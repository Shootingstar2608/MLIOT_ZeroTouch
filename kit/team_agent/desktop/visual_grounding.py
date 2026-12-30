"""Pure-stdlib PNG visual grounding: coordinate grid, click crosshair, and zoom crop."""
from __future__ import annotations

import base64
import struct
from typing import Any
import zlib

from ..contracts import ImageInput

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_GRID_COLOR = (0, 140, 210)
_GRID_LABEL_BG = (20, 24, 36)
_GRID_LABEL_FG = (255, 247, 214)
_CLICK_COLOR = (235, 30, 30)
_CLICK_PILL_BG = (210, 32, 32)
_CLICK_PILL_FG = (255, 255, 255)

# 5x7 crisp bitmap font glyphs (rows of 5 bits, MSB left)
_GLYPHS: dict[str, tuple[str, ...]] = {
    "0": (".###.", "#...#", "#..##", "#.#.#", "##..#", "#...#", ".###."),
    "1": ("..#..", ".##..", "..#..", "..#..", "..#..", "..#..", ".###."),
    "2": (".###.", "#...#", "....#", "..##.", ".#...", "#....", "#####"),
    "3": (".###.", "#...#", "....#", "..##.", "....#", "#...#", ".###."),
    "4": ("...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."),
    "5": ("#####", "#....", "####.", "....#", "....#", "#...#", ".###."),
    "6": (".###.", "#....", "####.", "#...#", "#...#", "#...#", ".###."),
    "7": ("#####", "....#", "...#.", "..#..", ".#...", ".#...", ".#..."),
    "8": (".###.", "#...#", "#...#", ".###.", "#...#", "#...#", ".###."),
    "9": (".###.", "#...#", "#...#", ".####", "....#", "...#.", ".##.."),
    ",": (".....", ".....", ".....", ".....", "..#..", "..#..", ".#..."),
    "(": ("...#.", "..#..", ".#...", ".#...", ".#...", "..#..", "...#."),
    ")": (".#...", "..#..", "...#.", "...#.", "...#.", "..#..", ".#..."),
    "-": (".....", ".....", ".....", "#####", ".....", ".....", "....."),
}

DecodedPNG = tuple[int, int, list[bytearray]]


