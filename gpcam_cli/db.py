"""Local metadata storage.  Reads and writes the same databases as the Haskell version."""

import json
import os
import sqlite3
import threading
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from itertools import groupby

from .api import AuthInfo, Medium
from .gpmf import GPSReading
from .meta import Summary, f32
from .schema import POSTGRES, SQLITE
from .util import parse_time, sql_time

CONFIG_OPTIONS = ("bucket", "s3copySQSQueue", "s3copyfunc")
GPMF, EXIF, NO_METADATA = "GPMF", "EXIF", "NoMetadata"


@dataclass
class MediaRow:
    medium: Medium
    thumbnail: bytes | None
    variants: object
    raw_json: object


@dataclass
class FileData:
    medium: str
    section: str
    label: str
    type: str
    item_num: int
    file_size: int = 0


@dataclass
class PartialUpload:
    filename: str
    medium_id: str
    upid: str
    did: str
    partnum: int
    chunk_size: int
    parts: list = field(default_factory=list)


def open_db(path):
    return Postgres(path) if path.startswith("postgres:") or path.startswith("postgresql:") \
        else Sqlite(path)


class DB:
    """Everything the two databases have in common.  SQL here uses `?` placeholders.

    One connection is shared by all threads, one statement (or transaction) at a time.
    """

    medium_columns = ("media_id, camera_model, captured_at, created_at, file_size, moments_count, "
                      "ready_to_view, source_duration, media_type, width, height, filename")

    def __init__(self):
        self.lock = threading.RLock()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.conn.close()

    # Provided by subclasses:
    #   _run(sql, params) -> cursor, _to_time, _from_time, _to_duration, _to_view, _from_view,
    #   _to_format, _from_format, init_tables, load_auth, fixup_query

    def _rows(self, sql, *params):
        with self.lock:
            return self._run(sql, params).fetchall()

    def _exec(self, sql, *params):
        with self.lock:
            self._run(sql, params)

    def _column(self, sql, *params):
        return [r[0] for r in self._rows(sql, *params)]

    @contextmanager
    def _transaction(self):
        with self.lock:
            self._run("begin", ())
            try:
                yield
            except BaseException:
                self._run("rollback", ())
                raise
            self._run("commit", ())

    def _many(self, sql, rows):
        with self._transaction():
            for r in rows:
                self._run(sql, r)

    # Config

    def load_config(self):
        cfg = dict(self._rows("select key, value from config"))
        if unknown := set(cfg) - set(CONFIG_OPTIONS):
            raise RuntimeError(f"invalid option in db: {', '.join(sorted(unknown))}")
        return cfg

    def update_config(self, cfg):
        with self._transaction():
            self._run("delete from config", ())
            for kv in cfg.items():
                self._run("insert into config (key, value) values (?, ?)", kv)

    # Auth

    def update_auth(self, auth):
        with self._transaction():
            self._run("delete from authinfo", ())
            self._run("insert into authinfo (ts, owner_id, access_token, refresh_token, expires_in)"
                      " values (current_timestamp, ?, ?, ?, ?)",
                      (auth.resource_owner_id, auth.access_token, auth.refresh_token,
                       auth.expires_in))

    def load_auth(self):
        """Return (AuthInfo, whether it has expired or is about to)."""
        rows = self._rows(self.auth_query)
        if not rows:
            raise RuntimeError("not authenticated: run `gpcam auth` first")
        *auth, expired = rows[0]
        return AuthInfo(*auth), bool(expired)

    # Media

    def store_media(self, rows):
        self._many(
            "insert into media (media_id, camera_model, captured_at, created_at, file_size,"
            " moments_count, source_duration, media_type, width, height, ready_to_view, filename,"
            " thumbnail, variants, raw_json) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " on conflict (media_id) do update set moments_count = excluded.moments_count,"
            " ready_to_view = excluded.ready_to_view, variants = excluded.variants,"
            " raw_json = excluded.raw_json",
            [(m.id, m.camera_model, self._to_time(m.captured_at), self._to_time(m.created_at),
              m.file_size, m.moments_count, self._to_duration(m.source_duration), m.type, m.width,
              m.height, self._to_view(m.ready_to_view), m.filename, r.thumbnail,
              self.null_json if r.variants is None else json.dumps(r.variants),
              json.dumps(r.raw_json))
             for r in rows for m in [r.medium]])

    def _medium(self, r):
        return Medium(r[0], r[1], self._from_time(r[2]), self._from_time(r[3]), r[4], r[5],
                      self._from_view(r[6]), r[7], r[8], "", r[9], r[10], r[11])

    def load_media_ids(self):
        return self._column("select media_id from media order by captured_at desc")

    def load_media(self):
        return [self._medium(r) for r in self._rows(
            f"select {self.medium_columns} from media order by captured_at desc")]

    def load_media_rows(self):
        def value(x):
            return json.loads(x) if isinstance(x, (str, bytes)) else x

        return [MediaRow(self._medium(r), r[12], value(r[13]), value(r[14])) for r in self._rows(
            f"select {self.medium_columns}, thumbnail, variants, raw_json from media")]

    def load_medium(self, mid):
        rows = self._rows(f"select {self.medium_columns} from media where media_id = ?", mid)
        return self._medium(rows[0]) if rows else None

    def load_thumbnail(self, mid):
        rows = self._column("select thumbnail from media where media_id = ?", mid)
        return rows[0] if rows else None

    def delete_media(self, mids):
        with self._transaction():
            for table in ("meta", "moments", "s3backup", "media"):
                for mid in mids:
                    self._run(f"delete from {table} where media_id = ?", (mid,))

    # Moments

    def store_moments(self, mid, moments):
        with self._transaction():
            self._run("delete from moments where media_id = ?", (mid,))
            for moment_id, time in moments:
                self._run("insert into moments (media_id, moment_id, timestamp) values (?, ?, ?)",
                          (mid, moment_id, time))

    def moments_todo(self):
        return self._column(
            "select m.media_id from media m left outer join"
            " (select media_id, count(*) as moco from moments group by media_id) as mo"
            " on (m.media_id = mo.media_id) where m.moments_count != coalesce(moco, 0)")

    # Raw metadata

    def metablob_todo(self):
        return self._rows(
            "select media_id, media_type from media m"
            " where not exists (select 1 from metablob where media_id = m.media_id)"
            " order by created_at desc")

    def insert_metablob(self, mid, fmt, blob):
        self._exec("insert into metablob (media_id, format, meta, meta_length, backedup)"
                   " values (?, ?, ?, ?, ?)",
                   mid, self._to_format(fmt), blob, len(blob or b""), False)

    def load_metablob(self, mid):
        rows = self._rows("select format, meta from metablob where media_id = ?", mid)
        return (self._from_format(rows[0][0]), rows[0][1]) if rows else None

    def select_metablobs(self):
        return self._rows("select media_id, meta from metablob where meta is not null")

    def clear_metablobs(self, mids):
        self._many("update metablob set meta = null, backedup = true where media_id = ?",
                   [(m,) for m in mids])

    # Summarized metadata

    def meta_todo(self):
        return [(mid, self._from_format(fmt), blob) for mid, fmt, blob in self._rows(
            "select b.media_id, b.format, b.meta from metablob b"
            " join media m on (m.media_id = b.media_id) where b.meta is not null"
            " and not exists (select 1 from meta where media_id = b.media_id) limit 20")]

    def insert_meta(self, mid, s):
        scene, prob = s.main_scene or (None, None)
        self._exec(
            "insert into meta (media_id, camera_model, captured_at, lat, lon, max_speed_2d,"
            " max_speed_3d, max_faces, main_scene, main_scene_prob, max_distance, total_distance)"
            " values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            mid, s.camera_model, s.captured_time and self._to_time(s.captured_time), s.lat, s.lon,
            s.max_speed2d, s.max_speed3d, s.max_faces, scene, prob, s.max_distance,
            s.total_distance)

    _meta_query = ("select media_id, camera_model, captured_at, lat, lon, max_speed_2d,"
                   " max_speed_3d, max_distance, total_distance, max_faces, main_scene,"
                   " main_scene_prob from meta where ")

    def _summary(self, r):
        scene = (r[10], f32(r[11])) if r[10] is not None and r[11] is not None else None
        return Summary(r[1], r[2] and self._from_time(r[2]), *r[3:10], scene)

    def select_meta(self):
        return {r[0]: self._summary(r)
                for r in self._rows(self._meta_query + "camera_model is not null")}

    def load_meta(self, mid):
        rows = self._rows(self._meta_query + "media_id = ?", mid)
        return self._summary(rows[0]) if rows else None

    # Uploads

    def store_upload(self, path, mid, upload, did, partnum, chunk_size):
        with self._transaction():
            self._drop_upload(mid, partnum)
            self._run("insert into uploads (filename, media_id, upid, did, partnum, chunk_size)"
                      " values (?, ?, ?, ?, ?, ?)",
                      (path, mid, upload.id, did, partnum, chunk_size))
            for p in upload.parts:
                self._run("insert into upload_parts (media_id, part, partnum) values (?, ?, ?)",
                          (mid, p.part, partnum))

    def completed_upload_part(self, mid, part, partnum):
        self._exec("delete from upload_parts where media_id = ? and part = ? and partnum = ?",
                   mid, part, partnum)

    def completed_upload(self, mid, partnum):
        with self._transaction():
            self._drop_upload(mid, partnum)

    def _drop_upload(self, mid, partnum):
        for table in ("upload_parts", "uploads"):
            self._run(f"delete from {table} where media_id = ? and partnum = ?", (mid, partnum))

    def list_partial_uploads(self):
        """Unfinished uploads grouped by medium, least remaining work first."""
        segments = defaultdict(list)
        for mid, part, partnum in self._rows("select media_id, part, partnum from upload_parts"):
            segments[mid, partnum].append(part)
        uploads = [PartialUpload(*r) for r in self._rows(
            "select filename, media_id, upid, did, partnum, chunk_size from uploads"
            " order by media_id")]
        for u in uploads:
            u.parts = segments.get((u.medium_id, u.partnum), [])
        groups = [list(g) for _, g in groupby(uploads, lambda u: u.medium_id)]
        return sorted(groups, key=lambda g: max(len(u.parts) for u in g))

    def list_queued_files(self):
        return self._column("select filename from uploads")

    def clear_uploads(self):
        with self._transaction():
            self._run("delete from metablob where media_id not in (select media_id from media)", ())
            self._run("delete from upload_parts", ())
            self._run("delete from uploads", ())

    # Backups

    def list_to_copy_to_s3(self):
        return self._column(
            "select media_id from media m"
            " where not exists (select 1 from s3backup where media_id = m.media_id)"
            " order by created_at")

    def queued_copy_to_s3(self, pairs):
        self._many("insert into s3backup (media_id, filename) values (?, ?)", pairs)

    def mark_s3_copy_complete(self, results):
        self._many("update s3backup set status = ?, response = ? where filename = ?",
                   [(ok, json.dumps(res), fn) for fn, ok, res in results])

    def list_s3_waiting(self):
        return self._column("select filename from s3backup where status is null")

    def list_to_copy_locally(self):
        return self._column("select media_id from media order by created_at")

    # GPS

    def gps_readings(self, mid, max_dop):
        return [GPSReading(*r[:5], self._from_time(r[5]), *r[6:]) for r in self._rows(
            "select lat, lon, altitude, speed2d, speed3d, timestamp, dop, fix from gps_readings"
            " where media_id = ? and dop < ? order by timestamp", mid, max_dop)]

    def store_gps_readings(self, mid, readings):
        with self._transaction():
            self._run("delete from gps_readings where media_id = ?", (mid,))
            for r in readings:
                self._run("insert into gps_readings (media_id, timestamp, lat, lon, altitude,"
                          " speed2d, speed3d, dop, fix) values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                          (mid, self._to_time(r.time), r.lat, r.lon, r.alt, r.speed2d, r.speed3d,
                           r.dop, r.fix))

    def gps_readings_todo(self):
        return self._column(
            "select m.media_id from meta m join metablob mb on (m.media_id = mb.media_id)"
            " where lat is not null and mb.format = ?"
            " and not exists (select 1 from gps_readings where media_id = m.media_id)",
            self._to_format(GPMF))

    # Files and areas

    def file_todo(self):
        return self._column(
            "select media_id from media m"
            " where not exists (select 1 from files where media_id = m.media_id)"
            " order by created_at desc")

    def store_files(self, files):
        self._many("insert into files (media_id, section, label, type, item_number, file_size)"
                   " values (?, ?, ?, ?, ?, ?)",
                   [(f.medium, f.section, f.label, f.type, f.item_num, f.file_size)
                    for f in files])

    def load_files(self, mid=None):
        q = "select media_id, section, label, type, item_number, file_size from files"
        rows = self._rows(q) if mid is None else self._rows(q + " where media_id = ?", mid)
        return [FileData(*r) for r in rows]

    def select_areas(self):
        return [{"id": i, "name": name, "nw": [lat1, lon1], "se": [lat2, lon2]}
                for i, name, lat1, lon1, lat2, lon2 in self._rows(
                    "select area_id, name, lat1, lon1, lat2, lon2 from areas")]


