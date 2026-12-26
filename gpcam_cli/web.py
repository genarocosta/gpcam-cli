"""The web UI's server."""

import base64
import gzip
import hashlib
import json
import mimetypes
import os
import queue
import re
import struct
import threading
import traceback
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import islice
from urllib.parse import unquote, urlsplit
from xml.sax.saxutils import escape as xml_escape

from . import sync
from .files import parse_name
from .util import show_time

PORT = 8008
PING_SECONDS = 30
_COMPRESSIBLE = ("text/", "application/json", "application/javascript", "application/gpx+xml",
                 "image/svg")


def run_server(app, port=PORT):
    server = make_server(app, port)
    app.log.info(f"Starting web server at http://localhost:{server.server_port}/")
    server.serve_forever()


def make_server(app, port):
    handler = type("BoundHandler", (Handler,), {"app": app})
    server = ThreadingHTTPServer(("", port), handler)
    server.daemon_threads = True
    return server


class NotFound(Exception):
    pass


def _found(x):
    if x is None:
        raise NotFound
    return x


# API responses.  Each takes the app (and an id) and returns JSON-able data.

def media(app):
    summaries = app.db.select_meta()
    out = []
    for m in app.db.load_media():
        j = m.to_json()
        if s := summaries.get(m.id):
            if m.camera_model is None:
                j["camera_model"] = s.camera_model
            j["meta_data"] = s.to_json()
        out.append(j)
    return out


def _camera_names(filename, count):
    """{item number: file name} for the parts of a recording, if we know how it's named."""
    first = parse_name(filename) if filename else None
    if first is None:
        return None

    def names():
        f = first
        while True:
            yield f.name
            f = f.next()

    return dict(enumerate(islice(names(), count), 1))


def all_files(app):
    by_medium = defaultdict(list)
    for f in app.db.load_files():
        by_medium[f.medium].append(f)
    out = []
    for m in app.db.load_media():
        j = m.to_json()
        files = [f for f in by_medium[m.id] if f.label == "source"]
        names = _camera_names(m.filename, len(files))
        if names is not None and m.id in by_medium and by_medium[m.id]:
            j["files"] = [_file_json(f) | {"filename": names.get(f.item_num, m.filename)}
                          for f in files]
        out.append(j)
    return out


def _file_json(f):
    return dict(vars(f))


def medium_files(app, mid):
    m = _found(app.db.load_medium(mid))
    sizes = {(f.section, f.label, f.item_num): f.file_size for f in app.db.load_files(mid)}
    found = sync.extract_files(mid, app.api.retrieve(mid))
    names = _camera_names(m.filename, len(found)) or {}
    return [{"url": url, "head": head, "filename": names.get(f.item_num, m.filename or ""),
             "fileData": _file_json(f) | {
                 "file_size": sizes.get((f.section, f.label, f.item_num), 0)}}
            for head, url, f in found]


def downloads(app, mid):
    """Simplified download links for the UI."""
    stuff = app.api.retrieve(mid)["_embedded"]

    def link(f, name, prefix=""):
        return {"url": f["url"], "name": name, "width": f["width"], "height": f["height"],
                "desc": f"{prefix}{f['width']}x{f['height']}"}

    return ([link(f, "file") for f in stuff["files"]]
            + [link(v, v["label"], "var ") for v in stuff["variations"]])


# GPS exports.  Each returns (content type, file extension, text).

def gps_csv(app, mid):
    rows = ["time,lat,lon,alt,speed2d,speed3d,dop,fix"]
    rows += [",".join(map(str, (show_time(r.time), r.lat, r.lon, r.alt, r.speed2d, r.speed3d,
                                r.dop, r.fix)))
             for r in app.db.gps_readings(mid, 1000)]
    return "text/csv", "csv", "\n".join(rows)


