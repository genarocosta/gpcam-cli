"""Builders for tiny synthetic GPMF, EXIF and MP4 data."""

import struct


def klv(fourcc, typ, size, repeat, raw):
    return fourcc.encode() + struct.pack(">cBH", typ.encode(), size, repeat) + raw + bytes(-len(raw) % 4)


def nest(fourcc, *items):
    raw = b"".join(items)
    return klv(fourcc, "\0", 4, len(raw) // 4, raw)


def text(fourcc, s):
    return klv(fourcc, "c", 1, len(s), s.encode())


def longs(fourcc, *xs):
    return klv(fourcc, "l", 4, len(xs), struct.pack(f">{len(xs)}i", *xs))


def gps9(points, dop=150):
    """points: (lat, lon, alt, speed2d, speed3d, milliseconds)"""
    raw = b"".join(struct.pack(">7i2H", int(lat * 1e7), int(lon * 1e7), int(alt * 1000),
                               int(s2 * 1000), int(s3 * 100), 8000, ms, dop, 3)
                   for lat, lon, alt, s2, s3, ms in points)
    return nest("STRM", text("STNM", "GPS (Lat., Long., Alt., 2D, 3D, days, secs, DOP, fix)"),
                longs("SCAL", 10**7, 10**7, 1000, 1000, 100, 1, 1000, 100, 1),
                text("TYPE", "lllllllSS"), klv("GPS9", "?", 32, len(points), raw))


def gps5(points, gpsp=20):
    raw = b"".join(struct.pack(">5i", int(lat * 1e7), int(lon * 1e7), int(alt * 1000),
                               int(s2 * 1000), int(s3 * 100)) for lat, lon, alt, s2, s3 in points)
    return nest("STRM", text("STNM", "GPS5"),
                klv("GPSF", "L", 4, 1, struct.pack(">I", 3)),
                klv("GPSU", "U", 16, 1, b"170817190122.900"),
                klv("GPSP", "S", 2, 1, struct.pack(">H", gpsp)),
                longs("SCAL", 10**7, 10**7, 1000, 1000, 100), klv("GPS5", "l", 20, len(points), raw))


def scenes(*samples):
    return nest("STRM", text("STNM", "Scene classification"), text("TYPE", "Ff"),
                *(klv("SCEN", "?", 8, len(s), b"".join(k.encode() + struct.pack(">f", v)
                                                         for k, v in s.items())) for s in samples))


def faces(n):
    face = klv("FACE", "?", 20, 1, struct.pack(">I4f", 1, .1, .2, .3, .4))
    return nest("STRM", text("STNM", "Faces"), text("TYPE", "Lffff"), *[face] * n)


def device(*streams, name="HERO11 Black"):
    return nest("DEVC", klv("DVID", "L", 4, 1, struct.pack(">I", 1)), text("DVNM", name), *streams)


POINTS = [(37.0, -122.0, 10.5, 1.0, 1.5, 1000), (37.001, -122.0, 11, 5.0, 6.5, 2000),
          (37.001, -122.001, 12, 3.0, 3.5, 3500)]
TELEMETRY = device(gps9(POINTS), faces(2),
                   scenes({"SNOW": .5, "WATR": .7}, {"SNOW": .1, "WATR": .9}))


def jpeg(order="<", gps=True, pad=5000):
    """A JPEG-ish file whose EXIF names a camera, and optionally a position and time."""
    def ifd(entries, at):
        body, extra = b"", b""
        data_at = at + 2 + 12 * len(entries) + 4
        for tag, fmt, count, raw in entries:
            if len(raw) <= 4:
                value = raw.ljust(4, b"\0")
            else:
                value = struct.pack(order + "I", data_at + len(extra))
                extra += raw
            body += struct.pack(order + "HHI", tag, fmt, count) + value
        return struct.pack(order + "H", len(entries)) + body + bytes(4) + extra

    def rationals(*xs):
        return struct.pack(f"{order}{2 * len(xs)}I", *(n for x in xs for n in x))

    main = [(0x0110, 2, 12, b"HERO9 Black\0")]
    if gps:
        main.append((0x8825, 4, 1, struct.pack(order + "I", 200)))
    tiff = (b"II" if order == "<" else b"MM") + struct.pack(order + "HI", 42, 8) + ifd(main, 8)
    if gps:
        tiff = tiff.ljust(200, b"\0") + ifd([
            (1, 2, 2, b"N\0"), (2, 5, 3, rationals((37, 1), (30, 1), (0, 1))),
            (3, 2, 2, b"W\0"), (4, 5, 3, rationals((122, 1), (15, 1), (36, 1))),
            (7, 5, 3, rationals((10, 1), (20, 1), (305, 10))), (0x1D, 2, 11, b"2021:02:03\0")], 200)
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + bytes(14)
    xmp = b"\xff\xe1" + struct.pack(">H", 32) + b"http://ns.adobe.com/xap/1.0/\0\0"
    app1 = b"\xff\xe1" + struct.pack(">H", len(tiff) + 8) + b"Exif\0\0" + tiff
    return b"\xff\xd8" + app0 + xmp + app1 + b"\xff\xda" + bytes(pad)


def mp4(telemetry):
    """A video file with nothing but a telemetry track."""
    def box(typ, *parts):
        raw = b"".join(parts)
        return struct.pack(">I", 8 + len(raw)) + typ + raw

    def u32(*xs):
        return struct.pack(f">{len(xs)}I", *xs)

    matrix = u32(0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
    ftyp = box(b"ftyp", b"mp41", u32(0), b"mp41")
    stbl = box(b"stbl",
               box(b"stsd", u32(0, 1), box(b"gpmd", bytes(6), b"\0\1", u32(0))),
               box(b"stts", u32(0, 1, 1, 1000)), box(b"stsc", u32(0, 1, 1, 1, 1)),
               box(b"stsz", u32(0, 0, 1, len(telemetry))), box(b"stco", u32(0, 1, len(ftyp) + 8)))
    minf = box(b"minf", box(b"gmhd", box(b"gmin", bytes(16))),
               box(b"dinf", box(b"dref", u32(0, 1), box(b"url ", u32(1)))), stbl)
    mdia = box(b"mdia", box(b"mdhd", u32(0, 0, 0, 1000, 1000, 0)),
               box(b"hdlr", u32(0), b"mhlrmeta", bytes(12), b"GoPro MET\0"), minf)
    trak = box(b"trak", box(b"tkhd", u32(15, 0, 0, 1, 0, 1000), bytes(16), matrix, bytes(8)), mdia)
    moov = box(b"moov", box(b"mvhd", u32(0, 0, 0, 1000, 1000, 0x10000), b"\1\0", bytes(10),
                            matrix, bytes(24), u32(2)), trak)
    return ftyp + box(b"mdat", telemetry) + moov
