"""Port of test/Spec.hs, plus the parsers the Haskell version got from libraries."""

import glob
import json
import os
import random
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from gpcam_cli import exif, gpmf, meta
from gpcam_cli.backup import extract_media, extract_orig
from gpcam_cli.cli import edit_toml, load_config_file, make_parser
from gpcam_cli.app import Options
from gpcam_cli.files import from_directory_full, parse_and_group, parse_name
from gpcam_cli.sync import metadata_sources, remove_urls
from gpcam_cli.util import iso_time, parse_time, sql_time

from . import samples

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name):
    with open(os.path.join(HERE, name + ".json")) as f:
        return json.load(f)


class Extract(unittest.TestCase):
    def check(self, fn, name, want):
        got = fn("xxx", load(name))
        self.assertEqual(got, [(f"derivatives/xxx/xxx-{k}", "h" + u, u) for k, u in want])

    def test_media(self):
        self.check(extract_media, "mediaex", [
            ("var-timelapse_video.mp4", "http://d/"), ("var-high_res_proxy_mp4.mp4", "http://e/"),
            ("var-mp4_low.mp4", "http://f/"), ("sidecar-ziplabel.zip", "http://b/"),
            ("files-1.JPG", "http://a/"), ("files-2.JPG", "http://aprime/")])

    def test_orig(self):
        self.check(extract_orig, "mediaex",
                   [("files-1.JPG", "http://a/"), ("files-2.JPG", "http://aprime/")])
        self.check(extract_orig, "mediavid",
                   [("var-source.mp4", "http://k/"), ("files-1.MP4", "http://a/")])

    SOURCES = [("var-source-1.mp4", "http://AAL"), ("var-source-2.mp4", "http://AAM"),
               ("var-source-3.mp4", "http://AAN")]

    def test_media_concat(self):
        self.check(extract_media, "concat", self.SOURCES + [
            ("var-high_res_proxy_mp4.mp4", "http://AAO"), ("var-mp4_low.mp4", "http://AAP"),
            ("sidecar-gpmf.1.mp4", "http://AAB"), ("sidecar-gpmf.antishake.json", "http://AAC"),
            ("sidecar-gpmf.antishake_horizon.json", "http://AAD"),
            ("sidecar-gpmf.antishake_horizon_worldlock.json", "http://AAE"),
            ("sidecar-gpmf.antishake_worldlock.json", "http://AAF"),
            ("sidecar-gpmf.proxy_antishake.json", "http://AAG"),
            ("sidecar-gpmf.proxy_horizon_worldlock.json", "http://AAH"),
            ("sidecar-gpmf.proxy_worldlock.json", "http://AAI"), ("files-1.MP4", "http://AAA")])

    def test_orig_concat(self):
        self.check(extract_orig, "concat", self.SOURCES + [("files-1.MP4", "http://AAA")])

    def test_media_dedup(self):
        self.check(extract_media, "trailing",
                   [("var-source.jpg", "http://a"), ("files-1.mp4", "http://a")])

    def test_orig_baked(self):
        self.check(extract_orig, "multiclip",
                   [("var-baked_source.mp4", "http://var"), ("files-1.mp4", "http://def")])

    def test_metadata_sources(self):
        for name, want in {
            "mediaex": [("http://a/", "default"), ("http://aprime/", "default"),
                        ("http://f/", "low"), ("http://e/", "high")],
            "multiclip": [("http://def", "default"), ("http://var", "baked_src")],
            "mediabrk": [("http://a/", "default"), ("http://f/", "low"), ("http://e/", "high")],
            "gpmf": [("https://A", "default"), ("https://P", "low"), ("https://O", "high"),
                     ("https://K", "concat"), ("https://L", "src"), ("https://M", "src"),
                     ("https://N", "src")],
        }.items():
            with self.subTest(name):
                self.assertEqual(metadata_sources(load(name)), want)

    def test_remove_urls(self):
        clean = remove_urls(load("mediaex"))
        self.assertNotIn("http", json.dumps(clean))
        self.assertEqual(clean["_embedded"]["files"][0]["width"], 1920)


