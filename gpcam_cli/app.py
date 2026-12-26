"""What every command needs: options, database, logging, notifications, auth and S3."""

import gzip
import os
import queue
import sys
import threading
import time
from dataclasses import dataclass, field
from functools import cached_property

from .api import APIClient, Client, refresh_auth


HOME = "~/.config/gpcam"  # the configuration, database and cache, private to the user


def _in_home(name):
    return field(default_factory=lambda: os.path.join(os.path.expanduser(HOME), name))


@dataclass
class Options:
    db_path: str = _in_home("gpcam.db")
    cache_dir: str = _in_home("cache")
    static_path: str = os.path.join(os.path.dirname(__file__), "static")
    verbose: bool = False
    upload_concurrency: int = 3
    download_concurrency: int = 11
    chunk_size: int = 6 * 1024 * 1024
    reference_dir: str | None = None
    # Only from the configuration file:
    video_dir: str | None = None  # what to upload when no files are given
    client_id: str | None = None
    client_secret: str | None = field(default=None, repr=False)


class Notifications:
    """Broadcasts messages to every subscriber."""

    def __init__(self):
        self.subscribers = set()
        self.lock = threading.Lock()

    def subscribe(self):
        q = queue.SimpleQueue()
        with self.lock:
            self.subscribers.add(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.subscribers.discard(q)

    def send(self, typ, title="", message=""):
        with self.lock:
            for q in self.subscribers:
                q.put({"type": typ, "title": title, "message": message})


class Log:
    """Logs to stderr.  Anything above debug is also a notification."""

    def __init__(self, notifications, verbose=False):
        self.notifications, self.verbose = notifications, verbose

    def debug(self, msg):
        if self.verbose:
            print(f"D: {msg}", file=sys.stderr, flush=True)

    def info(self, msg):
        print(f"I: {msg}", file=sys.stderr, flush=True)
        self.notifications.send("info", "gpcam", msg)

    def error(self, msg):
        print(f"E: {msg}", file=sys.stderr, flush=True)
        self.notifications.send("error", "gpcam", msg)


class App:
    def __init__(self, opts, db):
        self.opts, self.db = opts, db
        self.notifications = Notifications()
        self.log = Log(self.notifications, opts.verbose)
        self.config = db.load_config()
        self.api = Client(self.auth)
        self._auth, self._auth_until = None, 0.0
        self._lock = threading.RLock()
        self._aws = {}

    def api_client(self):
        """The API client credentials, which identify a program (not a user) to GoPro."""
        if not (self.opts.client_id and self.opts.client_secret):
            raise RuntimeError("no GoPro API client configured: set clientId and clientSecret in "
                               "the config file")
        return APIClient(self.opts.client_id, self.opts.client_secret)

    def auth(self):
        """Current credentials, refreshed when stale and cached for a minute."""
        with self._lock:
            if self._auth is None or time.monotonic() >= self._auth_until:
                self.log.debug("Reading auth token from DB")
                auth, expired = self.db.load_auth()
                if expired:
                    self.log.debug("Refreshing auth info")
                    auth = refresh_auth(self.api_client(), auth)
                    self.db.update_auth(auth)
                self._cache(auth)
            return self._auth

    def reauth(self):
        """Refresh the credentials now."""
        with self._lock:
            auth = refresh_auth(self.api_client(), self.db.load_auth()[0])
            self.db.update_auth(auth)
            self._cache(auth)

    def _cache(self, auth):
        self._auth, self._auth_until = auth, time.monotonic() + 60

    def set_config(self, key, value):
        self.config[key] = value
        self.db.update_config(self.config)

    def aws(self, service):
        """A boto3 client.  Everything lives in Oregon."""
        with self._lock:
            if service not in self._aws:
                try:
                    import boto3
                except ImportError as e:
                    raise RuntimeError("this needs boto3: pip install 'gpcam-cli[aws]'") from e
                self._aws[service] = boto3.client(service, region_name="us-west-2")
            return self._aws[service]

    @cached_property
    def s3(self):
        return MetaStore(self)


class MetaStore:
    """Metadata blobs cached in the configured S3 bucket."""

    def __init__(self, app):
        self.app = app

    @property
    def bucket(self):
        if bucket := self.app.config.get("bucket"):
            return bucket
        raise RuntimeError("s3 bucket is not configured")

    def get(self, mid):
        key, bucket = f"metablob/{mid}.gz", self.bucket
        self.app.log.debug(f"Requesting metablob from S3: {key}")
        obj = self.app.aws("s3").get_object(Bucket=bucket, Key=key)
        return gzip.decompress(obj["Body"].read())

    def put(self, mid, blob):
        key, bucket = f"metablob/{mid}.gz", self.bucket
        self.app.log.info(f"Storing metadata blob at {key}")
        self.app.aws("s3").put_object(Bucket=bucket, Key=key, Body=gzip.compress(blob or b""),
                                      StorageClass="STANDARD_IA")

    def list(self):
        """Ids of all media whose metadata is stored."""
        pages = self.app.aws("s3").get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix="metablob/")
        return {o["Key"].removeprefix("metablob/").removesuffix(".gz")
                for page in pages for o in page.get("Contents", []) if o["Key"].endswith(".gz")}
