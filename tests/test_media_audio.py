"""The WAV helpers that every generated sound passes through."""

import io
import struct
import wave

import numpy as np
import pytest

from src.application.services.media_audio import GUID_TAIL, pcm16_wav, wav_info
from src.infrastructure.voice.waveform import native_bytes


def test_wav_info_reads_pcm_float_and_extensible_headers():
    pcm = pcm16_wav(b"\x01\x00" * 48000, 48000)
    info = wav_info(pcm)
    assert (info.sample_rate, info.channels, info.bits, info.frames) == (
        48000,
        1,
        16,
        48000,
    )
    assert info.duration == 1.0
    raw, floating = native_bytes(np.zeros(22050, dtype=np.float32), 22050)
    assert wav_info(floating).duration == 1.0
    stream = io.BytesIO()
    with wave.open(stream, "wb") as writer:
        writer.setnchannels(2)
        writer.setsampwidth(3)
        writer.setframerate(16000)
        writer.writeframes(b"\x00" * 6 * 800)
    assert wav_info(stream.getvalue()).duration == 0.05
    extensible = bytearray(
        struct.pack(
            "<4sI4s4sIHHIIHHHHI",
            b"RIFF",
            0,
            b"WAVE",
            b"fmt ",
            40,
            0xFFFE,
            1,
            8000,
            16000,
            2,
            16,
            22,
            16,
            0,
        )
    )
    extensible += struct.pack("<H", 1) + GUID_TAIL
    extensible += b"data" + struct.pack("<I", 16000) + b"\x00" * 16000
    assert wav_info(bytes(extensible)).duration == 1.0


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"RIFF" + b"\x00" * 40,
        pcm16_wav(b"\x00\x00" * 10, 8000)[:40],
        pcm16_wav(b"\x00\x00" * 10, 8000).replace(b"fmt ", b"junk"),
        pcm16_wav(b"\x00\x00" * 10, 8000).replace(b"data", b"date"),
        # mu-law (format 7) is not PCM.
        pcm16_wav(b"\x00\x00" * 10, 8000)[:20]
        + b"\x07"
        + pcm16_wav(b"\x00\x00" * 10, 8000)[21:],
        bytearray(pcm16_wav(b"\x00\x00" * 10, 8000)),
    ],
)
def test_wav_info_refuses_malformed_headers(content):
    with pytest.raises(ValueError):
        wav_info(content)


def test_pcm16_wav_refuses_odd_payloads():
    for pcm, rate in ((b"", 48000), (b"\x00", 48000), (b"\x00\x00", 100)):
        with pytest.raises(ValueError):
            pcm16_wav(pcm, rate)
