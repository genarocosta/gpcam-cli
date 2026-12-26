"""Create and resume uploads."""

import hashlib
import os
from collections import Counter, defaultdict

from . import api, exif
from .api import Uploader
from .backup import extract_media
from .db import EXIF, GPMF
from .files import JPG, find_files, parse_and_group
from .meta import extract_gpmd_stream, find_gpmd_stream
from .util import pooled


def create_uploads(app, paths, dry_run=False):
    """Create an upload for each recording found in paths (files or directories).

    Recordings that are repeated in paths or already in the cloud are skipped.  A dry run only
    shows what would happen.
    """
    found = set()
    for p in paths:
        os.stat(p)  # complain about missing files now
        found.update(find_files(p) if os.path.isdir(p) else [p])
    # Skip files already being uploaded, whether by a repeated command or a multipart upload.
    queued = app.db.list_queued_files()
    already = {os.path.realpath(p) for p in queued}
    candidates = sorted(p for p in found if os.path.realpath(p) not in already)
    bad, good = parse_and_group(candidates)
    if bad:
        app.log.info(f"Ignoring some unknown files: {bad}")

    good, skipped = _skip_repeated(good, [p for p in queued if os.path.isfile(p)])
    good, in_cloud = _skip_in_cloud(app, good)
    skipped += in_cloud
    for group, why in skipped:
        say = print if dry_run else app.log.info
        say(f"Skipping {_describe(group)}: {why}")
    if dry_run:
        for group in good:
            print(f"Would upload {_describe(group)}")
        print(f"{len(good)} to upload ({_size(good) / 1e9:.2f} GB), {len(skipped)} skipped, "
              f"{len(bad)} ignored, {len(found) - len(candidates)} files already queued")
        return

    def upload(group):
        files = [f.path for f in group]
        photo = group[0].codec == JPG
        mid = create_multipart(app, "Photo" if photo else "Video", files)
        app.db.insert_metablob(mid, EXIF if photo else GPMF, _metadata(photo, files))

    pooled(app.opts.upload_concurrency, upload, good)


def _size(groups):
    return sum(os.path.getsize(f.path) for g in groups for f in g)


def _describe(group):
    return " + ".join(f.path for f in group)


def _skip_repeated(groups, queued):
    """Drop recordings whose every file is a copy of one in another recording or in queued.

    Returns (groups to keep, [(group, reason)]).
    """
    sizes = Counter(os.path.getsize(p) for p in queued + [f.path for g in groups for f in g])

    def identity(path):
        size = os.path.getsize(path)
        if sizes[size] == 1:
            return size, None  # nothing else can be the same, so don't bother reading it
        with open(path, "rb") as f:
            return size, hashlib.file_digest(f, "sha256").digest()

    seen = {identity(p): p for p in queued}
    keep, skipped = [], []
    # Longest first, so that a stray copy of one part gives way to the whole recording.
    for g in sorted(groups, key=len, reverse=True):
        ids = [identity(f.path) for f in g]
        if all(i in seen for i in ids):
            skipped.append((g, f"same content as {seen[ids[0]]}"))
        else:
            keep.append(g)
            for i, f in zip(ids, g):
                seen.setdefault(i, f.path)
    return sorted(keep, key=lambda g: g[0].path), skipped


