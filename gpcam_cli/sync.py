"""Bring the local database up to date with GoPro."""

import os
import re
import shutil
import time
from collections import defaultdict

from . import api, exif
from .backup import store_meta
from .db import EXIF, GPMF, NO_METADATA, FileData, MediaRow
from .gpmf import extract_readings
from .meta import extract_gpmd_stream, find_gpmd_stream, summarize_exif, summarize_gpmf
from .util import chunks, pooled, retry


def full_sync(app):
    fetch(app)
    get_meta(app)
    while metas := grok_metadata(app):
        app.log.debug(f"Did a batch of {len(metas)}")
        # If an S3 bucket is configured, make sure all metadata is in the cache.
        if app.config.get("bucket"):
            store_meta(app, metas)
    get_moments(app)
    sync_files(app)
    find_gps_readings(app)


def fetch(app, full=False):
    """Store media we haven't seen, stopping at the first page with any we have unless full."""
    seen = set(app.db.load_media_ids())
    listed = app.api.list_while(lambda ms: full or all(m.id not in seen for m in ms))
    todo = []
    for m in listed:
        if m.id in seen:
            continue
        if m.file_size is not None and m.ready_to_view == "ready":
            todo.append(m)
        else:
            app.log.debug(f"Skipping {m.id} fn={m.filename}, view state: {m.ready_to_view}, "
                          f"size: {m.file_size}, see: https://gopro.com/media-library/{m.id}/")
    app.log.info(f"{len(todo)} new items")

    def resolve(m):
        def attempt(n):
            if n:
                app.log.info(f"Retrying fetch of {m.id} attempt {n}")
            return _media_row(app, m.id)

        return retry(attempt, 3)

    for batch in chunks(100, todo):
        app.log.info(f"Storing batch of {len(batch)}")
        app.db.store_media(pooled(app.opts.download_concurrency, resolve, batch))


def _media_row(app, mid):
    raw = app.api.medium(mid)
    medium = api.Medium.from_json(raw)
    variants = remove_urls(app.api.retrieve(mid))
    try:
        thumbnail = app.api.thumbnail(medium)
    except Exception as e:
        app.log.debug(f"No thumbnail for {mid}: {e}")
        thumbnail = None
    return MediaRow(medium, thumbnail, variants, raw)


def remove_urls(v):
    """Blank out the (signed, short lived) URLs of every listed object."""
    if isinstance(v, dict):
        return {k: remove_urls(x) for k, x in v.items()}
    if isinstance(v, list):
        return [{**x, "url": "", "head": "", "urls": [], "heads": []} if isinstance(x, dict) else x
                for x in v]
    return v


def refresh(app, mids):
    """Update what we know about specific media."""
    def one(mid):
        app.log.debug(f"Refreshing {mid}")
        return _media_row(app, mid)

    for batch in chunks(100, mids):
        app.log.info(f"Processing batch of {len(batch)}")
        app.db.store_media(pooled(app.opts.download_concurrency, one, batch))


def remove_deleted(app):
    """Forget local media that no longer exists remotely."""
    local = set(app.db.load_media_ids())
    app.log.debug(f"Found {len(local)} local items")
    remote = {m.id for m in app.api.list_while()}
    app.log.debug(f"Found {len(remote)} remote items")
    if missing := sorted(local - remote):
        app.log.info(f"Deleting missing items: {missing}")
        app.db.delete_media(missing)


def get_moments(app):
    need = app.db.moments_todo()
    if need:
        app.log.info(f"Need to fetch {len(need)} moments")
    found = pooled(app.opts.download_concurrency, app.api.moments, need)
    for mid, moments in zip(need, found):
        app.db.store_moments(mid, moments)


def grok_metadata(app):
    """Summarize a batch of raw metadata, returning the [(id, blob)] that made sense."""
    done = []
    for mid, fmt, blob in app.db.meta_todo():
        app.log.info(f"Updating {mid} {fmt}")
        try:
            if fmt == NO_METADATA:
                raise ValueError("Can't summarize with no metadata")
            summary = (summarize_gpmf if fmt == GPMF else summarize_exif)(blob)
        except ValueError as e:
            app.log.error(f"Error parsing stuff for {mid}: {e}")
            continue
        app.db.insert_meta(mid, summary)
        done.append((mid, blob))
    return done


def metadata_sources(info):
    """[(url, name)] of places to look for metadata, best (smallest) first."""
    stuff = info["_embedded"]
    # GoPro keeps the telemetry of single file videos on its own, which is tiny.  Recordings in
    # several parts have one of these per part (type "1.mp4"...), which aren't used here.
    sources = [(f["url"], "gpmf") for f in stuff["sidecar_files"]
               if f["label"] == "gpmf" and f["type"] == "mp4" and f["url"]]
    sources += [(f["url"], f["camera_position"]) for f in stuff["files"] if f["url"]]
    for label, name in (("mp4_low", "low"), ("high_res_proxy_mp4", "high"), ("concat", "concat"),
                        ("source", "src"), ("baked_source", "baked_src")):
        sources += [(v["url"], name) for v in stuff["variations"] if v["label"] == label]
    return sources


_EXTRACTORS = {
    **dict.fromkeys(("Video", "MultiClipEdit", "TimeLapseVideo"), (GPMF, ".mp4")),
    **dict.fromkeys(("Photo", "TimeLapse", "Burst"), (EXIF, ".jpg")),
}


