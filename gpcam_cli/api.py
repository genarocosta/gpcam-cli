"""Client for the GoPro cloud API.  Port of the Haskell `gopro-plus` package."""

import io
import json
import math
import os
import random
import re
import shutil
import urllib.error
import urllib.request
from collections import namedtuple
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from http.client import HTTPException
from urllib.parse import quote, urlencode, urlsplit

from . import __version__
from .util import iso_time, parse_time, retry

API = "https://api.gopro.com"
THUMBNAIL = "https://images-0{n}.gopro.com/resize/450wwp/{token}"
TIMEOUT = 60

HEADERS = {"User-Agent": f"gpcam-cli/{__version__} (unofficial)"}
MEDIA_TYPE = "application/vnd.gopro.jk.media+json; version=2.0.0"
UPLOAD_TYPE = "application/vnd.gopro.jk.user-uploads+json; version=2.0.0"

MEDIUM_TYPES = ["Photo", "Video", "TimeLapse", "TimeLapseVideo", "Burst", "Chaptered",
                "Livestream", "Looped", "LoopedVideo", "BurstVideo", "Continuous",
                "ExternalVideo", "Session", "MultiClipEdit", "Audio"]

AuthInfo = namedtuple("AuthInfo", "access_token expires_in refresh_token resource_owner_id")
APIClient = namedtuple("APIClient", "id secret")
UploadPart = namedtuple("UploadPart", "length part url")
Upload = namedtuple("Upload", "id parts")


@dataclass
class Medium:
    id: str
    camera_model: str | None
    captured_at: datetime
    created_at: datetime
    file_size: int | None
    moments_count: int
    ready_to_view: str  # ready, failure, loading, registered, transcoding, uploading, ...
    source_duration: str | None
    type: str
    token: str
    width: int | None
    height: int | None
    filename: str | None

    @classmethod
    def from_json(cls, j):
        required = {k: j[k] for k in ("id", "moments_count", "ready_to_view", "type", "token")}
        optional = {k: j.get(k) for k in ("camera_model", "file_size", "source_duration",
                                          "width", "height", "filename")}
        return cls(captured_at=parse_time(j["captured_at"]),
                   created_at=parse_time(j["created_at"]), **required, **optional)

    def to_json(self):
        return asdict(self) | {"captured_at": iso_time(self.captured_at),
                               "created_at": iso_time(self.created_at)}


class APIError(urllib.error.HTTPError):
    """An HTTP error that says what was asked and answered, without addresses that give access."""

    def __init__(self, method, e):
        super().__init__(e.url, e.code, e.msg, e.headers, io.BytesIO())
        url = urlsplit(e.url)
        self.request = f"{method} {url.path if e.url.startswith(API) else url.netloc}"
        try:
            self.error_code, self.answer = _explain(e.read())
        except (OSError, HTTPException):
            self.error_code, self.answer = None, ""

    def __str__(self):
        return f"{self.request}: {self.code} {self.msg}" + (f" ({self.answer})" if self.answer else "")


def _explain(body):
    """(code, description) in an error from GoPro (JSON) or S3 (XML).  The rest may be private."""
    text = body.decode(errors="replace")
    try:
        first = json.loads(text)["_errors"][0]
        return first.get("code"), str(first.get("description", ""))[:300]
    except (ValueError, LookupError, TypeError, AttributeError):
        code = re.search(r"<Code>([^<]*)</Code>", text)
        return (code[1], code[1]) if code else (None, "")


def temporary(e):
    """Whether the same request may work later."""
    if isinstance(e, urllib.error.HTTPError):
        return (e.code in (408, 425, 429) or e.code >= 500
                or getattr(e, "error_code", None) == "RequestTimeout")  # S3 says 400
    return isinstance(e, (urllib.error.URLError, TimeoutError, ConnectionError, HTTPException))


def refused(e):
    """Whether a request had no effect and may work later, so that it's safe to create things."""
    return isinstance(e, urllib.error.HTTPError) and e.code in (429, 503)


def upload_gone(e):
    """Whether GoPro no longer has an upload in progress: it was completed or it expired."""
    return isinstance(e, APIError) and (e.code, e.error_code) in ((422, 6105), (404, "NoSuchUpload"))


def _open(method, url, body=None, headers=None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        return urllib.request.urlopen(req, timeout=TIMEOUT)
    except urllib.error.HTTPError as e:
        raise APIError(method, e) from None


def _token_request(client, **fields):
    form = {"client_id": client.id, "client_secret": client.secret, **fields}
    with _open("POST", f"{API}/v1/oauth2/token", urlencode(form).encode(), HEADERS) as r:
        j = json.load(r)
    return AuthInfo(*(j[k] for k in AuthInfo._fields))


def authenticate(client, username, password):
    return _token_request(client, grant_type="password", username=username, password=password,
                          scope="root root:channels public me upload media_library_beta live")


def refresh_auth(client, auth):
    return _token_request(client, grant_type="refresh_token", refresh_token=auth.refresh_token)


def content_length(url):
    with _open("HEAD", url) as r:
        return int(r.headers["Content-Length"])


def download(url, dest):
    """Fetch url into dest, failing if the connection drops part way."""
    with _open("GET", url) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f, 1024 * 1024)
        want = r.headers["Content-Length"]
        if want is not None and f.tell() != int(want):
            raise OSError(f"short download: got {f.tell()} of {want} bytes")


