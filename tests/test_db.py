"""Port of test/DBSpec.hs.

Runs against a fresh in-memory SQLite database or, when GPCAM_TEST_POSTGRES holds a
connection string, against that database, which is EMPTIED.
"""

import os
import random
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from gpcam_cli.api import AuthInfo, Medium, Upload, UploadPart
from gpcam_cli.db import CONFIG_OPTIONS, EXIF, GPMF, NO_METADATA, FileData, MediaRow, open_db
from gpcam_cli.gpmf import SCENE_ORDER, GPSReading
from gpcam_cli.meta import Summary, f32

POSTGRES = os.environ.get("GPCAM_TEST_POSTGRES")
NOW = datetime(2024, 5, 6, 7, 8, 9, tzinfo=timezone.utc)


def fresh_db():
    db = open_db(POSTGRES or ":memory:")
    db.init_tables()
    if POSTGRES:
        db.delete_media(db.load_media_ids())
        db.clear_uploads()
        for t in ("config", "authinfo", "files", "gps_readings", "areas"):
            db._exec(f"delete from {t}")
    return db


def medium(n, rnd=random.Random(1)):
    return Medium(
        id=f"id{n}", camera_model=rnd.choice([None, "HERO9 Black", "câmera"]),
        captured_at=NOW - timedelta(days=n), created_at=NOW + timedelta(seconds=n),
        file_size=rnd.choice([0, 2**40]), moments_count=0,
        ready_to_view=rnd.choice(["ready", "failure", "transcoding", "uploading"]),
        source_duration=rnd.choice([None, "0", "12345"]), type=rnd.choice(["Photo", "Video"]),
        token="", width=rnd.choice([None, 1920]), height=rnd.choice([None, 1080]),
        filename=rnd.choice([None, "GH010001.MP4"]))


