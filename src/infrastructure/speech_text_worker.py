"""Find the speech in a recording and write it down, inside the sandbox (ADR-257).

Runs as ``python -B -m src.infrastructure.speech_text_worker <spec-json>`` under bubblewrap
(src/infrastructure/speech_text.py): the sound is read-only at /in/audio.pcm (16 kHz, mono,
s16le), the models of the voice lane are read-only, there is no network. Modes:

- ``find``: the pieces with speech, found by the official Silero VAD;
- ``write``: what Qwen3-ASR-0.6B hears in the pieces of a few items, one answer for each item.

Every answer is one JSON line on stdout, so a crash loses only the item in progress. The text of a
recording leaves the sandbox there and nowhere else: whatever the libraries print is discarded.
"""

import json
import os
import re
import sys
from collections import Counter

SOUND = "/in/audio.pcm"
RATE = 16000
THREADS = 2
# The detector hears so much at once.
WINDOW = 600 * RATE
# As the dictation does with its clips, for every five seconds: the detector hears them as loud as
# this, or it misses who sits far from the microphone. The text is made from the sound as it is.
STRETCH, PEAK = 5 * RATE, 0.5
# Of a long speech without a break the quietest stretch of this length is where it is cut.
QUIET, HOP = RATE // 10, RATE // 20
MAX_TOKENS = 256
DEFAULT_LANGUAGE = "Vietnamese"
# The same words again and again: at least so often, and so many words in all.
REPEATS, REPEATED_WORDS, LONGEST_UNIT = 6, 12, 10
# The model sometimes ends after two words of a piece that is all speech. Speech gives about 15
# characters a second; a piece of this length with fewer than so many is heard again in halves.
THIN_SECONDS, THIN_CHARACTERS, HALVINGS = 4.0, 5, 2


def samples(sound, first, last):
    """Part of the mapped sound as the float values both models expect."""
    return sound[first:last].astype("float32") / 32768


def louder(window):
    """The copy for the detector, each stretch of it brought to the same peak."""
    for at in range(0, len(window), STRETCH):
        part = window[at : at + STRETCH]
        peak = abs(part).max()
        if 0 < peak < PEAK:
            part *= PEAK / peak
    return window


def quietest(sound, first, last):
    """The middle of the quietest tenth of a second between two times."""
    import numpy as np

    part = samples(sound, int(first * RATE), int(last * RATE))
    places = range(0, max(1, len(part) - QUIET), HOP)
    least = min(places, key=lambda at: float(np.square(part[at : at + QUIET]).sum()))
    return first + (least + QUIET / 2) / RATE


def find(sound):
    """[[from, to], ...] in seconds: the pieces of the recording that hold speech."""
    import torch
    from utils_vad import OnnxWrapper, get_speech_timestamps

    from src.application.services.recording_text import pieces

    torch.set_num_threads(THREADS)
    model = OnnxWrapper("/official/silero_vad.onnx", force_onnx_cpu=True)
    spans, start = [], 0
    while start < len(sound):
        window = louder(samples(sound, start, start + WINDOW))
        # The settings of the dictation (vad_decode.Runtime.observe).
        found = get_speech_timestamps(
            torch.from_numpy(window),
            model,
            threshold=0.5,
            sampling_rate=RATE,
            min_speech_duration_ms=250,
            min_silence_duration_ms=100,
            speech_pad_ms=30,
        )
        following = start + len(window)
        if (
            following < len(sound)
            and found
            and found[-1]["end"] >= len(window)
            and found[-1]["start"] >= WINDOW // 2
        ):
            # Somebody is speaking where the window ends: begin again in the silence before.
            before = found[-2]["end"] if len(found) > 1 else 0
            following = start + (before + found.pop()["start"]) // 2
        spans += [(start + span["start"], start + span["end"]) for span in found]
        start = following

    rows = pieces(
        [(first / RATE, last / RATE) for first, last in spans],
        len(sound) / RATE,
        lambda first, last: quietest(sound, first, last),
    )
    return [[round(first, 2), round(last, 2)] for first, last in rows]


def repeated(text):
    """Whether the model got stuck: the same few words over and over."""
    words = text.casefold().split()
    for size in range(1, LONGEST_UNIT + 1):
        least = max(REPEATS * size, REPEATED_WORDS) - size
        run = 0
        for one, other in zip(words, words[size:]):
            run = run + 1 if one == other else 0
            if run >= least:
                return True
    return False