class Client:
    """Authenticated API calls.  get_auth is called for each request."""

    def __init__(self, get_auth):
        self.get_auth = get_auth

    def _call(self, method, url, body=None, accept=MEDIA_TYPE):
        headers = HEADERS | {"Authorization": f"Bearer {self.get_auth().access_token}",
                             "Accept": accept, "Content-Type": "application/json"}
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
        with _open(method, url, body, headers) as r:
            return r.read()

    def _json(self, *args, **kwargs):
        return json.loads(self._call(*args, **kwargs))

    def list(self, size, page):
        fields = ("captured_at,created_at,file_size,id,moments_count,ready_to_view,"
                  "source_duration,type,token,width,height,camera_model")
        j = self._json("GET", f"{API}/media/search?fields={fields}&order_by=created_at"
                              f"&per_page={size}&page={page}")
        return [Medium.from_json(m) for m in j["_embedded"]["media"]]

    def list_while(self, pred=lambda page: True):
        """All media up to and including the first page that fails pred, ordered by id."""
        found, page = {}, 1
        while True:
            ms = self.list(100, page)
            for m in ms:
                found.setdefault(m.id, m)
            if not ms or not pred(ms):
                return [found[k] for k in sorted(found)]
            page += 1

    def not_ready(self):
        found, page, new = {}, 1, True
        while new:
            j = self._json("GET", f"{API}/media/filters/not-ready?page={page}&per_page=200")
            new = [m for m in j["_embedded"]["media"] if m["id"] not in found]
            found.update((m["id"], Medium.from_json(m)) for m in new)
            page += 1
        return list(found.values())

    def medium(self, mid):
        """The raw JSON record of a medium."""
        return self._json("GET", f"{API}/media/{quote(mid)}")

    def put_medium(self, mid, value):
        self._call("PUT", f"{API}/media/{quote(mid)}", value)

    def retrieve(self, mid):
        """Download descriptors: every file, variation, sprite and sidecar."""
        return self._json("GET", f"{API}/media/{quote(mid)}/download")

    def moments(self, mid):
        j = self._json("GET", f"{API}/media/{quote(mid)}/moments?fields=time")
        return [(m["id"], m.get("time")) for m in j["_embedded"]["moments"]]

    def thumbnail(self, medium):
        return self._call("GET", THUMBNAIL.format(n=random.randint(1, 4), token=medium.token))

    def delete(self, mid):
        """Delete a medium, returning a list of errors."""
        return self._json("DELETE", f"{API}/media?ids={quote(mid)}")["_embedded"]["errors"]

    def reprocess(self, mid):
        self._call("PUT", f"{API}/media/{quote(mid)}/process", b"")


class Uploader:
    """Uploads the files of a single medium."""

    def __init__(self, client, first_file, chunk_size, medium_id=""):
        self.client, self.chunk_size, self.medium_id = client, chunk_size, medium_id
        self.filename = os.path.basename(first_file)
        self.extension = os.path.splitext(self.filename)[1][1:].upper()

    def _owner(self):
        auth = self.client.get_auth()
        return {"access_token": auth.access_token, "gopro_user_id": auth.resource_owner_id}

    def create_medium(self, medium_type):
        j = self.client._json("POST", f"{API}/media", {
            "file_extension": self.extension, "filename": self.filename, "type": medium_type,
            "on_public_profile": False, "content_title": self.filename,
            "content_source": "gda", **self._owner()})
        self.medium_id = j["id"]
        return self.medium_id

    def create_source(self, nparts):
        return self.client._json("POST", f"{API}/derivatives", {
            "medium_id": self.medium_id, "file_extension": self.extension, "type": "Source",
            "label": "Source", "available": False, "item_count": nparts,
            "camera_positions": "default", "on_public_profile": False, **self._owner()})["id"]

    def create_upload(self, did, part, size):
        upid = self.client._json("POST", f"{API}/user-uploads", {
            "derivative_id": did, "camera_position": "default", "item_number": part,
            **self._owner()}, accept=UPLOAD_TYPE)["id"]
        return self.get_upload(upid, did, part, size)

    def get_upload(self, upid, did, part, size):
        params = urlencode({
            "id": upid, "page": 1, "per_page": math.ceil(size / self.chunk_size),
            "item_number": part, "camera_position": "default", "file_size": size,
            "part_size": self.chunk_size})
        j = self.client._json("GET", f"{API}/user-uploads/{quote(did)}?{params}",
                              accept=UPLOAD_TYPE)
        return Upload(upid, [UploadPart(int(a["Content-Length"]), a["part"], a["url"])
                             for a in j["_embedded"]["authorizations"]])

    def upload_chunk(self, path, part, log):
        def attempt(n):
            if n:
                log.info(f"Retrying upload of {path} part {part.part} attempt {n}")
            with open(path, "rb") as f:
                f.seek((part.part - 1) * self.chunk_size)
                data = f.read(part.length)
            headers = HEADERS | {"Content-Type": "application/octet-stream"}
            _open("PUT", part.url, data, headers).close()

        retry(attempt, 9, temporary)

    def complete_upload(self, upid, did, part, size):
        self.client._call("PUT", f"{API}/user-uploads/{quote(did)}", {
            "id": upid, "item_number": part, "camera_position": "default", "complete": True,
            "derivative_id": did, "file_size": str(size), "part_size": str(self.chunk_size),
        }, accept=UPLOAD_TYPE)

    def mark_available(self, did):
        self.client._call("PUT", f"{API}/derivatives/{quote(did)}",
                          {"available": True, **self._owner()}, accept=UPLOAD_TYPE)
        now = iso_time(datetime.now(timezone.utc))
        self.client.put_medium(self.medium_id, {
            "upload_completed_at": now, "client_updated_at": now, "revision_number": 0,
            **self._owner()})
