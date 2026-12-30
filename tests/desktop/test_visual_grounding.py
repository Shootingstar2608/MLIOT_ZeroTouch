import base64
import struct
import zlib

import pytest

from team_agent.contracts import ImageInput
from team_agent.desktop.visual_grounding import annotate_screen, decode_png, encode_png, zoom_region


def _chunk(ctype: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _make_png(width: int, height: int, *, color_type: int = 2, filter_types: list[int] | None = None) -> tuple[bytes, list[bytearray]]:
    bpp = 1 if color_type == 0 else (3 if color_type == 2 else 4)
    stride = width * bpp
    rgb_rows: list[bytearray] = []
    raw_scanlines = bytearray()
    prev = bytearray(stride)
    for y in range(height):
        cur = bytearray(stride)
        rgb = bytearray(width * 3)
        for x in range(width):
            if color_type == 0:
                v = (x * 7 + y * 13) & 0xFF
                cur[x] = v
                rgb[x * 3:x * 3 + 3] = bytes((v, v, v))
            else:
                r = (x * 5 + y * 3) & 0xFF
                g = (x * 11 + y * 7) & 0xFF
                b = (x * 17 + y * 13) & 0xFF
                if color_type == 2:
                    cur[x * 3:x * 3 + 3] = bytes((r, g, b))
                else:
                    cur[x * 4:x * 4 + 4] = bytes((r, g, b, 255))
                rgb[x * 3:x * 3 + 3] = bytes((r, g, b))
        rgb_rows.append(rgb)
        ft = filter_types[y % len(filter_types)] if filter_types else 0
        raw_scanlines.append(ft)
        for i in range(stride):
            a = cur[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if ft == 0:
                val = cur[i]
            elif ft == 1:
                val = (cur[i] - a) & 0xFF
            elif ft == 2:
                val = (cur[i] - b) & 0xFF
            elif ft == 3:
                val = (cur[i] - ((a + b) >> 1)) & 0xFF
            elif ft == 4:
                val = (cur[i] - _paeth(a, b, c)) & 0xFF
            else:
                raise ValueError(ft)
            raw_scanlines.append(val)
        prev = cur
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw_scanlines)) + _chunk(b"IEND", b"")
    return png, rgb_rows


@pytest.mark.parametrize("color_type", [0, 2, 6])
def test_decode_png_all_supported_color_types_and_filters(color_type):
    png, expected_rows = _make_png(24, 15, color_type=color_type, filter_types=[0, 1, 2, 3, 4])
    decoded = decode_png(png)
    assert decoded is not None
    w, h, rows = decoded
    assert (w, h) == (24, 15)
    assert rows == expected_rows

    reencoded = encode_png(w, h, rows)
    redecoded = decode_png(reencoded)
    assert redecoded == (w, h, expected_rows)


def test_annotate_screen_passes_through_non_png_and_draws_grid_and_crosshair():
    fake = ImageInput("image/png", base64.b64encode(b"not-a-png").decode(), 100, 100)
    assert annotate_screen(fake, last_click=(50, 50)) is fake

    rows = [bytearray(b"\xff\xff\xff" * 320) for _ in range(240)]
    raw_b64 = base64.b64encode(encode_png(320, 240, rows)).decode("ascii")
    img = ImageInput("image/png", raw_b64, 320, 240)

    annotated = annotate_screen(img, last_click=(160, 120), step=100)
    assert annotated.width == 320 and annotated.height == 240
    assert annotated.data_base64 != raw_b64

    dec = decode_png(base64.b64decode(annotated.data_base64))
    assert dec is not None
    _, _, out = dec
    # Grid line at x=100 should be tinted blue-ish away from white
    gx_r, gx_g, gx_b = out[120][100 * 3:100 * 3 + 3]
    assert gx_r < 200 and gx_b > gx_r
    # Red crosshair arm at (160 - 12, 120) should be bright red
    cr, cg, cb = out[120][(160 - 12) * 3:(160 - 12) * 3 + 3]
    assert cr > 200 and cg < 60 and cb < 60
    # Center pixel (160, 120) remains open/visible (white)
    assert tuple(out[120][160 * 3:160 * 3 + 3]) == (255, 255, 255)


def test_zoom_region_upscale_grid_step_clamping_and_crosshair():
    rows = [bytearray(b"\xee\xee\xee" * 800) for _ in range(600)]
    raw_b64 = base64.b64encode(encode_png(800, 600, rows)).decode("ascii")
    img = ImageInput("image/png", raw_b64, 800, 600)

    # Compact reversed bounds -> normalized, 2x upscale, fine 25px grid
    zoomed, meta = zoom_region(img, x1=260, y1=180, x2=140, y2=80, last_click=(200, 130))
    assert meta == {
        "crop": [140, 80, 260, 180],
        "scale": 2,
        "grid_step": 25,
        "screen_width": 800,
        "screen_height": 600,
    }
    assert zoomed.width == 240 and zoomed.height == 200
    _, _, zrows = decode_png(base64.b64decode(zoomed.data_base64))
    # Crosshair at ((200-140)*2, (130-80)*2) = (120, 100)
    cr, cg, cb = zrows[100][(120 - 10) * 3:(120 - 10) * 3 + 3]
    assert cr > 200 and cg < 60 and cb < 60

    # Large crop -> 1x scale, 50px grid, clamped to bounds
    large, lmeta = zoom_region(img, x1=-10, y1=-10, x2=700, y2=500)
    assert lmeta["crop"] == [0, 0, 700, 500]
    assert lmeta["scale"] == 1 and lmeta["grid_step"] == 50
    assert large.width == 700 and large.height == 500

    # Tiny crop expands to minimum 40x40
    tiny, tmeta = zoom_region(img, x1=100, y1=100, x2=105, y2=105)
    x1, y1, x2, y2 = tmeta["crop"]
    assert (x2 - x1) == 40 and (y2 - y1) == 40
    assert tiny.width == 80 and tiny.height == 80


def test_normalized_1000_grid_and_zoom_region():
    rows = [bytearray(b"\xee\xee\xee" * 1000) for _ in range(500)]
    raw_b64 = base64.b64encode(encode_png(1000, 500, rows)).decode("ascii")
    img = ImageInput("image/png", raw_b64, 1000, 500)

    annotated = annotate_screen(img, last_click=(150, 154), coord_space=1000, click_label="(150,308)")
    assert annotated.width == 1000 and annotated.height == 500
    _, _, arows = decode_png(base64.b64decode(annotated.data_base64))
    # Grid line at nx=200 -> px=200
    gx_r, gx_g, gx_b = arows[250][200 * 3:200 * 3 + 3]
    assert gx_r < 200 and gx_b > gx_r
    # Crosshair at pixel (150, 154)
    cr, cg, cb = arows[154][(150 - 10) * 3:(150 - 10) * 3 + 3]
    assert cr > 200 and cg < 60 and cb < 60

    zoomed, meta = zoom_region(img, x1=100, y1=200, x2=300, y2=400,
                               last_click=(150, 154), coord_space=1000, click_label="(150,308)")
    assert meta["coord_space"] == "0..1000"
    assert meta["crop"] == [100, 200, 300, 400]
    assert meta["pixel_crop"] == [100, 100, 300, 200]
    assert meta["grid_step"] == 25 and meta["scale"] == 2
    assert zoomed.width == 400 and zoomed.height == 200
