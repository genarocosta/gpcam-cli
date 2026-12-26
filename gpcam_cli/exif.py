"""Just enough EXIF: camera model, GPS position and time, and the smallest prefix
of an image that still holds the same EXIF data.

Follows the Haskell `hsexif` package, including reading (and requiring) every tag.
"""

import re
import struct
from datetime import datetime, timedelta, timezone

IFD0, EXIF_IFD, GPS_IFD = "IFD0", "Exif", "GPS"
MODEL = (IFD0, 0x0110)

# EXIF format -> (size, struct code); 5 and 10 are (numerator, denominator) pairs.
_FORMATS = {1: (1, "B"), 2: (1, "s"), 3: (2, "H"), 4: (4, "I"), 5: (8, "II"), 6: (1, "b"),
            7: (1, "s"), 8: (2, "h"), 9: (4, "i"), 10: (8, "ii")}


class ExifError(ValueError):
    pass


class _Reader:
    """Random access to bytes that remembers the furthest byte it needed."""

    def __init__(self, data):
        self.data, self.used = data, 0

    def take(self, pos, n):
        end = pos + n
        if pos < 0 or n < 0 or end > len(self.data):
            raise ExifError("not enough bytes")
        self.used = max(self.used, end)
        return self.data[pos:end]

    def u16(self, pos, order=">"):
        return struct.unpack(order + "H", self.take(pos, 2))[0]

    def u32(self, pos, order=">"):
        return struct.unpack(order + "I", self.take(pos, 4))[0]


def parse(data):
    """Parse image bytes into {(ifd, tag): value}.  Raises ExifError."""
    return _parse(_Reader(data))


def minimal(data):
    """The smallest prefix of data that yields the same EXIF (plus a byte, as ever)."""
    r = _Reader(data)
    _parse(r)
    return data[: r.used + 1]


def _parse(r):
    head = r.take(0, 20)
    if head[:2] == b"\xff\xd8":
        return _jpeg(r, 2)
    if head[:4] in (b"MM\0*", b"II*\0", b"IIRO", b"IIU\0"):
        return _tiff(r, 0)
    if head[:4] == b"FUJI":
        if r.take(0, 20) != b"FUJIFILMCCD-RAW 0201":
            raise ExifError("Incorrect RAF header")
        return _jpeg(r, r.u32(84) + 2)
    if head[4:8] == b"ftyp" and head[16:20] in (b"mif1", b"msf1"):
        m = re.search(rb"Exif\0\0(?=MM|II)", r.data)
        if not m:
            raise ExifError("No EXIF in HEIC")
        return _tiff(r, m.end())
    raise ExifError("Not a JPEG, TIFF, RAF, or TIFF-based raw file")


def _jpeg(r, pos):
    while True:
        marker, size = r.u16(pos), r.u16(pos + 2)
        if marker == 0xFFDA:
            raise ExifError("No EXIF in JPEG")
        if marker == 0xFFE1 and r.take(pos + 4, 6) == b"Exif\0\0":
            return _tiff(r, pos + 10)
        if size < 2:
            raise ExifError("invalid JPEG segment")
        pos += 2 + size


def _tiff(r, base):
    order = {b"II": "<", b"MM": ">"}.get(r.take(base, 2))
    if not order:
        raise ExifError("Unknown byte alignment")
    magic = r.u16(base + 2, order)
    if magic != 0x2A and not (order == "<" and magic in (0x55, 0x4F52)):
        raise ExifError("exif byte alignment mismatch")
    tags = {}
    _ifd(r, base, order, IFD0, r.u32(base + 4, order), tags)
    return tags


def _ifd(r, base, order, ifd, offset, tags):
    start = base + offset
    for i in range(r.u16(start, order)):
        entry = start + 2 + 12 * i
        tag, fmt = r.u16(entry, order), r.u16(entry + 2, order)
        count, content = r.u32(entry + 4, order), r.u32(entry + 8, order)
        sub = {0x8769: EXIF_IFD, 0x8825: GPS_IFD}.get(tag) if ifd == IFD0 else None
        if sub:
            _ifd(r, base, order, sub, content, tags)
        elif fmt not in _FORMATS:
            tags[ifd, tag] = f"Unknown exif type. Type: {fmt} count: {count} value: {content}"
        else:
            size = _FORMATS[fmt][0] * count
            tags[ifd, tag] = _value(r.take(entry + 8 if size <= 4 else base + content, size),
                                    fmt, count, order)


def _value(raw, fmt, count, order):
    if fmt == 2:
        return raw.removesuffix(b"\0").decode("latin-1")
    if fmt == 7:
        return raw
    code = _FORMATS[fmt][1]
    xs = list(struct.unpack(order + code * count, raw))
    if len(code) == 2:
        xs = list(zip(xs[::2], xs[1::2]))
    return xs[0] if count == 1 else xs


def lat_lon(tags):
    """Signed decimal (latitude, longitude), or None."""

    def degrees(ref_tag, tag, negative):
        ref, v = tags.get((GPS_IFD, ref_tag)), tags.get((GPS_IFD, tag))
        if not isinstance(ref, str) or not _rationals(v) or any(d == 0 for _, d in v):
            return None
        d, m, s = (n / q for n, q in v)
        return (d + m / 60 + s / 3600) * (-1 if ref == negative else 1)

    lat, lon = degrees(1, 2, "S"), degrees(3, 4, "W")
    return None if lat is None or lon is None else (lat, lon)


def _rationals(v):
    return isinstance(v, list) and len(v) == 3 and all(isinstance(x, tuple) for x in v)


def gps_time(tags):
    date, t = tags.get((GPS_IFD, 0x1D)), tags.get((GPS_IFD, 7))
    m = re.match(r"([0-9]{4}):([0-9]{2}):([0-9]{2})", date) if isinstance(date, str) else None
    if not m or not _rationals(t) or any(d == 0 for _, d in t):
        return None
    try:
        day = datetime(*map(int, m.groups()), tzinfo=timezone.utc)
    except ValueError:
        return None
    (hn, hd), (mn, md), (sn, sd) = t
    return day + timedelta(hours=hn // hd, minutes=mn // md, seconds=sn / sd)
