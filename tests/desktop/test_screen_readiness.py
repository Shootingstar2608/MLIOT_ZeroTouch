import base64
import struct
import zlib

from team_agent.contracts import ImageInput
from team_agent.desktop.readiness import screenshot_is_uniform


def _chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)


def _image(color, patterned=False):
    width, height = 128, 80
    pixel = bytes(color)
    pixels = b"".join(pixel if not patterned or x < width // 2 else b"\xff\xff\xff"
                      for x in range(width))
    row = b"\x00" + pixels
    raw = row * height
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", header)
           + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b""))
    return ImageInput("image/png", base64.b64encode(png).decode(), width, height)


def test_blank_frames_are_not_ready():
    assert screenshot_is_uniform([_image((0, 0, 0))])
    assert screenshot_is_uniform([_image((255, 255, 255))])


def test_rendered_ui_frame_is_ready():
    assert not screenshot_is_uniform([_image((12, 36, 90), patterned=True)])