def decode_png(raw: bytes) -> DecodedPNG | None:
    """Decode an 8-bit non-interlaced PNG (color types 0, 2, 6) into RGB rows.

    Returns None for invalid, unsupported, or non-PNG byte sequences so callers
    can safely pass through fake/mock payloads unchanged.
    """
    if not raw or not raw.startswith(_PNG_SIGNATURE):
        return None
    pos = 8
    total_len = len(raw)
    width = height = bit_depth = color_type = compression = filter_method = interlace = -1
    idat_parts: list[bytes] = []
    saw_ihdr = False
    while pos + 8 <= total_len:
        length, chunk_type = struct.unpack_from(">I4s", raw, pos)
        pos += 8
        if pos + length + 4 > total_len:
            return None
        data = raw[pos:pos + length]
        pos += length + 4  # skip CRC
        if chunk_type == b"IHDR":
            if length != 13:
                return None
            width, height, bit_depth, color_type, compression, filter_method, interlace = struct.unpack(
                ">IIBBBBB", data
            )
            saw_ihdr = True
        elif chunk_type == b"IDAT":
            idat_parts.append(data)
        elif chunk_type == b"IEND":
            break

    if (not saw_ihdr or width <= 0 or height <= 0 or bit_depth != 8
            or compression != 0 or filter_method != 0 or interlace != 0
            or color_type not in (0, 2, 6) or not idat_parts):
        return None

    bpp = 1 if color_type == 0 else (3 if color_type == 2 else 4)
    stride = width * bpp
    try:
        inflated = zlib.decompress(b"".join(idat_parts))
    except zlib.error:
        return None
    expected = height * (stride + 1)
    if len(inflated) < expected:
        return None

    mv = memoryview(inflated)
    prev = bytearray(stride)
    rows: list[bytearray] = []
    offset = 0
    rgb_len = width * 3

    for _ in range(height):
        ftype = mv[offset]
        offset += 1
        scan = mv[offset:offset + stride]
        offset += stride

        if ftype == 0:
            cur = bytearray(scan)
        elif ftype == 1:
            cur = bytearray(scan)
            for i in range(bpp, stride):
                cur[i] = (cur[i] + cur[i - bpp]) & 0xFF
        elif ftype == 2:
            cur = bytearray(stride)
            for i in range(stride):
                cur[i] = (scan[i] + prev[i]) & 0xFF
        elif ftype == 3:
            cur = bytearray(stride)
            for i in range(bpp):
                cur[i] = (scan[i] + (prev[i] >> 1)) & 0xFF
            for i in range(bpp, stride):
                cur[i] = (scan[i] + ((cur[i - bpp] + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            cur = bytearray(stride)
            for i in range(bpp):
                cur[i] = (scan[i] + prev[i]) & 0xFF
            for i in range(bpp, stride):
                a = cur[i - bpp]
                b = prev[i]
                c = prev[i - bpp]
                p = a + b - c
                pa = p - a if p >= a else a - p
                pb = p - b if p >= b else b - p
                pc = p - c if p >= c else c - p
                if pa <= pb and pa <= pc:
                    pr = a
                elif pb <= pc:
                    pr = b
                else:
                    pr = c
                cur[i] = (scan[i] + pr) & 0xFF
        else:
            return None

        prev = cur
        if color_type == 2:
            rows.append(cur)
        elif color_type == 6:
            rgb = bytearray(rgb_len)
            rgb[0::3] = cur[0::4]
            rgb[1::3] = cur[1::4]
            rgb[2::3] = cur[2::4]
            rows.append(rgb)
        else:  # color_type == 0 (grayscale)
            rgb = bytearray(rgb_len)
            rgb[0::3] = cur
            rgb[1::3] = cur
            rgb[2::3] = cur
            rows.append(rgb)

    return width, height, rows


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def encode_png(width: int, height: int, rows: list[bytearray]) -> bytes:
    """Encode RGB rows (length width * 3 each) into a valid 8-bit PNG using filter 0."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_parts = bytearray(height * (width * 3 + 1))
    stride = width * 3 + 1
    for y, row in enumerate(rows):
        base = y * stride
        raw_parts[base] = 0
        raw_parts[base + 1:base + stride] = row
    compressed = zlib.compress(raw_parts, level=1)
    return _PNG_SIGNATURE + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", compressed) + _png_chunk(b"IEND", b"")


def _clone_rows(rows: list[bytearray]) -> list[bytearray]:
    return [bytearray(row) for row in rows]


def _blend_hline(rows: list[bytearray], width: int, y: int, x0: int, x1: int,
                 color: tuple[int, int, int]) -> None:
    row = rows[y]
    cr, cg, cb = color
    cr_w = cr * 35
    cg_w = cg * 35
    cb_w = cb * 35
    start = max(0, x0)
    end = min(width, x1)
    for x in range(start, end):
        i = x * 3
        row[i] = (row[i] * 65 + cr_w) // 100
        row[i + 1] = (row[i + 1] * 65 + cg_w) // 100
        row[i + 2] = (row[i + 2] * 65 + cb_w) // 100


def _blend_vline(rows: list[bytearray], height: int, x: int, y0: int, y1: int,
                 color: tuple[int, int, int]) -> None:
    cr, cg, cb = color
    cr_w = cr * 35
    cg_w = cg * 35
    cb_w = cb * 35
    i = x * 3
    start = max(0, y0)
    end = min(height, y1)
    for y in range(start, end):
        row = rows[y]
        row[i] = (row[i] * 65 + cr_w) // 100
        row[i + 1] = (row[i + 1] * 65 + cg_w) // 100
        row[i + 2] = (row[i + 2] * 65 + cb_w) // 100


def _fill_rect(rows: list[bytearray], width: int, height: int,
               x0: int, y0: int, x1: int, y1: int,
               color: tuple[int, int, int]) -> None:
    sx = max(0, x0)
    ex = min(width, x1)
    sy = max(0, y0)
    ey = min(height, y1)
    if sx >= ex or sy >= ey:
        return
    span = bytes(color) * (ex - sx)
    si = sx * 3
    ei = ex * 3
    for y in range(sy, ey):
        rows[y][si:ei] = span


def _draw_pill_text(rows: list[bytearray], width: int, height: int,
                    x: int, y: int, text: str, *,
                    bg: tuple[int, int, int] = _GRID_LABEL_BG,
                    fg: tuple[int, int, int] = _GRID_LABEL_FG,
                    scale: int = 2) -> None:
    filtered = [ch for ch in text if ch in _GLYPHS]
    if not filtered:
        return
    pad = 2
    char_w = 5 * scale
    char_h = 7 * scale
    gap = scale
    box_w = len(filtered) * char_w + (len(filtered) - 1) * gap + pad * 2
    box_h = char_h + pad * 2

    # Clamp box inside image bounds
    if x + box_w > width:
        x = max(0, width - box_w)
    if y + box_h > height:
        y = max(0, height - box_h)
    x = max(0, x)
    y = max(0, y)

    _fill_rect(rows, width, height, x, y, x + box_w, y + box_h, bg)
    fg_bytes = bytes(fg) * scale
    cx = x + pad
    cy = y + pad
    for ch in filtered:
        glyph = _GLYPHS[ch]
        for gy, pattern in enumerate(glyph):
            py0 = cy + gy * scale
            for gx, bit in enumerate(pattern):
                if bit == "#":
                    px0 = cx + gx * scale
                    if 0 <= px0 and px0 + scale <= width:
                        si = px0 * 3
                        ei = si + scale * 3
                        for dy in range(scale):
                            py = py0 + dy
                            if 0 <= py < height:
                                rows[py][si:ei] = fg_bytes
        cx += char_w + gap


def _draw_click_marker(rows: list[bytearray], width: int, height: int,
                       cx: int, cy: int, label_text: str) -> None:
    if not (0 <= cx < width and 0 <= cy < height):
        return
    arm = 18
    gap = 6
    # 3px thick crosshair arms with open center ring
    _fill_rect(rows, width, height, cx - arm, cy - 1, cx - gap + 1, cy + 2, _CLICK_COLOR)
    _fill_rect(rows, width, height, cx + gap, cy - 1, cx + arm + 1, cy + 2, _CLICK_COLOR)
    _fill_rect(rows, width, height, cx - 1, cy - arm, cx + 2, cy - gap + 1, _CLICK_COLOR)
    _fill_rect(rows, width, height, cx - 1, cy + gap, cx + 2, cy + arm + 1, _CLICK_COLOR)

    # Open square/ring around exact pixel (radius 6, 2px border)
    r = 6
    _fill_rect(rows, width, height, cx - r, cy - r, cx + r + 1, cy - r + 2, _CLICK_COLOR)
    _fill_rect(rows, width, height, cx - r, cy + r - 1, cx + r + 1, cy + r + 1, _CLICK_COLOR)
    _fill_rect(rows, width, height, cx - r, cy - r, cx - r + 2, cy + r + 1, _CLICK_COLOR)
    _fill_rect(rows, width, height, cx + r - 1, cy - r, cx + r + 1, cy + r + 1, _CLICK_COLOR)

    # Compact red pill label offset near crosshair
    pill_w = len(label_text) * 12 + 4
    pill_h = 18
    lx = cx + 12 if cx + 12 + pill_w <= width else max(0, cx - 12 - pill_w)
    ly = cy - pill_h - 10 if cy - pill_h - 10 >= 0 else min(height - pill_h, cy + 12)
    _draw_pill_text(rows, width, height, lx, ly, label_text,
                    bg=_CLICK_PILL_BG, fg=_CLICK_PILL_FG, scale=2)


def _draw_grid(rows: list[bytearray], width: int, height: int, *,
               x_origin: int = 0, y_origin: int = 0,
               step: int = 100, scale: int = 1,
               draw_both_edges: bool = True) -> None:
    minor = step // 2
    if minor >= 10:
        first_mx = ((x_origin + minor - 1) // minor) * minor
        mx = first_mx
        while True:
            px = (mx - x_origin) * scale
            if px >= width:
                break
            if px >= 0 and mx % step != 0:
                _blend_vline(rows, height, px, 0, 8, _GRID_COLOR)
                _blend_vline(rows, height, px, max(0, height - 8), height, _GRID_COLOR)
            mx += minor
        first_my = ((y_origin + minor - 1) // minor) * minor
        my = first_my
        while True:
            py = (my - y_origin) * scale
            if py >= height:
                break
            if py >= 0 and my % step != 0:
                _blend_hline(rows, width, py, 0, 8, _GRID_COLOR)
                _blend_hline(rows, width, py, max(0, width - 8), width, _GRID_COLOR)
            my += minor

    # Vertical grid lines + X labels (avoid corner overlap with Y labels)
    first_x = ((x_origin + step - 1) // step) * step
    gx = first_x
    while True:
        px = (gx - x_origin) * scale
        if px >= width:
            break
        if px >= 0:
            _blend_vline(rows, height, px, 0, height, _GRID_COLOR)
            if (gx > 0 or x_origin == 0) and 48 <= px <= width - 48:
                label = str(gx)
                lw = len(label) * 12 + 4
                lx = max(0, min(width - lw, px - lw // 2))
                _draw_pill_text(rows, width, height, lx, 2, label)
                if draw_both_edges and height >= 120:
                    _draw_pill_text(rows, width, height, lx, height - 20, label)
        gx += step

    # Horizontal grid lines + Y labels (avoid corner overlap with X labels)
    first_y = ((y_origin + step - 1) // step) * step
    gy = first_y
    while True:
        py = (gy - y_origin) * scale
        if py >= height:
            break
        if py >= 0:
            _blend_hline(rows, width, py, 0, width, _GRID_COLOR)
            if (gy > 0 or y_origin == 0) and 22 <= py <= height - 22:
                label = str(gy)
                lw = len(label) * 12 + 4
                ly = max(0, min(height - 18, py - 9))
                _draw_pill_text(rows, width, height, 2, ly, label)
                if draw_both_edges and width >= 200:
                    _draw_pill_text(rows, width, height, width - lw - 2, ly, label)
        gy += step


def _draw_normalized_grid(rows: list[bytearray], out_w: int, out_h: int, *,
                          full_w: int, full_h: int,
                          px1: int = 0, py1: int = 0,
                          nx1: int = 0, ny1: int = 0,
                          nx2: int = 1000, ny2: int = 1000,
                          step: int = 100, scale: int = 1,
                          draw_both_edges: bool = True) -> None:
    """Draw a 0..1000 normalized coordinate grid mapped to exact pixel positions."""
    minor = step // 2
    if minor >= 10:
        mx = ((nx1 + minor - 1) // minor) * minor
        while mx <= nx2:
            if mx % step != 0:
                px = round((mx * full_w / 1000 - px1) * scale)
                if 0 <= px < out_w:
                    _blend_vline(rows, out_h, px, 0, 8, _GRID_COLOR)
                    _blend_vline(rows, out_h, px, max(0, out_h - 8), out_h, _GRID_COLOR)
            mx += minor
        my = ((ny1 + minor - 1) // minor) * minor
        while my <= ny2:
            if my % step != 0:
                py = round((my * full_h / 1000 - py1) * scale)
                if 0 <= py < out_h:
                    _blend_hline(rows, out_w, py, 0, 8, _GRID_COLOR)
                    _blend_hline(rows, out_w, py, max(0, out_w - 8), out_w, _GRID_COLOR)
            my += minor

    gx = ((nx1 + step - 1) // step) * step
    while gx <= nx2:
        px = round((gx * full_w / 1000 - px1) * scale)
        if 0 <= px < out_w:
            _blend_vline(rows, out_h, px, 0, out_h, _GRID_COLOR)
            if 0 < gx < 1000 and 48 <= px <= out_w - 48:
                label = str(gx)
                lw = len(label) * 12 + 4
                lx = max(0, min(out_w - lw, px - lw // 2))
                _draw_pill_text(rows, out_w, out_h, lx, 2, label)
                if draw_both_edges and out_h >= 120:
                    _draw_pill_text(rows, out_w, out_h, lx, out_h - 20, label)
        gx += step

    gy = ((ny1 + step - 1) // step) * step
    while gy <= ny2:
        py = round((gy * full_h / 1000 - py1) * scale)
        if 0 <= py < out_h:
            _blend_hline(rows, out_w, py, 0, out_w, _GRID_COLOR)
            if 0 < gy < 1000 and 22 <= py <= out_h - 22:
                label = str(gy)
                lw = len(label) * 12 + 4
                ly = max(0, min(out_h - 18, py - 9))
                _draw_pill_text(rows, out_w, out_h, 2, ly, label)
                if draw_both_edges and out_w >= 200:
                    _draw_pill_text(rows, out_w, out_h, out_w - lw - 2, ly, label)
        gy += step


def annotate_screen(image: ImageInput, *,
                    last_click: tuple[int, int] | None = None,
                    step: int = 100,
                    coord_space: int | None = None,
                    click_label: str | None = None) -> ImageInput:
    """Overlay a subtle coordinate grid and optional last-click crosshair on a PNG."""
    try:
        raw = base64.b64decode(image.data_base64)
    except Exception:
        return image
    decoded = decode_png(raw)
    if decoded is None:
        return image
    width, height, src_rows = decoded
    rows = _clone_rows(src_rows)
    if coord_space == 1000:
        _draw_normalized_grid(
            rows, width, height,
            full_w=width, full_h=height,
            px1=0, py1=0, nx1=0, ny1=0, nx2=1000, ny2=1000,
            step=step, scale=1, draw_both_edges=True,
        )
    else:
        _draw_grid(rows, width, height, x_origin=0, y_origin=0, step=step, scale=1, draw_both_edges=True)
    if last_click is not None:
        cx, cy = last_click
        _draw_click_marker(rows, width, height, cx, cy, click_label or f"({cx},{cy})")
    encoded = encode_png(width, height, rows)
    return ImageInput(
        mime_type="image/png",
        data_base64=base64.b64encode(encoded).decode("ascii"),
        width=width,
        height=height,
    )


def zoom_region(image: ImageInput, *,
                x1: int, y1: int, x2: int, y2: int,
                last_click: tuple[int, int] | None = None,
                decoded: DecodedPNG | None = None,
                coord_space: int | None = None,
                click_label: str | None = None) -> tuple[ImageInput, dict[str, Any]]:
    """Crop a screen region, upscale 2x when compact, and draw a fine coordinate grid."""
    if decoded is None:
        try:
            raw = base64.b64decode(image.data_base64)
        except Exception as exc:
            raise ValueError("Screen image is not a valid PNG for zooming.") from exc
        decoded = decode_png(raw)
    if decoded is None:
        raise ValueError("Screen image is not a valid PNG for zooming.")
    width, height, src_rows = decoded

    if coord_space == 1000:
        nx1, nx2 = (x1, x2) if x1 <= x2 else (x2, x1)
        ny1, ny2 = (y1, y2) if y1 <= y2 else (y2, y1)
        nx1 = max(0, min(1000, nx1))
        nx2 = max(0, min(1000, nx2))
        ny1 = max(0, min(1000, ny1))
        ny2 = max(0, min(1000, ny2))
        min_norm = 40
        if nx2 - nx1 < min_norm:
            center = (nx1 + nx2) // 2
            nx1 = max(0, min(1000 - min_norm, center - min_norm // 2))
            nx2 = min(1000, nx1 + min_norm)
        if ny2 - ny1 < min_norm:
            center = (ny1 + ny2) // 2
            ny1 = max(0, min(1000 - min_norm, center - min_norm // 2))
            ny2 = min(1000, ny1 + min_norm)
        lx1 = max(0, min(width, round(nx1 * width / 1000)))
        lx2 = max(0, min(width, round(nx2 * width / 1000)))
        ly1 = max(0, min(height, round(ny1 * height / 1000)))
        ly2 = max(0, min(height, round(ny2 * height / 1000)))
    else:
        nx1 = nx2 = ny1 = ny2 = 0
        lx1, lx2 = (x1, x2) if x1 <= x2 else (x2, x1)
        ly1, ly2 = (y1, y2) if y1 <= y2 else (y2, y1)
        lx1 = max(0, min(width, lx1))
        lx2 = max(0, min(width, lx2))
        ly1 = max(0, min(height, ly1))
        ly2 = max(0, min(height, ly2))

    min_size = 40
    if lx2 - lx1 < min_size:
        center = (lx1 + lx2) // 2
        half = min_size // 2
        lx1 = max(0, min(width - min(width, min_size), center - half))
        lx2 = min(width, lx1 + min_size)
    if ly2 - ly1 < min_size:
        center = (ly1 + ly2) // 2
        half = min_size // 2
        ly1 = max(0, min(height - min(height, min_size), center - half))
        ly2 = min(height, ly1 + min_size)

    crop_w = lx2 - lx1
    crop_h = ly2 - ly1
    if crop_w <= 0 or crop_h <= 0:
        raise ValueError("Zoom region is empty after clamping to screen bounds.")

    scale = 2 if crop_w <= 640 and crop_h <= 400 else 1
    out_w = crop_w * scale
    out_h = crop_h * scale
    si = lx1 * 3
    ei = lx2 * 3

    out_rows: list[bytearray] = []
    if scale == 1:
        for y in range(ly1, ly2):
            out_rows.append(bytearray(src_rows[y][si:ei]))
    else:
        for y in range(ly1, ly2):
            src = src_rows[y]
            dst = bytearray(out_w * 3)
            di = 0
            for xi in range(si, ei, 3):
                r = src[xi]
                g = src[xi + 1]
                b = src[xi + 2]
                dst[di] = r
                dst[di + 1] = g
                dst[di + 2] = b
                dst[di + 3] = r
                dst[di + 4] = g
                dst[di + 5] = b
                di += 6
            out_rows.append(dst)
            out_rows.append(bytearray(dst))

    if coord_space == 1000:
        grid_step = 25 if (nx2 - nx1) <= 300 and (ny2 - ny1) <= 250 else 50
        _draw_normalized_grid(
            out_rows, out_w, out_h,
            full_w=width, full_h=height,
            px1=lx1, py1=ly1,
            nx1=nx1, ny1=ny1, nx2=nx2, ny2=ny2,
            step=grid_step, scale=scale,
            draw_both_edges=(out_w >= 260 and out_h >= 160),
        )
    else:
        grid_step = 25 if crop_w <= 300 and crop_h <= 250 else 50
        _draw_grid(
            out_rows, out_w, out_h,
            x_origin=lx1, y_origin=ly1,
            step=grid_step, scale=scale,
            draw_both_edges=(out_w >= 260 and out_h >= 160),
        )

    if last_click is not None:
        cx, cy = last_click
        if lx1 <= cx < lx2 and ly1 <= cy < ly2:
            zcx = (cx - lx1) * scale
            zcy = (cy - ly1) * scale
            _draw_click_marker(out_rows, out_w, out_h, zcx, zcy, click_label or f"({cx},{cy})")

    encoded = encode_png(out_w, out_h, out_rows)
    zoomed = ImageInput(
        mime_type="image/png",
        data_base64=base64.b64encode(encoded).decode("ascii"),
        width=out_w,
        height=out_h,
    )
    if coord_space == 1000:
        meta: dict[str, Any] = {
            "coord_space": "0..1000",
            "crop": [nx1, ny1, nx2, ny2],
            "pixel_crop": [lx1, ly1, lx2, ly2],
            "scale": scale,
            "grid_step": grid_step,
            "screen_width": width,
            "screen_height": height,
        }
    else:
        meta = {
            "crop": [lx1, ly1, lx2, ly2],
            "scale": scale,
            "grid_step": grid_step,
            "screen_width": width,
            "screen_height": height,
        }
    return zoomed, meta