class Sqlite(DB):
    null_json = "null"
    auth_query = ("select access_token, expires_in, refresh_token, owner_id,"
                  " datetime(ts, '-30 minutes', '+' || cast(expires_in as text) || ' seconds')"
                  " < current_timestamp from authinfo")

    _formats = {GPMF: "gpmf", EXIF: "exif", NO_METADATA: ""}

    def __init__(self, path):
        super().__init__()
        if path != ":memory:":  # it holds access tokens, so only the user can read a new one
            os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)

    def _run(self, sql, params):
        return self.conn.execute(sql, params)

    def init_tables(self):
        version = self._column("pragma user_version")[0]
        for v, q in SQLITE:
            if v > version:
                self._exec(q)
        if version < SQLITE[-1][0]:
            self._exec(f"pragma user_version = {SQLITE[-1][0]}")
        self._exec("create table if not exists authinfo"
                   " (ts, owner_id, access_token, refresh_token, expires_in)")

    _to_time = staticmethod(sql_time)
    _from_time = staticmethod(parse_time)

    def _to_duration(self, d):
        return d

    def _to_view(self, v):
        return v

    _from_view = _to_view

    def _to_format(self, fmt):
        return self._formats[fmt]

    def _from_format(self, s):
        return {v: k for k, v in self._formats.items()}[s]

    def fixup_query(self, query):
        """Run the user's query, returning a list of [(column, value)] rows."""
        with self.lock:
            cur = self.conn.execute(query)
            columns = [d[0] for d in cur.description or ()]
            rows = [list(zip(columns, r)) for r in cur]
        if any(isinstance(v, bytes) for r in rows for _, v in r):
            raise RuntimeError("can't use blobs in a fixup query")
        return rows