def _xml(name, *children, **attrs):
    """An element.  String children are text; use Markup (from this function) to nest."""
    quoted = "".join(f' {k}="{_esc(v)}"' for k, v in attrs.items())
    body = "".join(c if isinstance(c, Markup) else _esc(c) for c in children)
    return Markup(f"<{name}{quoted}>{body}</{name}>" if children else f"<{name}{quoted} />")


class Markup(str):
    pass


def _esc(s):
    return xml_escape(str(s), {'"': "&quot;", "'": "&#39;"})


def kml(app, mid):
    m, meta = _found(app.db.load_medium(mid)), _found(app.db.load_meta(mid))

    def num(x, scale=1):
        return "unknown" if x is None else f"{x * scale:.2f}"

    coords = "\n".join(f"{r.lon},{r.lat},{r.alt}" for r in app.db.gps_readings(mid, 50))
    doc = _xml(
        "Document",
        _xml("name", "GoPro Path"),
        _xml("description", f"Captured at {show_time(m.captured_at)}"),
        _xml("Style",
             _xml("LineStyle", _xml("color", "7f00ffff"), _xml("width", "4")),
             _xml("PolyStyle", _xml("color", "7f00ff00")),
             id="yellowLineGreenPoly"),
        _xml("Placemark",
             _xml("name", "Path"),
             _xml("description",
                  "Path recorded from the GoPro GPS<br/>"
                  f"Max distance from home: {num(meta.max_distance)} m<br/>\n"
                  f"Maximum speed: {num(meta.max_speed2d, 3.6)} kph<br/>\n"
                  f"Total distance traveled: {num(meta.total_distance)} m<br/>\n"),
             _xml("styleUrl", "#yellowLineGreenPoly"),
             _xml("LineString",
                  _xml("extrude", "1"),
                  _xml("tessellate", "1"),
                  _xml("altitudeMode", "relative"),
                  _xml("coordinates", coords))))
    return ("application/gpx+xml", "gpx",
            "<?xml version='1.0' ?>" + _xml("kml", doc, xmlns="http://www.opengis.net/kml/2.2"))


def gpx(app, mid):
    m = _found(app.db.load_medium(mid))
    _found(app.db.load_meta(mid))
    points = [_xml("trkpt", _xml("ele", r.alt), _xml("time", show_time(r.time)),
                   _xml("speed", r.speed2d), lat=r.lat, lon=r.lon)
              for r in app.db.gps_readings(mid, 50)]
    track = _xml("trk", _xml("name", f'GoPro Path "{m.id}" {show_time(m.captured_at)}'),
                 _xml("trkseg", *points))
    return ("application/gpx+xml", "gpx", "<?xml version='1.0' ?>"
            + _xml("gpx", track, xmlns="http://www.topografix.com/GPX/1/1"))


JSON_ROUTES = {
    "/api/media": media,
    "/api/files": all_files,
    "/api/areas": lambda app: app.db.select_areas(),
}
JSON_ID_ROUTES = {
    "/api/retrieve/": lambda app, mid: app.api.retrieve(mid),
    "/api/retrieve2/": downloads,
    "/api/files/": medium_files,
}
EXPORT_ROUTES = {"/api/gpslog/": gps_csv, "/api/gpspath/": kml, "/api/gpxpath/": gpx}


