"""Synthetic PNG/PDF fixtures built with the standard library only."""
import struct
import zlib


def png(width=60, height=40, rgb=(255, 255, 255)):
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    rows = (b"\x00" + bytes(rgb) * width) * height
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def text_page(text, *, strike=False, image=False):
    return {"text": text, "strike": strike, "image": image}


def scan_page(text=""):
    return {"text": text, "strike": False, "image": True}


def pdf(pages):
    """Write a PDF whose text layer supports any Unicode through ToUnicode.

    Each page maps its distinct characters to single-byte codes, as subset fonts
    do in real files. ``strike`` draws a line over the text, which leaves no
    trace in the text layer. ``image`` embeds a page-sized picture (a "scan").
    """
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b""]
    kids = []

    def add(body):
        objects.append(body)
        return len(objects)

    def stream(data, extra=b""):
        return b"<< /Length %d %s >>\nstream\n" % (len(data), extra) + data + b"\nendstream"

    for page in pages:
        chars = sorted(set(page["text"]) - {"\n"})
        codes = {c: 33 + i for i, c in enumerate(chars)}
        assert len(chars) < 200
        pairs = b"".join(b"<%02x> <%s>\n" % (n, c.encode("utf-16-be").hex().encode())
                         for c, n in codes.items())
        content = b""
        resources = b""
        if page["image"]:
            picture = add(stream(zlib.compress(b"\xdd" * 200 * 280), b"/Type /XObject /Subtype /Image "
                          b"/Width 200 /Height 280 /ColorSpace /DeviceGray /BitsPerComponent 8 "
                          b"/Filter /FlateDecode"))
            resources += b"/XObject << /Im %d 0 R >> " % picture
            content += b"q 595 0 0 842 0 0 cm /Im Do Q\n"
        if chars:
            cmap = add(stream(
                b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
                b"/CMapName /T def /CMapType 2 def\n1 begincodespacerange <00> <ff> endcodespacerange\n"
                b"%d beginbfchar\n%sendbfchar\nendcmap end end" % (len(chars), pairs)))
            font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier /FirstChar 0 /LastChar 255 "
                       b"/Widths [%s] /ToUnicode %d 0 R >>" % (b"600 " * 256, cmap))
            resources += b"/Font << /F %d 0 R >> " % font
            for i, line in enumerate(page["text"].split("\n")):
                encoded = bytes(codes[c] for c in line).hex().encode()
                content += b"BT /F 10 Tf 40 %d Td <%s> Tj ET\n" % (800 - 14 * i, encoded)
        if page["strike"]:
            content += b"1 w 40 803 m 400 803 l S\n"
        body = add(stream(content))
        kids.append(add(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
                        b"/Resources << %s>> /Contents %d 0 R >>" % (resources, body)))
    objects[1] = b"<< /Type /Pages /Count %d /Kids [%s] >>" % (
        len(kids), b" ".join(b"%d 0 R" % k for k in kids))
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + b"trailer << /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, start)