def _skip_in_cloud(app, groups):
    """Drop recordings GoPro has with the same name and size.  Same results as above."""
    if not groups:
        return [], []
    app.log.info("Checking what is already in the cloud")
    media = {m.id: m for m in app.api.list_while() + app.api.not_ready()
             if m.ready_to_view != "failure"}
    names = {m.id: m.filename for m in app.db.load_media()}

    def name(m):
        # Listings don't include names.
        found = m.filename or names.get(m.id) or app.api.medium(m.id).get("filename")
        return (found or "").upper()

    by_name = defaultdict(list)
    for m, n in zip(media.values(), pooled(app.opts.download_concurrency, name, media.values())):
        by_name[n].append(m)

    def check(group):
        size = _size([group])
        for m in by_name[group[0].name.upper()]:
            if m.file_size == size:
                return f"already in the cloud as {m.id}"
            if m.ready_to_view != "ready":
                # There may be nothing to compare with yet, so leave it for another time.
                return (f"{m.id} has the same name and is still {m.ready_to_view} in the cloud; "
                        "try again when it's done, or see the cleanup command")
            if _cloud_size(app, m.id) == size:
                return f"already in the cloud as {m.id}"
            app.log.info(f"{group[0].path} has the same name as {m.id}, but a different size")
        return None

    reasons = pooled(app.opts.download_concurrency, check, groups)
    return ([g for g, why in zip(groups, reasons) if not why],
            [(g, why) for g, why in zip(groups, reasons) if why])


def _cloud_size(app, mid):
    """Total size of what was uploaded for a medium."""
    found = extract_media(mid, app.api.retrieve(mid))
    sources = [x for x in found if "-var-source" in x[0]] or [x for x in found if "-files-" in x[0]]
    return sum(api.content_length(head) for _, head, _ in sources)


def _metadata(photo, files):
    if photo:
        with open(files[0], "rb") as f:
            try:
                return exif.minimal(f.read())
            except exif.ExifError:
                return None
    stream = find_gpmd_stream(files[0])
    return None if stream is None else extract_gpmd_stream(files, stream)


def create_multipart(app, medium_type, paths):
    """Create one medium made of all the given files, in order.  Returns its id."""
    up = Uploader(app.api, paths[0], app.opts.chunk_size)
    mid = up.create_medium(medium_type)
    did = up.create_source(len(paths))

    def create(item):
        n, path = item
        upload = up.create_upload(did, n, os.path.getsize(path))
        app.log.info(f"Creating part {path} as {mid} part {n}: did={did}, upid={upload.id}")
        app.db.store_upload(path, mid, upload, did, n, up.chunk_size)

    pooled(app.opts.upload_concurrency, create, enumerate(paths, 1))
    app.log.info("Multipart upload created.  Use the 'upload' command to complete the upload.")
    return mid


def resume_uploads(app):
    """Upload every chunk still missing."""
    def nchunks(us):
        return sum(len(u.parts) for u in us)

    def mb(us):
        return sum(u.chunk_size // (1024 * 1024) * len(u.parts) for u in us)

    groups = app.db.list_partial_uploads()
    everything = [u for g in groups for u in g]
    app.log.info(f"Have {len(groups)} media items to upload in {len(everything)} parts with a "
                 f"total of {nchunks(everything)} chunks ({mb(everything)} MB)")
    for group in groups:
        first = group[0]
        app.log.info(f"Uploading {first.medium_id} in {nchunks(group)} chunks ({mb(group)} MB)")
        for u in group:
            _upload_file(app, u)
        app.log.info(f"Finished uploading {first.medium_id}")
        Uploader(app.api, first.filename, first.chunk_size,
                 first.medium_id).mark_available(first.did)


def _upload_file(app, u):
    size = os.path.getsize(u.filename)
    up = Uploader(app.api, u.filename, u.chunk_size, u.medium_id)
    upload = up.get_upload(u.upid, u.did, u.partnum, size)
    # Last chunk first.
    todo = sorted((p for p in upload.parts if p.part in u.parts), key=lambda p: -p.part)
    app.log.info(f"Uploading {u.filename} ({size} bytes) as {u.medium_id}:{u.partnum}: "
                 f"did={u.did}, upid={u.upid}, parts={len(todo)}")

    def chunk(part):
        app.log.debug(f"Uploading part {part.part} of {u.filename}")
        up.upload_chunk(u.filename, part, app.log)
        app.db.completed_upload_part(u.medium_id, part.part, u.partnum)
        app.log.debug(f"Finished part {part.part} of {u.filename}")

    pooled(app.opts.upload_concurrency, chunk, todo)
    up.complete_upload(u.upid, u.did, u.partnum, size)
    app.db.completed_upload(u.medium_id, u.partnum)