class Files(unittest.TestCase):
    def check(self, good, bad, prefix=""):
        """good: [[(name, codec, kind, num, group)]]"""
        paths = [prefix + b for b in bad] + [prefix + f[0] for g in reversed(good) for f in g]
        got_bad, got = parse_and_group(paths)
        self.assertEqual(got_bad, [prefix + b for b in bad])
        self.assertEqual([[(f.path, f.codec, f.kind, f.num, f.group) for f in g] for g in got],
                         [[(prefix + f[0], *f[1:]) for f in g] for g in good])

    def test_group(self):
        def gx(ch, n):
            return (f"GX{ch:02}{n:04}.MP4", "GoProHEVC", "basic", ch, n)

        self.check([
            [("GOPR0645.JPG", "GoProJPG", "none", 645, "OPR")],
            [("GOPR0650.JPG", "GoProJPG", "none", 650, "OPR")],
            [("GS020206.360", "GoPro360", "basic", 2, 206)],
            [gx(1, 644)], [gx(1, 646)], [gx(1, 647)],
            [gx(1, 648), gx(2, 648)], [gx(1, 649), gx(2, 649)],
        ], ["GL010644.LRV", "GL020648.LRV", "GOPR0645.GPR", "GX010644.THM",
            "Get_started_with_GoPro.url", "leinfo.sav"], "/some/path/")

    def test_group_loop(self):
        self.check([[(f"GXAA{n:04}.MP4", "GoProHEVC", "loop", n, "AA") for n in range(658, 664)]],
                   ["leinfo.sav", "Get_started_with_GoPro.url", "GLAA0658.LRV", "GXAA0663.THM"])

    def test_group_loop_two_dirs(self):
        self.check([[(f"a/GXAA{n:04}.MP4", "GoProHEVC", "loop", n, "AA") for n in range(658, 664)],
                    [("b/GXAA0664.MP4", "GoProHEVC", "loop", 664, "AA")]], ["a/leinfo.sav"])

    def test_group_session5(self):
        self.check([[("GOPR2016.MP4", "GoProAVC", "basic", 1, 2016),
                     ("GP012016.MP4", "GoProAVC", "basic", 1, 2016)]],
                   ["GOPR2016.LRV", "GOPR2016.THM", "GP012016.LRV"])

    def test_group_nonstandard_jpg(self):
        _, got = parse_and_group(["file1.jpg", "file2.jpg", "IMG_8008.JPG"])
        self.assertEqual([[f.path for f in g] for g in got],
                         [["file1.jpg"], ["file2.jpg"], ["IMG_8008.JPG"]])

    def test_next(self):
        for name, want in (("GH012345.MP4", "GH022345.MP4"), ("GOPR1234.MP4", "GH021234.MP4"),
                           ("GHAA2345.MP4", "GHAA2346.MP4")):
            self.assertEqual(parse_name("/blah/" + name).next().path, "/blah/" + want)

    def test_at(self):
        for name in ("GH012345.MP4", "GOPR1234.MP4", "GHAA0001.MP4"):
            for n in range(1, 26):
                self.assertEqual(parse_name(parse_name(name).at(n).path).num, n)

    def test_directory(self):
        with tempfile.TemporaryDirectory() as d:
            for p in ("a/GH010001.MP4", "a/GH020001.MP4", "Proxy/GH010002.MP4"):
                os.makedirs(os.path.dirname(f"{d}/{p}"), exist_ok=True)
                open(f"{d}/{p}", "w").close()
            found = from_directory_full(d)
        self.assertEqual({k: [f.name for f in v] for k, v in found.items()},
                         dict.fromkeys(["GH010001.MP4", "GH020001.MP4"],
                                       ["GH010001.MP4", "GH020001.MP4"]))


