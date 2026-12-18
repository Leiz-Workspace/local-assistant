"""Write and read back the machine-readable AI disclosure of generated media (ADR-227 §7, O5).

``ASSISTANT_MEDIA_AI_LABEL=metadata`` (and ``visible``) makes the host, after the safety pass,
mark every kept output with the IPTC Digital Source Type of AI media:

- PNG: one ``iTXt`` chunk ``XML:com.adobe.xmp`` (uncompressed) right after IHDR;
- JPEG: one APP1 XMP segment (``http://ns.adobe.com/xap/1.0/``) after SOI and any APP0;
- WebP: one ``XMP `` chunk at the end, with the VP8X XMP flag (a simple VP8/VP8L file is
  promoted to the extended layout with its canvas size taken from the bitstream);
- MP4 and WAV: a stream copy in the FFmpeg sandbox (media_mux ``disclose``) with fixed tags.
  ffmpeg cannot write XMP there: MP4 gets ``comment``, ``description`` and the
  ``Iptc4xmpExt:DigitalSourceType`` QuickTime ``mdta`` key, WAV gets one RIFF INFO ``ICMT``
  sentence that names the URI.

Every value is fixed host text chosen by kind, never model or prompt text. Older XMP of the
same container is replaced. Each write is read back by the parsers below (not by trusting the
worker) and must match exactly; any failure raises DisclosureError and the caller refuses the
output (fail-closed). Re-encoding by another service usually strips all of this.
"""

import struct
import zlib
from xml.etree import ElementTree

from src.infrastructure.media_mux_worker import (
    DISCLOSURE_COMMENT,
    DISCLOSURE_KEY,
    IPTC_SOURCE_TYPES,
    disclosure_description,
    disclosure_tags,
)

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_XMP_KEYWORD = b"XML:com.adobe.xmp"
JPEG_XMP_HEADER = b"http://ns.adobe.com/xap/1.0/\x00"
WEBP_XMP_FLAG = 0x04
WEBP_ALPHA_FLAG = 0x10
IPTC_EXT_NS = "http://iptc.org/std/Iptc4xmpExt/2008-02-29/"
RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})
CONTAINER_TYPES = frozenset({"video/mp4", "audio/wav"})
MAX_BOXES = 4096


class DisclosureError(Exception):
    """Carry the single typed failure of a disclosure write or read-back."""

    code = "media_label_write_failed"

    def __init__(self, reason="invalid"):
        """Keep a short internal reason for tests; callers expose only ``code``."""
        self.reason = reason
        super().__init__(self.code)


def source_type_for(kind, inputs=()):
    """Return the IPTC source type key by operation, not by where the input came from.

    composite (compositeWithTrainedAlgorithmicMedia, the IPTC term for inpainting into other
    media): an image edit, and a lip-sync dub (the ``face`` input is an MP4 whose frames are kept
    and whose mouth region is redrawn). trained (trainedAlgorithmicMedia): everything else,
    including talk mode (a face picture is first animated by image-to-video, like I2V).
    Known approximation: kept uploads take no MP4 (attachments.KEPT_SUFFIXES), so today every
    dub input is an Aevra-generated clip and a dub is composite of generated media; a real
    photo in talk mode is trained. Keying on provenance instead is an open owner question.
    """
    if kind == "image_edit":
        return "composite"
    if kind == "lipsync" and any(
        getattr(item, "media_type", None) == "video/mp4"
        and getattr(item, "role", None) == "face"
        for item in inputs
    ):
        return "composite"
    return "trained"


def xmp_packet(source_type):
    """Return the fixed XMP packet that names the IPTC source type and the disclosure text."""
    uri = IPTC_SOURCE_TYPES[source_type]
    text = disclosure_description(source_type)
    return (
        '<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">\n'
        f' <rdf:RDF xmlns:rdf="{RDF_NS}">\n'
        '  <rdf:Description rdf:about=""\n'
        f'    xmlns:Iptc4xmpExt="{IPTC_EXT_NS}"\n'
        '    xmlns:dc="http://purl.org/dc/elements/1.1/"\n'
        f'    Iptc4xmpExt:DigitalSourceType="{uri}">\n'
        "   <dc:description><rdf:Alt>"
        f'<rdf:li xml:lang="x-default">{text}</rdf:li>'
        "</rdf:Alt></dc:description>\n"
        "  </rdf:Description>\n"
        " </rdf:RDF>\n"
        "</x:xmpmeta>\n"
        '<?xpacket end="r"?>'
    ).encode()