def get_meta(app):
    """Extract raw metadata from media that has none stored yet."""
    needs = app.db.metablob_todo()
    app.log.info(f"Fetching meta {len(needs)}")
    app.log.debug(f"Need meta: {needs}")
    # Without this check every video would be permanently recorded as having no metadata.
    if any(_EXTRACTORS.get(typ, ("",))[0] == GPMF for _, typ in needs) and not (
            shutil.which("ffprobe") and shutil.which("ffmpeg")):
        raise RuntimeError("ffmpeg and ffprobe are required to read video metadata")
    pooled(app.opts.download_concurrency, lambda need: _get_meta(app, *need), needs)


def _get_meta(app, mid, typ):
    if typ not in _EXTRACTORS:
        app.log.error(f"Unhandled type: {typ}")
        return
    fmt, ext = _EXTRACTORS[typ]
    sources = metadata_sources(app.api.retrieve(mid))

    def cached(name):
        return os.path.join(app.opts.cache_dir, f"{mid}-{name}{ext}")

    def candidates():
        yield lambda: app.s3.get(mid)
        for url, name in sources:
            yield lambda: _extract(app, fmt, mid, _cache(app, mid, name, url, cached(name)))

    blob = None
    for candidate in candidates():
        try:
            blob = candidate()
            break
        except Exception as e:
            app.log.debug(f"No metadata for {mid} here: {e}")
    if blob is None:
        app.log.info(f"Found no metadata for {mid} ({typ})")
        app.db.insert_metablob(mid, NO_METADATA, None)
    else:
        app.log.info(f"MetaData stream for {mid} ({typ}) is {len(blob)} bytes")
        app.db.insert_metablob(mid, fmt, blob)

    for _, name in sources:
        if os.path.exists(cached(name)):
            os.remove(cached(name))


def _cache(app, mid, name, url, dest):
    if os.path.exists(dest):
        return dest

    def attempt(n):
        os.makedirs(app.opts.cache_dir, exist_ok=True)
        app.log.info(f"Fetching {mid} variant {name} attempt {n}")
        api.download(url, dest + ".tmp")
        os.replace(dest + ".tmp", dest)
        return dest

    # Don't insist on the telemetry file: there are other places to look.
    return retry(attempt, 1 if name == "gpmf" else 9)


def _extract(app, fmt, mid, path):
    if fmt == EXIF:
        with open(path, "rb") as f:
            try:
                return exif.minimal(f.read())
            except exif.ExifError as e:
                app.log.error(f"Can't find EXIF for {mid}: {e}")
                raise
    stream = find_gpmd_stream(path)
    if stream is None:
        app.log.error(f"Can't find GPMD stream for {mid}")
        raise ValueError("no gpmd")
    if not (blob := extract_gpmd_stream([path], stream)):
        raise ValueError("empty gpmd stream")
    return blob


def wait(app):
    """Block until nothing is uploading or transcoding, showing what is."""
    def attempt(n):
        if n:
            app.log.info(f"Retrying notReady call attempt {n}")
        return app.api.not_ready()

    while True:
        ms = retry(attempt, 9)
        by_state = defaultdict(list)
        for m in ms:
            by_state[m.ready_to_view].append(m)
        for state, media in sorted(by_state.items()):
            print(f"{state.capitalize()}:")
            for m in media:
                print(f"  {m.id} - {m.filename or ''}")
        if all(m.ready_to_view == "failure" for m in ms):
            return
        time.sleep(15)


def find_gps_readings(app):
    todo = app.db.gps_readings_todo()
    if todo:
        app.log.info(f"Found {len(todo)} gps readings to process")
    for mid in todo:
        app.log.debug(f"Finding gps readings for {mid}")
        fmt, blob = app.db.load_metablob(mid) or (None, None)
        if fmt == GPMF and blob is not None:
            app.db.store_gps_readings(mid, extract_readings(blob))


def sync_files(app):
    """Record the size of every file GoPro has for each medium."""
    todo = app.db.file_todo()
    if todo:
        app.log.info(f"Found {len(todo)} media with files to process")

    def update_length(stuff):
        head, _, fd = stuff
        try:
            fd.file_size = api.content_length(head)
            return fd
        except Exception as e:
            app.log.error(f"Could not find data for {fd}: {e}")
            return None

    for mid in todo:
        found = extract_files(mid, app.api.retrieve(mid))
        if not found:
            app.log.info(f"No files found for {mid}")
            continue
        app.log.debug(f"Found {len(found)} files for {mid}")
        sized = pooled(app.opts.download_concurrency, update_length, found)
        app.db.store_files([f for f in sized if f])


def extract_files(mid, info):
    """[(head url, url, FileData)] for everything GoPro has of a medium.  Sizes are zero."""
    stuff = info["_embedded"]
    out = [(f["head"], f["url"],
            FileData(mid, section, f["label"], f["type"], f.get("item_number") or 0))
           for section, key in (("var", "variations"), ("sidecar", "sidecar_files"))
           for f in stuff[key]]
    typ = re.sub(r"^\.", "", os.path.splitext(info["filename"])[1]).lower()
    return out + [(f["head"], f["url"],
                   FileData(mid, "files", f"{f['item_number']}.{typ}", typ, f["item_number"]))
                  for f in stuff["files"]]
