"""Presented-frame captures: keep the first PPM of each capture window as PNG.

RT64 writes one `<prefix>.<present>.ppm` per present while a capture window is
open (`shot`, `bookmark`, a replay mismatch). A still screen gives one file and a
moving one gives several; each PPM is about 3 MB. `convert_dir` keeps the frame
with the lowest present number of each prefix, writes `<prefix>.png` beside it
and deletes the PPMs.

Captured frames are copyrighted game output. They stay in the run folder and are
never part of an uploaded report.
"""

from __future__ import annotations

import re
import struct
import time
import zlib
from pathlib import Path

RE_PPM = re.compile(r"^(?P<prefix>.+)\.(?P<n>\d+)\.ppm$")


def _ppm_tokens(data: bytes, count: int) -> tuple[list[bytes], int]:
    out: list[bytes] = []
    i = 0
    n = len(data)
    while len(out) < count:
        while i < n and data[i:i + 1].isspace():
            i += 1
        if i < n and data[i:i + 1] == b"#":
            while i < n and data[i:i + 1] not in (b"\n", b"\r"):
                i += 1
            continue
        start = i
        while i < n and not data[i:i + 1].isspace():
            i += 1
        out.append(data[start:i])
    return out, i + 1  # one whitespace byte after maxval


def read_ppm(path: Path) -> tuple[int, int, bytes]:
    data = Path(path).read_bytes()
    toks, off = _ppm_tokens(data, 4)
    if toks[0] != b"P6":
        raise ValueError(f"{path}: not a binary PPM (P6)")
    w, h, maxval = int(toks[1]), int(toks[2]), int(toks[3])
    if maxval != 255:
        raise ValueError(f"{path}: maxval {maxval} is not supported")
    pixels = data[off:off + w * h * 3]
    if len(pixels) != w * h * 3:
        raise ValueError(f"{path}: truncated pixel data")
    return w, h, pixels


def write_png(path: Path, w: int, h: int, rgb: bytes) -> None:
    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    stride = w * 3
    raw = b"".join(b"\x00" + rgb[y * stride:(y + 1) * stride] for y in range(h))
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) \
        + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")
    Path(path).write_bytes(png)


def convert_dir(directory: Path, delete: bool = True) -> list[Path]:
    """Convert every capture window in `directory`. Returns the PNGs written."""
    groups: dict[str, list[tuple[int, Path]]] = {}
    for p in Path(directory).glob("*.ppm"):
        m = RE_PPM.match(p.name)
        if m:
            groups.setdefault(m.group("prefix"), []).append((int(m.group("n")), p))
    written: list[Path] = []
    for prefix, files in sorted(groups.items()):
        files.sort()
        first = files[0][1]
        out = first.with_name(prefix + ".png")
        try:
            w, h, rgb = read_ppm(first)
        except (OSError, ValueError):
            continue
        write_png(out, w, h, rgb)
        written.append(out)
        if delete:
            for _, p in files:
                p.unlink(missing_ok=True)
    return written


def wait_and_convert(prefix: Path, wait_s: float = 2.0) -> Path | None:
    """After `shot`: wait for the window's first PPM, let the window close, convert."""
    directory, name = prefix.parent, prefix.name
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if any(directory.glob(name + ".*.ppm")):
            break
        time.sleep(0.1)
    else:
        return None
    time.sleep(0.6)  # the capture window is 400 ms
    for p in convert_dir(directory):
        if p.name == name + ".png":
            return p
    return None
