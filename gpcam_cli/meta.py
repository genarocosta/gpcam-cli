"""Summaries of the metadata embedded in media, plus the ffmpeg calls that extract it."""

import json
import math
import struct
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from . import exif, gpmf
from .util import iso_time

MAX_DOP = 50


@dataclass
class Summary:
    camera_model: str
    captured_time: datetime | None = None
    lat: float | None = None
    lon: float | None = None
    max_speed2d: float | None = None
    max_speed3d: float | None = None
    max_distance: float | None = None
    total_distance: float | None = None
    max_faces: int = 0
    main_scene: tuple[str, float] | None = None  # (name, probability)

    def to_json(self):
        scene, prob = self.main_scene or (None, None)
        return {
            "camera": self.camera_model,
            "ts": self.captured_time and iso_time(self.captured_time),
            "lat": self.lat,
            "lon": self.lon,
            "maxSpeed2d": self.max_speed2d,
            "maxSpeed3d": self.max_speed3d,
            "maxFaces": self.max_faces,
            "scene": scene,
            "sceneProb": prob if prob is None else _shortest32(prob),
            "maxDistance": self.max_distance,
            "totalDistance": self.total_distance,
        }


def f32(x):
    """Round to single precision, which is what scene probabilities are."""
    return struct.unpack("f", struct.pack("f", x))[0]


def _shortest32(x):
    return next((y for p in range(1, 9) if f32(y := float(f"{x:.{p}g}")) == f32(x)), x)


def summarize_gpmf(data):
    devcs = gpmf.parse_devc(data)
    readings = [r for d in devcs for r in gpmf.gps_readings(d)]
    gps = summarize_gps(readings)
    lat, lon = gps["home"] or (None, None)
    telems = [t for d in devcs for _, t in sorted(d.telems.items())]
    return Summary(
        camera_model=devcs[0].name if devcs else "",
        captured_time=next((r.time for r in readings if r.dop < MAX_DOP), None),
        lat=lat,
        lon=lon,
        max_speed2d=gps["max_speed2d"],
        max_speed3d=gps["max_speed3d"],
        max_distance=gps["max_distance"],
        total_distance=gps["total_distance"],
        max_faces=max((len(v) for kind, v in telems if kind == "FACE"), default=0),
        main_scene=_main_scene([s for kind, v in telems if kind == "SCEN" for s in v]),
    )


def _main_scene(samples):
    probs = defaultdict(list)
    for sample in samples:
        for scene, p in sample.items():
            probs[scene].append(p)
    if not probs:
        return None
    averages = {}
    for scene, ps in probs.items():
        total = 0.0
        for p in ps:
            total = f32(total + p)
        averages[scene] = f32(total / len(ps))
    best = max(averages, key=lambda s: (averages[s], -gpmf.SCENE_ORDER.index(s)))
    return best, averages[best]


def summarize_gps(readings):
    out = {"home": None, "last": None, "max_distance": 0.0, "max_speed2d": 0.0,
           "max_speed3d": 0.0, "total_distance": 0.0}
    # The original folds from the right, so "home" is where the recording *ended*.
    for r in reversed(readings):
        if not r.dop < MAX_DOP:
            continue
        here = _position(r.lat, r.lon)
        out["max_distance"] = max(out["max_distance"], _distance(out["home"], here))
        out["total_distance"] += _distance(out["last"], here)
        out["max_speed2d"] = max(out["max_speed2d"], r.speed2d)
        out["max_speed3d"] = max(out["max_speed3d"], r.speed3d)
        out["home"] = out["home"] or here
        out["last"] = here or out["last"]
    return out


def _position(lat, lon):
    if not (-90 <= lat <= 90 and -180 <= lon < 360):
        return None
    return lat, lon - 360 if lon > 180 else lon


def _distance(a, b):
    return ground_distance(a, b) if a and b else 0.0


def ground_distance(p1, p2):
    """Meters between two (lat, lon) points on WGS84 (Vincenty), 0 if it won't converge.

    Matches Haskell's geodetics, down to its `4 * cos2dm - 3` where the published
    formula squares cos2dm.  The difference is far below a millimeter.
    """
    a, f = 6378137.0, 1 / 298.257223563
    b = a * (1 - f)
    (lat1, lon1), (lat2, lon2) = [tuple(map(math.radians, p)) for p in (p1, p2)]
    l = abs(lon1 - lon2)
    u1, u2 = math.atan((1 - f) * math.tan(lat1)), math.atan((1 - f) * math.tan(lat2))
    su1, cu1, su2, cu2 = math.sin(u1), math.cos(u1), math.sin(u2), math.cos(u2)
    lam = l
    for _ in range(100):
        sl, cl = math.sin(lam), math.cos(lam)
        sd = math.hypot(cu2 * sl, cu1 * su2 - su1 * cu2 * cl)
        cd = su1 * su2 + cu1 * cu2 * cl
        d = math.atan2(sd, cd)
        sa = cu1 * cu2 * sl / sd if sd else 0.0
        c2a = 1 - sa * sa
        c2m = cd - 2 * su1 * su2 / c2a if c2a else 0.0
        c = f / 16 * c2a * (4 + f * (4 - 3 * c2a))
        prev, lam = lam, l + (1 - c) * f * sa * (d + c * sd * (c2m + c * cd * (2 * c2m**2 - 1)))
        if abs(prev - lam) <= 1e-14:
            break
    else:
        return 0.0
    usq = c2a * (a * a - b * b) / (b * b)
    big_a = 1 + usq / 16384 * (4096 + usq * (-768 + usq * (320 - 175 * usq)))
    big_b = usq / 1024 * (256 + usq * (-128 + usq * (74 - 47 * usq)))
    dd = big_b * sd * (c2m + big_b / 4 * (cd * (2 * c2m**2 - 1)
                                          - big_b / 6 * c2m * (4 * sd**2 - 3) * (4 * c2m - 3)))
    return b * big_a * (d - dd)


def summarize_exif(data):
    tags = exif.parse(data)
    lat, lon = exif.lat_lon(tags) or (None, None)
    return Summary(camera_model=str(tags.get(exif.MODEL, "Unknown")).split("\0")[0],
                   captured_time=exif.gps_time(tags), lat=lat, lon=lon)


def _output(*cmd):
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE).stdout


def find_gpmd_stream(path):
    """Index of the telemetry stream in a video, or None."""
    out = _output("ffprobe", "-show_streams", "-loglevel", "-8", "-print_format", "json", path)
    try:
        streams = json.loads(out).get("streams", [])
    except ValueError:
        return None
    return next((s["index"] for s in streams if s.get("codec_tag_string") == "gpmd"), None)


def extract_gpmd_stream(paths, stream):
    return b"".join(
        _output("ffmpeg", "-i", p, "-y", "-loglevel", "-8", "-codec", "copy",
                "-map", f"0:{stream}", "-f", "rawvideo", "-")
        for p in paths)
