"""Parser for GoPro GPMF telemetry (https://github.com/gopro/gpmf-parser).

Port of the parts of the Haskell `gpmf` package this tool uses.  Accelerometer,
gyroscope and audio streams are parsed but not given a higher level form.
"""

import struct
from collections import namedtuple
from datetime import datetime, timedelta, timezone

# A parsed value: `type` is the GPMF type character, "" for nested data, None if unknown.
Value = namedtuple("Value", "type data")
GPSReading = namedtuple("GPSReading", "lat lon alt speed2d speed3d time dop fix")
# telems maps stream name -> (kind, readings); kind is None for streams we don't interpret.
DEVC = namedtuple("DEVC", "id name telems")

# type character -> (size, struct code)
_NUMERIC = {"L": (4, "I"), "l": (4, "i"), "s": (2, "h"), "S": (2, "H"), "J": (8, "Q"),
            "f": (4, "f"), "b": (1, "b"), "B": (1, "B")}

SCENES = {"SNOW": "Snow", "URBA": "Urban", "INDO": "Indoor", "WATR": "Water",
          "VEGE": "Vegetation", "BEAC": "Beach"}
SCENE_ORDER = list(SCENES.values())


class ParseError(ValueError):
    pass


def parse_gpmf(data):
    """Parse a telemetry stream into a list of (fourcc, [Value])."""
    return _parse_many(data, "")


def _parse_many(data, fmt):
    # Like the original: stop quietly at trailing junk, but require at least one item.
    items, pos = [], 0
    while pos < len(data):
        try:
            fourcc, values, pos = _parse_one(data, pos, fmt)
        except ParseError:
            break
        if fourcc == "TYPE" and len(values) == 1 and values[0].type == "c":
            fmt = values[0].data
        items.append((fourcc, values))
    if not items:
        raise ParseError("no GPMF data found")
    return items


def _parse_one(data, pos, fmt):
    if pos + 8 > len(data):
        raise ParseError("truncated header")
    fourcc = data[pos : pos + 4].decode("latin-1")
    typ, size, repeat = chr(data[pos + 4]), data[pos + 5], int.from_bytes(data[pos + 6 : pos + 8])
    start, length = pos + 8, size * repeat
    end = start + length + -length % 4
    if end > len(data):
        raise ParseError("truncated value")
    return fourcc, _parse_value(data[start : start + length], typ, size, repeat, fmt), end


def _parse_value(raw, typ, size, repeat, fmt):
    items = [raw[i * size : (i + 1) * size] for i in range(repeat)]
    if typ == "\0":
        return [Value("", item) for item in _parse_many(raw, fmt)]
    if typ == "c":
        return [Value("c", raw.rstrip(b"\0").decode("latin-1"))]
    if typ == "F" and size == 4:
        return [Value("F", i.decode("latin-1")) for i in items]
    if typ == "U" and size == 16 and repeat == 1:
        try:
            t = datetime.strptime(raw.decode("latin-1"), "%y%m%d%H%M%S.%f")
        except ValueError as e:
            raise ParseError(str(e)) from e
        return [Value("U", t.replace(tzinfo=timezone.utc))]
    if typ in _NUMERIC:
        width, code = _NUMERIC[typ]
        n = size // width
        return [Value(typ, list(struct.unpack_from(f">{n}{code}", i))) for i in items]
    if typ == "?" and fmt and all(c == "F" or c in _NUMERIC for c in fmt):
        width = sum(4 if c == "F" else _NUMERIC[c][0] for c in fmt)
        return [Value("?", (fmt, _complex(i, fmt) if len(i) >= width else [])) for i in items]
    return [Value(None, (typ, size, repeat, raw))]


def _complex(raw, fmt):
    out = struct.unpack_from(">" + "".join("4s" if c == "F" else _NUMERIC[c][1] for c in fmt), raw)
    return [x.decode("latin-1") if c == "F" else x for c, x in zip(fmt, out)]


