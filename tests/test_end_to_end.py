"""Whole commands against a fake GoPro."""

import contextlib
import gzip
import io
import json
import os
import re
import shutil
import socket
import struct
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from gpcam_cli import api, backup, cli, sync, upload, web
from gpcam_cli.api import AuthInfo
from gpcam_cli.app import App, Options
from gpcam_cli.cli import main
from gpcam_cli.db import EXIF, GPMF, NO_METADATA
from gpcam_cli.util import iso_time

from . import samples
from .test_db import fresh_db

HAVE_FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")


class FakeGoPro(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def reply(self, body=b"", status=200):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def handle_any(self):
        s = self.server
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        url = urlsplit(self.path)
        parts, q = url.path.strip("/").split("/"), parse_qs(url.query)
        s.requests.append((self.command, url.path, body))
        if parts[0] == "blob":
            if self.command == "PUT":
                if s.failures:
                    s.failures.pop()
                    return self.reply(status=500)
                s.uploaded[parts[1]] = body
                return self.reply()
            blob = s.blobs.get(parts[1])
            return self.reply(b"gone", 404) if blob is None else self.reply(blob)
        if url.path == "/v1/oauth2/token":
            s.tokens += 1
            return self.reply({"access_token": f"token{s.tokens}", "expires_in": 7200,
                               "refresh_token": "r", "resource_owner_id": "me"})
        if self.headers["Authorization"] != f"Bearer token{s.tokens}":
            return self.reply(b"who?", 401)
        route = (self.command, *parts)
        if route == ("GET", "media", "search"):
            n = int(q["page"][0]) - 1
            size = 2  # ignore per_page to exercise paging
            return self.reply({"_embedded": {"media": s.media[n * size:(n + 1) * size]}})
        if route == ("GET", "media", "filters", "not-ready"):
            n = int(q["page"][0]) - 1
            return self.reply({"_embedded": {"media": s.not_ready[n * 200:(n + 1) * 200]}})
        for problem in s.problems:
            if problem[:2] == (self.command, url.path) and problem[2]:
                status, body = problem[2].pop(0)
                if status:
                    return self.reply(body, status)
        if route == ("DELETE", "media"):
            s.deleted += q["ids"]
            return self.reply({"_embedded": {"errors": [
                {"reason": "not_found", "code": 5022, "id": i} for i in q["ids"] if i in s.stale]}})
        if route == ("POST", "media"):
            return self.reply({"id": "new1"})
        if route == ("POST", "derivatives"):
            return self.reply({"id": "deriv1"})
        if route == ("POST", "user-uploads"):
            return self.reply({"id": f"up{json.loads(body)['item_number']}"})
        if route[:2] == ("GET", "user-uploads"):
            size, chunk = int(q["file_size"][0]), int(q["part_size"][0])
            item = q["item_number"][0]
            return self.reply({"_embedded": {"authorizations": [
                {"Content-Length": str(min(chunk, size - i * chunk)), "part": i + 1,
                 "url": f"{api.API}/blob/{item}-{i + 1}"}
                for i in range(int(q["per_page"][0]))]}})
        if self.command == "PUT":
            return self.reply(b"")
        if parts[0] == "media" and len(parts) == 2:
            found = [m for m in s.media + s.not_ready if m["id"] == parts[1] not in s.stale]
            return self.reply(found[0]) if found else self.reply(b"", 404)
        if parts[-1] == "download":
            return self.reply(s.downloads[parts[1]])
        if parts[-1] == "moments":
            return self.reply({"_embedded": {"moments": [{"id": "mo1", "time": 5}, {"id": "mo2"}]}})
        self.reply(b"huh?", 404)

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = handle_any


def medium(mid, typ, filename, **kw):
    return {"id": mid, "camera_model": None, "captured_at": "2021-11-26T00:00:01Z",
            "created_at": "2021-11-27T00:00:00Z", "file_size": 10, "moments_count": 0,
            "ready_to_view": "ready", "source_duration": "3000", "type": typ, "token": "tok" + mid,
            "width": 1920, "height": 1080, "filename": filename, "extra": "kept"} | kw


def links(blob):
    url = f"{api.API}/blob/{blob}"
    return {"url": url, "head": url, "urls": [url], "heads": [url], "width": 1, "height": 2}


def download(filename, files=(), variations=()):
    return {"filename": filename, "_embedded": {
        "files": [links(b) | {"camera_position": "default", "item_number": n}
                  for n, b in enumerate(files, 1)],
        "variations": [links(b) | {"label": label, "type": "mp4", "quality": "x"}
                       | ({"item_number": n} if n else {}) for label, n, b in variations],
        "sprites": [], "sidecar_files": []}}


class FakeAWS:
    """Just enough of S3, Lambda and SQS.  The lambda function always succeeds."""

    def __init__(self):
        self.objects, self.queue, self.gone = {}, [], []

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, Bucket, Key, Body, StorageClass):
        self.objects[Key] = Body

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return types.SimpleNamespace(paginate=lambda Bucket, Prefix: [
            {}, {"Contents": [{"Key": k} for k in self.objects if k.startswith(Prefix)]}])

    def invoke(self, FunctionName, InvocationType, Payload):
        self.queue.append({"ReceiptHandle": f"r{len(self.queue)}", "Body": json.dumps({
            "requestContext": {"condition": "Success"}, "requestPayload": json.loads(Payload)})})

    def receive_message(self, MaxNumberOfMessages, **kw):
        out = [self.queue.pop() for _ in range(min(MaxNumberOfMessages, len(self.queue)))]
        return {"Messages": out} if out else {}

    def delete_message_batch(self, QueueUrl, Entries):
        assert len(Entries) <= 10
        self.gone += [e["ReceiptHandle"] for e in Entries]


