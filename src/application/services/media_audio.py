"""Read and write bounded RIFF/WAVE headers without decoding audio (ADR-227 WP16/WP17).

The speech and lip-sync backends use this to measure a WAV's length before any sandbox runs and
to wrap synthesized PCM. Only uncompressed PCM, IEEE float and WAVE_FORMAT_EXTENSIBLE carrying
one of them are understood; everything else is refused with ValueError.
"""

import struct
from dataclasses import dataclass

PCM = 1
IEEE_FLOAT = 3
EXTENSIBLE = 0xFFFE
# The sub-format GUID tail shared by KSDATAFORMAT_SUBTYPE_PCM and _IEEE_FLOAT.
GUID_TAIL = b"\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"
MAX_CHUNKS = 64


@dataclass(frozen=True)
class WavInfo:
    """Describe one WAV: format tag, rate, channels, bits, sample frames and duration."""

    format_tag: int
    sample_rate: int
    channels: int
    bits: int
    frames: int
    # Where the samples start in the file.
    start: int = 44

    @property
    def duration(self):
        """Return the length in seconds."""
        return self.frames / self.sample_rate


def wav_info(content):
    """Parse the fmt and data chunks of one WAV; raise ValueError("wav_invalid") otherwise."""
    if (
        type(content) is not bytes
        or len(content) < 44
        or content[:4] != b"RIFF"
        or content[8:12] != b"WAVE"
    ):
        raise ValueError("wav_invalid")
    offset, fmt, data = 12, None, None
    for _ in range(MAX_CHUNKS):
        if offset + 8 > len(content):
            break
        name, size = (
            content[offset : offset + 4],
            struct.unpack_from("<I", content, offset + 4)[0],
        )
        body = offset + 8
        if name == b"fmt ":
            if size < 16 or body + size > len(content):
                raise ValueError("wav_invalid")
            fmt = content[body : body + size]
        elif name == b"data":
            # A streaming writer may leave the size open; count only what is present.
            data = min(size, len(content) - body)
            break
        offset = body + size + (size & 1)
    if fmt is None or data is None:
        raise ValueError("wav_invalid")
    tag, channels, rate, _, align, bits = struct.unpack_from("<HHIIHH", fmt)
    if tag == EXTENSIBLE:
        if len(fmt) < 40 or fmt[26:40] != GUID_TAIL:
            raise ValueError("wav_invalid")
        tag = struct.unpack_from("<H", fmt, 24)[0]
    if (
        tag not in (PCM, IEEE_FLOAT)
        or not 1 <= channels <= 8
        or not 8000 <= rate <= 192000
        or bits not in (8, 16, 24, 32, 64)
        or (tag == IEEE_FLOAT and bits not in (32, 64))
        or align != channels * bits // 8
        or align == 0
    ):
        raise ValueError("wav_invalid")
    frames = data // align
    if frames < 1:
        raise ValueError("wav_invalid")
    return WavInfo(tag, rate, channels, bits, frames, body)


def pcm16_wav(pcm, sample_rate, channels=1):
    """Wrap little-endian s16 PCM bytes in a canonical 44-byte WAV header."""
    if (
        type(pcm) is not bytes
        or not pcm
        or len(pcm) % (2 * channels)
        or not 8000 <= sample_rate <= 192000
        or not 1 <= channels <= 2
    ):
        raise ValueError("wav_payload")
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(pcm),
        b"WAVE",
        b"fmt ",
        16,
        PCM,
        channels,
        sample_rate,
        sample_rate * channels * 2,
        channels * 2,
        16,
        b"data",
        len(pcm),
    )
    return header + pcm


# Sound below -50 dBFS counts as silence; looked at in steps of a tenth of a second.
SILENT_PEAK = 104
STEPS_PER_SECOND = 10


def samples_of(content, info):
    """Return the samples of an s16 WAV, channels interleaved."""
    end = info.start + info.frames * info.channels * 2
    return memoryview(content)[info.start : end].cast("h")


def sounding(content, info, peak=SILENT_PEAK):
    """Return (first, last) sample frame of the part of an s16 WAV above ``peak``, or None."""
    samples = samples_of(content, info)
    step = max(1, info.sample_rate // STEPS_PER_SECOND) * info.channels

    def loud(at):
        """Whether the step that starts at this sample has a sound in it."""
        part = samples[at : at + step]
        return max(part) > peak or min(part) < -peak

    places = range(0, len(samples), step)
    first = next((at for at in places if loud(at)), None)
    if first is None:
        return None
    last = next(at for at in reversed(places) if loud(at))
    return first // info.channels, min(len(samples), last + step) // info.channels


def clear_start(content, info, share):
    """Return the sample frame where an s16 WAV first reaches this share of its loudest sound."""
    samples = samples_of(content, info)
    part = sounding(content, info, share * max(max(samples), -min(samples)))
    return 0 if part is None else part[0]


def fitted_wav(content, frames, start=0):
    """Return an s16 WAV from ``start`` on, cut or filled up with silence to this many frames."""
    info = wav_info(content)
    if (info.format_tag, info.bits) != (PCM, 16) or frames < 1:
        raise ValueError("wav_invalid")
    size = info.channels * 2
    first = info.start + start * size
    kept = content[first : first + min(info.frames - start, frames) * size]
    return pcm16_wav(kept.ljust(frames * size, b"\0"), info.sample_rate, info.channels)
