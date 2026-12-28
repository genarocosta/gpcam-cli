"""Create and resume uploads."""

import hashlib
import os
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from . import api, exif
from .api import Uploader, refused, temporary, upload_gone
from .backup import extract_media
from .db import EXIF, GPMF
from .files import JPG, find_files, parse_and_group
from .meta import extract_gpmd_stream, find_gpmd_stream
from .util import pooled, retry

RETRIES = 8  # about 8 minutes in total


class UploadError(Exception):
    """What couldn't be done with which file.  The cause is the original error."""

    @property
    def fatal(self):
        """Whether every other file would fail too, because the user isn't authenticated."""
        e = self.__cause__
        return isinstance(e, api.APIError) and (e.code == 401 or "/oauth2/" in e.request)


def _step(app, path, what, fn, when=temporary):
    """Call fn, retrying while `when` allows it."""
    def attempt(n):
        if n:
            app.log.info(f"{path}: trying again to {what}, attempt {n} of {RETRIES}")
        return fn()

    try:
        return retry(attempt, RETRIES, when)
    except Exception as e:
        raise UploadError(f"{path}: couldn't {what}: {type(e).__name__}: {e}") from e


def _ask(fn):
    return retry(lambda n: fn(), RETRIES, temporary)


def create_uploads(app, paths, dry_run=False):
    """Create an upload for each recording found in paths (files or directories).

    Recordings that are repeated in paths or already in the cloud are skipped.  A dry run only
    shows what would happen.  Returns the errors of those that failed, which aren't queued.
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
        return []

    errors = []

    def upload(group):
        files = [f.path for f in group]
        photo = group[0].codec == JPG
        try:
            mid = create_multipart(app, "Photo" if photo else "Video", files)
        except UploadError as e:
            if e.fatal:
                raise
            app.log.error(str(e))
            errors.append(e)
            return
        try:
            app.db.insert_metablob(mid, EXIF if photo else GPMF, _metadata(photo, files))
        except OSError as e:  # sync can get it from the cloud later
            app.log.error(f"{files[0]}: couldn't read its metadata: {e}")

    pooled(app.opts.upload_concurrency, upload, good)
    return errors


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
    media = {m.id: m for m in _ask(app.api.list_while) + _ask(app.api.not_ready)
             if m.ready_to_view != "failure"}
    names = {m.id: m.filename for m in app.db.load_media()}

    def name(m):
        # Listings don't include names.
        found = m.filename or names.get(m.id) or (_find(app, m.id) or {}).get("filename")
        return (found or "").upper()

    by_name = defaultdict(list)
    for m, n in zip(media.values(), pooled(app.opts.download_concurrency, name, media.values())):
        by_name[n].append(m)

    def check(group):
        size = _size([group])
        others = []
        # Cameras reuse names, so look at the likeliest first.
        for m in sorted(by_name[group[0].name.upper()], key=lambda m: m.file_size != size):
            if _find(app, m.id) is None:
                continue
            if m.file_size == size:
                return f"already in the cloud as {m.id}"
            if _is_abandoned(app, m):
                app.log.info(f"Ignoring {m.id}, an upload of {group[0].name} that never finished")
                continue
            if m.ready_to_view != "ready":
                # There may be nothing to compare with yet, so leave it for another time.
                return (f"{m.id} has the same name and is still {m.ready_to_view} in the cloud; "
                        "try again when it's done")
            if _ask(lambda: _cloud_size(app, m.id)) == size:
                return f"already in the cloud as {m.id}"
            others.append(m.id)
        if others:
            app.log.info(f"{group[0].path} isn't in the cloud yet: {', '.join(others)} has the same "
                         "name, but is another recording or only a part of it")
        return None

    reasons = pooled(app.opts.download_concurrency, check, groups)
    return ([g for g, why in zip(groups, reasons) if not why],
            [(g, why) for g, why in zip(groups, reasons) if why])


def _cloud_size(app, mid):
    """Total size of what was uploaded for a medium."""
    found = extract_media(mid, app.api.retrieve(mid))
    sources = [x for x in found if "-var-source" in x[0]] or [x for x in found if "-files-" in x[0]]
    return sum(api.content_length(head) for _, head, _ in sources)


def _find(app, mid):
    """The record of a medium, or None if it was deleted.  Listings take a while to notice."""
    try:
        return _ask(lambda: app.api.medium(mid))
    except api.APIError as e:
        if e.code == 404:
            return None
        raise


def _is_abandoned(app, m):
    """Whether a medium never got its files, and nothing seems to be sending them."""
    # Files only show up when complete, so give time to uploads from other devices.
    old = datetime.now(timezone.utc) - m.created_at > timedelta(days=7)
    if not (m.ready_to_view == "registered" or m.ready_to_view == "uploading" and old):
        return False
    try:
        return _ask(lambda: _cloud_size(app, m.id)) == 0
    except api.APIError as e:
        if e.code in (403, 404):  # what S3 says of files that don't exist
            return True
        raise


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
    # Trying again after an unclear failure could create two of these.
    mid = _step(app, paths[0], "create it in the cloud", lambda: up.create_medium(medium_type),
                refused)

    def create(item):
        n, path = item
        size = os.path.getsize(path)
        upload = _step(app, path, "create its upload", lambda: up.create_upload(did, n, size))
        app.log.info(f"Creating part {path} as {mid} part {n}: did={did}, upid={upload.id}")
        app.db.store_upload(path, mid, upload, did, n, up.chunk_size)

    try:
        did = _step(app, paths[0], "create its source", lambda: up.create_source(len(paths)),
                    refused)
        pooled(app.opts.upload_concurrency, create, enumerate(paths, 1))
    except Exception:
        # Don't leave behind something that will never be uploaded.
        for n in range(1, len(paths) + 1):
            app.db.completed_upload(mid, n)
        try:
            app.api.delete(mid)
        except Exception as e:
            app.log.error(f"Couldn't remove {mid}, which is empty: {e}")
        raise
    app.log.info("Multipart upload created.  Use the 'upload' command to complete the upload.")
    return mid


def resume_uploads(app):
    """Upload every chunk still missing.

    A recording that fails doesn't stop the others, and stays queued.  Returns the errors.
    """
    def nchunks(us):
        return sum(len(u.parts) for u in us)

    def mb(us):
        return sum(u.chunk_size // (1024 * 1024) * len(u.parts) for u in us)

    groups = app.db.list_partial_uploads()
    everything = [u for g in groups for u in g]
    app.log.info(f"Have {len(groups)} media items to upload in {len(everything)} parts with a "
                 f"total of {nchunks(everything)} chunks ({mb(everything)} MB)")
    while True:
        failed, errors = [], []
        for group in groups:
            mid = group[0].medium_id
            app.log.info(f"Uploading {mid} in {nchunks(group)} chunks ({mb(group)} MB)")
            try:
                _upload_group(app, group)
                app.log.info(f"Finished uploading {mid}")
            except UploadError as e:
                if e.fatal:
                    raise
                app.log.error(f"{e}.  It stays queued")
                failed.append(group)
                errors.append(e)
        # Whatever was wrong may be over, unless it's been the same for all of them.
        if not failed or len(failed) == len(groups):
            return errors
        app.log.info(f"Trying the {len(failed)} media items that failed again")
        groups = failed


def _upload_group(app, group):
    for u in group:
        _upload_file(app, u)
    first = group[0]
    up = Uploader(app.api, first.filename, first.chunk_size, first.medium_id)
    _step(app, first.filename, "mark it as uploaded", lambda: up.mark_available(first.did))
    # Only now, or a failure above would be forgotten.
    for u in group:
        app.db.completed_upload(u.medium_id, u.partnum)


def _upload_file(app, u):
    size = _step(app, u.filename, "read it", lambda: os.path.getsize(u.filename))
    up = Uploader(app.api, u.filename, u.chunk_size, u.medium_id)
    for renewed in (False, True):
        try:
            _send_chunks(app, up, u, size)
            _step(app, u.filename, "complete its upload",
                  lambda: up.complete_upload(u.upid, u.did, u.partnum, size))
            return
        except UploadError as e:
            if not upload_gone(e.__cause__):
                raise
            # It was completed if we were interrupted, or the answer was lost, right after that.
            if _step(app, u.filename, "check if it arrived", lambda: _arrived(app, u, size)):
                app.log.info(f"{u.filename} had already arrived")
                return
            if renewed:
                raise
        app.log.info(f"The upload of {u.filename} expired: starting it over")
        new = _step(app, u.filename, "create its upload again",
                    lambda: up.create_upload(u.did, u.partnum, size))
        app.db.store_upload(u.filename, u.medium_id, new, u.did, u.partnum, u.chunk_size)
        u.upid, u.parts = new.id, [p.part for p in new.parts]


def _arrived(app, u, size):
    """Whether the cloud has the whole file."""
    try:
        files = app.api.retrieve(u.medium_id)["_embedded"]["files"]
        return any(f.get("item_number") == u.partnum and api.content_length(f["head"]) == size
                   for f in files)
    except api.APIError as e:
        if e.code in (403, 404):  # what S3 says of files that don't exist
            return False
        raise


def _send_chunks(app, up, u, size):
    def chunk(part):
        app.log.debug(f"Uploading part {part.part} of {u.filename}")
        up.upload_chunk(u.filename, part, app.log)
        app.db.completed_upload_part(u.medium_id, part.part, u.partnum)
        u.parts.remove(part.part)
        app.log.debug(f"Finished part {part.part} of {u.filename}")

    while u.parts:
        upload = _step(app, u.filename, "get its upload addresses",
                       lambda: up.get_upload(u.upid, u.did, u.partnum, size))
        # Last chunk first.
        todo = sorted((p for p in upload.parts if p.part in u.parts), key=lambda p: -p.part)
        if len(todo) != len(u.parts):
            raise UploadError(f"{u.filename}: GoPro didn't give addresses for all of its chunks. "
                              "Did the file change?")
        app.log.info(f"Uploading {u.filename} ({size} bytes) as {u.medium_id}:{u.partnum}: "
                     f"did={u.did}, upid={u.upid}, parts={len(todo)}")
        try:
            pooled(app.opts.upload_concurrency, chunk, todo)
        except Exception as e:
            # The addresses expire, so get new ones for as long as that helps.
            if getattr(e, "code", None) == 403 and len(u.parts) < len(todo):
                continue
            raise UploadError(f"{u.filename}: couldn't send its content: "
                              f"{type(e).__name__}: {e}") from e