class EndToEnd(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.realpath(tmp.name)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.dir)

        self.gopro = s = self.serve(ThreadingHTTPServer(("127.0.0.1", 0), FakeGoPro))
        s.requests, s.uploaded, s.failures, s.deleted, s.not_ready = [], {}, [], [], []
        s.problems = []  # (method, path, [(status, body) of each answer; status 0 is normal])
        s.stale = []  # deleted, but still listed
        s.tokens = 0
        base = f"http://127.0.0.1:{s.server_port}"
        for p in (mock.patch.object(api, "API", base),
                  mock.patch.object(api, "THUMBNAIL", base + "/blob/thumb-{token}"),
                  mock.patch("gpcam_cli.util.BACKOFF", 0.001),
                  contextlib.redirect_stderr(io.StringIO())):
            p.__enter__()
            self.addCleanup(p.__exit__, None, None, None)

        s.media = [medium("vid1", "Video", "GH010001.MP4", moments_count=2),
                   medium("pic1", "Photo", "GOPR0002.JPG", captured_at="2021-02-03T00:00:00Z"),
                   medium("wait1", "Video", "GH010003.MP4", ready_to_view="transcoding"),
                   medium("none1", "Video", "GH010004.MP4")]
        s.blobs = {"thumb-tokvid1": b"\xff\xd8thumb", "v1": b"part one", "v2": b"part two",
                   "low": samples.mp4(samples.TELEMETRY), "pic": samples.jpeg(), "junk": b"junk"}
        s.downloads = {
            "vid1": download("GH010001.MP4", variations=[
                ("source", 1, "v1"), ("source", 2, "v2"), ("mp4_low", None, "low"),
                ("concat", None, "gone")]),
            "pic1": download("GOPR0002.JPG", files=["pic"]),
            "none1": download("GH010004.MP4", files=["junk"])}

        self.db = fresh_db()
        self.addCleanup(self.db.conn.close)
        self.app = App(Options(cache_dir=".cache", chunk_size=1000, client_id="me", client_secret="shh"), self.db)
        self.aws = FakeAWS()
        self.app.aws = lambda service: self.aws
        self.db.update_auth(AuthInfo("stale", 0, "r", "me"))  # must be refreshed first

    def serve(self, server):
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def write(self, path, data):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return os.path.abspath(path)

    def read(self, path):
        with open(path, "rb") as f:
            return f.read()

    # Sync

    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    def test_sync(self):
        self.app.set_config("bucket", "b")
        sync.full_sync(self.app)
        self.assertEqual(self.gopro.tokens, 1)
        self.assertCountEqual(self.db.load_media_ids(), ["vid1", "pic1", "none1"])
        self.assertEqual(self.db.load_thumbnail("vid1"), b"\xff\xd8thumb")
        self.assertIsNone(self.db.load_thumbnail("pic1"))
        self.assertEqual(self.db.load_metablob("vid1"), (GPMF, samples.TELEMETRY))
        self.assertEqual(self.db.load_metablob("pic1")[0], EXIF)
        self.assertEqual(self.db.load_metablob("none1"), (NO_METADATA, None))
        self.assertEqual(self.db.load_meta("vid1").camera_model, "HERO11 Black")
        self.assertAlmostEqual(self.db.load_meta("pic1").lat, 37.5)
        self.assertEqual(len(self.db.gps_readings("vid1", 1000)), 3)
        self.assertEqual(self.db.moments_todo(), [])
        self.assertCountEqual([(f.label, f.item_num, f.file_size) for f in self.db.load_files("vid1")],
                              [("source", 1, 8), ("source", 2, 8),
                               ("mp4_low", 0, len(self.gopro.blobs["low"]))])
        self.assertEqual(os.listdir(".cache"), [])
        self.assertNotIn(api.API, json.dumps([r.variants for r in self.db.load_media_rows()]))
        # Metadata went to S3, so the local copies can be dropped and fetched again.
        self.assertCountEqual(self.aws.objects, ["metablob/vid1.gz", "metablob/pic1.gz"])
        self.assertEqual(gzip.decompress(self.aws.objects["metablob/vid1.gz"]), samples.TELEMETRY)
        backup.clear_meta(self.app)
        self.assertEqual(self.db.load_metablob("vid1"), (GPMF, None))
        # A second run has nothing to do, except look again for the missing concat.
        self.gopro.requests.clear()
        sync.full_sync(self.app)
        self.assertEqual([p for _, p, _ in self.gopro.requests], ["/media/search"])

    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    def test_telemetry_file(self):
        def sidecar(blob, typ="mp4"):
            return links(blob) | {"label": "gpmf", "type": typ}

        def fetched():
            return [p for m, p, _ in self.gopro.requests if m == "GET" and p.startswith("/blob/")
                    and "thumb" not in p]

        sync.fetch(self.app)
        self.gopro.blobs |= {"side": samples.mp4(samples.TELEMETRY), "empty": samples.mp4(b"")}
        files = self.gopro.downloads["vid1"]["_embedded"]
        # The small file is enough, and anything wrong with it means looking elsewhere.
        for sidecars, want in (([sidecar("side")], ["/blob/side"]),
                               ([sidecar("junk")], ["/blob/junk", "/blob/low"]),
                               ([sidecar("empty")], ["/blob/empty", "/blob/low"]),
                               ([sidecar("lost")], ["/blob/lost"] * 2 + ["/blob/low"]),
                               ([sidecar("side", "1.mp4")], ["/blob/low"])):
            with self.subTest(want):
                files["sidecar_files"] = sidecars
                self.gopro.requests.clear()
                sync._get_meta(self.app, "vid1", "Video")
                self.assertEqual(fetched(), want)
                self.assertEqual(self.db.load_metablob("vid1"), (GPMF, samples.TELEMETRY))
                self.assertEqual(os.listdir(".cache"), [])
                self.db._exec("delete from metablob")

    def test_remove_deleted_and_refresh(self):
        sync.fetch(self.app)
        self.gopro.media[0]["moments_count"] = 7
        sync.refresh(self.app, ["vid1"])
        self.assertEqual(self.db.load_medium("vid1").moments_count, 7)
        self.gopro.media = self.gopro.media[:1]
        sync.remove_deleted(self.app)
        self.assertEqual(self.db.load_media_ids(), ["vid1"])

    def test_needs_ffmpeg(self):
        sync.fetch(self.app)
        with mock.patch("shutil.which", return_value=None):
            self.assertRaises(RuntimeError, sync.get_meta, self.app)
        self.assertEqual(len(self.db.metablob_todo()), 3)

    # Upload

    def test_upload(self):
        one, two = bytes(range(256)) * 10, b"second" * 100
        self.write("card/GH010009.MP4", one)
        self.write("card/GH020009.MP4", two)
        self.write("card/leinfo.sav", b"")
        with (mock.patch.object(upload, "find_gpmd_stream", return_value=3),
              mock.patch.object(upload, "extract_gpmd_stream", return_value=b"tele") as extract):
            upload.create_uploads(self.app, ["card"])
            upload.create_uploads(self.app, ["card"])  # already queued
        self.assertEqual([os.path.basename(p) for p in extract.call_args.args[0]],
                         ["GH010009.MP4", "GH020009.MP4"])
        self.assertEqual(extract.call_count, 1)
        self.assertEqual(self.db.load_metablob("new1"), (GPMF, b"tele"))
        # Interrupted: the first chunk fails for good.
        self.gopro.failures = [1] * 1000
        error, = upload.resume_uploads(self.app)
        self.assertRegex(str(error), r"GH0[12]0009.MP4: couldn't send its content: APIError: "
                                     r"PUT /blob/\d-\d: 500 Internal Server Error$")
        self.gopro.failures = [1] * 2  # hiccups are retried
        upload.resume_uploads(self.app)
        up = self.gopro.uploaded
        self.assertEqual(up["1-1"] + up["1-2"] + up["1-3"], one)
        self.assertEqual(up["2-1"], two)
        self.assertEqual(self.db.list_partial_uploads(), [])
        done = [(p, json.loads(b)) for m, p, b in self.gopro.requests
                if m == "PUT" and not p.startswith("/blob")]
        self.assertEqual([p for p, _ in done], ["/user-uploads/deriv1"] * 2
                         + ["/derivatives/deriv1", "/media/new1"])
        self.assertCountEqual([b["file_size"] for _, b in done[:2]], ["2560", "600"])

    GONE = (422, {"_errors": [{"code": 6105, "description": "Unprocessable: upload ID invalid"}]})

    def queue(self, *names):
        """Queue uploads of different media, each called after its file."""
        for i, name in enumerate(names):
            path = self.write(name + ".MP4", bytes([i]) * 2500)
            up = api.Upload("up1", [api.UploadPart(1000, n, "") for n in (1, 2, 3)])
            self.db.store_upload(path, name, up, "d" + name, 1, 1000)

    def queued(self):
        return sorted((g[0].medium_id, g[0].upid, sorted(g[0].parts))
                      for g in self.db.list_partial_uploads())

    def test_upload_failures_dont_stop_the_rest(self):
        self.queue("GX010001", "GX010002", "GX010003")
        secret = {"_errors": [{"code": 1, "description": "bad size"}], "token": "secret"}
        self.gopro.problems = [
            ("PUT", "/user-uploads/dGX010001", [(400, secret)] * 9),
            ("PUT", "/user-uploads/dGX010002", [(503, b"")] * 3),
            ("PUT", "/media/GX010003", [(400, b"")])]  # works in the second round
        error, = upload.resume_uploads(self.app)
        self.assertRegex(str(error), r"/GX010001.MP4: couldn't complete its upload: APIError: PUT "
                                     r"/user-uploads/dGX010001: 400 Bad Request \(bad size\)$")
        self.assertEqual(self.queued(), [("GX010001", "up1", [])])
        self.gopro.problems = []
        self.assertEqual(upload.resume_uploads(self.app), [])
        self.assertEqual(self.queued(), [])
        # There's no point in going on when not authenticated.
        self.queue("GX010004", "GX010005")
        self.gopro.problems = [("GET", "/user-uploads/dGX010004", [(401, b"")])]
        self.assertRaisesRegex(upload.UploadError, "401", upload.resume_uploads, self.app)
        self.assertEqual(len(self.queued()), 2)

    def test_upload_gone(self):
        # Completed without us knowing: nothing left to do but to mark it.
        self.queue("GX010001")
        for n in (1, 2, 3):
            self.db.completed_upload_part("GX010001", n, 1)
        self.gopro.problems = [("PUT", "/user-uploads/dGX010001", [self.GONE] * 9)]
        self.gopro.blobs["whole"] = bytes(2500)
        self.gopro.downloads["GX010001"] = download("GX010001.MP4", files=["whole"])
        self.assertEqual(upload.resume_uploads(self.app), [])
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.gopro.requests[-1][:2], ("PUT", "/media/GX010001"))
        self.assertEqual(self.gopro.uploaded, {})
        # Expired: everything is sent again, once.
        self.queue("GX010002")
        self.db.completed_upload_part("GX010002", 3, 1)
        self.gopro.downloads["GX010002"] = download("GX010002.MP4", files=["missing"])
        self.gopro.problems = [("GET", "/user-uploads/dGX010002", [self.GONE])]
        self.assertEqual(upload.resume_uploads(self.app), [])
        self.assertEqual(sorted(self.gopro.uploaded), ["1-1", "1-2", "1-3"])
        self.queue("GX010003")
        self.gopro.downloads["GX010003"] = download("GX010003.MP4", files=["missing"])
        self.gopro.problems = [("GET", "/user-uploads/dGX010003", [self.GONE, (0, ""), self.GONE])]
        error, = upload.resume_uploads(self.app)
        self.assertIn("get its upload addresses", str(error))
        self.assertIn("upload ID invalid", str(error))
        self.assertEqual(self.queued(), [("GX010003", "up1", [1, 2, 3])])

    def test_upload_addresses_expire(self):
        self.queue("GX010001")
        send, calls = api.Uploader.upload_chunk, []

        def expire(up, path, part, log):
            calls.append(part.part)
            if len(calls) == 2:
                raise urllib.error.HTTPError("", 403, "Forbidden", {}, io.BytesIO())
            send(up, path, part, log)

        self.app.opts.upload_concurrency = 1
        with mock.patch.object(api.Uploader, "upload_chunk", expire):
            self.assertEqual(upload.resume_uploads(self.app), [])
        self.assertCountEqual(calls, [3, 2, 2, 1])

    def test_create_failures(self):
        self.gopro.media = []
        self.write("up/GOPR0001.JPG", samples.jpeg())
        self.gopro.problems = [("POST", "/user-uploads", [(422, b"")])]
        error, = upload.create_uploads(self.app, ["up"])
        self.assertRegex(str(error), "GOPR0001.JPG: couldn't create its upload: .*422")
        self.assertEqual((self.gopro.deleted, self.queued()), (["new1"], []))
        # One that never started doesn't count as being in the cloud, even far down the list.
        self.gopro.not_ready = [medium(f"x{i}", "Photo", f"GOPR{i:04}.JPG", ready_to_view="uploading")
                                for i in range(1000, 1200)]
        self.gopro.not_ready.append(
            medium("old", "Photo", "GOPR0001.JPG", ready_to_view="registered"))
        self.gopro.downloads["old"] = download("GOPR0001.JPG", files=["missing"])
        self.assertEqual(upload.create_uploads(self.app, ["up"]), [])
        self.assertEqual(self.db.list_queued_files(), ["up/GOPR0001.JPG"])
        self.db.clear_uploads()
        # Deleted ones don't count either, though they're still listed, with or without a name.
        self.gopro.stale = ["old", "gone"]
        self.gopro.not_ready[-1]["ready_to_view"] = "uploading"
        self.gopro.media = [medium("gone", "Photo", None, ready_to_view="uploading")]
        self.assertEqual(upload.create_uploads(self.app, ["up"]), [])
        self.assertEqual(self.db.list_queued_files(), ["up/GOPR0001.JPG"])
        self.db.clear_uploads()
        self.gopro.stale, self.gopro.media = [], []
        # Another device may be uploading it, unless it's been long.
        now = iso_time(datetime.now(timezone.utc))
        for created, queued in ((now, []), ("2021-11-27T00:00:00Z", ["up/GOPR0001.JPG"])):
            self.gopro.not_ready[-1] |= {"ready_to_view": "uploading", "created_at": created}
            upload.create_uploads(self.app, ["up"])
            self.assertEqual(self.db.list_queued_files(), queued)
        self.db.clear_uploads()
        self.gopro.downloads["old"] = download("GOPR0001.JPG", files=["pic"])
        upload.create_uploads(self.app, ["up"])
        self.assertEqual(self.db.list_queued_files(), [])

    def test_upload_photo(self):
        path = self.write("GOPR0001.JPG", samples.jpeg())
        upload.create_uploads(self.app, [path])
        upload.resume_uploads(self.app)
        self.assertEqual(self.db.load_metablob("new1")[0], EXIF)
        created = next(json.loads(b) for m, p, b in self.gopro.requests if (m, p) == ("POST", "/media"))
        self.assertEqual((created["type"], created["file_extension"]), ("Photo", "JPG"))
        self.assertRaises(FileNotFoundError, upload.create_uploads, self.app, ["nope.mp4"])

    def dry_run(self, *paths):
        out = io.StringIO()
        before = len(self.gopro.requests)
        with contextlib.redirect_stdout(out):
            upload.create_uploads(self.app, paths, dry_run=True)
        self.assertFalse([r for r in self.gopro.requests[before:]
                          if r[0] not in ("GET", "HEAD") and r[1] != "/v1/oauth2/token"])
        self.assertEqual(self.db.list_queued_files(), [])
        return out.getvalue().replace(self.dir + "/", "").splitlines()

    def test_skip_repeated(self):
        self.gopro.media = []
        self.write("in/a/GH010009.MP4", b"part one")
        self.write("in/a/GH020009.MP4", b"part two")
        self.write("in/b/GH020009.MP4", b"part two")  # stray copy of a part
        self.write("in/c/deep/GH010009.MP4", b"PART ONE")  # same name and size, other content
        self.write("in/d/GH010077.MP4", b"PART ONE")  # renamed copy
        self.assertEqual(self.dry_run("in"), [
            "Skipping in/b/GH020009.MP4: same content as in/a/GH020009.MP4",
            "Skipping in/d/GH010077.MP4: same content as in/c/deep/GH010009.MP4",
            "Would upload in/a/GH010009.MP4 + in/a/GH020009.MP4",
            "Would upload in/c/deep/GH010009.MP4",
            "2 to upload (0.00 GB), 2 skipped, 0 ignored, 0 files already queued"])
        with mock.patch.object(upload, "_metadata", return_value=None):
            upload.create_uploads(self.app, ["in/c"])
            queued = self.db.list_queued_files()
            self.assertEqual(len(queued), 1)
            # Neither the same file by another path nor a copy of it.
            upload.create_uploads(self.app, [os.path.abspath("in/c"), "in/d"])
        self.assertEqual(self.db.list_queued_files(), queued)

    def test_skip_in_cloud(self):
        def cloud(mid, name, size, state="ready"):
            # As in real listings, there's no name.
            return medium(mid, "Video", name, file_size=size, ready_to_view=state)

        self.gopro.media = [
            cloud("reused", "GH010001.MP4", 99), cloud("same", "GH010001.MP4", 4), cloud("other", "GH010002.MP4", 99),
            cloud("parts", "GH010003.MP4", 1), cloud("busy", "GH010004.MP4", None, "transcoding"),
            cloud("failed", "GH010005.MP4", 4, "failure")]
        self.gopro.downloads |= {
            "reused": download("GH010001.MP4", variations=[("source", None, "v1")]),
            "other": download("GH010002.MP4", variations=[("source", None, "v1")]),
            "parts": download("GH010003.MP4", files=["low"], variations=[
                ("source", 1, "v1"), ("source", 2, "v2"), ("concat", None, "low")])}
        for n in (1, 2, 4, 5, 6):
            self.write(f"in/GH01000{n}.MP4", b"%d..." % n)
        self.write("in/GH010003.MP4", b"part ONE")
        self.write("in/GH020003.MP4", b"part TWO")
        full = api.Medium.from_json
        with mock.patch.object(api.Medium, "from_json",
                               lambda j: full(j | {"filename": None})), \
                mock.patch.object(self.app.log, "info") as info:
            got = self.dry_run("in")
        # A name used twice is only worth a mention when there's something to upload.
        said = [c.args[0] for c in info.call_args_list if "same name" in c.args[0]]
        self.assertEqual(len(said), 1)
        self.assertIn("in/GH010002.MP4 isn't in the cloud yet: other has", said[0])
        self.assertEqual(got[0], "Skipping in/GH010001.MP4: already in the cloud as same")
        self.assertEqual(got[1], "Skipping in/GH010003.MP4 + in/GH020003.MP4: "
                                 "already in the cloud as parts")
        self.assertIn("in/GH010004.MP4: busy has the same name and is still transcoding", got[2])
        self.assertEqual(got[3:6], [f"Would upload in/GH01000{n}.MP4" for n in (2, 5, 6)])
        # Not knowing what's there is no reason to upload.
        with mock.patch.object(self.app.api, "list", side_effect=OSError("offline")):
            self.assertRaises(OSError, upload.create_uploads, self.app, ["in"])
        self.assertEqual(self.db.list_queued_files(), [])

    # Backup

    def test_local_backup(self):
        sync.fetch(self.app)
        backup.local_backup(self.app, backup.extract_orig, ["out"])
        vid = "out/2021/11/vid1/"
        self.assertCountEqual(os.listdir(vid), ["vid1-var-source-1.mp4", "vid1-var-source-2.mp4",
                                                "GH010001.MP4", "GH020001.MP4"])
        self.assertEqual(self.read(vid + "GH020001.MP4"), b"part two")
        self.assertEqual(self.read("out/2021/02/pic1/pic1-files-1.JPG"), self.gopro.blobs["pic"])
        self.assertEqual(os.stat(vid).st_mtime, 1637884801)
        self.gopro.requests.clear()
        backup.local_backup(self.app, backup.extract_orig, ["other", "out"])
        self.assertEqual(self.gopro.requests, [])

    def test_reference_dir(self):
        sync.fetch(self.app)
        mine = [self.write(f"ref/vid1/GH0{n}0001.MP4", b"mine %d" % n) for n in (1, 2)]
        self.app.opts.reference_dir = "ref"
        backup.download_media(self.app, backup.extract_orig, ["out"], ["vid1", "unknown"])
        self.assertEqual(self.read("out/2021/11/vid1/vid1-var-source-2.mp4"), b"mine 2")
        self.assertEqual([self.read(p) for p in mine], [b"mine 1", b"mine 2"])

    def test_failed_download_leaves_nothing(self):
        sync.fetch(self.app)
        del self.gopro.blobs["v2"]
        self.assertRaises(urllib.error.HTTPError, backup.download_media, self.app,
                          backup.extract_orig, ["out"], ["vid1"])
        self.assertFalse(os.path.exists("out/2021"))

    def test_s3_backup(self):
        sync.fetch(self.app)
        self.app.set_config("bucket", "b")
        backup.backup(self.app, backup.extract_media)
        backup.receive_s3_copy_queue(self.app)
        self.assertEqual((self.db.list_s3_waiting(), self.db.list_to_copy_to_s3()), ([], []))
        self.assertEqual(len(self.aws.gone), 5)  # not the concat

    # Command line

    @unittest.skipIf(os.environ.get("GPCAM_TEST_POSTGRES"), "uses its own database")
    def test_commands(self):
        def run(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                main(["--db", "x.db", *args])
            return out.getvalue()

        with (mock.patch("sys.stdin", io.StringIO("someone\n")),
              mock.patch("getpass.getpass", return_value="secret"),
              mock.patch.dict(os.environ, {"HOME": self.dir})):
            with self.assertRaises(SystemExit) as e:
                run("auth")
            self.assertIn("set clientId and clientSecret", str(e.exception))
            self.assertEqual(self.gopro.requests, [])
            self.write(".gopro.toml", b'clientId = "me"\nclientSecret = "shh"\n')
            run("auth")
            sent = parse_qs(self.gopro.requests[0][2].decode())
            self.assertEqual([sent[k] for k in ("client_id", "client_secret", "password")],
                             [["me"], ["shh"], ["secret"]])
            with self.assertRaises(SystemExit) as e:
                run("--version")
            self.assertEqual(e.exception.code, 0)
            run("reauth")
            run("fetchall")
            run("config", "bucket", "mine")
            self.assertEqual(run("config", "bucket"), "mine\n")
            shown = run("config")
            for line in ("s3copyfunc = download-to-s3", "database = x.db", "videoDir = ",
                         "upload.concurrency = 3", "clientId = me", "clientSecret = ********"):
                self.assertIn(line + "\n", shown)
            self.assertNotIn("shh", shown + run("config", "clientSecret"))
            conf = ".config/gpcam/config.toml"
            run("config", "videoDir", "My Videos")
            run("config", "upload.concurrency", "5")
            self.assertEqual(self.read(conf).decode(),
                             f'videoDir = "{self.dir}/My Videos"\nupload.concurrency = 5\n')
            self.assertEqual(os.stat(conf).st_mode & 0o777, 0o600)
            self.assertEqual(run("config", "videoDir"), self.dir + "/My Videos\n")
            for bad in (("upload.concurrency", "0"), ("upload.concurrency", "x"), ("videoDir", "")):
                self.assertRaises(SystemExit, run, "config", *bad)
            os.remove(conf)
            for url, safe in (("postgres://me:p:w@x@h/d", "postgres://me:********@h/d"),
                              ("postgres://h/d?password=pw&x=1", "postgres://h/d?password=********&x=1"),
                              ("postgres://me@h/d", "postgres://me@h/d")):
                self.assertEqual(cli._shown(App(Options(url), self.app.db), "database"), safe)
            self.gopro.not_ready = [medium("bad1", "Video", None, ready_to_view="failure"),
                                    medium("busy1", "Video", None, ready_to_view="transcoding")]
            self.assertEqual(run("cleanup"), "Removing bad1 (failure)\n")
            self.gopro.stale = ["bad1"]
            self.assertEqual(run("cleanup"), "Removing bad1 (failure)\n already removed\n")
            self.assertEqual(self.gopro.deleted, ["bad1"] * 2)
            self.gopro.not_ready.pop()
            self.assertEqual(run("wait"), "Failure:\n  bad1 - \n")
            run("reprocess", "vid1")
            self.assertEqual(self.gopro.requests[-1], ("PUT", "/media/vid1/process", b""))
            run("fixup", "select media_id, 'HERO' as camera_model, 1 as junk from media"
                         " where media_id = 'vid1'")
            self.assertEqual(json.loads(self.gopro.requests[-1][2]),
                             self.gopro.media[0] | {"camera_model": "HERO"})
            self.write("up/GOPR0002.JPG", self.gopro.blobs["pic"])
            self.assertIn("already in the cloud as pic1", run("upload", "--dry-run", "up"))
            self.assertRaises(SystemExit, run, "upload", "--dry-run")
            self.assertRaises(SystemExit, run, "createupload")
            run("upload")  # nothing to resume
            # With a configured directory, upload looks there unless told otherwise.
            self.write(".gopro.toml", b'videoDir = "~/up"\ndatabase = "other.db"\n')
            self.assertIn("already in the cloud as pic1", run("upload", "--dry-run"))
            self.assertIn("already in the cloud as pic1", run("createupload", "--dry-run"))
            self.assertRaises(SystemExit, run, "upload", "--resume", "up")
            with (mock.patch.object(upload, "create_uploads", return_value=[]) as create,
                  mock.patch.object(upload, "resume_uploads", return_value=[]) as resume):
                run("upload", "--resume")
                self.assertEqual((create.call_count, resume.call_count), (0, 1))
                run("upload")
                self.assertEqual(create.call_args.args[1:], ([self.dir + "/up"], False))
                run("upload", "elsewhere")
                self.assertEqual(create.call_args.args[1:], (["elsewhere"], False))
                self.assertEqual(resume.call_count, 3)
                run("upload", "--dry-run")
                self.assertEqual(resume.call_count, 3)
                resume.return_value = [upload.UploadError("a.MP4: broken")]
                with self.assertRaises(SystemExit) as e:
                    run("upload")
                self.assertIn("1 failed", str(e.exception))
                self.assertIn("a.MP4: broken", str(e.exception))
            with contextlib.redirect_stdout(io.StringIO()):
                main(["config"])
            self.assertTrue(os.path.exists("other.db"))
            os.remove(".gopro.toml")
            # By default everything is in a private directory, wherever this runs.
            with contextlib.redirect_stdout(io.StringIO()):
                main(["config"])
            for path, mode in ((".config/gpcam", 0o700), (".config/gpcam/gpcam.db", 0o600)):
                self.assertEqual(os.stat(path).st_mode & 0o777, mode)
            self.assertEqual(Options().cache_dir, self.dir + "/.config/gpcam/cache")
            run("download", "dl", "pic1")
            self.assertTrue(os.path.exists("dl/2021/02/pic1/pic1-files-1.JPG"))
            with self.assertRaises(SystemExit) as e:
                run("fixup", "select 1 as x")
            self.assertIn("no media_id", str(e.exception))

    # Web

    def get(self, path, method="GET", **headers):
        req = urllib.request.Request(self.web + path, method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.headers, r.read()

    def status(self, path, method="GET"):
        try:
            return self.get(path, method)[0]
        except urllib.error.HTTPError as e:
            with e:
                return e.code

    def start_web(self):
        server = self.serve(web.make_server(self.app, 0))
        self.web = f"http://127.0.0.1:{server.server_port}"
        return server.server_port

    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    def test_web(self):
        sync.full_sync(self.app)
        self.start_web()

        def load(path):
            return json.loads(self.get(path)[2])

        media = {m["id"]: m for m in load("/api/media")}
        self.assertEqual(media["vid1"]["camera_model"], "HERO11 Black")
        self.assertEqual(media["vid1"]["captured_at"], "2021-11-26T00:00:01Z")
        self.assertEqual(media["vid1"]["meta_data"]["maxFaces"], 2)
        self.assertNotIn("meta_data", media["none1"])
        files = {m["id"]: m.get("files") for m in load("/api/files")}
        self.assertEqual([f["filename"] for f in files["vid1"]], ["GH010001.MP4", "GH020001.MP4"])
        self.assertEqual(load("/api/areas"), [])
        self.assertEqual(load("/api/retrieve/vid1"), self.gopro.downloads["vid1"])
        self.assertEqual(load("/api/retrieve2/pic1")[0]["desc"], "1x2")
        self.assertEqual([f["fileData"]["file_size"] for f in load("/api/files/vid1")][:2], [8, 8])
        self.assertEqual(self.get("/api/gpslog/vid1")[2].decode().splitlines()[1],
                         "2021-11-26 00:00:01 UTC,37.0,-122.0,10.5,1.0,1.5,1.5,3")
        import xml.etree.ElementTree as ET
        kml = ET.fromstring(self.get("/api/gpspath/vid1")[2])
        self.assertIn("-122.0,37.0,10.5", "".join(kml.itertext()))
        gpx = ET.fromstring(self.get("/api/gpxpath/vid1")[2])
        self.assertEqual(len(gpx.findall(".//{*}trkpt")), 3)
        self.assertEqual(self.get("/thumb/vid1")[2], b"\xff\xd8thumb")
        _, headers, body = self.get("/api/media", **{"Accept-Encoding": "gzip"})
        self.assertEqual((headers["Content-Encoding"], len(json.loads(gzip.decompress(body)))),
                         ("gzip", 3))
        self.assertEqual(self.status("/api/refresh/vid1", "POST"), 204)
        self.assertEqual(self.status("/api/reauth", "POST"), 204)
        self.assertEqual(self.gopro.tokens, 2)

    def test_web_static(self):
        self.app.opts.static_path = "s"
        self.write("s/index.html", b"<p>hi")
        self.write("s/nothumb.jpg", b"no")
        self.write("secret", b"x")
        os.symlink("../secret", "s/link")
        self.start_web()
        self.assertEqual(self.get("/")[2], b"<p>hi")
        self.assertEqual(self.get("/thumb/nope")[2], b"no")
        for bad in ("/../secret", "/%2e%2e/secret", "/link", "/nope", "/api/gpxpath/nope",
                    "/api/nope", "/%00", "/api/retrieve/..%2fx"):
            self.assertEqual(self.status(bad), 404, bad)

    def test_web_ui_is_included(self):
        self.start_web()
        page = self.get("/")[2].decode()
        for path in re.findall(r"""(?:src|href)=['"]/?((?!https?:)[^'"]+)""", page) + ["nothumb.jpg"]:
            self.assertEqual(self.status("/" + path), 200, path)
        self.assertIn("gopro.min.js", page)

    def test_websocket(self):
        port = self.start_web()
        with socket.create_connection(("127.0.0.1", port), timeout=10) as s, s.makefile("rb") as f:
            # Key and answer are the example in RFC 6455.
            s.sendall(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
                      b"Sec-WebSocket-Version: 13\r\n"
                      b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n")
            head = b"".join(iter(f.readline, b"\r\n"))
            self.assertIn(b"101 ", head)
            self.assertIn(b"s3pPLMBiTxaQ9kYGzzhZRbK+xOo=", head)

            def message():
                op, n = f.read(2)
                self.assertEqual(op, 0x81)
                return json.loads(f.read(struct.unpack(">H", f.read(2))[0] if n == 126 else n))

            self.app.log.info("é" * 200)
            self.assertEqual(message(), {"type": "info", "title": "gpcam", "message": "é" * 200})
            with mock.patch.object(sync, "full_sync"):
                self.get("/api/sync", "POST")
                self.assertEqual(message()["type"], "reload")
            with (mock.patch.object(sync, "full_sync", side_effect=OSError("boom")),
                  mock.patch("traceback.print_exc")):
                self.get("/api/sync", "POST")
                self.assertEqual(message()["message"], "Sync failed: boom")


if __name__ == "__main__":
    unittest.main()