class Database(unittest.TestCase):
    def setUp(self):
        self.db = fresh_db()
        self.addCleanup(self.db.conn.close)

    def store(self, *media):
        self.db.store_media([MediaRow(m, None, None, {}) for m in media])

    def test_init_again(self):
        self.db.init_tables()

    def test_auth(self):
        self.assertRaises(RuntimeError, self.db.load_auth)
        for n in range(3):
            auth = AuthInfo(f"at{n}", 7200, f"rt{n}", f"o{n}")
            self.db.update_auth(auth)
            self.assertEqual(self.db.load_auth(), (auth, False))
        self.db.update_auth(auth._replace(expires_in=1700))  # refreshed half an hour early
        self.assertTrue(self.db.load_auth()[1])

    def test_config(self):
        self.db.update_config({"bucket": "busket"})
        self.assertEqual(self.db.load_config(), {"bucket": "busket"})
        self.db.update_config(dict.fromkeys(CONFIG_OPTIONS, "x"))
        self.assertEqual(self.db.load_config(), dict.fromkeys(CONFIG_OPTIONS, "x"))
        self.db._exec("insert into config (key, value) values ('garbage', '')")
        self.assertRaises(RuntimeError, self.db.load_config)

    def test_media(self):
        rows = [MediaRow(medium(n), b"\0\xff" if n % 2 else None, {"a": [n]} if n % 3 else None,
                         {"id": n}) for n in range(30)]
        self.db.store_media(rows)
        self.assertEqual(sorted(self.db.load_media_rows(), key=lambda r: r.medium.captured_at),
                         rows[::-1])
        self.assertEqual(self.db.load_media(), [r.medium for r in rows])
        self.assertEqual(self.db.load_media_ids(), [r.medium.id for r in rows])
        for r in rows:
            self.assertEqual(self.db.load_medium(r.medium.id), r.medium)
            self.assertEqual(self.db.load_thumbnail(r.medium.id), r.thumbnail)
        self.assertIsNone(self.db.load_medium("nope"))
        # Storing again only updates what can change.
        changed = replace(rows[0].medium, ready_to_view="loading", moments_count=4, width=1)
        self.store(changed)
        self.assertEqual(self.db.load_medium("id0"),
                         replace(rows[0].medium, ready_to_view="loading", moments_count=4))
        self.db.delete_media(["id0", "id1"])
        self.assertEqual(len(self.db.load_media_ids()), 28)

    def test_transaction_rolls_back(self):
        self.assertRaises(ZeroDivisionError, self.fail_midway)
        self.assertNotEqual(self.db.load_config().get("bucket"), "x")

    def fail_midway(self):
        with self.db._transaction():
            self.db._run("insert into config (key, value) values (?, ?)", ("bucket", "x"))
            1 / 0

    def test_metablob(self):
        for fmt in (GPMF, EXIF, NO_METADATA):
            with self.subTest(fmt):
                m = medium(1)
                self.store(m)
                self.assertEqual(self.db.metablob_todo(), [(m.id, m.type)])
                self.db.insert_metablob(m.id, fmt, b"\0blob\xff")
                self.assertEqual(self.db.metablob_todo(), [])
                self.assertEqual(self.db.meta_todo(), [(m.id, fmt, b"\0blob\xff")])
                self.assertEqual(self.db.select_metablobs(), [(m.id, b"\0blob\xff")])
                self.db.clear_metablobs([m.id])
                self.assertEqual(self.db.load_metablob(m.id), (fmt, None))
                self.assertEqual((self.db.meta_todo(), self.db.select_metablobs()), ([], []))
                self.db.delete_media([m.id])
                self.db.clear_uploads()

    def test_meta(self):
        rnd = random.Random(2)
        for n in range(40):
            def num():
                return rnd.choice([None, round(rnd.uniform(-90, 90), 3)])

            scene = rnd.choice([None, (rnd.choice(SCENE_ORDER), f32(round(rnd.random(), 3)))])
            s = Summary(f"cam{n}", rnd.choice([None, NOW]), num(), num(), num(), num(), num(),
                        num(), rnd.randint(0, 9), scene)
            self.store(medium(n))
            self.db.insert_metablob(f"id{n}", GPMF, b"")
            self.db.insert_meta(f"id{n}", s)
            self.assertEqual(self.db.load_meta(f"id{n}"), s)
            self.assertEqual(self.db.select_meta()[f"id{n}"], s)
        self.assertIsNone(self.db.load_meta("nope"))

    def test_moments(self):
        self.store(replace(medium(1), moments_count=2), medium(2))
        self.assertEqual(self.db.moments_todo(), ["id1"])
        self.db.store_moments("id1", [("a", 5), ("b", None)])
        self.assertEqual(self.db.moments_todo(), [])

    def test_uploads(self):
        def upload(name, parts):
            return Upload(name, [UploadPart(1, p, "") for p in parts])

        self.db.store_upload("/b1", "big", upload("u1", [1, 2, 3]), "d1", 1, 100)
        self.db.store_upload("/b2", "big", upload("u2", [1]), "d1", 2, 100)
        self.db.store_upload("/s", "small", upload("u3", [1, 2]), "d2", 1, 100)
        self.assertCountEqual(self.db.list_queued_files(), ["/b1", "/b2", "/s"])
        groups = self.db.list_partial_uploads()
        self.assertEqual([[(u.filename, u.partnum, sorted(u.parts)) for u in g] for g in groups],
                         [[("/s", 1, [1, 2])], [("/b1", 1, [1, 2, 3]), ("/b2", 2, [1])]])
        self.db.completed_upload_part("big", 1, 2)
        self.db.completed_upload("small", 1)
        groups = self.db.list_partial_uploads()
        self.assertEqual([[u.parts and sorted(u.parts) for u in g] for g in groups],
                         [[[1, 2, 3], []]])
        self.db.clear_uploads()
        self.assertEqual(self.db.list_partial_uploads(), [])

    def test_s3_backup(self):
        self.store(medium(1), medium(2))
        self.assertEqual(self.db.list_to_copy_to_s3(), ["id1", "id2"])
        self.db.queued_copy_to_s3([("id1", "k1"), ("id1", "k2")])
        self.assertEqual(self.db.list_to_copy_to_s3(), ["id2"])
        self.db.mark_s3_copy_complete([("k1", True, {"a": 1})])
        self.assertEqual(self.db.list_s3_waiting(), ["k2"])

    def test_gps(self):
        self.store(medium(1))
        self.db.insert_metablob("id1", GPMF, b"x")
        self.db.insert_meta("id1", Summary("c", NOW, 1.0, 2.0, 0, 0, 0, 0, 0, None))
        self.assertEqual(self.db.gps_readings_todo(), ["id1"])
        # Tiny coordinates used to get lost in translation.
        rs = [GPSReading(0.00001, -0.05, 3.5, 1.0, 2.0, NOW + timedelta(milliseconds=100 * n),
                         10 * n, 3) for n in range(8)]
        self.db.store_gps_readings("id1", rs)
        self.assertEqual(self.db.gps_readings("id1", 1000), rs)
        self.assertEqual(self.db.gps_readings("id1", 50), rs[:5])
        self.assertEqual(self.db.gps_readings_todo(), [])

    def test_files_and_areas(self):
        self.store(medium(1), medium(2))
        fs = [FileData("id1", "var", "source", "mp4", n, 2**33 + n) for n in range(2)]
        self.db.store_files(fs)
        self.assertCountEqual(self.db.load_files(), fs)
        self.assertCountEqual(self.db.load_files("id1"), fs)
        self.assertEqual((self.db.load_files("id2"), self.db.file_todo()), ([], ["id2"]))
        self.db._exec("insert into areas (name, lat1, lon1, lat2, lon2) values ('A', 1, 2, 3, 4)")
        area, = self.db.select_areas()
        self.assertEqual((area["name"], area["nw"], area["se"]), ("A", [1, 2], [3, 4]))

    @unittest.skipIf(POSTGRES, "SQLite only")
    def test_fixup(self):
        self.store(medium(1))
        self.assertEqual(self.db.fixup_query("select media_id, 3 as width from media"),
                         [[("media_id", "id1"), ("width", 3)]])
        self.assertRaises(RuntimeError, self.db.fixup_query, "select x'00' as media_id")


if __name__ == "__main__":
    unittest.main()
