"""Wait for a desktop application to render before asking a model to act."""
from __future__ import annotations

import base64
import struct
import zlib


def screenshot_is_uniform(images) -> bool:
    """Return true for a blank black/white frame, a common X11 startup state."""
    if not images:
        return True
    try:
        raw = base64.b64decode(images[0].data_base64, validate=True)
        if raw[:8] != b"\x89PNG\r\n\x1a\n":
            return False
        width = height = bit_depth = color_type = None
        compressed = bytearray()
        offset = 8
        while offset + 12 <= len(raw):
            length = struct.unpack(">I", raw[offset:offset + 4])[0]
            kind = raw[offset + 4:offset + 8]
            data = raw[offset + 8:offset + 8 + length]
            if kind == b"IHDR":
                width, height, bit_depth, color_type = struct.unpack(">IIBB", data[:10])
            elif kind == b"IDAT":
                compressed.extend(data)
            elif kind == b"IEND":
                break
            offset += length + 12
        channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color_type)
        if not width or not height or channels is None or bit_depth not in {1, 8}:
            return False
        if bit_depth == 1 and color_type != 0:
            return False
        stride = (width * channels * bit_depth + 7) // 8
        bytes_per_pixel = max(1, (channels * bit_depth + 7) // 8)
        decoded = zlib.decompress(compressed)
        previous = bytearray(stride)
        lows = [255] * channels
        highs = [0] * channels
        row_offset = 0
        sample_step = max(1, min(width, height) // 24)
        for y in range(height):
            filter_type = decoded[row_offset]
            row = bytearray(decoded[row_offset + 1:row_offset + 1 + stride])
            row_offset += stride + 1
            for i in range(stride):
                left = row[i - bytes_per_pixel] if i >= bytes_per_pixel else 0
                above = previous[i]
                upper_left = previous[i - bytes_per_pixel] if i >= bytes_per_pixel else 0
                if filter_type == 1:
                    row[i] = (row[i] + left) & 255
                elif filter_type == 2:
                    row[i] = (row[i] + above) & 255
                elif filter_type == 3:
                    row[i] = (row[i] + ((left + above) // 2)) & 255
                elif filter_type == 4:
                    p = left + above - upper_left
                    pa, pb, pc = abs(p - left), abs(p - above), abs(p - upper_left)
                    predictor = left if pa <= pb and pa <= pc else above if pb <= pc else upper_left
                    row[i] = (row[i] + predictor) & 255
                elif filter_type != 0:
                    return False
            if y % sample_step == 0:
                for x in range(0, width, sample_step):
                    if bit_depth == 1:
                        value = (row[x // 8] >> (7 - (x % 8))) & 1
                        lows[0] = min(lows[0], value)
                        highs[0] = max(highs[0], value)
                    else:
                        start = x * channels
                        for c in range(channels):
                            lows[c] = min(lows[c], row[start + c])
                            highs[c] = max(highs[c], row[start + c])
            previous = row
    except Exception:
        return True
    return all(high - low < 2 for low, high in zip(lows, highs))


async def capture_ready_screen(registry, ctx, backend: str, trajectory=None, *, attempts: int = 10):
    """Capture without model calls while the virtual desktop starts rendering."""
    result = await registry.invoke("desktop_capture_screen", f'{{"backend":"{backend}"}}', ctx)
    waited = 0
    for _ in range(attempts):
        if not result.ok or not screenshot_is_uniform(result.images):
            break
        if ctx.remaining_seconds() < 2:
            break
        await ctx.exec("python3 -c 'import time; time.sleep(1)'", timeout_sec=2)
        waited += 1
        result = await registry.invoke("desktop_capture_screen", f'{{"backend":"{backend}"}}', ctx)
    if trajectory is not None and waited:
        trajectory.record("gui_startup_wait", backend=backend, waited_seconds=waited,
                          ready=bool(result.ok and result.images and not screenshot_is_uniform(result.images)))
    return result
