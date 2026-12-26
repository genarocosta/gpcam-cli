"""Copy media to S3 (via a lambda function) or to a local directory."""

import json
import os
import shutil

from . import api
from .files import from_directory_full, parse_name
from .util import chunks, pooled, retry


def extract_media(mid, info):
    """[(key, head url, url)] for all files of a medium."""
    stuff = info["_embedded"]
    prefix = f"derivatives/{mid}/{mid}"
    out = []
    for section, key in (("var", "variations"), ("sidecar", "sidecar_files")):
        for f in stuff[key]:
            n = f.get("item_number")
            suffix = "" if n is None else f"-{n}"
            out.append((f"{prefix}-{section}-{f['label']}{suffix}.{f['type']}", f["head"], f["url"]))
    ext = os.path.splitext(info["filename"])[1][1:] or "mp4"
    out += [(f"{prefix}-files-{f['item_number']}.{ext}", f["head"], f["url"])
            for f in stuff["files"]]
    # Explicitly ignoring concats because they're derived and huge.
    return [x for x in out if not x[0].endswith("-concat.mp4")]


def extract_orig(mid, info):
    """Like extract_media, but only what came out of the camera."""
    def original(key):
        k = key.lower()
        return ("-source" in k or "-baked_source" in k or "raw_photo.gpr" in k
                or (k.endswith((".jpg", ".mp4")) and "-file" in k))

    return [x for x in extract_media(mid, info) if original(x[0])]


def _retrieve(app, mid):
    def attempt(n):
        if n:
            app.log.info(f"retrying metadata {mid} attempt {n}")
        return app.api.retrieve(mid)

    return retry(attempt, 9)


# S3

def backup(app, extract):
    """Ask the lambda function to copy the next few media."""
    todo = app.db.list_to_copy_to_s3()[:5]
    app.log.debug(f"todo: {todo}")
    pooled(app.opts.upload_concurrency, lambda mid: _copy_to_s3(app, extract, mid), todo)


def _copy_to_s3(app, extract, mid):
    todo = extract(mid, _retrieve(app, mid))
    bucket, func = app.s3.bucket, app.config.get("s3copyfunc", "")

    def copy(item):
        key, head, url = item
        app.log.debug(f"Queueing copy of {mid} to {key}")
        app.aws("lambda").invoke(FunctionName=func, InvocationType="Event", Payload=json.dumps(
            {"src": url, "head": head, "dest": {"bucket": bucket, "key": key}, "mid": mid}))

    pooled(5, copy, todo)
    app.db.queued_copy_to_s3([(mid, key) for key, _, _ in todo])