class Telemetry(unittest.TestCase):
    def test_summary(self):
        s = meta.summarize_gpmf(samples.TELEMETRY)
        self.assertEqual(s.camera_model, "HERO11 Black")
        self.assertEqual(s.captured_time, datetime(2021, 11, 26, 0, 0, 1, tzinfo=timezone.utc))
        self.assertEqual((s.max_speed2d, s.max_speed3d, s.max_faces), (5.0, 6.5, 2))
        # "home" is the end of the recording, as in the original.
        self.assertEqual((s.lat, s.lon), (37.001, -122.001))
        self.assertEqual(s.main_scene[0], "Water")
        self.assertAlmostEqual(s.to_json()["sceneProb"], 0.8, places=6)
        self.assertAlmostEqual(s.total_distance, 110.98 + 88.98, delta=0.1)
        self.assertAlmostEqual(s.max_distance, 142.2, delta=0.2)

    def test_gps5_and_preference(self):
        five = samples.gps5([(1.5, 2.5, 3, 4, 5)] * 3)
        rs = gpmf.extract_readings(samples.device(five))
        self.assertEqual(rs[0][:5], (1.5, 2.5, 3, 4, 5))
        self.assertEqual((rs[0].dop, rs[0].fix), (20, 3))
        self.assertEqual(rs[2].time - rs[0].time, timedelta(milliseconds=200))
        self.assertEqual(iso_time(rs[0].time), "2017-08-17T19:01:22.900Z")
        both = gpmf.extract_readings(samples.device(five, samples.gps9(samples.POINTS)))
        self.assertEqual([r.lat for r in both], [p[0] for p in samples.POINTS])

    def test_bad_precision_is_ignored(self):
        s = meta.summarize_gpmf(samples.device(samples.gps9(samples.POINTS, dop=5000)))
        self.assertEqual((s.lat, s.captured_time, s.max_speed2d), (None, None, 0))

    def test_junk(self):
        self.assertEqual(len(gpmf.parse_devc(samples.TELEMETRY + b"junk")), 1)
        for bad in (b"", b"nope", samples.TELEMETRY[:50]):
            self.assertRaises(ValueError, gpmf.parse_gpmf, bad)

    def test_distance(self):
        # Vincenty's own test line: Flinders Peak to Buninyong, 54972.271 m on ANS;
        # on WGS84/GRS80 it is 54972.271 m too (Geoscience Australia).
        flinders = (-(37 + 57 / 60 + 3.72030 / 3600), 144 + 25 / 60 + 29.52440 / 3600)
        buninyong = (-(37 + 39 / 60 + 10.15610 / 3600), 143 + 55 / 60 + 35.38390 / 3600)
        self.assertAlmostEqual(meta.ground_distance(flinders, buninyong), 54972.271, places=2)
        self.assertEqual(meta.ground_distance(flinders, flinders), 0)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
    def test_ffmpeg(self):
        with tempfile.TemporaryDirectory() as d:
            path = f"{d}/x.mp4"
            with open(path, "wb") as f:
                f.write(samples.mp4(samples.TELEMETRY))
            stream = meta.find_gpmd_stream(path)
            self.assertEqual(stream, 0)
            self.assertEqual(meta.extract_gpmd_stream([path, path], stream), samples.TELEMETRY * 2)
            self.assertIsNone(meta.find_gpmd_stream(__file__))


class Exif(unittest.TestCase):
    def test_summary(self):
        for order in "<>":
            s = meta.summarize_exif(samples.jpeg(order))
            self.assertEqual(s.camera_model, "HERO9 Black")
            self.assertAlmostEqual(s.lat, 37.5)
            self.assertAlmostEqual(s.lon, -122.26)
            self.assertEqual(sql_time(s.captured_time), "2021-02-03 10:20:30.5")
        s = meta.summarize_exif(samples.jpeg(gps=False))
        self.assertEqual((s.camera_model, s.lat, s.captured_time), ("HERO9 Black", None, None))

    def test_minimal(self):
        for order in "<>":
            for gps in (True, False):
                full = samples.jpeg(order, gps)
                small = exif.minimal(full)
                self.assertLess(len(small), 600)
                self.assertTrue(full.startswith(small))
                self.assertEqual(exif.parse(small), exif.parse(full))
                self.assertEqual(exif.parse(small[:-1]), exif.parse(full))
                self.assertRaises(exif.ExifError, exif.parse, small[:-2])

    def test_junk(self):
        rnd = random.Random(1)
        good = samples.jpeg()[:500]
        for _ in range(3000):
            b = bytearray(good)
            for _ in range(rnd.randint(1, 8)):
                b[rnd.randrange(len(b))] = rnd.randrange(256)
            try:
                meta.summarize_exif(bytes(b[: rnd.randint(0, 500)]))
            except exif.ExifError:
                pass


