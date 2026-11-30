"""Embed WhatsApp sticker metadata (pack name / author / emojis) into a WebP.

WhatsApp reads a JSON blob stored in the WebP's EXIF chunk under the private
TIFF tag 0x5741 ("WA"). That's what shows as the pack name and author when
someone taps the sticker.
"""

import json
import struct
import uuid
from pathlib import Path


def _exif_blob(meta: dict) -> bytes:
    data = json.dumps(meta, ensure_ascii=False).encode("utf-8")
    # Little-endian TIFF header, 1 IFD entry: tag 0x5741, type 7 (UNDEFINED), count=len, offset=0x16
    head = bytearray(b"II*\x00\x08\x00\x00\x00\x01\x00\x41\x57\x07\x00\x00\x00\x00\x00\x16\x00\x00\x00")
    struct.pack_into("<I", head, 14, len(data))
    return bytes(head) + data


def _chunks(body: bytes):
    i = 0
    while i + 8 <= len(body):
        fourcc, size = body[i:i + 4], struct.unpack("<I", body[i + 4:i + 8])[0]
        yield fourcc, body[i + 8:i + 8 + size]
        i += 8 + size + (size & 1)


def _chunk(fourcc: bytes, payload: bytes) -> bytes:
    return fourcc + struct.pack("<I", len(payload)) + payload + (b"\x00" if len(payload) & 1 else b"")


def _dims(fourcc: bytes, payload: bytes):
    if fourcc == b"VP8 ":
        w, h = struct.unpack("<HH", payload[6:10])
        return w & 0x3FFF, h & 0x3FFF
    if fourcc == b"VP8L":
        b = int.from_bytes(payload[1:5], "little")
        return (b & 0x3FFF) + 1, ((b >> 14) & 0x3FFF) + 1
    return 512, 512


def set_sticker_metadata(path: Path, pack: str = "", author: str = "", emojis=None) -> None:
    raw = Path(path).read_bytes()
    if raw[:4] != b"RIFF" or raw[8:12] != b"WEBP":
        raise ValueError(f"{path} is not a WebP file")
    chunks = [(c, p) for c, p in _chunks(raw[12:]) if c != b"EXIF"]

    meta = {
        "sticker-pack-id": str(uuid.uuid4()),
        "sticker-pack-name": pack or "Sound Stickers",
        "sticker-pack-publisher": author or "",
        "emojis": emojis or ["🔊"],
    }
    exif = _exif_blob(meta)

    if chunks[0][0] == b"VP8X":
        vp8x = bytearray(chunks[0][1])
        vp8x[0] |= 0x08                     # EXIF present
        chunks[0] = (b"VP8X", bytes(vp8x))
    else:                                   # simple (still) WebP → promote to extended format
        w, h = _dims(*chunks[0])
        flags = 0x08 | (0x10 if chunks[0][0] == b"VP8L" else 0)
        vp8x = bytes([flags, 0, 0, 0]) + (w - 1).to_bytes(3, "little") + (h - 1).to_bytes(3, "little")
        chunks.insert(0, (b"VP8X", vp8x))

    body = b"WEBP" + b"".join(_chunk(c, p) for c, p in chunks) + _chunk(b"EXIF", exif)
    Path(path).write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)


def read_sticker_metadata(path: Path):
    raw = Path(path).read_bytes()
    for c, p in _chunks(raw[12:]):
        if c == b"EXIF":
            n = struct.unpack("<I", p[14:18])[0]
            return json.loads(p[22:22 + n])
    return None