class Hearer:
    """The installed Qwen3-ASR-0.6B with the settings of the dictation, on one device."""

    def __init__(self, device):
        """Load the weights; the GPU exactly as the dictation does."""
        if device == "cuda":
            from src.infrastructure.voice.asr_runtime import Runtime

            engine = Runtime("qwen3-asr-0.6b").engine
            self.torch, self.model = engine.torch, engine.model
            self.processor = engine.processor
            return
        import torch
        from qwen_asr.core.transformers_backend import (
            Qwen3ASRForConditionalGeneration,
            Qwen3ASRProcessor,
        )

        torch.set_num_threads(THREADS)
        torch.set_num_interop_threads(1)
        torch.manual_seed(7)
        self.torch = torch
        self.model = Qwen3ASRForConditionalGeneration.from_pretrained(
            "/model",
            dtype=torch.float32,
            local_files_only=True,
            attn_implementation="eager",
        ).eval()
        self.processor = Qwen3ASRProcessor.from_pretrained(
            "/model", local_files_only=True, fix_mistral_regex=True
        )

    def hear(self, sound, first, last, language):
        """(raw text, whether it is complete) of one piece; without a language the model names it."""
        import numpy as np

        from src.infrastructure.voice.asr_decode import qwen_prompt

        waveform = samples(sound, int(first * RATE), int(last * RATE))
        if len(waveform) < RATE:
            waveform = np.pad(waveform, (0, RATE - len(waveform)))
        prompt = qwen_prompt(self.processor, language or "")
        if language is None:
            prompt = prompt.removesuffix("language <asr_text>")
        with self.torch.inference_mode():
            inputs = self.processor(
                text=[prompt], audio=[waveform], return_tensors="pt", padding=True
            )
            inputs = inputs.to(self.model.device).to(self.model.dtype)
            made = self.model.generate(
                **inputs, max_new_tokens=MAX_TOKENS, do_sample=False
            )
        tokens = made.sequences[:, inputs["input_ids"].shape[1] :]
        text = self.processor.batch_decode(
            tokens, skip_special_tokens=True, clean_up_tokenization_spaces=False
        )[0]
        return text, tokens.shape[1] < MAX_TOKENS

    def language(self, sound, pieces):
        """The language most of the pieces are in, as the model names it; else Vietnamese."""
        known, named = self.model.config.support_languages, Counter()
        for first, last in pieces:
            text, _ = self.hear(sound, first, last, None)
            found = re.match(r"\s*language\s+([A-Za-z]+)", text)
            if found and found[1] in known:
                named[found[1]] += 1
        for name, count in named.most_common(1):
            if count * 2 > len(pieces):
                return name
        return DEFAULT_LANGUAGE


def heard(hearer, sound, first, last, language):
    """The text of one piece, or None when nobody can make it out."""
    text, complete = hearer.hear(sound, first, last, language)
    text = " ".join(text.split())
    return text if complete and not repeated(text) else None


def heard_whole(hearer, sound, first, last, language, halvings=HALVINGS):
    """[[second, text], ...] of one piece, heard again in halves when the model gave up on it.

    The halves count only when they say at least twice as much: music and a long breath stay thin.
    """
    text = heard(hearer, sound, first, last, language)
    seconds, length = last - first, len(text or "")
    if not halvings or seconds < THIN_SECONDS or length >= THIN_CHARACTERS * seconds:
        return [[first, text]]
    middle = quietest(sound, first + seconds / 3, last - seconds / 3)
    parts = [
        row
        for start, end in ((first, middle), (middle, last))
        for row in heard_whole(hearer, sound, start, end, language, halvings - 1)
    ]
    if sum(len(part or "") for _, part in parts) > max(2 * length, THIN_CHARACTERS):
        return parts
    return [[first, text]]


def write(sound, spec, emit):
    """Say the language and then, item by item, [second, text]; None is what nobody can make out."""
    hearer = Hearer(spec["device"])
    language = spec["language"] or hearer.language(sound, spec["guess"])
    emit(language=language)
    for item in spec["items"]:
        lines = []
        for first, last in item["pieces"]:
            rows = heard_whole(hearer, sound, first, last, language)
            lines += [[round(at, 2), text] for at, text in rows if text != ""]
        emit(n=item["n"], lines=lines)


def main():
    """Run one job; only the answers reach the host."""
    answers = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)
    # The CUDA runtime is a folder of its own beside the packages of the CPU one.
    packages = "/venv/lib/python3.12/site-packages"
    if packages not in sys.path:
        import site

        site.addsitedir(packages)
    import numpy as np

    def emit(**answer):
        """Hand over one answer at once."""
        answers.write(json.dumps(answer, ensure_ascii=False) + "\n")
        answers.flush()

    spec = json.loads(sys.argv[1])
    sound = np.memmap(SOUND, dtype="<i2", mode="r")
    if spec["mode"] == "find":
        emit(pieces=find(sound))
    else:
        write(sound, spec, emit)


if __name__ == "__main__":
    main()
