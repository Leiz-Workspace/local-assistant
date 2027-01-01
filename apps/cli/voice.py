"""Give the CLI the web client's dictation and read-aloud flows over the same harness voice routes."""

import base64
import binascii
import io
import logging
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import time
import unicodedata
import wave
from pathlib import Path
from uuid import uuid4

from apps.cli.client import RESPONSE_LIMIT, ClientError

LOGGER = logging.getLogger(__name__)
PREFIX = "/api/v1/harness"
RATE = 16000
# Canonical 16 kHz mono 16-bit WAV of 1 to 20 s (apps/harness/voice.py, recorder.js).
MIN_SAMPLES = RATE
MAX_RECORD_SECONDS = 20
MAX_WAV_BYTES = 640044
# A local WAV may carry extra chunks (LIST, fact) that are dropped; read at most this much.
MAX_WAV_INPUT_BYTES = 4 * 1024 * 1024
MAX_SPEAK_BYTES = 2048
MAX_CHUNK_CHARS = 160
MAX_CHUNK_SENTENCES = 3
MAX_SPEAK_INPUT_BYTES = 65536
MAX_AUDIO_BASE64 = 1400000
SPEAK_RESPONSE_LIMIT = 1600000
MAX_TRANSCRIPT = 8192
PREPARE_TIMEOUT_SECONDS = 180
POLL_SECONDS = 0.5
# The server bounds one operation at 65 s; the request also carries the body.
OPERATION_TIMEOUT_SECONDS = 90
SUBMIT_ATTEMPTS = 2
PLAY_TIMEOUT_SECONDS = 600
PLAYERS = ("pw-play", "paplay", "aplay")
WAITING = frozenset({"preparing", "busy", "retiring"})
RELEASE_REASONS = frozenset(
    {"owner", "idle", "revoked", "unhealthy", "expired", "shutdown"}
)
STATUS_ERRORS = frozenset(
    {
        "dependency_failed",
        "timeout",
        "invalid_result",
        "closed",
        "busy",
        "memory_low",
    }
)
OFF_REASONS = frozenset({"vram_low", "operator_disabled", "gpu_unknown"})
URL_PATTERN = re.compile(r"\b(?:https?://|www\.)[^\s<>()]+", re.IGNORECASE)
FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
THEMATIC_BREAK = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
# The web client's speechText steps, in order; anchored steps replace only their first match.
SPEECH_STEPS = (
    (re.compile(r"^\s{0,3}#{1,6}\s+"), ""),
    (re.compile(r"^\s*(>\s?)+"), ""),
    (re.compile(r"^\s*(?:[-*+]|[0-9]{1,3}[.)])\s+(\[[ xX]\]\s+)?"), ""),
    (re.compile(r"!\[([^\]]*)\]\([^)]*\)"), r"\1"),
    (re.compile(r"\[([^\]]+)\]\([^)]*\)"), r"\1"),
    (re.compile(r"<(?:https?://|mailto:)[^>]*>", re.IGNORECASE), " đường dẫn "),
    (URL_PATTERN, " đường dẫn "),
    (re.compile(r"</?[A-Za-z][^>]*>"), " "),
    (re.compile(r"`+([^`]*)`+"), r"\1"),
    (re.compile(r"(\*{1,3}|_{1,3}|~~)(?=\S)([^*_~]*?\S)\1"), r"\2"),
    (re.compile(r"[*~`#]"), " "),
    (re.compile(r"\|"), ", "),
    (re.compile(r"[<>]"), " "),
    (re.compile("[\x00-\x1f\x7f​-‏  ﻿]"), " "),
    (re.compile(r"\s+"), " "),
    (re.compile(r"\s+,"), ","),
    (re.compile(r",(\s*,)+"), ","),
    (re.compile(r"^[\s,]+|[\s,]+$"), ""),
)
SENTENCE = re.compile(r"[^.!?…]+(?:[.!?…]+[\"'”’)\]]*|$)|[.!?…]+")
CLAUSE_BREAK = re.compile(r"(?<=[,;:–—])\s+")


def spoken(text):
    """Whether the text has a letter or digit worth reading."""
    return any(char.isalnum() for char in text)


