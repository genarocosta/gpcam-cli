"""GoPro file naming and grouping.

https://community.gopro.com/t5/en/GoPro-Camera-File-Naming-Convention/ta-p/390220
"""

import os
import re
from dataclasses import dataclass, replace
from itertools import groupby

AVC, HEVC, V360, JPG = "GoProAVC", "GoProHEVC", "GoPro360", "GoProJPG"
_IDENT = {AVC: "H", HEVC: "X", V360: "S", JPG: "OPR"}


@dataclass(frozen=True)
class File:
    path: str
    codec: str
    kind: str  # "none" (group is a prefix), "basic" (group is a number) or "loop" (two letters)
    num: int
    group: object

    @property
    def dir(self):
        return os.path.dirname(self.path) or "."

    @property
    def name(self):
        return os.path.basename(self.path)

    def _order(self):
        return (self.dir, "" if self.kind == "none" else str(self.group), self.num)

    def _group_key(self):
        # Ungrouped files never share a group, even with an identical twin.
        return (self.dir, self.kind, id(self) if self.kind == "none" else self.group)

    def _ident(self, num):
        if self.kind == "none":
            return f"{self.group}{num:06d}"
        if self.kind == "basic":
            return f"{_IDENT[self.codec]}{num:02d}{self.group:04d}"
        return f"{_IDENT[self.codec]}{self.group}{num:04d}"

    def at(self, n):
        """The n'th file of this recording, assuming this is the first one."""
        if n in (0, 1):
            return self
        name = self.name.replace("GOPR", "GH01") if "GOPR" in self.path else self.name
        name = name.replace(self._ident(self.num), self._ident(n))
        return replace(self, num=n, path=os.path.join(self.dir, name))

    def next(self):
        return self.at(self.num + 1)


def parse_name(path):
    """Parse a file name into a File, or None if it isn't something GoPro makes."""
    name = os.path.basename(path).upper()

    def vid(codec, ab, num):
        if not re.fullmatch("[0-9]{4}", num):
            return None
        if re.fullmatch("[0-9]+", ab):
            return File(path, codec, "basic", int(ab), int(num))
        return File(path, codec, "loop", int(num), ab)

    for pattern, codec in (
        (r"GH(..)(.{4})\.MP4", AVC),
        (r"GX(..)(.{4})\.MP4", HEVC),
        (r"GS(..)(.{4})\.360", V360),
    ):
        if m := re.fullmatch(pattern, name):
            return vid(codec, *m.groups())
    if m := re.fullmatch(r"G(...)(.{4})\.JPG", name):
        if not re.fullmatch("[0-9]{4}", m[2]):
            return None
        return File(path, JPG, "none", int(m[2]), m[1])
    if m := re.fullmatch(r"GOPR(.{4})\.MP4", name):
        return vid(AVC, "1", m[1])
    if m := re.fullmatch(r"GP(..)(.{4})\.MP4", name):
        return vid(AVC, *m.groups())
    return File(path, JPG, "none", 0, "") if name.endswith(".JPG") else None


def parse_and_group(paths):
    """Return (unrecognized paths, list of non-empty groups of Files)."""
    parsed = [(p, parse_name(p)) for p in paths]
    good = sorted((f for _, f in parsed if f), key=File._order)
    return [p for p, f in parsed if not f], [list(g) for _, g in groupby(good, File._group_key)]


def find_files(root):
    """All files under root, skipping any directory named "proxy"."""
    found = set()
    for d, dirs, names in os.walk(root, followlinks=True):
        if os.path.basename(d).lower() == "proxy":
            dirs.clear()
            continue
        found.update(os.path.join(d, n) for n in names)
    return sorted(found)


def from_directory_full(root):
    """Map every GoPro file name under root to the whole group it belongs to."""
    _, groups = parse_and_group(find_files(root))
    return {f.name: g for g in groups for f in g}
