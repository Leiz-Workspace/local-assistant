"""Read the lines of a conversation again with feeling, in the same preset voices (ADR-244).

The preset reader (dialogue_voices.py) has no control for emotion. So it reads every line as before,
plus one sentence per voice, and VoxCPM2 then says each line in that voice with the way of speaking
the script asks for. The only voices it ever hears are the presets of the first reader, made in the
same job: there is no way to hand in a recording, so nobody's voice can be copied.

VoxCPM2 runs on the CPU in the audio.cpp sandbox songs use, with no GPU and no network, beside CORE.
It is an improvement, never a condition: whatever goes wrong, the plain reading is used. Logs carry
counts, codes and milliseconds only, never a line.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from functools import cached_property, partial
from pathlib import Path

import numpy as np

from src.application.ports.media_generation import GenerationError
from src.application.services.dialogue_script import SAMPLE_RATE
from src.application.services.media_audio import pcm16_wav
from src.infrastructure.dialogue_voices import MAX_LINE_BYTES, read_wav
from src.infrastructure.image_generation import available_memory_mib
from src.infrastructure.lipsync import (
    CONFIG_BYTES,
    CONFIG_DIR,
    MIB,
    MODELS_ROOT,
    ConfigError,
    check_model,
    check_runtime,
    model_path,
    read_json,
    runtime_bin,
    sandbox_prefix,
    tools_present,
    whole,
)
from src.infrastructure.media_mux import (
    MediaMuxError,
    default_work_root,
    joined,
    private_dir,
    run_cancellable,
)
from src.infrastructure.model_store import store_root

LOGGER = logging.getLogger(__name__)
FLAG = "ASSISTANT_EXPRESSIVE_VOICES_ENABLED"
MODEL_ID = MODEL_SET = "voxcpm2"
CONFIG_NAME = f"voice-model-{MODEL_ID}.json"
MODEL_SUBDIRS = ("voice", "candidates/voice")
RUNTIME_DIR = Path(".cache") / "aevra" / "audio-cpp-voice"
TOOLS = ("/usr/bin/bwrap", "/usr/bin/prlimit")
READINESS_REASONS = (
    "expressive_voices_disabled",
    "expressive_voices_config_invalid",
    "expressive_voices_weights_missing",
    "expressive_voices_runtime_missing",
)
# Read by every voice of the clip, so that even a voice with one short word can be recognised.
REFERENCE = (
    "Chào mọi người, hôm nay trời đẹp quá, chúng mình cùng đi dạo rồi uống cà phê nhé."
)
REFERENCE_SECONDS = 12
SEED = 300
# The CLI unpacks its tokenizer from the GGUF under the same file-size limit as a line.
MAX_FILE_BYTES = max(64 * MIB, MAX_LINE_BYTES)
# A take much shorter or longer than the plain reading lost or invented words.
MIN_RATIO, MAX_RATIO = 0.55, 1.9
# One speech level for every line, without letting a peak clip (as dialogue_voice_worker.py).
LEVEL, PEAK = 0.1, 0.89
SILENCE, MARGIN_SECONDS = 0.008, 0.04


@dataclass(frozen=True)
class VoiceConfig:
    """Hold the validated pinned model, audio.cpp build and resource envelope."""

    model: dict
    runtime: dict
    envelope: dict


def load_config(path):
    """Read and validate the pinned config without following a symlink; raise ConfigError."""
    try:
        value = read_json(path, CONFIG_BYTES)
    except (OSError, ValueError):
        raise ConfigError("config_file") from None
    if (
        not isinstance(value, dict)
        or set(value)
        != {"schema", "model_id", "name", "license", "model", "runtime", "envelope"}
        or value["schema"] != 1
        or value["model_id"] != MODEL_ID
    ):
        raise ConfigError("keys")
    check_model(value["model"])
    check_runtime(value["runtime"])
    item = value["envelope"]
    if (
        not isinstance(item, dict)
        or set(item) != {"min_available_mib", "worker_seconds", "threads"}
        or not whole(item["min_available_mib"], 5120, 131072)
        or not whole(item["worker_seconds"], 30, 900)
        or not whole(item["threads"], 1, 16)
    ):
        raise ConfigError("envelope")
    return VoiceConfig(value["model"], value["runtime"], item)


def spoken_request(index, text, delivery, reference):
    """Return one request of the CLI: the way of speaking in brackets, then the words."""
    # A bracket inside the note would end it, and the rest would be read aloud.
    note = " ".join(re.sub(r"[()\[\]{}]", " ", delivery).split())
    return dict(
        id=f"line{index:02d}",
        text=f"({note}){text}" if note else text,
        voice_ref=reference,
        options={"seed": SEED + index},
    )


def levelled(pcm):
    """Trim the silence at both ends of s16 mono samples and set the speech level, or refuse."""
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    loud = np.flatnonzero(np.abs(samples) > SILENCE)
    if not len(loud):
        raise GenerationError("dialogue_voice_invalid")
    margin = int(MARGIN_SECONDS * SAMPLE_RATE)
    samples = samples[max(0, loud[0] - margin) : loud[-1] + margin]
    level = float(np.sqrt(np.mean(samples**2)))
    samples = samples * min(LEVEL / level, PEAK / float(np.abs(samples).max()))
    return (samples * 32767).astype("<i2").tobytes()


class Takes(list):
    """The lines as they are to be heard; ``plain`` is the first reading, often a shorter one."""

    def __init__(self, takes, plain):
        """Keep both readings of every line."""
        super().__init__(takes)
        self.plain = plain


class ExpressiveVoices:
    """Turn (voice, speed, words, way of speaking) rows into s16 mono 48 kHz samples."""

    def __init__(
        self,
        plain,
        *,
        environ=None,
        config_path=CONFIG_DIR / CONFIG_NAME,
        models_root=MODELS_ROOT,
        runtime_dir=None,
        work_root=None,
        memory_probe=available_memory_mib,
        launcher=run_cancellable,
        tools=partial(tools_present, TOOLS),
    ):
        """Bind the preset reader and the host-fixed paths; nothing is read or started here."""
        self.plain = plain
        self.environ = os.environ if environ is None else environ
        self.config_path, self.models_root = config_path, models_root
        self.runtime_dir, self.work_root = runtime_dir, work_root
        self.memory_probe, self.launcher, self.tools = memory_probe, launcher, tools

    @cached_property
    def config(self):
        """Return the pinned config, read once; raise ConfigError while it is not valid."""
        return load_config(self.config_path)

    def find_model(self):
        """Return the GGUF from the model store (ADR-226 §16) or models/, or None."""
        for root in (store_root(self.environ), self.models_root):
            path = (
                None
                if root is None
                else model_path(self.config, root, subdirs=MODEL_SUBDIRS)
            )
            if path is not None:
                return path
        return None

    def find_runtime(self, full=False):
        """Return the bin/ directory of the pinned voxcpm2 build, or None."""
        root = self.runtime_dir
        if root is None:
            home = Path(self.environ.get("HOME") or Path.home())
            root = home / RUNTIME_DIR / self.config.runtime["commit"]
        return runtime_bin(self.config, root, full, MODEL_SET)

    def missing(self):
        """Return the first unmet prerequisite, or None; with the flag off only the flag is read."""
        if self.environ.get(FLAG, "0") != "1":
            return "expressive_voices_disabled"
        try:
            if self.find_model() is None:
                return "expressive_voices_weights_missing"
            if self.find_runtime() is None or not self.tools():
                return "expressive_voices_runtime_missing"
        except ConfigError:
            return "expressive_voices_config_invalid"
        return None

    def command(self, bin_dir, model, job, out):
        """Return the fixed sandboxed command that says every line of /job/lines.json."""
        envelope = self.config.envelope
        threads = envelope["threads"]
        return sandbox_prefix(
            bin_dir=bin_dir,
            model=model,
            devices=(),
            gpu_index=None,
            threads=threads,
            cpu_seconds=envelope["worker_seconds"] * threads,
            max_file_bytes=MAX_FILE_BYTES,
            binds=(("--ro-bind", job, "/job"), ("--bind", out, "/out")),
            workdir="/out",
            model_target="/model/voice.gguf",
        ) + [
            *("--task", "tts", "--family", MODEL_SET, "--model", "/model/voice.gguf"),
            *("--backend", "cpu", "--threads", str(threads)),
            *("--request-sequence", "/job/lines.json", "--out-dir", "/out"),
        ]

    def speak_sync(self, lines, parts, references, cancel):
        """Say every line again in one sandbox run; a line that came out wrong keeps its reading."""
        model, bin_dir = self.find_model(), self.find_runtime(full=True)
        if model is None or bin_dir is None:
            raise GenerationError("dialogue_voice_unavailable")
        root = Path(self.work_root or default_work_root(self.environ))
        try:
            os.close(private_dir(root))
            workdir = Path(tempfile.mkdtemp(prefix="expressive-", dir=root))
        except (MediaMuxError, OSError):
            raise GenerationError("video_workdir_unavailable") from None
        try:
            job, out = workdir / "job", workdir / "out"
            job.mkdir(mode=0o700)
            out.mkdir(mode=0o700)
            names = {}
            for place, (voice, pcm) in enumerate(references.items()):
                names[voice] = f"voice{place}.wav"
                (job / names[voice]).write_bytes(pcm16_wav(pcm, SAMPLE_RATE))
            rows = [
                spoken_request(index, text, delivery, f"/job/{names[voice]}")
                for index, (voice, _, text, delivery) in enumerate(lines)
            ]
            (job / "lines.json").write_text(
                json.dumps(rows, ensure_ascii=False), encoding="utf-8"
            )
            try:
                returncode = self.launcher(
                    self.command(bin_dir, model, job, out),
                    timeout=self.config.envelope["worker_seconds"],
                    cancel=cancel,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env={},
                    close_fds=True,
                    start_new_session=True,
                )
            except subprocess.TimeoutExpired:
                raise GenerationError("dialogue_voice_timeout") from None
            except MediaMuxError:
                raise GenerationError("dialogue_voice_failed") from None
            if returncode != 0:
                LOGGER.warning("expressive_voices_exit returncode=%s", returncode)
                raise GenerationError("dialogue_voice_failed")
            return [
                self.checked(out / f"line{index:02d}.wav", part)
                for index, part in enumerate(parts)
            ]
        except OSError:
            raise GenerationError("video_workdir_unavailable") from None
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
            if workdir.exists():
                LOGGER.warning("expressive_voices_cleanup_incomplete")

    @staticmethod
    def checked(path, plain):
        """Return the new take of a line, or None when it is not a likely reading of it."""
        try:
            part = levelled(read_wav(path))
        except GenerationError:
            return None
        return part if MIN_RATIO <= len(part) / len(plain) <= MAX_RATIO else None

    async def __call__(self, lines):
        """Read every line, with feeling where that works; cancellation stops the sandbox first."""
        lines = [
            (voice, float(speed), text, note) for voice, speed, text, note in lines
        ]
        plain_rows = [row[:3] for row in lines]
        reason = await asyncio.to_thread(self.missing)
        if reason is not None:
            if reason != "expressive_voices_disabled":
                LOGGER.warning("expressive_voices_skipped reason=%s", reason)
            return await self.plain(plain_rows)
        speeds = {voice: speed for voice, speed, _, _ in lines}
        read = await self.plain(
            plain_rows + [(voice, speed, REFERENCE) for voice, speed in speeds.items()]
        )
        parts, spare = read[: len(lines)], read[len(lines) :]
        available = self.memory_probe()
        if available is None or available < self.config.envelope["min_available_mib"]:
            LOGGER.warning("expressive_voices_skipped reason=memory")
            return parts
        limit = 2 * SAMPLE_RATE * REFERENCE_SECONDS
        references = {
            voice: (
                sentence
                + b"".join(
                    part
                    for (name, *_), part in zip(lines, parts, strict=True)
                    if name == voice
                )
            )[:limit]
            for voice, sentence in zip(speeds, spare, strict=True)
        }
        started = time.monotonic()
        try:
            takes = await joined(self.speak_sync, lines, parts, references)
        except GenerationError as error:
            LOGGER.warning("expressive_voices_failed code=%s", error.code)
            return parts
        LOGGER.info(
            "expressive_voices_ready lines=%d kept_plain=%d ms=%d",
            len(parts),
            sum(take is None for take in takes),
            round((time.monotonic() - started) * 1000),
        )
        return Takes(
            (
                part if take is None else take
                for take, part in zip(takes, parts, strict=True)
            ),
            parts,
        )
