"""Read the lines of one conversation with preset voices, inside the reading sandbox (ADR-235).

Runs with the voice lane's own offline environment under bubblewrap (dialogue_voices.py). It
reads /job/lines.json, ``[{"voice", "speed", "text"}]``, and writes one 48 kHz mono s16 WAV per
line to /out. Only the names of the model's presets are accepted, so nothing here can clone a
voice. Nothing is printed but one finite word on failure.
"""

import json
import sys
import wave

RATE = 48000
SEED = 7
THREADS = 8
# Every line is brought to one speech level, without letting a peak clip.
LEVEL, PEAK = 0.1, 0.89
# Quieter than this at either end is silence; a short margin of it stays.
SILENCE, MARGIN = 0.008, 0.04
MODEL = "/model"
SHORT_WORDS = 5


def keeping_mark(phonemes, line):
    """Return the reader of written words into sounds that keeps a ? or ! at the end of a short line.

    The voice model turns the mark of a line under five words into a full stop, so "Thật à?" was
    read as a statement.
    """
    mark = line.rstrip()[-1:]
    short = mark in ("?", "!") and len(line.split()) < SHORT_WORDS

    def read(text):
        sounds = phonemes(text)
        return sounds[:-1] + mark if short and sounds.endswith(".") else sounds

    return read


def finished(samples, speed, np, soxr):
    """Trim the silence at both ends, apply the speed (pitch follows it) and set the level."""
    samples = np.asarray(samples, dtype=np.float32).reshape(-1)
    if not len(samples) or not np.isfinite(samples).all():
        raise ValueError("samples")
    loud = np.flatnonzero(np.abs(samples) > SILENCE)
    if not len(loud):
        raise ValueError("silent")
    margin = int(MARGIN * RATE)
    samples = samples[max(0, loud[0] - margin) : loud[-1] + margin]
    if speed != 1.0:
        samples = soxr.resample(samples, RATE * speed, RATE)
    level = float(np.sqrt(np.mean(samples**2)))
    peak = float(np.abs(samples).max())
    samples = samples * min(LEVEL / level, PEAK / peak)
    return (samples * 32767).astype("<i2").tobytes()


def main():
    """Load the model once and write one WAV per line."""
    import numpy as np
    import soxr
    from vieneu import v3turbo

    with open("/job/lines.json", encoding="utf-8") as stream:
        lines = json.load(stream)
    phonemes = v3turbo.phonemize_text_with_emotions
    engine = v3turbo.V3TurboVieNeuTTS(
        backbone_repo=MODEL,
        onnx_dir=f"{MODEL}/onnx_update",
        device="cpu",
        backend="onnx",
        precision="fp32",
        threads=THREADS,
        babble_retries=0,
    )
    if engine.sample_rate != RATE:
        raise ValueError("rate")
    for index, line in enumerate(lines):
        np.random.seed(SEED + index)
        v3turbo.phonemize_text_with_emotions = keeping_mark(phonemes, line["text"])
        samples = engine.infer(line["text"], voice=line["voice"])
        content = finished(samples, line["speed"], np, soxr)
        with wave.open(f"/out/{index:02d}.wav", "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(RATE)
            output.writeframes(content)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("dialogue_voice_failed")
        sys.exit(2)