def speech_text(markdown):
    """Turn Markdown into plain reading text like the web client; code blocks and links are not read."""
    lines, fence = [], None
    text = unicodedata.normalize("NFC", str(markdown or ""))
    for line in re.sub(r"\r\n?", "\n", text).split("\n"):
        marker = FENCE.match(line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = None
            continue
        if marker:
            fence = marker[1]
            lines.append("Bỏ qua khối code.")
            continue
        if TABLE_RULE.match(line) or THEMATIC_BREAK.match(line):
            continue
        for pattern, replacement in SPEECH_STEPS:
            line = pattern.sub(replacement, line)
        if not line or not spoken(line):
            continue
        if not re.search(r"[.!?…:;,]$", line):
            line += "."
        lines.append(line)
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


def weight(text):
    """Spoken weight of a piece: digits grow into words when the server normalizes numbers."""
    return len(text) + 4 * len(re.findall(r"[0-9]", text))


def pack(parts, limit):
    """Greedily join parts while each joined piece stays within the weight limit."""
    out, current = [], ""
    for part in parts:
        if not part:
            continue
        joined = f"{current} {part}" if current else part
        if current and weight(joined) > limit:
            out.append(current)
            current = part
        else:
            current = joined
    if current:
        out.append(current)
    return out


def split_long(sentence, limit):
    """Split one over-long sentence at clause marks, then at spaces, then inside a word."""
    if weight(sentence) <= limit:
        return [sentence]
    out = []
    for clause in pack(CLAUSE_BREAK.split(sentence), limit):
        if weight(clause) <= limit:
            out.append(clause)
            continue
        words, step = [], max(1, limit // 5)
        for word in clause.split(" "):
            if weight(word) <= limit:
                words.append(word)
            else:
                words.extend(word[i : i + step] for i in range(0, len(word), step))
        out.extend(pack(words, limit))
    return out


def speech_chunks(text, max_chars=MAX_CHUNK_CHARS, max_sentences=MAX_CHUNK_SENTENCES):
    """Split reading text into ordered TTS requests at sentence boundaries, each within the server bounds."""
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if not clean:
        return []
    sentences = [
        part.strip() for part in (SENTENCE.findall(clean) or [clean]) if part.strip()
    ]
    chunks, current, size = [], [], 0
    for sentence in sentences:
        for piece in split_long(sentence, max_chars):
            cost = weight(piece)
            if current and (
                size + 1 + cost > max_chars or len(current) >= max_sentences
            ):
                chunks.append(" ".join(current))
                current, size = [], 0
            size += (1 if current else 0) + cost
            current.append(piece)
    if current:
        chunks.append(" ".join(current))
    return [
        chunk
        for chunk in chunks
        if spoken(chunk) and len(chunk.encode("utf-8")) <= MAX_SPEAK_BYTES
    ]


def wave_header(pcm_length):
    """Return the canonical 44-byte header of a 16 kHz mono 16-bit PCM WAV."""
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + pcm_length,
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        RATE,
        RATE * 2,
        2,
        16,
        b"data",
        pcm_length,
    )


def read_bounded(path, limit, too_large):
    """Read one regular file of at most limit bytes without blocking on a FIFO or device."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ClientError("input_not_regular_file", 2)
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise ClientError(too_large, 2)
    return value


def canonical_wav(raw, max_seconds=MAX_RECORD_SECONDS, max_bytes=MAX_WAV_BYTES):
    """Rewrap a 16 kHz mono 16-bit PCM WAV with the exact header the server accepts; never resample."""
    try:
        with wave.open(io.BytesIO(raw), "rb") as reader:
            if (
                reader.getcomptype() != "NONE"
                or reader.getnchannels() != 1
                or reader.getsampwidth() != 2
                or reader.getframerate() != RATE
            ):
                raise ClientError("voice_wav_format_unsupported", 2)
            frames = reader.getnframes()
            pcm = reader.readframes(frames)
    except (wave.Error, EOFError, struct.error):
        raise ClientError("voice_wav_format_unsupported", 2) from None
    if len(pcm) != frames * 2:
        raise ClientError("voice_wav_format_unsupported", 2)
    if frames < MIN_SAMPLES:
        raise ClientError("voice_audio_too_short", 2)
    if frames > max_seconds * RATE or 44 + len(pcm) > max_bytes:
        raise ClientError("voice_audio_too_long", 2)
    return wave_header(len(pcm)) + pcm


def returned_pcm(encoded):
    """Decode one returned base64 canonical WAV into its PCM bytes, refusing anything else."""
    if not isinstance(encoded, str) or not encoded or len(encoded) > MAX_AUDIO_BASE64:
        raise ClientError("voice_invalid_result", 6)
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise ClientError("voice_invalid_result", 6) from None
    pcm = raw[44:]
    if len(raw) < 46 or len(pcm) % 2 or raw[:44] != wave_header(len(pcm)):
        raise ClientError("voice_invalid_result", 6)
    return pcm


def write_exclusive(path, data, mode=0o600):
    """Create a new file without overwriting an existing file or following a final symlink."""
    try:
        descriptor = os.open(
            path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode
        )
    except FileExistsError:
        raise ClientError("output_exists", 5) from None
    with os.fdopen(descriptor, "wb") as output:
        output.write(data)


def play_wav(data, *, which=shutil.which, run=subprocess.run):
    """Play one WAV through the first available local player; nothing is kept afterwards."""
    player = next((path for path in map(which, PLAYERS) if path), None)
    if player is None:
        raise ClientError("audio_player_unavailable", 6)
    with tempfile.TemporaryDirectory(prefix="aevra-voice-") as directory:
        target = Path(directory) / "speech.wav"
        write_exclusive(target, data)
        try:
            completed = run(
                [player, str(target)],
                check=False,
                timeout=PLAY_TIMEOUT_SECONDS,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise ClientError("voice_audio_failed", 6) from None
    if completed.returncode != 0:
        raise ClientError("voice_audio_failed", 6)
    LOGGER.info("cli_voice_played player=%s", Path(player).name)


def pause(seconds):
    """Wait between status polls."""
    time.sleep(seconds)


def clock():
    """Monotonic seconds for the prepare deadline."""
    return time.monotonic()


class VoiceClient:
    """Drive one voice group like the web VoiceController: prepare once, poll, run one operation at a time."""

    def __init__(self, client, *, sleep=None, now=None, uuid=None):
        """Bind the authenticated harness client; clocks are injectable for tests."""
        self.client = client
        self.sleep, self.now = sleep or pause, now or clock
        self.uuid = uuid or (lambda: str(uuid4()))
        self.prepared = False

    def capabilities(self):
        """Return the /status voice block, refusing a stack that runs without voice."""
        status = self.client.request("GET", PREFIX + "/status")
        voice = status.get("voice") if isinstance(status, dict) else None
        if not isinstance(voice, dict):
            raise ClientError("invalid_server_response", 6)
        return voice

    def require(self, mode=None):
        """Refuse before any voice request when the stack has no voice or not this mode."""
        voice = self.capabilities()
        if voice.get("enabled") is not True:
            reason = voice.get("reason")
            raise ClientError(
                "voice_unavailable", 6, reason if reason in OFF_REASONS else None
            )
        if mode is not None and voice.get(mode) is not True:
            raise ClientError(f"voice_{mode}_unavailable", 6)
        return voice

    def status(self):
        """Read the non-content voice status of this credential's group."""
        status = self.client.request("GET", PREFIX + "/voice/status")
        if not isinstance(status, dict) or not isinstance(status.get("state"), str):
            raise ClientError("invalid_server_response", 6)
        return status

    def prepare(self):
        """Ask the server to reserve residency and load the voice models (empty body)."""
        LOGGER.info("cli_voice_prepare_requested")
        self.prepared = True
        status = self.client.request("POST", PREFIX + "/voice/prepare")
        if not isinstance(status, dict) or not isinstance(status.get("state"), str):
            raise ClientError("invalid_server_response", 6)
        return status

    def release(self):
        """Release this credential's group and free the GPU ("Tắt giọng nói")."""
        result = self.client.request("POST", PREFIX + "/voice/release")
        LOGGER.info("cli_voice_released")
        return result

    def ensure_ready(self, kind=None):
        """Return only a ready group, preparing once and polling busy, preparing and retiring states.

        Without a kind any ready group will do; its status says when dictation was left out.
        """
        status = self.status()
        deadline = self.now() + PREPARE_TIMEOUT_SECONDS
        prepared = renewed = False
        while True:
            state = status["state"]
            if state == "ready":
                remaining = status.get("operations_remaining")
                if (
                    kind is None
                    or not isinstance(remaining, dict)
                    or remaining.get(kind) != 0
                ):
                    return status
                if prepared:
                    # Loaded just now without this kind: too little free VRAM for dictation.
                    raise ClientError("voice_gpu_busy", 7)
                if renewed:
                    return status
                left = status.get("preparations_remaining")
                if type(left) is not int or left <= 0:
                    # Releasing now would only take the other kind away as well.
                    raise ClientError("voice_rate_limited", 7)
                # This group used up its calls for this kind; a fresh Prepare renews them.
                renewed = True
                self.release()
                status = self.status()
                continue
            if state in {"idle", "error"}:
                error = status.get("error")
                if error == "retirement_unverified":
                    raise ClientError("voice_retirement_unverified", 6)
                if prepared:
                    released = status.get("released")
                    if released in RELEASE_REASONS:
                        raise ClientError("voice_released_" + released, 5)
                    code = error if error in STATUS_ERRORS else "dependency_failed"
                    raise ClientError("voice_" + code, 6)
                remaining = status.get("preparations_remaining")
                if type(remaining) is not int or remaining <= 0:
                    raise ClientError("voice_rate_limited", 7)
                prepared = True
                status = self.prepare()
                continue
            if state not in WAITING:
                raise ClientError("invalid_server_response", 6)
            if self.now() > deadline:
                raise ClientError("voice_timeout", 7)
            self.sleep(POLL_SECONDS)
            status = self.status()

    def submit(self, kind, *, content=None, payload=None, media=None, limit=None):
        """Send one operation with a fresh X-Voice-Id; a busy refusal is polled out and retried once."""
        for attempt in range(SUBMIT_ATTEMPTS):
            operation = self.uuid()
            headers = {"X-Voice-Id": operation}
            if media is not None:
                headers["Content-Type"] = media
            try:
                value = self.client.request(
                    "POST",
                    PREFIX + f"/voice/{kind}",
                    payload,
                    content=content,
                    headers=headers,
                    timeout=OPERATION_TIMEOUT_SECONDS,
                    limit=limit or RESPONSE_LIMIT,
                )
            except ClientError as error:
                # A busy refusal comes before the body is admitted, so the group stays ready.
                if error.code != "voice_busy" or attempt + 1 == SUBMIT_ATTEMPTS:
                    raise
                LOGGER.info("cli_voice_busy_retry kind=%s", kind)
                self.ensure_ready(kind)
                continue
            if not isinstance(value, dict) or value.get("id") != operation:
                raise ClientError("voice_invalid_result", 6)
            return value

    def transcribe(self, wav):
        """Recognize one canonical WAV and return the reviewed-by-owner transcript text."""
        self.ensure_ready("transcribe")
        value = self.submit("transcribe", content=wav, media="audio/wav")
        text = value.get("transcript")
        text = text.strip() if isinstance(text, str) else ""
        if not text or len(text) > MAX_TRANSCRIPT:
            raise ClientError("voice_invalid_result", 6)
        LOGGER.info("cli_voice_transcribed characters=%d", len(text))
        return dict(transcript=text, server_seconds=value.get("server_seconds"))

    def speak(self, chunks):
        """Synthesize the chunks in order within the group's speak budget and join them into one WAV."""
        if not chunks:
            raise ClientError("voice_nothing_to_read", 2)
        status = self.ensure_ready("speak")
        budget = (status.get("operations_remaining") or {}).get("speak")
        limit = min(len(chunks), budget) if type(budget) is int else len(chunks)
        if limit < 1:
            raise ClientError("voice_closed", 5)
        pcm, skipped = bytearray(), 0
        for chunk in chunks[:limit]:
            try:
                value = self.submit(
                    "speak",
                    payload={"text": chunk},
                    limit=SPEAK_RESPONSE_LIMIT,
                )
            except ClientError as error:
                # The reading policy refused this chunk; the group stays ready, so skip it.
                if error.code != "voice_invalid_input":
                    raise
                skipped += 1
                continue
            pcm.extend(returned_pcm(value.get("audio_base64")))
        if not pcm:
            raise ClientError("voice_nothing_to_read", 2)
        LOGGER.info(
            "cli_voice_spoken chunks=%d spoken=%d skipped=%d",
            len(chunks),
            limit - skipped,
            skipped,
        )
        return dict(
            wav=wave_header(len(pcm)) + bytes(pcm),
            chunks_total=len(chunks),
            chunks_spoken=limit - skipped,
            chunks_skipped=skipped,
            truncated=limit < len(chunks),
            seconds=round(len(pcm) / 2 / RATE, 2),
        )