def packet_source_type(packet):
    """Return the DigitalSourceType URI of one XMP packet, or None."""
    try:
        root = ElementTree.fromstring(packet)
    except ElementTree.ParseError:
        return None
    for node in root.iter(f"{{{RDF_NS}}}Description"):
        value = node.get(f"{{{IPTC_EXT_NS}}}DigitalSourceType")
        if value is not None:
            return value
    return None


# ---------------------------------------------------------------- PNG


def png_chunk(kind, data):
    """Return one PNG chunk with its length and CRC."""
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    )


def png_chunks(content):
    """Return (type, data, raw) of every chunk of a well-formed PNG, or raise DisclosureError."""
    if not content.startswith(PNG_SIGNATURE):
        raise DisclosureError("png_signature")
    chunks, offset = [], len(PNG_SIGNATURE)
    while offset < len(content):
        if offset + 12 > len(content):
            raise DisclosureError("png_truncated")
        (length,) = struct.unpack(">I", content[offset : offset + 4])
        end = offset + 12 + length
        kind = content[offset + 4 : offset + 8]
        if end > len(content):
            raise DisclosureError("png_truncated")
        data = content[offset + 8 : offset + 8 + length]
        (crc,) = struct.unpack(">I", content[end - 4 : end])
        if zlib.crc32(kind + data) & 0xFFFFFFFF != crc:
            raise DisclosureError("png_crc")
        chunks.append((kind, data, content[offset:end]))
        offset = end
        if kind == b"IEND":
            break
    if (
        not chunks
        or chunks[0][0] != b"IHDR"
        or chunks[-1][0] != b"IEND"
        or offset != len(content)
    ):
        raise DisclosureError("png_layout")
    return chunks


def is_png_xmp(kind, data):
    """Return whether one chunk is an XMP iTXt chunk."""
    return kind == b"iTXt" and data.startswith(PNG_XMP_KEYWORD + b"\x00")


def embed_png(content, packet):
    """Return the PNG with every older XMP chunk dropped and one new one after IHDR."""
    parts = [PNG_SIGNATURE]
    for kind, data, raw in png_chunks(content):
        if is_png_xmp(kind, data):
            continue
        parts.append(raw)
        if kind == b"IHDR":
            # keyword NUL, compression flag 0, method 0, empty language NUL, empty translation NUL.
            parts.append(png_chunk(b"iTXt", PNG_XMP_KEYWORD + b"\x00" * 5 + packet))
    return b"".join(parts)


def read_png_xmp(content):
    """Return the text of every XMP iTXt chunk of a PNG (compressed ones are refused)."""
    packets = []
    for kind, data, _ in png_chunks(content):
        if not is_png_xmp(kind, data):
            continue
        # compression flag, method, language NUL, translated keyword NUL, then the text.
        rest = data[len(PNG_XMP_KEYWORD) + 1 :]
        if len(rest) < 2 or rest[0] != 0:
            raise DisclosureError("png_xmp_compressed")
        language_end = rest.find(b"\x00", 2)
        translated_end = (
            -1 if language_end < 0 else rest.find(b"\x00", language_end + 1)
        )
        if translated_end < 0:
            raise DisclosureError("png_xmp_layout")
        packets.append(rest[translated_end + 1 :])
    return packets


# ---------------------------------------------------------------- JPEG