class Misc(unittest.TestCase):
    def test_english_only(self):
        """Messages and documentation are in English.  Accented letters give most others away."""
        root = os.path.dirname(HERE)
        for path in ["README.md", "example.toml"] + glob.glob("gpcam_cli/*.py", root_dir=root):
            with open(os.path.join(root, path), encoding="utf-8") as f:
                text = f.read()
            self.assertEqual([c for c in text if c.isalpha() and not c.isascii()], [], path)

    def test_times(self):
        for s, sql, iso in (
            ("2020-01-02T03:04:05Z", "2020-01-02 03:04:05", "2020-01-02T03:04:05Z"),
            ("2020-01-02 03:04:05.5", "2020-01-02 03:04:05.5", "2020-01-02T03:04:05.500Z"),
            ("2020-01-02T03:04:05.123456+01:00", "2020-01-02 02:04:05.123456",
             "2020-01-02T02:04:05.123456Z")):
            self.assertEqual((sql_time(parse_time(s)), iso_time(parse_time(s))), (sql, iso))

    def test_config_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = f"{d}/c.toml"

            def load(text):
                with open(path, "w") as f:
                    f.write(text)
                return load_config_file(Options(), path)

            o = load('database = "x.db"\nupload.concurrency = 4\nupload.chunkSize = 5242880\n')
            self.assertEqual((o.db_path, o.upload_concurrency, o.chunk_size, o.static_path),
                             ("x.db", 4, 5242880, Options.static_path))
            self.assertEqual(make_parser(o).parse_args(["-u", "9", "sync"]).upload_concurrency, 9)
            for bad in ("upload.concurrency = 0", "upload.chunkSize = 5", "database = 3", "x = ["):
                self.assertRaises(ValueError, load, bad)
        self.assertEqual(load_config_file(Options(), "/does/not/exist"), Options())

    def test_edit_config_file(self):
        for before, key, value, after in (
                ("", "videoDir", "/a b", 'videoDir = "/a b"\n'),
                ("# hi\nvideoDir = '/x#y' # why\nz = 1\n", "videoDir", 'q"\\#é',
                 '# hi\nvideoDir = "q\\"\\\\#é" # why\nz = 1\n'),
                ('# videoDir = "x"\n\n# end\n', "videoDir", "y",
                 '# videoDir = "x"\nvideoDir = "y"\n\n# end\n'),
                ("a = 1\n[upload]\n# c\nconcurrency = 3\n", "upload.concurrency", 4,
                 "a = 1\n[upload]\n# c\nconcurrency = 4\n"),
                ("[upload]\nconcurrency = 3", "upload.chunkSize", 6000000,
                 "[upload]\nchunkSize = 6000000\nconcurrency = 3\n"),
                ("[upload]\nconcurrency = 3\n", "videoDir", "y",
                 'videoDir = "y"\n[upload]\nconcurrency = 3\n')):
            with self.subTest(before=before, key=key):
                self.assertEqual(edit_toml(before, key, value), after)
        for odd in ('videoDir = """\nx"""\n', "upload = {concurrency = 3}\n"):
            with self.assertRaisesRegex(ValueError, "by hand"):
                edit_toml(odd, "videoDir" if "video" in odd else "upload.concurrency", 1)


if __name__ == "__main__":
    unittest.main()