class Postgres(DB):
    null_json = None
    medium_columns = DB.medium_columns.replace(
        "source_duration", "(extract(epoch from source_duration)*1000)::integer::text")
    auth_query = ("select access_token, expires_in, refresh_token, owner_id,"
                  " ts - '30 minutes'::interval + ('1 second'::interval * expires_in)"
                  " < current_timestamp from authinfo")

    _views = {v.lower(): "View" + v for v in (
        "Ready", "Failure", "Loading", "Registered", "Transcoding", "Processing", "Uploading",
        "PreTranscoding", "Updating", "Live")}

    def __init__(self, url):
        super().__init__()
        try:
            import psycopg
        except ImportError as e:
            raise RuntimeError("postgres needs psycopg: pip install 'gpcam-cli[postgres]'") from e
        self._connect = lambda: psycopg.connect(url, autocommit=True)
        self.conn = self._connect()

    def _run(self, sql, params):
        if self.conn.closed:
            self.conn = self._connect()
        return self.conn.execute(sql.replace("?", "%s"), params or None)

    def init_tables(self):
        from psycopg import sql

        version = self._column(
            "select coalesce(nullif(current_setting('gopro.version', true), '')::int8, 0)")[0]
        latest = POSTGRES[-1][0]
        for v, q in POSTGRES:
            if v > version:
                self._exec(q)
        if version < latest:
            name = sql.Identifier(self._column("select current_database()")[0])
            with self.lock:
                self.conn.execute(sql.SQL("alter database {} set gopro.version to {}").format(
                    name, sql.Literal(str(latest))))

    def _to_time(self, t):
        return t

    def _from_time(self, t):
        return parse_time(t.isoformat())

    def _to_duration(self, d):
        try:
            return timedelta(milliseconds=int(d))
        except (TypeError, ValueError):
            return None

    def _to_view(self, v):
        return self._views[v]

    def _from_view(self, s):
        return s.removeprefix("View").lower()

    def _to_format(self, fmt):
        return fmt

    _from_format = _to_format

    def fixup_query(self, query):
        raise RuntimeError("fixup query isn't currently supported for postgres")