def jpeg_segments(content):
    """Return (marker, raw) of the header segments and the remaining scan data of a JPEG."""
    if not content.startswith(b"\xff\xd8"):
        raise DisclosureError("jpeg_signature")
    segments, offset = [], 2
    while True:
        if offset + 4 > len(content) or content[offset] != 0xFF:
            raise DisclosureError("jpeg_layout")
        marker = content[offset + 1]
        if marker == 0xFF:
            offset += 1
            continue
        if marker == 0xD9 or 0xD0 <= marker <= 0xD7 or marker == 0x01:
            raise DisclosureError("jpeg_layout")
        (length,) = struct.unpack(">H", content[offset + 2 : offset + 4])
        end = offset + 2 + length
        if length < 2 or end > len(content):
            raise DisclosureError("jpeg_truncated")
        if marker == 0xDA:
            return segments, content[offset:]
        segments.append((marker, content[offset:end]))
        offset = end


def is_jpeg_xmp(marker, raw):
    """Return whether one segment is an APP1 XMP segment."""
    return marker == 0xE1 and raw[4:].startswith(JPEG_XMP_HEADER)


def embed_jpeg(content, packet):
    """Return the JPEG with every older XMP APP1 dropped and one new one after SOI/APP0."""
    payload = JPEG_XMP_HEADER + packet
    if len(payload) + 2 > 0xFFFF:
        raise DisclosureError("jpeg_xmp_size")
    segments, scan = jpeg_segments(content)
    kept = [(marker, raw) for marker, raw in segments if not is_jpeg_xmp(marker, raw)]
    head = 0
    while head < len(kept) and kept[head][0] == 0xE0:
        head += 1
    xmp = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    parts = [raw for _, raw in kept[:head]] + [xmp] + [raw for _, raw in kept[head:]]
    return b"\xff\xd8" + b"".join(parts) + scan


def read_jpeg_xmp(content):
    """Return the packet of every APP1 XMP segment of a JPEG."""
    segments, _ = jpeg_segments(content)
    return [
        raw[4 + len(JPEG_XMP_HEADER) :]
        for marker, raw in segments
        if is_jpeg_xmp(marker, raw)
    ]


# ---------------------------------------------------------------- WebP


def webp_chunks(content):
    """Return (fourcc, data) of every chunk of a RIFF WebP file, or raise DisclosureError."""
    if len(content) < 12 or content[:4] != b"RIFF" or content[8:12] != b"WEBP":
        raise DisclosureError("webp_signature")
    (size,) = struct.unpack("<I", content[4:8])
    if size + 8 != len(content):
        raise DisclosureError("webp_size")
    chunks, offset = [], 12
    while offset < len(content):
        if offset + 8 > len(content):
            raise DisclosureError("webp_truncated")
        fourcc = content[offset : offset + 4]
        (length,) = struct.unpack("<I", content[offset + 4 : offset + 8])
        end = offset + 8 + length
        if end > len(content):
            raise DisclosureError("webp_truncated")
        chunks.append((fourcc, content[offset + 8 : end]))
        offset = end + (length & 1)
    if offset != len(content) or not chunks:
        raise DisclosureError("webp_layout")
    return chunks


def webp_chunk(fourcc, data):
    """Return one RIFF chunk padded to an even length."""
    return (
        fourcc
        + struct.pack("<I", len(data))
        + data
        + (b"\x00" if len(data) & 1 else b"")
    )


def webp_canvas(fourcc, data):
    """Return (width, height, alpha) of a simple VP8 or VP8L bitstream."""
    if fourcc == b"VP8 " and len(data) >= 10 and data[3:6] == b"\x9d\x01\x2a":
        width = struct.unpack("<H", data[6:8])[0] & 0x3FFF
        height = struct.unpack("<H", data[8:10])[0] & 0x3FFF
        return width, height, False
    if fourcc == b"VP8L" and len(data) >= 5 and data[0] == 0x2F:
        (bits,) = struct.unpack("<I", data[1:5])
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1, bool(bits >> 28 & 1)
    raise DisclosureError("webp_bitstream")