def parse_devc(data):
    return [_mk_devc(values) for fourcc, values in parse_gpmf(data) if fourcc == "DEVC"]


def _find_all(fourcc, values):
    return [v.data[1] for v in values if v.type == "" and v.data[0] == fourcc]


def _single(fourcc, typ, values):
    """The one scalar tagged fourcc, or None if it's absent, ambiguous or another type."""
    found = _find_all(fourcc, values)
    if len(found) != 1 or len(found[0]) != 1 or found[0][0].type != typ:
        return None
    data = found[0][0].data
    if isinstance(data, list):
        return data[0] if len(data) == 1 else None
    return data


def _first(fourcc, typ, values, default):
    for v in values:
        if v.type == "" and v.data[0] == fourcc and (x := _single(fourcc, typ, [v])) is not None:
            return x
    return default


def _mk_devc(values):
    telems = {}
    for strm in _find_all("STRM", values):
        # When two streams share a name, the first one wins.
        telems.setdefault(_first("STNM", "c", strm, ""), _telemetry(strm))
    return DEVC(_first("DVID", "L", values, 0), _first("DVNM", "c", values, ""), telems)


def _telemetry(values):
    grokkers = {"FACE": _faces, "GPS5": _gps5, "GPS9": _gps9, "SCEN": _scenes}
    known = ("ACCL", "GYRO", "AALP", *grokkers)
    kind = next((v.data[0] for v in values if v.type == "" and v.data[0] in known), None)
    result = grokkers[kind](values) if kind in grokkers else None
    return (None, []) if result is None else (kind, result)


def _faces(values):
    """Face ids.  Only the count matters to us."""
    return [f[0].data[1][0] for f in _find_all("FACE", values)
            if len(f) == 1 and f[0].type == "?" and f[0].data[0] in ("Lffffff", "Lffff")
            and f[0].data[1]]


def _scales(values):
    found = _find_all("SCAL", values)
    if len(found) != 1:
        return None
    return [v.data[0] for v in found[0] if v.type == "l" and len(v.data) == 1]


def _gps5(values):
    dop, fix = _single("GPSP", "S", values), _single("GPSF", "L", values)
    start, scales = _single("GPSU", "U", values), _scales(values)
    readings = _find_all("GPS5", values)
    if None in (dop, fix, start, scales) or len(readings) != 1:
        return None
    out = []
    for i, v in enumerate(readings[0]):
        if v.type != "l" or min(len(v.data), len(scales)) != 5:
            return None
        scaled = [n / s for n, s in zip(v.data, scales)]
        out.append(GPSReading(*scaled, start + timedelta(milliseconds=100 * i), float(dop), fix))
    return out


def _gps9(values):
    scales, readings = _scales(values), _find_all("GPS9", values)
    if scales is None or len(readings) != 1:
        return None
    out = []
    for v in readings[0]:
        if (v.type != "?" or v.data[0] != "lllllllSS" or len(v.data[1]) != 9 or len(scales) != 9
                or (scales[5], scales[6], scales[8]) != (1, 1000, 1)):
            return None
        n = v.data[1]
        when = datetime(2000, 1, 1, tzinfo=timezone.utc) + timedelta(days=n[5], milliseconds=n[6])
        out.append(GPSReading(*(n[i] / scales[i] for i in range(5)), when, n[7] / scales[7], n[8]))
    return out


def _scenes(values):
    """One {scene: probability} per sample."""
    return [{SCENES[v.data[1][0]]: v.data[1][1] for v in sample
             if v.type == "?" and v.data[0] == "Ff" and v.data[1] and v.data[1][0] in SCENES}
            for sample in _find_all("SCEN", values)]


def gps_readings(devc):
    """The best GPS readings of a device: GPS9 if there is any, otherwise GPS5."""
    best = []
    for name in sorted(devc.telems, reverse=True):
        kind, readings = devc.telems[name]
        if kind == "GPS9" or (kind == "GPS5" and not best):
            best = readings
    return best


def extract_readings(data):
    return [r for d in parse_devc(data) for r in gps_readings(d)]