class Handler(BaseHTTPRequestHandler):
    app = None
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.headers.get("Upgrade", "").lower() == "websocket":
            self._websocket()
        else:
            self._handle(self._get)

    def do_POST(self):
        # Nothing takes a body, but it must be consumed to reuse the connection.
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._handle(self._post)

    def _handle(self, route):
        path = unquote(urlsplit(self.path).path)
        # Split a trailing id, which is also used to build GoPro URLs, so be strict about it.
        m = re.fullmatch(r"(/(?:api/\w+|thumb)/)([\w-]+)", path)
        try:
            route(path, *(m.groups() if m else (None, None)))
        except NotFound:
            self._send(404, "text/plain", b"not found")
        except ConnectionError:
            self.close_connection = True
        except Exception as e:
            traceback.print_exc()
            self._send(500, "text/plain", f"{type(e).__name__}: {e}".encode())

    def _get(self, path, prefix, mid):
        if path == "/":
            self._file(os.path.join(self.app.opts.static_path, "index.html"))
        elif path in JSON_ROUTES:
            self._json(JSON_ROUTES[path](self.app))
        elif prefix in JSON_ID_ROUTES:
            self._json(JSON_ID_ROUTES[prefix](self.app, mid))
        elif prefix in EXPORT_ROUTES:
            ctype, ext, text = EXPORT_ROUTES[prefix](self.app, mid)
            self._send(200, ctype, text.encode(), {
                "Content-Disposition": f'attachment; filename="{mid}.{ext}"'})
        elif prefix == "/thumb/":
            if thumb := self.app.db.load_thumbnail(mid):
                self._send(200, "image/jpeg", thumb, {"Cache-Control": "max-age=86400"})
            else:
                self._file(os.path.join(self.app.opts.static_path, "nothumb.jpg"))
        elif "\0" in path:
            raise NotFound
        else:
            root = os.path.realpath(self.app.opts.static_path)
            target = os.path.realpath(os.path.join(root, path.lstrip("/")))
            if os.path.commonpath([root, target]) != root:
                raise NotFound
            self._file(target)

    def _post(self, path, prefix, mid):
        if path == "/api/sync":
            threading.Thread(target=self._sync, daemon=True).start()
        elif prefix == "/api/refresh/":
            self.app.log.info(f"Refreshing {mid}")
            sync.refresh(self.app, [mid])
        elif path == "/api/reauth":
            self.app.reauth()
            self.app.log.info("Refreshed auth")
        else:
            raise NotFound
        self._send(204)

    def _sync(self):
        try:
            sync.full_sync(self.app)
        except Exception as e:
            traceback.print_exc()
            self.app.log.error(f"Sync failed: {e}")
        else:
            self.app.notifications.send("reload")

    def _json(self, value):
        self._send(200, "application/json; charset=utf-8", json.dumps(value).encode())

    def _file(self, path):
        if not os.path.isfile(path):
            raise NotFound
        with open(path, "rb") as f:
            self._send(200, mimetypes.guess_type(path)[0] or "application/octet-stream", f.read())

    def _send(self, status, ctype=None, body=b"", headers=None):
        headers = dict(headers or {})
        if ctype:
            headers["Content-Type"] = ctype
            if ctype.startswith(_COMPRESSIBLE):
                headers["Vary"] = "Accept-Encoding"
                if len(body) > 860 and "gzip" in self.headers.get("Accept-Encoding", ""):
                    headers["Content-Encoding"] = "gzip"
                    body = gzip.compress(body, 6)
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _websocket(self):
        """Push notifications to the browser.

        ponytail: never reads from the socket, so a closed tab is only noticed when a send
        fails (at most a ping or two later).  Read frames if clients ever need to talk.
        """
        self.close_connection = True
        key = self.headers.get("Sec-WebSocket-Key", "")
        accept = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        q = self.app.notifications.subscribe()
        try:
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", base64.b64encode(accept).decode())
            self.end_headers()
            while True:
                try:
                    self.wfile.write(_frame(1, json.dumps(q.get(timeout=PING_SECONDS)).encode()))
                except queue.Empty:
                    self.wfile.write(_frame(9, b""))
        except OSError:
            pass
        finally:
            self.app.notifications.unsubscribe(q)


def _frame(opcode, data):
    n = len(data)
    if n < 126:
        size = bytes([n])
    elif n < 65536:
        size = b"\x7e" + struct.pack(">H", n)
    else:
        size = b"\x7f" + struct.pack(">Q", n)
    return bytes([0x80 | opcode]) + size + data