def embed_webp(content, packet):
    """Return the WebP with every older XMP chunk dropped, one new one last and the flag set."""
    chunks = [item for item in webp_chunks(content) if item[0] != b"XMP "]
    first, data = chunks[0]
    if first == b"VP8X":
        if len(data) != 10:
            raise DisclosureError("webp_vp8x")
        chunks[0] = (first, bytes([data[0] | WEBP_XMP_FLAG]) + data[1:])
    else:
        if len(chunks) != 1:
            raise DisclosureError("webp_layout")
        width, height, alpha = webp_canvas(first, data)
        if not 1 <= width <= 1 << 24 or not 1 <= height <= 1 << 24:
            raise DisclosureError("webp_canvas")
        flags = WEBP_XMP_FLAG | (WEBP_ALPHA_FLAG if alpha else 0)
        header = (
            bytes([flags, 0, 0, 0])
            + (width - 1).to_bytes(3, "little")
            + (height - 1).to_bytes(3, "little")
        )
        chunks.insert(0, (b"VP8X", header))
    chunks.append((b"XMP ", packet))
    body = b"WEBP" + b"".join(webp_chunk(fourcc, data) for fourcc, data in chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def read_webp_xmp(content):
    """Return every XMP chunk of a WebP; without the VP8X XMP flag none counts."""
    chunks = webp_chunks(content)
    packets = [data for fourcc, data in chunks if fourcc == b"XMP "]
    first, data = chunks[0]
    if packets and (first != b"VP8X" or not data or not data[0] & WEBP_XMP_FLAG):
        raise DisclosureError("webp_xmp_flag")
    return packets


# ---------------------------------------------------------------- MP4 and WAV


def boxes(content, start, end):
    """Yield (type, payload start, payload end) of the ISO BMFF boxes in one byte range."""
    offset, count = start, 0
    while offset + 8 <= end:
        count += 1
        if count > MAX_BOXES:
            raise DisclosureError("mp4_boxes")
        size, kind = struct.unpack(">I4s", content[offset : offset + 8])
        header = 8
        if size == 1:
            if offset + 16 > end:
                raise DisclosureError("mp4_truncated")
            (size,) = struct.unpack(">Q", content[offset + 8 : offset + 16])
            header = 16
        elif size == 0:
            size = end - offset
        if size < header or offset + size > end:
            raise DisclosureError("mp4_truncated")
        yield kind, offset + header, offset + size
        offset += size
    if offset != end:
        raise DisclosureError("mp4_truncated")


def child(content, start, end, kind):
    """Return the payload range of the single child box of this type, or None."""
    found = [(s, e) for k, s, e in boxes(content, start, end) if k == kind]
    if len(found) > 1:
        raise DisclosureError("mp4_duplicate")
    return found[0] if found else None


def read_mp4_tags(content):
    """Return the QuickTime ``mdta`` tags of moov/udta/meta (keys + ilst) as a dict."""
    moov = child(content, 0, len(content), b"moov")
    udta = moov and child(content, *moov, b"udta")
    meta = udta and child(content, *udta, b"meta")
    if not meta:
        return {}
    start, end = meta
    keys_box = child(content, start + 4, end, b"keys")
    ilst = child(content, start + 4, end, b"ilst")
    if keys_box is None or ilst is None:
        return {}
    offset, stop = keys_box
    if offset + 8 > stop:
        raise DisclosureError("mp4_keys")
    (count,) = struct.unpack(">I", content[offset + 4 : offset + 8])
    names, offset = [], offset + 8
    for _ in range(count):
        if offset + 8 > stop:
            raise DisclosureError("mp4_keys")
        size, space = struct.unpack(">I4s", content[offset : offset + 8])
        if size < 8 or offset + size > stop or space != b"mdta":
            raise DisclosureError("mp4_keys")
        names.append(content[offset + 8 : offset + size].decode("utf-8", "strict"))
        offset += size
    tags = {}
    for kind, item_start, item_end in boxes(content, *ilst):
        index = struct.unpack(">I", kind)[0]
        data = child(content, item_start, item_end, b"data")
        if not 1 <= index <= len(names) or data is None or data[1] - data[0] < 8:
            raise DisclosureError("mp4_ilst")
        name = names[index - 1]
        if name in tags:
            raise DisclosureError("mp4_duplicate")
        tags[name] = content[data[0] + 8 : data[1]].decode("utf-8", "strict")
    return tags


def read_wav_info(content):
    """Return the RIFF LIST/INFO entries of a WAV file as a dict of four-letter ids."""
    if len(content) < 12 or content[:4] != b"RIFF" or content[8:12] != b"WAVE":
        raise DisclosureError("wav_signature")
    info, offset = {}, 12
    while offset + 8 <= len(content):
        fourcc = content[offset : offset + 4]
        (length,) = struct.unpack("<I", content[offset + 4 : offset + 8])
        end = offset + 8 + length
        if end > len(content):
            raise DisclosureError("wav_truncated")
        if fourcc == b"LIST" and content[offset + 8 : offset + 12] == b"INFO":
            inner = offset + 12
            while inner + 8 <= end:
                name = content[inner : inner + 4].decode("ascii", "strict")
                (size,) = struct.unpack("<I", content[inner + 4 : inner + 8])
                if inner + 8 + size > end or name in info:
                    raise DisclosureError("wav_info")
                value = content[inner + 8 : inner + 8 + size].rstrip(b"\x00")
                info[name] = value.decode("utf-8", "strict")
                inner += 8 + size + (size & 1)
        offset = end + (length & 1)
    return info


# ---------------------------------------------------------------- write and verify

EMBED = {"image/png": embed_png, "image/jpeg": embed_jpeg, "image/webp": embed_webp}
READ_XMP = {
    "image/png": read_png_xmp,
    "image/jpeg": read_jpeg_xmp,
    "image/webp": read_webp_xmp,
}


def verify(content, mime_type, source_type):
    """Read the disclosure back from the bytes and require exactly what the host writes."""
    try:
        if mime_type in IMAGE_TYPES:
            packet = xmp_packet(source_type)
            packets = READ_XMP[mime_type](content)
            if (
                packets != [packet]
                or packet_source_type(packets[0]) != (IPTC_SOURCE_TYPES[source_type])
            ):
                raise DisclosureError("xmp_mismatch")
            return
        if mime_type == "video/mp4":
            tags = read_mp4_tags(content)
            expected = disclosure_tags("disclose_mp4", source_type)
        elif mime_type == "audio/wav":
            tags = read_wav_info(content)
            expected = {"ICMT": disclosure_description(source_type)}
        else:
            raise DisclosureError("media_type")
    except (struct.error, UnicodeError, ValueError, IndexError):
        raise DisclosureError("unreadable") from None
    if any(tags.get(key) != value for key, value in expected.items()):
        raise DisclosureError("tags_mismatch")


class MediaDisclosure:
    """Write the AI disclosure into one kept output and verify it by reading it back."""

    def __init__(self, mux=None):
        """Bind the FFmpeg sandbox used for MP4 and WAV; built on first use."""
        self.mux = mux

    async def __call__(self, content, mime_type, source_type):
        """Return the disclosed bytes, or raise DisclosureError (the output is then refused)."""
        if source_type not in IPTC_SOURCE_TYPES or type(content) is not bytes:
            raise DisclosureError("request")
        if mime_type in IMAGE_TYPES:
            try:
                written = EMBED[mime_type](content, xmp_packet(source_type))
            except (struct.error, ValueError, IndexError, OverflowError):
                raise DisclosureError("embed") from None
        elif mime_type in CONTAINER_TYPES:
            from src.infrastructure.media_mux import MediaMux, MediaMuxError

            if self.mux is None:
                self.mux = MediaMux()
            try:
                written = (
                    await self.mux.disclose(content, mime_type, source_type)
                ).content
            except MediaMuxError as error:
                raise DisclosureError(error.code) from None
        else:
            raise DisclosureError("media_type")
        verify(written, mime_type, source_type)
        return written


__all__ = [
    "DISCLOSURE_COMMENT",
    "DISCLOSURE_KEY",
    "DisclosureError",
    "IPTC_SOURCE_TYPES",
    "MediaDisclosure",
    "read_jpeg_xmp",
    "read_mp4_tags",
    "read_png_xmp",
    "read_wav_info",
    "read_webp_xmp",
    "source_type_for",
    "verify",
    "xmp_packet",
]
