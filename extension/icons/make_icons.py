#!/usr/bin/env python3
"""
Generate the VideoNotes AI extension icons (16 / 48 / 128 px) with the
standard library only -- no Pillow, no external image tooling.

A rounded square carrying the app's indigo -> purple accent ramp
(#6366f1 -> #a855f7) with a white play glyph, rendered 4x supersampled
and box-filtered down so the small sizes stay clean.

    python3 make_icons.py
"""

import struct
import zlib
from pathlib import Path

# ─── Palette (identical to frontend/index.css tokens) ───────────────
INDIGO = (99, 102, 241)    # #6366f1  --blob-1
PURPLE = (168, 85, 247)    # #a855f7  accent ramp end
GLYPH = (255, 255, 255)

SIZES = (16, 48, 128)
SS = 4                      # supersample factor


# ─── Geometry ──────────────────────────────────────────────────────
def _in_rounded_square(x: float, y: float, n: float, margin: float, radius: float) -> bool:
    """Point-in-rounded-square test in supersampled space."""
    lo = margin
    hi = n - margin
    if x < lo or x > hi or y < lo or y > hi:
        return False
    cx = min(max(x, lo + radius), hi - radius)
    cy = min(max(y, lo + radius), hi - radius)
    dx = x - cx
    dy = y - cy
    return (dx * dx + dy * dy) <= (radius * radius)


def _in_triangle(px, py, ax, ay, bx, by, cx, cy) -> bool:
    """Barycentric sign test for the play glyph."""
    d1 = (px - bx) * (ay - by) - (ax - bx) * (py - by)
    d2 = (px - cx) * (by - cy) - (bx - cx) * (py - cy)
    d3 = (px - ax) * (cy - ay) - (cx - ax) * (py - ay)
    has_neg = (d1 < 0) or (d2 < 0) or (d3 < 0)
    has_pos = (d1 > 0) or (d2 > 0) or (d3 > 0)
    return not (has_neg and has_pos)


def _lerp(a, b, t):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


# ─── Rasteriser ────────────────────────────────────────────────────
def render(size: int) -> bytes:
    """Return raw RGBA scanlines (no PNG framing) for one icon size."""
    n = size * SS
    margin = n * 0.035
    radius = n * 0.235

    # Play triangle, nudged right for optical centring.
    cx, cy = n / 2.0 + n * 0.022, n / 2.0
    ax, ay = cx + n * 0.245, cy                 # apex
    bx, by = cx - n * 0.175, cy - n * 0.245     # top-left
    tx, ty = cx - n * 0.175, cy + n * 0.245     # bottom-left

    rows = []
    inv = 1.0 / (SS * SS)
    for oy in range(size):
        row = bytearray()
        for ox in range(size):
            r_acc = g_acc = b_acc = a_acc = 0
            for sy in range(SS):
                py = oy * SS + sy + 0.5
                for sx in range(SS):
                    px = ox * SS + sx + 0.5
                    if not _in_rounded_square(px, py, n, margin, radius):
                        continue
                    if _in_triangle(px, py, ax, ay, bx, by, tx, ty):
                        r, g, b = GLYPH
                    else:
                        t = (px + py) / (2.0 * n)
                        r, g, b = _lerp(INDIGO, PURPLE, t)
                    # accumulate premultiplied so edges do not fringe
                    r_acc += r
                    g_acc += g
                    b_acc += b
                    a_acc += 255
            if a_acc == 0:
                row += b"\x00\x00\x00\x00"
                continue
            alpha = int(round(a_acc * inv))
            covered = a_acc / 255.0
            row += bytes((
                int(round(r_acc / covered)),
                int(round(g_acc / covered)),
                int(round(b_acc / covered)),
                alpha,
            ))
        rows.append(bytes(row))
    return b"".join(b"\x00" + r for r in rows)   # filter type 0 per scanline


# ─── PNG writer ────────────────────────────────────────────────────
def _chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def write_png(path: Path, size: int, raw: bytes) -> None:
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)  # 8-bit RGBA
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, 9))
        + _chunk(b"IEND", b"")
    )
    path.write_bytes(png)


def main() -> None:
    out_dir = Path(__file__).resolve().parent
    for size in SIZES:
        target = out_dir / "icon{}.png".format(size)
        write_png(target, size, render(size))
        print("wrote {} ({} bytes)".format(target.name, target.stat().st_size))


if __name__ == "__main__":
    main()
