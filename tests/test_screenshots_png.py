"""The committed PNGs cannot hide text or drift from the scanned SVG sources.

What this covers, plainly: the PNGs are raster images. A name drawn into the pixels cannot be found by
decoding bytes as text, and this file does NOT run OCR. Text in the pixels is covered through the SVG
source: the denylist test scans each SVG, a manifest (docs/images/manifest.json, written by
scripts/make_screenshots.py) records the SHA-256 of the SVG and of the PNG made from it, and these
tests fail when either file changes without the other being regenerated. So the PNG shows what the
scanned SVG shows, and what a scanner reads in the SVG is what a reader sees.

On the PNG itself the tests parse the chunks and fail on any text or EXIF metadata chunk and on any
denylist hit in a non-pixel chunk. Collects loosely (every PNG), asserts strictly, and plants bad
input to prove each check bites.
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
import zlib
from pathlib import Path

import pytest
from test_screenshots_denylist import IMAGES, scan

MANIFEST = IMAGES / "manifest.json"
SIG = bytes([0x89]) + b"PNG\r\n" + bytes([0x1A]) + b"\n"
FORBIDDEN_CHUNKS = {b"tEXt", b"iTXt", b"zTXt", b"eXIf"}
PIXEL_CHUNKS = {b"IDAT"}


def chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    """(type, payload) for each chunk; raises ValueError on a bad signature, CRC, length or tail."""
    if not data.startswith(SIG):
        raise ValueError("not a PNG")
    out, pos = [], len(SIG)
    while pos < len(data):
        if pos + 8 > len(data):
            raise ValueError("truncated chunk header")
        (length,) = struct.unpack(">I", data[pos : pos + 4])
        kind = data[pos + 4 : pos + 8]
        payload = data[pos + 8 : pos + 8 + length]
        crc = data[pos + 8 + length : pos + 12 + length]
        if len(payload) != length or len(crc) != 4:
            raise ValueError("truncated chunk")
        if struct.unpack(">I", crc)[0] != zlib.crc32(kind + payload):
            raise ValueError(f"bad CRC in {kind!r}")
        out.append((kind, payload))
        pos += 12 + length
        if kind == b"IEND":
            break
    if not out or out[-1][0] != b"IEND":
        raise ValueError("no IEND")
    if pos != len(data):
        raise ValueError("bytes after IEND")
    return out


def png_problems(data: bytes) -> list[str]:
    try:
        parsed = chunks(data)
    except ValueError as exc:
        return [f"unparseable: {exc}"]
    bad = []
    for kind, payload in parsed:
        if kind in FORBIDDEN_CHUNKS:
            bad.append(f"metadata chunk {kind.decode()}")
        elif kind not in PIXEL_CHUNKS:
            hits = scan(kind + payload)
            if hits:
                bad.append(f"{kind.decode()}: {hits}")
    return bad


def png_size(data: bytes) -> tuple[int, int]:
    first = chunks(data)[0]
    assert first[0] == b"IHDR"
    return struct.unpack(">II", first[1][:8])


def svg_viewport(svg: bytes) -> tuple[int, int]:
    """The size the PNG is rendered at: the viewBox, truncated, plus one (as make_screenshots.to_png)."""
    m = re.search(rb'viewBox="0 0 ([0-9.]+) ([0-9.]+)"', svg)
    assert m, "svg has no viewBox"
    return int(float(m.group(1))) + 1, int(float(m.group(2))) + 1


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pngs() -> list[Path]:
    return sorted(IMAGES.glob("*.png"))


def test_something_is_collected():
    assert {p.stem for p in pngs()} >= {"table", "line", "tui"}


@pytest.mark.parametrize("path", pngs(), ids=lambda p: p.name)
def test_png_has_no_metadata_or_name_in_non_pixel_chunks(path):
    assert png_problems(path.read_bytes()) == []


def _png(extra: list[tuple[bytes, bytes]], tail: bytes = b"") -> bytes:
    def chunk(kind: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    body = chunk(b"IHDR", ihdr) + b"".join(chunk(k, p) for k, p in extra)
    body += chunk(b"IDAT", zlib.compress(bytes(4))) + chunk(b"IEND", b"")
    return SIG + body + tail


def test_png_check_bites_on_planted_input():
    assert png_problems(_png([])) == []
    for kind in sorted(FORBIDDEN_CHUNKS):
        assert png_problems(_png([(kind, b"Comment" + bytes(1) + b"hello")])), kind
    assert png_problems(_png([(b"tIME", b"/home/someone/project")]))
    assert png_problems(_png([(b"zzzz", b"mail me at user@example.com")]))
    assert png_problems(_png([], tail=b"junk"))
    assert png_problems(b"not a png")
    corrupt = bytearray(_png([]))
    corrupt[20] ^= 0xFF
    assert png_problems(bytes(corrupt))


def manifest() -> dict:
    assert MANIFEST.is_file(), "run scripts/make_screenshots.py --png to write docs/images/manifest.json"
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert isinstance(data, dict) and data
    return data


def test_manifest_lists_every_png():
    assert set(manifest()) == {p.stem for p in pngs()}


@pytest.mark.parametrize("path", pngs(), ids=lambda p: p.name)
def test_png_matches_its_scanned_svg(path):
    entry = manifest()[path.stem]
    svg = path.with_suffix(".svg")
    assert svg.is_file(), f"{svg.name} (the scanned source) is missing"
    assert entry["svg_sha256"] == sha(svg), f"{svg.name} changed; regenerate with --png"
    assert entry["png_sha256"] == sha(path), f"{path.name} changed; regenerate with --png"
    assert png_size(path.read_bytes()) == svg_viewport(svg.read_bytes())
    assert [entry["width"], entry["height"]] == list(svg_viewport(svg.read_bytes()))


def test_drift_checks_bite():
    """The comparisons tell a wrong-size PNG and an edited SVG from the originals (planted data)."""
    svg = b'<svg viewBox="0 0 100.5 40">x fafo x</svg>'
    assert svg_viewport(svg) == (101, 41)
    assert png_size(_png([])) == (1, 1) != svg_viewport(svg)
    edited = svg.replace(b"fafo", b"fafx")
    assert hashlib.sha256(edited).hexdigest() != hashlib.sha256(svg).hexdigest()