def receive_s3_copy_queue(app):
    """Collect lambda results from SQS until nothing is outstanding."""
    queue_url = app.config.get("s3copySQSQueue", "")

    def receive(n):
        # Poll in parallel to keep up with bursts, but only wait for messages on the first.
        return app.aws("sqs").receive_message(
            QueueUrl=queue_url, MaxNumberOfMessages=10, VisibilityTimeout=60,
            WaitTimeSeconds=20 if n == 0 else 0).get("Messages", [])

    def delete(entries):
        app.aws("sqs").delete_message_batch(QueueUrl=queue_url, Entries=entries)

    while waiting := app.db.list_s3_waiting():
        app.log.info(f"Waiting for {len(waiting)} files to finish copying")
        pollers = min(9, len(waiting) // 10) + 1
        msgs = [m for ms in pooled(pollers, receive, range(pollers)) for m in ms]
        app.log.info(f"Processing {len(msgs)} responses")
        results = [_copy_result(json.loads(m["Body"])) for m in msgs]
        for key, ok, _ in results:
            app.log.debug(f"Finished {key} with status: {ok}")
        app.db.mark_s3_copy_complete(results)
        if msgs:
            app.log.debug("Deleting processed messages from SQS.")
            batches = chunks(10, [{"Id": str(i), "ReceiptHandle": m["ReceiptHandle"]}
                                  for i, m in enumerate(msgs, 1)])
            pooled(len(batches), delete, batches)
    app.log.info("Not waiting for any results")


def _copy_result(body):
    request = body["requestPayload"]
    slim = {k: v for k, v in request.items() if k not in ("src", "head")}
    return (request["dest"]["key"], body["requestContext"]["condition"] == "Success",
            body | {"requestPayload": slim})


# Metadata in S3

def store_meta(app, blobs):
    """Upload any of these [(id, blob)] that S3 doesn't have."""
    have = app.s3.list()
    todo = [(mid, blob) for mid, blob in blobs if mid not in have]
    if todo:
        app.log.info(f"storemeta todo: {[mid for mid, _ in todo]}")
    pooled(app.opts.upload_concurrency, lambda x: app.s3.put(*x), todo)


def clear_meta(app):
    """Drop local metadata blobs that are safely in S3."""
    have = app.s3.list()
    backed_up = [mid for mid, _ in app.db.select_metablobs() if mid in have]
    app.log.debug(f"clearing {backed_up}")
    app.db.clear_metablobs(backed_up)


# Local

def local_backup(app, extract, paths):
    download_media(app, extract, paths, app.db.list_to_copy_locally())


def download_media(app, extract, paths, mids):
    """Download media into paths[0], skipping any already in one of the paths."""
    have = set()
    for path in paths:
        for d, dirs, _ in os.walk(path, followlinks=True):
            if os.path.basename(d) in ("Proxy", "tmp"):
                dirs.clear()
            have.update(dirs)
    todo = [mid for mid in mids if mid not in have]
    app.log.debug(f"todo: {todo}")

    def one(mid):
        medium = app.db.load_medium(mid)
        if medium is None:
            app.log.error(f"Cannot find record for {mid}")
        else:
            _download_medium(app, paths[0], extract, medium)

    pooled(app.opts.download_concurrency, one, todo)


def _download_medium(app, path, extract, medium):
    mid, tmp = medium.id, os.path.join(path, "tmp")
    app.log.info(f"Beginning backup of {mid}")
    info = _retrieve(app, mid)
    todo = extract(mid, info)
    if not todo:
        app.log.info(f"Nothing to back up for {mid}")
        return

    def staged(key):
        return os.path.join(tmp, key.removeprefix("derivatives/"))

    sources = sorted(key for key, _, _ in todo if "-var-source" in key)
    _copy_references(app, info, mid, [staged(k) for k in sources])

    def fetch(item):
        key, _, url = item

        def attempt(n):
            app.log.debug(f"Fetching {mid} {key} attempt {n}")
            _store(app, staged(key), lambda dest: api.download(url, dest))

        retry(attempt, 9)

    pooled(5, fetch, todo)
    _link_names(app, medium, [staged(k) for k, _, _ in todo if "-var-source" in k])

    final = os.path.join(path, medium.captured_at.strftime("%Y/%m"), mid)
    os.makedirs(os.path.dirname(final), exist_ok=True)
    os.rename(os.path.join(tmp, mid), final)
    when = int(medium.captured_at.timestamp())
    os.utime(final, (when, when))
    app.log.info(f"Completed backup of {mid}")


def _store(app, dest, write):
    """Create dest through a temporary file, unless it already exists."""
    if os.path.exists(dest):
        app.log.debug(f"Using existing file: {dest}")
        return
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    partial = dest + ".tmp"
    # A leftover may be a hard link to the user's own footage: never write through it.
    if os.path.lexists(partial):
        os.remove(partial)
    write(partial)
    os.replace(partial, dest)


def _copy_references(app, info, mid, dests):
    """Take source files from the reference directory, if it has exactly these."""
    if not app.opts.reference_dir:
        return
    group = from_directory_full(app.opts.reference_dir).get(info["filename"], [])
    refs = [f.path for f in group if os.path.basename(f.dir) == mid]
    if len(refs) != len(dests):
        app.log.debug(f"no match {dests} {refs}")
        return

    for src, dest in zip(refs, dests):
        def link_or_copy(partial):
            try:
                os.link(src, partial)
            except OSError:
                shutil.copyfile(src, partial)

        app.log.info(f"Copying local file {src} to {dest}")
        _store(app, dest, link_or_copy)


def _link_names(app, medium, paths):
    """Give source files the names the camera would have used, too."""
    f = parse_name(medium.filename) if medium.filename else None
    if f is None:
        return
    for existing in paths:
        new = os.path.join(os.path.dirname(existing), f.name)
        app.log.debug(f"  linking {existing} -> {new}")
        try:
            os.link(existing, new)
        except OSError as e:
            app.log.debug(f"  not linked: {e}")
        f = f.next()
