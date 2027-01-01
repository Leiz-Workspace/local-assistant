"""Exercise CLI voice, attachment and status parity with the web client over a mocked harness."""

import base64
import io
import json
import os
import struct
import wave
from uuid import UUID, uuid4

import httpx
import pytest

from apps.cli import attachments as cli_attachments
from apps.cli import main as cli
from apps.cli import voice as cli_voice
from apps.cli.client import ApiClient, ClientError
from apps.harness import routes

TOKEN = "t" * 48
STATUS = dict(
    schema_version=1,
    product="Aevra",
    profile="core",
    model_status="approved",
    workspace_tools=False,
    image_generation=False,
    video_generation=False,
    attachments=dict(pdf=True, image=True, max_upload_bytes=10485760, max_vlm_pages=4),
    voice=dict(
        enabled=True,
        dictation=True,
        read_aloud=True,
        conversation=False,
        max_record_seconds=20,
        max_wav_bytes=640044,
        max_speak_bytes=2048,
    ),
)


def pcm_wave(samples, *, rate=16000, channels=1, width=2, extra=b""):
    """Return a WAV file of silence, optionally with an extra chunk the server would refuse."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(width)
        writer.setframerate(rate)
        writer.writeframes(b"\x01\x00" * samples * channels * (width // 2 or 1))
    raw = buffer.getvalue()
    if extra:
        chunk = b"LIST" + struct.pack("<I", len(extra)) + extra
        body = raw[12:36] + chunk + raw[36:]
        raw = b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WAVE" + body
    return raw


def speech(samples):
    """Return a base64 canonical WAV like the harness speak route."""
    pcm = b"\x02\x00" * samples
    return base64.b64encode(cli_voice.wave_header(len(pcm)) + pcm).decode()


class Harness:
    """A scripted harness: each route pops queued responses and every request is recorded."""

    def __init__(self, status=None):
        """Start with the given /status body and no queued voice responses."""
        self.status = json.loads(json.dumps(status or STATUS))
        self.routes, self.requests = {}, []

    def queue(self, method, path, *responses):
        """Queue responses (status, body) for one route; the last one repeats."""
        self.routes.setdefault((method, path), []).extend(responses)

    def __call__(self, request):
        """Answer one request from the script, failing loudly for unscripted routes."""
        self.requests.append(request)
        assert request.headers["authorization"] == "Bearer " + TOKEN
        key = (request.method, request.url.path)
        if key == ("GET", "/api/v1/harness/status") and key not in self.routes:
            return httpx.Response(200, json=self.status)
        queued = self.routes.get(key)
        assert queued, f"unscripted request {key}"
        status, body = queued.pop(0) if len(queued) > 1 else queued[0]
        if callable(body):
            body = body(request)
        return httpx.Response(status, json=body)

    def paths(self, method=None):
        """Return the request paths in order, optionally for one method."""
        return [
            r.url.path.removeprefix("/api/v1/harness")
            for r in self.requests
            if method is None or r.method == method
        ]


@pytest.fixture
def harness(monkeypatch):
    """Route every CLI ApiClient to one scripted harness and skip real waiting."""
    server = Harness()
    monkeypatch.setattr(cli, "read_token", lambda path: TOKEN)
    monkeypatch.setattr(
        cli,
        "ApiClient",
        lambda url, token: ApiClient(
            url, token, transport=httpx.MockTransport(lambda r: server(r))
        ),
    )
    monkeypatch.setattr(cli_voice, "pause", lambda seconds: None)
    return server


def error_of(capsys):
    """Return the CLI's JSON error line from stderr."""
    lines = [
        line for line in capsys.readouterr().err.splitlines() if line.startswith("{")
    ]
    return json.loads(lines[-1])


def ready(**remaining):
    """A ready voice status with the given remaining operations."""
    operations = {"transcribe": 24, "speak": 24, **remaining}
    return dict(
        state="ready",
        remaining=min(operations.values()),
        operations_remaining=operations,
        preparations_remaining=2,
        released=None,
        error=None,
    )


IDLE = dict(state="idle", preparations_remaining=3, released=None, error=None)
PREPARING = dict(state="preparing", preparations_remaining=2, released=None, error=None)


def echo_transcript(text="xin chào"):
    """A transcribe response that echoes the operation id."""
    return lambda request: dict(
        id=request.headers["x-voice-id"], transcript=text, server_seconds=1.5
    )


# --- WAV and chunking -------------------------------------------------------------------


def test_wav_with_extra_chunks_is_rewrapped_with_the_canonical_header_unchanged_pcm():
    """A LIST chunk is dropped; the PCM samples and rate are never altered."""
    raw = pcm_wave(16000, extra=b"INFOISFT\x05\x00\x00\x00test\x00\x00")
    wav = cli_voice.canonical_wav(raw)
    assert wav[:44] == cli_voice.wave_header(32000)
    assert wav[44:] == b"\x01\x00" * 16000
    assert wav == cli_voice.canonical_wav(pcm_wave(16000))


@pytest.mark.parametrize(
    "raw",
    [
        pcm_wave(16000, channels=2),
        pcm_wave(16000, rate=8000),
        pcm_wave(48000, rate=48000),
        b"RIFF" + b"\x00" * 60,
        b"not a wav at all",
        pcm_wave(16000)[:-2000],
    ],
    ids=["stereo", "8k", "48k", "garbage-riff", "text", "truncated"],
)
def test_wav_outside_the_recorder_format_is_refused(raw):
    """Only 16 kHz mono 16-bit PCM is accepted; nothing is resampled."""
    with pytest.raises(ClientError) as raised:
        cli_voice.canonical_wav(raw)
    assert (raised.value.code, raised.value.exit_code) == (
        "voice_wav_format_unsupported",
        2,
    )


def test_eight_bit_wav_is_refused():
    """An 8-bit WAV has the wrong sample width."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(1)
        writer.setframerate(16000)
        writer.writeframes(b"\x80" * 16000)
    with pytest.raises(ClientError, match="voice_wav_format_unsupported"):
        cli_voice.canonical_wav(buffer.getvalue())


@pytest.mark.parametrize(
    "samples, code",
    [(15999, "voice_audio_too_short"), (320001, "voice_audio_too_long")],
)
def test_wav_duration_bounds_match_the_web_recorder(samples, code):
    """One to twenty seconds: one sample outside either bound is refused."""
    with pytest.raises(ClientError, match=code):
        cli_voice.canonical_wav(pcm_wave(samples))


def test_wav_duration_boundaries_are_accepted_and_server_limits_tighten_them():
    """Exactly 1 s and 20 s pass; a smaller server limit is honoured."""
    assert len(cli_voice.canonical_wav(pcm_wave(16000))) == 32044
    assert len(cli_voice.canonical_wav(pcm_wave(320000))) == 640044
    with pytest.raises(ClientError, match="voice_audio_too_long"):
        cli_voice.canonical_wav(pcm_wave(16001 * 5), max_seconds=5)


def test_speech_chunks_stay_within_server_bounds_and_keep_order():
    """Long Markdown is cleaned, code is not read, and every chunk fits one TTS request."""
    text = cli_voice.speech_text(
        "# Tiêu đề\n\n```py\nprint(1)\n```\n" + "Câu số 123 rất dài. " * 60
    )
    chunks = cli_voice.speech_chunks(text)
    assert text.startswith("Tiêu đề. Bỏ qua khối code.")
    assert len(chunks) > 10
    assert all(len(c.encode()) <= cli_voice.MAX_SPEAK_BYTES for c in chunks)
    assert all(cli_voice.weight(c) <= cli_voice.MAX_CHUNK_CHARS for c in chunks)
    assert " ".join(chunks) == text
    assert cli_voice.speech_chunks("   ") == []
    assert cli_voice.speech_text("| --- | --- |\n***") == ""


def test_returned_audio_must_be_a_canonical_wav():
    """Invalid base64, foreign headers and oversized audio are invalid results."""
    assert cli_voice.returned_pcm(speech(10)) == b"\x02\x00" * 10
    foreign = base64.b64encode(pcm_wave(16000, rate=24000)).decode()
    for value in ("@@@", foreign, "", None, "A" * (cli_voice.MAX_AUDIO_BASE64 + 4)):
        with pytest.raises(ClientError, match="voice_invalid_result"):
            cli_voice.returned_pcm(value)


# --- voice transcribe --------------------------------------------------------------------


def test_transcribe_prepares_polls_and_posts_the_canonical_wav(
    harness, tmp_path, capsys
):
    """Idle -> prepare -> preparing -> ready, then one raw WAV with a fresh operation id."""
    path = tmp_path / "clip.wav"
    path.write_bytes(pcm_wave(16000, extra=b"INFOjunk"))
    harness.queue(
        "GET",
        "/api/v1/harness/voice/status",
        (200, IDLE),
        (200, PREPARING),
        (200, ready()),
    )
    harness.queue("POST", "/api/v1/harness/voice/prepare", (202, PREPARING))
    harness.queue("POST", "/api/v1/harness/voice/transcribe", (200, echo_transcript()))
    assert cli.main(["voice", "transcribe", str(path)]) == 0
    assert capsys.readouterr().out == "xin chào\n"
    assert harness.paths() == [
        "/status",
        "/voice/status",
        "/voice/prepare",
        "/voice/status",
        "/voice/status",
        "/voice/transcribe",
    ]
    post = harness.requests[-1]
    assert post.headers["content-type"] == "audio/wav"
    assert str(UUID(post.headers["x-voice-id"])) == post.headers["x-voice-id"]
    assert post.content == cli_voice.canonical_wav(pcm_wave(16000))
    assert harness.requests[2].content == b""


def test_transcribe_json_mode_returns_the_transcript_object(harness, tmp_path, capsys):
    """Machine output keeps the transcript and server timing."""
    path = tmp_path / "clip.wav"
    path.write_bytes(pcm_wave(16000))
    harness.queue("GET", "/api/v1/harness/voice/status", (200, ready()))
    harness.queue("POST", "/api/v1/harness/voice/transcribe", (200, echo_transcript()))
    assert cli.main(["--json", "voice", "transcribe", str(path)]) == 0
    assert json.loads(capsys.readouterr().out) == dict(
        transcript="xin chào", server_seconds=1.5
    )


@pytest.mark.parametrize(
    "reason, expected",
    [
        ("vram_low", "vram_low"),
        ("operator_disabled", "operator_disabled"),
        ("PRIVATE", None),
    ],
)
def test_voice_disabled_stack_refuses_before_any_voice_request(
    harness, tmp_path, capsys, reason, expected
):
    """A stack without voice exits 6 with only an allowlisted reason."""
    harness.status["voice"] = dict(enabled=False, dictation=False, reason=reason)
    path = tmp_path / "clip.wav"
    path.write_bytes(pcm_wave(16000))
    assert cli.main(["voice", "transcribe", str(path)]) == 6
    error = error_of(capsys)
    assert error["error"] == "voice_unavailable"
    assert error.get("reason") == expected
    assert harness.paths() == ["/status"]


def test_read_aloud_mode_disabled_is_refused(harness, tmp_path, capsys):
    """A stack with dictation only refuses speak before synthesizing."""
    harness.status["voice"]["read_aloud"] = False
    assert cli.main(["voice", "speak", "Xin chào.", "-o", str(tmp_path / "o.wav")]) == 6
    assert error_of(capsys)["error"] == "voice_read_aloud_unavailable"
    assert harness.paths() == ["/status"]


def test_prepare_rate_limit_is_reported_without_preparing(harness, tmp_path, capsys):
    """Three Prepares per ten minutes: the CLI does not spend or retry one."""
    path = tmp_path / "clip.wav"
    path.write_bytes(pcm_wave(16000))
    harness.queue(
        "GET",
        "/api/v1/harness/voice/status",
        (200, dict(IDLE, preparations_remaining=0)),
    )
    assert cli.main(["voice", "transcribe", str(path)]) == 7
    assert error_of(capsys)["error"] == "voice_rate_limited"
    assert "/voice/prepare" not in harness.paths()


def test_busy_refusal_is_polled_out_and_retried_once_with_a_new_id(
    harness, tmp_path, capsys
):
    """A busy refusal comes before body admission; the CLI waits for ready and resends."""
    path = tmp_path / "clip.wav"
    path.write_bytes(pcm_wave(16000))
    busy = dict(state="busy", preparations_remaining=2, released=None, error=None)
    harness.queue(
        "GET",
        "/api/v1/harness/voice/status",
        (200, ready()),
        (200, busy),
        (200, ready()),
    )
    harness.queue(
        "POST",
        "/api/v1/harness/voice/transcribe",
        (409, {"detail": {"code": "voice_busy"}}),
        (200, echo_transcript()),
    )
    assert cli.main(["voice", "transcribe", str(path)]) == 0
    posts = [r for r in harness.requests if r.url.path.endswith("/transcribe")]
    assert len(posts) == 2
    assert posts[0].headers["x-voice-id"] != posts[1].headers["x-voice-id"]


def test_busy_twice_exits_with_the_conflict_category(harness, tmp_path, capsys):
    """The retry is bounded: a second busy refusal ends the command."""
    path = tmp_path / "clip.wav"
    path.write_bytes(pcm_wave(16000))
    harness.queue("GET", "/api/v1/harness/voice/status", (200, ready()))
    harness.queue(
        "POST",
        "/api/v1/harness/voice/transcribe",
        (409, {"detail": {"code": "voice_busy"}}),
    )
    assert cli.main(["voice", "transcribe", str(path)]) == 5
    assert error_of(capsys)["error"] == "voice_busy"
    assert harness.paths("POST").count("/voice/transcribe") == 2


def test_group_held_by_another_session_is_busy(harness, tmp_path, capsys):
    """The web session owning the group makes /voice/status refuse the CLI credential."""
    path = tmp_path / "clip.wav"
    path.write_bytes(pcm_wave(16000))
    harness.queue(
        "GET", "/api/v1/harness/voice/status", (409, {"detail": {"code": "voice_busy"}})
    )
    assert cli.main(["voice", "transcribe", str(path)]) == 5
    assert error_of(capsys)["error"] == "voice_busy"
    assert harness.paths("POST") == []


def test_prepare_wait_is_bounded(harness, monkeypatch, tmp_path, capsys):
    """A group stuck preparing times out after the web client's 180 s deadline."""
    clock = iter(range(0, 10000, 30))
    monkeypatch.setattr(cli_voice, "clock", lambda: next(clock))
    path = tmp_path / "clip.wav"
    path.write_bytes(pcm_wave(16000))
    harness.queue("GET", "/api/v1/harness/voice/status", (200, IDLE), (200, PREPARING))
    harness.queue("POST", "/api/v1/harness/voice/prepare", (202, PREPARING))
    assert cli.main(["voice", "transcribe", str(path)]) == 7
    assert error_of(capsys)["error"] == "voice_timeout"
    assert harness.paths().count("/voice/status") <= 9
    assert "/voice/transcribe" not in harness.paths()


@pytest.mark.parametrize(
    "after, code, exit_code",
    [
        (dict(IDLE, error="dependency_failed"), "voice_dependency_failed", 6),
        (dict(IDLE, error="memory_low"), "voice_memory_low", 6),
        (dict(IDLE, released="idle"), "voice_released_idle", 5),
        (dict(IDLE, error="retirement_unverified"), "voice_retirement_unverified", 6),
        (dict(IDLE, error="PRIVATE_TEXT"), "voice_dependency_failed", 6),
    ],
)
def test_failed_prepare_is_not_retried(
    harness, tmp_path, capsys, after, code, exit_code
):
    """After one Prepare an idle or error state ends the command with a finite code."""
    path = tmp_path / "clip.wav"
    path.write_bytes(pcm_wave(16000))
    harness.queue("GET", "/api/v1/harness/voice/status", (200, IDLE), (200, after))
    harness.queue("POST", "/api/v1/harness/voice/prepare", (202, PREPARING))
    assert cli.main(["voice", "transcribe", str(path)]) == exit_code
    assert error_of(capsys)["error"] == code
    assert harness.paths("POST") == ["/voice/prepare"]


def test_a_group_prepared_without_dictation_reports_the_busy_gpu(
    harness, tmp_path, capsys
):
    """A fresh group without the ASR sends no audio and is not prepared again."""
    path = tmp_path / "clip.wav"
    path.write_bytes(pcm_wave(16000))
    harness.queue(
        "GET",
        "/api/v1/harness/voice/status",
        (200, IDLE),
        (200, ready(transcribe=0)),
    )
    harness.queue("POST", "/api/v1/harness/voice/prepare", (202, PREPARING))
    assert cli.main(["voice", "transcribe", str(path)]) == 7
    assert error_of(capsys)["error"] == "voice_gpu_busy"
    assert harness.paths("POST") == ["/voice/prepare"]


def test_dictation_without_a_prepare_left_keeps_the_ready_reader(
    harness, tmp_path, capsys
):
    """The group is not released when nothing could replace it."""
    path = tmp_path / "clip.wav"
    path.write_bytes(pcm_wave(16000))
    reader = dict(ready(transcribe=0), preparations_remaining=0)
    harness.queue("GET", "/api/v1/harness/voice/status", (200, reader))
    assert cli.main(["voice", "transcribe", str(path)]) == 7
    assert error_of(capsys)["error"] == "voice_rate_limited"
    assert harness.paths("POST") == []


def test_prepare_accepts_a_group_with_the_reader_alone(harness, capsys):
    """``voice prepare`` succeeds and its status shows that dictation was left out."""
    harness.queue(
        "GET", "/api/v1/harness/voice/status", (200, IDLE), (200, ready(transcribe=0))
    )
    harness.queue("POST", "/api/v1/harness/voice/prepare", (202, PREPARING))
    assert cli.main(["--json", "voice", "prepare"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["operations_remaining"] == {"transcribe": 0, "speak": 24}


def test_used_up_group_is_released_and_renewed_once(harness, tmp_path):
    """A ready group with no transcribe calls left is released and prepared again."""
    path = tmp_path / "clip.wav"
    path.write_bytes(pcm_wave(16000))
    harness.queue(
        "GET",
        "/api/v1/harness/voice/status",
        (200, ready(transcribe=0)),
        (200, IDLE),
        (200, ready()),
    )
    harness.queue("POST", "/api/v1/harness/voice/release", (200, {"code": "released"}))
    harness.queue("POST", "/api/v1/harness/voice/prepare", (202, PREPARING))
    harness.queue("POST", "/api/v1/harness/voice/transcribe", (200, echo_transcript()))
    assert cli.main(["voice", "transcribe", str(path)]) == 0
    assert harness.paths("POST") == [
        "/voice/release",
        "/voice/prepare",
        "/voice/transcribe",
    ]


@pytest.mark.parametrize(
    "body",
    [
        dict(id="00000000-0000-4000-8000-000000000000", transcript="x"),
        "echo-empty",
        "echo-long",
    ],
)
def test_transcript_must_belong_to_the_operation_and_be_bounded(
    harness, tmp_path, capsys, body
):
    """A foreign id, empty transcript or one beyond 8192 characters is an invalid result."""
    if body == "echo-empty":
        body = echo_transcript("   ")
    elif body == "echo-long":
        body = echo_transcript("a" * 8193)
    path = tmp_path / "clip.wav"
    path.write_bytes(pcm_wave(16000))
    harness.queue("GET", "/api/v1/harness/voice/status", (200, ready()))
    harness.queue("POST", "/api/v1/harness/voice/transcribe", (200, body))
    assert cli.main(["voice", "transcribe", str(path)]) == 6
    assert error_of(capsys)["error"] == "voice_invalid_result"


def test_no_speech_maps_to_the_input_category(harness, tmp_path, capsys):
    """The server's 422 voice_no_speech reaches the CLI as exit 2."""
    path = tmp_path / "clip.wav"
    path.write_bytes(pcm_wave(16000))
    harness.queue("GET", "/api/v1/harness/voice/status", (200, ready()))
    harness.queue(
        "POST",
        "/api/v1/harness/voice/transcribe",
        (422, {"detail": {"code": "voice_no_speech"}}),
    )
    assert cli.main(["voice", "transcribe", str(path)]) == 2
    assert error_of(capsys)["error"] == "voice_no_speech"


def test_oversized_or_special_audio_file_is_refused_without_network(
    harness, tmp_path, capsys
):
    """More than 4 MiB, a directory or a FIFO never reaches the server."""
    big = tmp_path / "big.wav"
    big.write_bytes(b"\x00" * (cli_voice.MAX_WAV_INPUT_BYTES + 1))
    assert cli.main(["voice", "transcribe", str(big)]) == 2
    assert error_of(capsys)["error"] == "voice_audio_too_large"
    fifo = tmp_path / "fifo.wav"
    os.mkfifo(fifo)
    assert cli.main(["voice", "transcribe", str(fifo)]) == 2
    assert error_of(capsys)["error"] == "input_not_regular_file"
    assert cli.main(["voice", "transcribe", str(tmp_path / "missing.wav")]) == 2
    assert harness.requests == []


def test_release_flag_releases_even_after_a_failure(harness, tmp_path, capsys):
    """--release frees the GPU after the operation whatever its outcome."""
    path = tmp_path / "clip.wav"
    path.write_bytes(pcm_wave(16000))
    harness.queue("GET", "/api/v1/harness/voice/status", (200, ready()))
    harness.queue(
        "POST",
        "/api/v1/harness/voice/transcribe",
        (504, {"detail": {"code": "voice_timeout"}}),
    )
    harness.queue("POST", "/api/v1/harness/voice/release", (200, {"code": "released"}))
    assert cli.main(["voice", "transcribe", str(path), "--release"]) == 1
    assert error_of(capsys)["error"] == "voice_timeout"
    assert harness.paths("POST")[-1] == "/voice/release"


# --- voice speak, status, prepare, release ----------------------------------------------


def test_speak_posts_chunks_in_order_and_joins_one_wav(harness, tmp_path, capsys):
    """Each chunk is one JSON request; the output is one canonical WAV of all PCM."""
    text = "Câu thứ nhất khá dài để đầy đoạn. " * 8
    chunks = cli_voice.speech_chunks(cli_voice.speech_text(text))
    assert len(chunks) >= 2
    harness.queue("GET", "/api/v1/harness/voice/status", (200, ready()))
    harness.queue(
        "POST",
        "/api/v1/harness/voice/speak",
        (200, lambda r: dict(id=r.headers["x-voice-id"], audio_base64=speech(100))),
    )
    out = tmp_path / "out.wav"
    assert cli.main(["--json", "voice", "speak", text, "-o", str(out)]) == 0
    result = json.loads(capsys.readouterr().out)
    sent = [
        json.loads(r.content) for r in harness.requests if r.url.path.endswith("/speak")
    ]
    assert sent == [{"text": chunk} for chunk in chunks]
    data = out.read_bytes()
    assert data == cli_voice.wave_header(200 * len(chunks)) + b"\x02\x00" * 100 * len(
        chunks
    )
    assert oct(out.stat().st_mode & 0o777) == "0o600"
    assert result["chunks_spoken"] == len(chunks) and not result["truncated"]


def test_speak_stops_at_the_group_budget_and_says_so(harness, tmp_path, capsys):
    """Like the web client, reading stops at the remaining speak budget."""
    text = "Một câu. " * 60
    harness.queue("GET", "/api/v1/harness/voice/status", (200, ready(speak=1)))
    harness.queue(
        "POST",
        "/api/v1/harness/voice/speak",
        (200, lambda r: dict(id=r.headers["x-voice-id"], audio_base64=speech(10))),
    )
    assert (
        cli.main(["--json", "voice", "speak", text, "-o", str(tmp_path / "o.wav")]) == 0
    )
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["truncated"] and result["chunks_spoken"] == 1
    assert "1/" in captured.err
    assert harness.paths("POST") == ["/voice/speak"]


def test_speak_skips_refused_chunks_and_fails_when_nothing_was_read(
    harness, tmp_path, capsys
):
    """A reading-policy refusal skips one chunk; all refused is an input error."""
    harness.queue("GET", "/api/v1/harness/voice/status", (200, ready()))
    harness.queue(
        "POST",
        "/api/v1/harness/voice/speak",
        (422, {"detail": {"code": "voice_invalid_input"}}),
    )
    assert cli.main(["voice", "speak", "Xin chào.", "-o", str(tmp_path / "o.wav")]) == 2
    assert error_of(capsys)["error"] == "voice_nothing_to_read"
    assert not (tmp_path / "o.wav").exists()


@pytest.mark.parametrize(
    "argv, code, exit_code",
    [
        (["voice", "speak", "Xin chào."], "output_required", 2),
        (["voice", "speak", "| --- |", "-o", "OUT"], "voice_nothing_to_read", 2),
        (["voice", "speak", "a" * 65537, "-o", "OUT"], "voice_text_too_large", 2),
        (["voice", "speak", "Xin chào.", "-o", "EXISTING"], "output_exists", 5),
        (["voice", "speak", "Xin chào.", "-o", "MISSING"], "output_dir_missing", 2),
    ],
)
def test_speak_refuses_bad_requests_without_network(
    harness, tmp_path, capsys, argv, code, exit_code
):
    """Missing output, empty reading text, oversized text and an existing file stay local."""
    (tmp_path / "EXISTING").write_bytes(b"keep")
    argv = [
        str(tmp_path / "nodir" / "o.wav")
        if value == "MISSING"
        else str(tmp_path / value)
        if value in {"OUT", "EXISTING"}
        else value
        for value in argv
    ]
    assert cli.main(argv) == exit_code
    assert error_of(capsys)["error"] == code
    assert harness.requests == []
    assert (tmp_path / "EXISTING").read_bytes() == b"keep"


def test_speak_rejects_a_foreign_audio_result(harness, tmp_path, capsys):
    """Audio for another operation id is never written."""
    harness.queue("GET", "/api/v1/harness/voice/status", (200, ready()))
    harness.queue(
        "POST",
        "/api/v1/harness/voice/speak",
        (200, dict(id="00000000-0000-4000-8000-000000000000", audio_base64=speech(10))),
    )
    out = tmp_path / "o.wav"
    assert cli.main(["voice", "speak", "Xin chào.", "-o", str(out)]) == 6
    assert error_of(capsys)["error"] == "voice_invalid_result"
    assert not out.exists()


def test_speak_reads_stdin_with_a_bound(harness, monkeypatch, tmp_path, capsys):
    """'-' reads the text from stdin, refusing more than 64 KiB."""

    class Stdin:
        def __init__(self, data):
            self.buffer = io.BytesIO(data)

    monkeypatch.setattr(cli.sys, "stdin", Stdin(b"a" * 65537))
    assert cli.main(["voice", "speak", "-", "-o", str(tmp_path / "o.wav")]) == 2
    assert error_of(capsys)["error"] == "voice_text_too_large"
    assert harness.requests == []


def test_play_uses_a_local_player_and_removes_the_temporary_file(tmp_path):
    """The WAV is handed to the first available player and deleted afterwards."""
    seen = {}

    def run(argv, **options):
        seen["argv"], seen["data"] = argv, open(argv[1], "rb").read()

        class Done:
            returncode = 0

        return Done()

    cli_voice.play_wav(
        b"RIFFdata",
        which=lambda name: "/usr/bin/" + name if name == "aplay" else None,
        run=run,
    )
    assert seen["argv"][0] == "/usr/bin/aplay" and seen["data"] == b"RIFFdata"
    assert not os.path.exists(seen["argv"][1])


def test_play_without_player_or_with_a_failing_player_is_reported():
    """No player exits 6; a non-zero player exit is an audio failure."""
    with pytest.raises(ClientError, match="audio_player_unavailable"):
        cli_voice.play_wav(b"x", which=lambda name: None)

    class Failed:
        returncode = 1

    with pytest.raises(ClientError, match="voice_audio_failed"):
        cli_voice.play_wav(
            b"x", which=lambda name: "/bin/p", run=lambda *a, **k: Failed()
        )


def test_voice_status_on_a_stack_without_voice_is_not_an_error(harness, capsys):
    """voice status reports the off reason with exit 0 and no voice request."""
    harness.status["voice"] = dict(enabled=False, reason="gpu_unknown")
    assert cli.main(["--json", "voice", "status"]) == 0
    assert json.loads(capsys.readouterr().out) == dict(
        enabled=False, reason="gpu_unknown", state="unavailable"
    )
    assert harness.paths() == ["/status"]


def test_voice_status_prepare_and_release_use_the_voice_routes(harness, capsys):
    """status reads, prepare waits for ready, release posts an empty body."""
    harness.queue(
        "GET",
        "/api/v1/harness/voice/status",
        (200, IDLE),
        (200, IDLE),
        (200, ready()),
    )
    harness.queue("POST", "/api/v1/harness/voice/prepare", (202, PREPARING))
    harness.queue("POST", "/api/v1/harness/voice/release", (200, {"code": "released"}))
    assert cli.main(["--json", "voice", "status"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "idle"
    assert cli.main(["--json", "voice", "prepare"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "ready"
    assert cli.main(["--json", "voice", "release"]) == 0
    assert json.loads(capsys.readouterr().out) == {"code": "released"}
    assert [r.content for r in harness.requests if r.method == "POST"] == [b"", b""]


# --- attachments ------------------------------------------------------------------------


def extracted(name="tai-lieu.pdf", content="Attached text", **extra):
    """An extraction response like the harness route."""
    body = dict(
        name=name,
        content=content,
        size=len(content.encode()),
        media_type="application/pdf",
        page_count=1,
        included_pages=[1],
        vlm_pages=[],
        omitted_pages=[],
        truncated=False,
        review_required=False,
        content_trust="untrusted",
    )
    return dict(body, **extra)


def test_attach_uploads_the_raw_body_with_the_web_upload_contract(
    harness, tmp_path, capsys
):
    """Raw bytes, percent-encoded display name header and the suffix's media type."""
    path = tmp_path / "Báo cáo 50%.pdf"
    path.write_bytes(b"%PDF-1.7 body")
    harness.queue(
        "POST",
        "/api/v1/harness/attachments/extract",
        (200, extracted("Báo cáo 50_.pdf")),
    )
    assert cli.main(["attach", str(path)]) == 0
    assert capsys.readouterr().out == "Attached text\n"
    upload = harness.requests[-1]
    assert upload.content == b"%PDF-1.7 body"
    assert upload.headers["content-type"] == "application/pdf"
    assert upload.headers["x-aevra-filename"] == "B%C3%A1o%20c%C3%A1o%2050_.pdf"
    assert "B%C3%A1o" not in str(upload.url)


@pytest.mark.parametrize(
    "name, media",
    [
        (
            "bao-cao.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
        (
            "so-lieu.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
        (
            "slide.pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ),
    ],
)
def test_attach_uploads_office_files_when_the_server_offers_them(
    harness, tmp_path, capsys, name, media
):
    """DOCX, XLSX and PPTX go to the extraction route with their exact media type (ADR-202)."""
    harness.status["attachments"] = dict(harness.status["attachments"], office=True)
    path = tmp_path / name
    path.write_bytes(b"PK\x03\x04 office")
    harness.queue("POST", "/api/v1/harness/attachments/extract", (200, extracted(name)))
    assert cli.main(["attach", str(path)]) == 0
    assert capsys.readouterr().out == "Attached text\n"
    upload = harness.requests[-1]
    assert upload.headers["content-type"] == media
    assert upload.content == b"PK\x03\x04 office"


def test_attach_output_is_exclusive_and_omits_content_from_stdout(
    harness, tmp_path, capsys
):
    """-o writes the text privately; an existing target is refused before upload."""
    path = tmp_path / "scan.png"
    path.write_bytes(b"\x89PNG data")
    harness.queue(
        "POST",
        "/api/v1/harness/attachments/extract",
        (200, extracted("scan.png", review_required=True, vlm_pages=[1])),
    )
    out = tmp_path / "scan.txt"
    assert cli.main(["attach", str(path), "-o", str(out)]) == 0
    captured = capsys.readouterr()
    assert out.read_text() == "Attached text"
    assert "Attached text" not in captured.out
    assert "OCR" in captured.err
    harness.requests.clear()
    assert cli.main(["attach", str(path), "-o", str(out)]) == 5
    assert error_of(capsys)["error"] == "output_exists"
    assert harness.requests == []


@pytest.mark.parametrize(
    "name, capabilities, code, exit_code",
    [
        ("notes.doc", dict(pdf=True, image=True), "attachments_unavailable", 6),
        ("notes.docx", dict(pdf=True, image=True), "attachments_unavailable", 6),
        ("photo.jpg", dict(pdf=True, image=False), "vision_unavailable", 6),
        ("paper.pdf", dict(pdf=False, image=False), "attachments_unavailable", 6),
    ],
)
def test_attach_refuses_what_the_server_would_refuse_before_upload(
    harness, tmp_path, capsys, name, capabilities, code, exit_code
):
    """Unsupported types, a profile without vision and a stack without the sandbox stay local."""
    if capabilities is not None:
        harness.status["attachments"] = dict(
            capabilities, max_upload_bytes=10485760, max_vlm_pages=0
        )
    path = tmp_path / name
    path.write_bytes(b"data")
    assert cli.main(["attach", str(path)]) == exit_code
    assert error_of(capsys)["error"] == code
    assert "/attachments/extract" not in harness.paths()


def test_attach_size_bounds_follow_the_server_capability(harness, tmp_path, capsys):
    """An empty file and one byte over the advertised upload limit are refused locally."""
    harness.status["attachments"]["max_upload_bytes"] = 8
    exact, over, empty = tmp_path / "a.pdf", tmp_path / "b.pdf", tmp_path / "c.pdf"
    exact.write_bytes(b"x" * 8)
    over.write_bytes(b"x" * 9)
    empty.write_bytes(b"")
    harness.queue("POST", "/api/v1/harness/attachments/extract", (200, extracted()))
    assert cli.main(["attach", str(over)]) == 2
    assert error_of(capsys)["error"] == "attachment_upload_too_large"
    assert cli.main(["attach", str(empty)]) == 2
    assert error_of(capsys)["error"] == "attachment_empty"
    assert "/attachments/extract" not in harness.paths()
    assert cli.main(["attach", str(exact)]) == 0


@pytest.mark.parametrize(
    "status, code, exit_code",
    [
        (429, "attachment_busy", 7),
        (413, "attachment_text_limit", 1),
        (415, "file_type_mismatch", 1),
        (503, "vision_unavailable", 6),
    ],
)
def test_attach_server_refusals_keep_their_code_and_category(
    harness, tmp_path, capsys, status, code, exit_code
):
    """Busy, text limit, type mismatch and vision failures reach the CLI unchanged."""
    path = tmp_path / "a.pdf"
    path.write_bytes(b"%PDF")
    harness.queue(
        "POST",
        "/api/v1/harness/attachments/extract",
        (status, {"detail": {"code": code}}),
    )
    assert cli.main(["attach", str(path)]) == exit_code
    assert error_of(capsys)["error"] == code


def test_safe_upload_name_matches_the_web_client():
    """Values checked against limits.js safeUploadName."""
    cases = {
        "../../etc/x.PDF": "_.._etc_x.pdf",
        "Báo cáo 50%.pdf": "Báo cáo 50_.pdf",
        "con.png": "_con.png",
        " .hidden.jpg": "hidden.jpg",
        "a:b*c?.webp": "a_b_c_.webp",
        "...pdf": "tai-lieu.pdf",
        "Tài liệu quét.JPEG": "Tài liệu quét.jpeg",
    }
    for name, expected in cases.items():
        assert cli_attachments.safe_upload_name(name) == expected
    long = cli_attachments.safe_upload_name("ả" * 200 + ".png")
    assert len(long.encode()) <= 255 and long.endswith(".png")


# --- chat --attach ----------------------------------------------------------------------


def chat_reply(request):
    """A chat completion response."""
    return dict(result=dict(choices=[dict(message=dict(content="ok"))]), context={})


def test_chat_attach_sends_text_and_extracted_files_in_order(harness, tmp_path, capsys):
    """Text files are inline, PDFs are extracted; both go on the turn as attachments."""
    notes, paper = tmp_path / "notes.md", tmp_path / "paper.pdf"
    notes.write_text("# Ghi chú\n")
    paper.write_bytes(b"%PDF")
    harness.queue(
        "POST",
        "/api/v1/harness/attachments/extract",
        (200, extracted("paper.pdf", "PDF text")),
    )
    harness.queue("POST", "/api/v1/harness/chat", (200, chat_reply))
    argv = ["--json", "chat", "--message", "Tóm tắt", "--attach", str(paper)]
    assert cli.main(argv + ["--attach", str(notes)]) == 0
    body = json.loads(harness.requests[-1].content)
    assert body["attachments"] == [
        dict(name="paper.pdf", content="PDF text"),
        dict(name="notes.md", content="# Ghi chú\n"),
    ]
    assert body["messages"] == [dict(role="user", content="Tóm tắt")]


def test_chat_attach_sends_the_kept_file_id_so_tools_open_that_file(
    harness, tmp_path, capsys
):
    """A kept upload's id rides with its attachment; a missing or malformed id is left out."""
    first, second, third = (tmp_path / name for name in ("a.pdf", "b.pdf", "c.pdf"))
    for path in (first, second, third):
        path.write_bytes(b"%PDF")
    kept = "0B0F7A52-3C3E-4C1F-9A43-6F7C1D2E9A10"
    harness.queue(
        "POST",
        "/api/v1/harness/attachments/extract",
        (200, extracted("a.pdf", "Word text", file_id=kept)),
    )
    harness.queue(
        "POST",
        "/api/v1/harness/attachments/extract",
        (200, extracted("b.pdf", "PDF text", file_id=None)),
    )
    harness.queue(
        "POST",
        "/api/v1/harness/attachments/extract",
        (200, extracted("c.pdf", "PDF text", file_id="../../status")),
    )
    harness.queue("POST", "/api/v1/harness/chat", (200, chat_reply))
    argv = ["--json", "chat", "--message", "/read a.pdf"]
    for path in (first, second, third):
        argv += ["--attach", str(path)]
    assert cli.main(argv) == 0
    body = json.loads(harness.requests[-1].content)
    assert body["attachments"] == [
        dict(name="a.pdf", content="Word text", file_id=kept.lower()),
        dict(name="b.pdf", content="PDF text"),
        dict(name="c.pdf", content="PDF text"),
    ]


def test_interactive_chat_keeps_the_files_of_the_first_turn(
    harness, monkeypatch, tmp_path, capsys
):
    """Attachments belong to their turn; later turns carry them as earlier files (ADR-252)."""
    notes = tmp_path / "notes.txt"
    notes.write_text("dữ liệu")
    replies = iter(["một", "hai", "ba", "/image một con mèo", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(replies))
    harness.queue("POST", "/api/v1/harness/chat", (200, chat_reply))
    assert cli.main(["chat", "--attach", str(notes)]) == 0
    bodies = [
        json.loads(r.content) for r in harness.requests if r.url.path.endswith("/chat")
    ]
    file = dict(name="notes.txt", content="dữ liệu")
    assert bodies[0]["attachments"] == [file] and "earlier_files" not in bodies[0]
    for body in bodies[1:3]:
        assert "attachments" not in body and body["earlier_files"] == [file]
    assert "earlier_files" not in bodies[3]


def test_interactive_chat_says_once_which_earlier_file_was_not_read(
    harness, monkeypatch, tmp_path, capsys
):
    notes = tmp_path / "notes.txt"
    notes.write_text("dữ liệu")
    replies = iter(["một", "hai", "ba", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(replies))
    unread = {"earlier_unread": [{"index": 0, "shown": "none"}]}

    def reply(request):
        """As the server: a file already told is not listed again."""
        told = json.loads(request.content)["earlier_files"][0].get("told")
        return chat_reply(request) | {"context": {} if told else unread}

    harness.queue(
        "POST", "/api/v1/harness/chat", (200, chat_reply), (200, reply), (200, reply)
    )
    assert cli.main(["chat", "--attach", str(notes)]) == 0
    assert capsys.readouterr().err.count("lượt này chưa đọc notes.txt.") == 1
    files, named = [{"name": "a.txt"}], {"index": 0, "shown": "part", "named": True}
    note = cli_attachments.unread_note({"earlier_unread": [named]}, files, {"a.txt"})
    assert "chỉ đọc phần đầu của a.txt." in note and "đính kèm lại tệp đó" in note
    kept = cli_attachments.unread_note(
        {"earlier_unread": [{**named, "kept": True}]}, files, set()
    )
    assert "tìm trong cả tệp" in kept and "đính kèm" not in kept
    for context in (None, {}, {"earlier_unread": [{"index": 4, "shown": "none"}]}):
        assert cli_attachments.unread_note(context, files, set()) is None


def test_earlier_files_are_bounded_as_the_server_takes_them():
    """Newest first and once each; a long one by its start, the rest by name; no pictures."""
    sent = [dict(name=f"{n}.txt", content=f"tệp {n}") for n in range(12)]
    rows = cli_attachments.earlier_files([*sent, sent[0]], [], "Tóm tắt")
    assert [row["name"] for row in rows] == [
        "0.txt",
        *(f"{n}.txt" for n in range(11, 2, -1)),
    ]
    assert not any("cut" in row for row in rows)
    old = dict(name="cu.txt", content="cũ " * 13000)
    long = dict(name="dai.txt", content="dòng chữ dài\n" * 4000)
    picture = dict(name="anh.PNG", content="chữ trong ảnh")
    rows = cli_attachments.earlier_files([old, picture, long], [], "x")
    assert [row["name"] for row in rows] == ["dai.txt", "cu.txt"]
    assert rows[0]["cut"] and long["content"].startswith(rows[0]["content"])
    assert rows[1] == {**old, "content": "", "cut": True}
    # Small files go whole before a long one takes the rest, in the order of the list.
    small = [dict(name=f"nho {n}.txt", content=f"{n} " * 900) for n in range(6)]
    rows = cli_attachments.earlier_files([*small, long], [], "x")
    assert [row["name"] for row in rows][:2] == ["dai.txt", "nho 5.txt"]
    assert rows[0]["cut"] and len(rows[0]["content"]) > 5000
    assert rows[1:] == small[::-1]
    body = dict(messages=[dict(role="user", content="x")], earlier_files=rows)
    assert routes.ChatInput.model_validate(body).earlier_files[0].cut
    # A file the message names takes its place before newer ones.
    many = [dict(name="Báo giá.txt", content="giá"), *sent]
    rows = cli_attachments.earlier_files(many, [], "So với bao gia.txt", 0, {"3.txt"})
    assert [row["name"] for row in rows][-2:] == ["3.txt", "Báo giá.txt"]
    assert len(rows) == 10 and rows[-2]["told"] and "told" not in rows[-1]
    # Without room for text the names still go.
    tight = cli_attachments.MAX_REQUEST_BYTES - 1200
    rows = cli_attachments.earlier_files([old], [], "x", tight)
    assert rows == [{**old, "content": "", "cut": True}]
    full = [dict(name="moi.txt", content="x" * 230000)]
    assert cli_attachments.earlier_files([old], full, "x") == rows
    # A file attached again travels with its own turn only.
    assert cli_attachments.earlier_files([old], [old], "x") == []


def test_earlier_files_leave_a_long_conversation_its_room():
    """The whole body stays under the server's limit, line breaks and quotes included."""
    for letters in (30000, 58000, 62000, 65300, 66000):
        rows = [dict(role="user", content="a" * letters) for _ in range(4)]
        for text in ("b" * 60000, 'dòng "x"\n' * 6000, "\x01" * 60000):
            body = dict(messages=rows, preset="fast", context_strategy="evidence-first")
            used = cli_attachments.json_bytes(body)
            sent = [
                dict(name="cu.txt", content="cũ"),
                dict(name="dai.txt", content=text),
            ]
            again = cli_attachments.earlier_files(sent, [], "x", used)
            if again:
                body["earlier_files"] = again
                routes.ChatInput.model_validate(body)
            size = cli_attachments.json_bytes(body)
            assert size <= routes.REQUEST_LIMIT or used > routes.REQUEST_LIMIT - 512
            if letters == 58000 and "\x01" not in text:
                assert [row["name"] for row in again] == ["dai.txt", "cu.txt"]
                assert len(again[0]["content"]) > 15000 and again[1]["content"] == "cũ"
            if letters == 66000:
                assert again == []


def test_the_chat_loop_counts_the_messages_it_sends(harness, tmp_path, monkeypatch):
    notes = tmp_path / "notes.txt"
    notes.write_text("c" * 60000)
    replies = iter([*("a" * 58000 for _ in range(4)), "tiếp", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(replies))
    harness.queue("POST", "/api/v1/harness/chat", (200, chat_reply))
    assert cli.main(["chat", "--attach", str(notes)]) == 0
    sent = [r.content for r in harness.requests if r.url.path.endswith("/chat")]
    assert len(sent) == 5 and max(map(len, sent)) <= routes.REQUEST_LIMIT
    assert json.loads(sent[-1])["earlier_files"][0]["cut"]


def test_chat_attach_limits_match_the_web_composer(harness, tmp_path, capsys):
    """Eleven files, a binary file, an empty file and per-file or total overflow stay local."""
    files = []
    for index in range(11):
        path = tmp_path / f"f{index}.txt"
        path.write_text("x")
        files.append(path)
    argv = ["--json", "chat", "--message", "hi"]
    assert cli.main(argv + [arg for f in files for arg in ("--attach", str(f))]) == 2
    assert error_of(capsys)["error"] == "too_many_attachments"
    binary, empty = tmp_path / "b.txt", tmp_path / "e.txt"
    binary.write_bytes(b"\xff\xfe\x00")
    empty.write_text("  \n")
    for path, code in ((binary, "attachment_not_text"), (empty, "attachment_empty")):
        assert cli.main(argv + ["--attach", str(path)]) == 2
        assert error_of(capsys)["error"] == code
    # This server takes no text, so a long file has nowhere to go.
    header = len("Attached file: Makefile\n\n")
    big = tmp_path / "Makefile"
    big.write_text("y" * (65536 - header + 1))
    assert cli.main(argv + ["--attach", str(big)]) == 2
    assert error_of(capsys)["error"] == "attachment_too_large"
    assert set(harness.paths()) == {"/status"}


def test_ten_long_files_all_go_each_by_its_start(harness, tmp_path, capsys):
    """Over the limit of a message no file is refused: each gets a share and keeps its id."""
    argv = ["--json", "chat", "--message", "So sánh"]
    identifiers = [str(uuid4()) for _ in range(10)]
    for index, identifier in enumerate(identifiers):
        path = tmp_path / f"{index}.pdf"
        path.write_bytes(b"%PDF")
        argv += ["--attach", str(path)]
        content = "Đầu tệp\n\n" + "chữ dài\n" * (5 if index == 3 else 5500)
        harness.queue(
            "POST",
            "/api/v1/harness/attachments/extract",
            (200, extracted(path.name, content, file_id=identifier)),
        )
    harness.queue("POST", "/api/v1/harness/chat", (200, chat_reply))
    assert cli.main(argv) == 0
    body = json.loads(harness.requests[-1].content)
    sent = routes.ChatInput.model_validate(body).attachments
    assert [str(item.file_id) for item in sent] == identifiers
    assert [item.cut for item in sent] == [index != 3 for index in range(10)]
    assert sent[3].content.endswith("chữ dài\n")
    sizes = [cli_attachments.evidence_bytes(i.name, i.content) for i in sent]
    assert sum(sizes) <= cli_attachments.MAX_ATTACHMENTS_TOTAL
    assert min(sizes[:3] + sizes[4:]) > 20000
    assert capsys.readouterr().err.count("Aevra vẫn mở được phần còn lại") == 9


def test_text_files_that_do_not_fit_together_are_kept_by_the_server(
    harness, tmp_path, capsys
):
    """Files read here go to the server when they are cut, where it takes them."""
    argv = ["--json", "chat", "--message", "hi"]
    for index in range(4):
        path = tmp_path / f"t{index}.txt"
        path.write_text(f"{index}\n" * 30000)
        argv += ["--attach", str(path)]
    harness.queue("POST", "/api/v1/harness/chat", (200, chat_reply))
    assert cli.main(argv) == 0
    first = json.loads(harness.requests[-1].content)["attachments"]
    assert all(item["cut"] and "file_id" not in item for item in first)
    assert "Aevra vẫn mở được" not in capsys.readouterr().err
    text_capable(harness)
    for index in range(4):
        answer = extracted(f"t{index}.txt", f"{index}\n" * 30000, file_id=str(uuid4()))
        harness.queue("POST", "/api/v1/harness/attachments/extract", (200, answer))
    assert cli.main(argv) == 0
    second = json.loads(harness.requests[-1].content)["attachments"]
    assert all(item["cut"] and item["file_id"] for item in second)
    routes.ChatInput.model_validate(json.loads(harness.requests[-1].content))


def test_the_client_knows_every_kind_the_server_converts():
    """A kind missing here would be sent as text, such as the source of an RTF file."""
    from src.infrastructure import file_formats as server

    kinds = {
        **dict.fromkeys(server.OFFICE_TARGETS, "office"),
        **dict.fromkeys(server.DRAWINGS | server.PICTURES, "image"),
    }
    for suffix in server.CONVERTED_SUFFIXES:
        kind = cli_attachments.document_kind(f"a.{suffix.upper()}")
        if suffix in kinds:
            assert kind == kinds[suffix], suffix
        assert kind is not None, suffix
    assert cli_attachments.safe_upload_name("a:b.DOC") == "a_b.doc"


def test_other_kinds_and_old_encodings_go_to_the_server(harness, tmp_path, capsys):
    """An old Word file, a file without a known name and an ANSI file are the server's to judge."""
    text_capable(harness)
    files = {
        "don.rtf": rb"{\rtf1 chu}",
        "bang.csv": "Họ tên\n".encode("utf-16"),
        "du-lieu.bin": b"\x00\x01",
    }
    argv = ["--json", "chat", "--message", "hi"]
    note = "Tệp .rtf đã được chuyển sang .docx."
    for name, raw in files.items():
        (tmp_path / name).write_bytes(raw)
        argv += ["--attach", str(tmp_path / name)]
        harness.queue(
            "POST",
            "/api/v1/harness/attachments/extract",
            (200, extracted(name, "chữ", note=note if name == "don.rtf" else None)),
        )
    harness.queue("POST", "/api/v1/harness/chat", (200, chat_reply))
    assert cli.main(argv) == 0
    uploads = [r for r in harness.requests if r.url.path.endswith("/extract")]
    assert [r.content for r in uploads] == list(files.values())
    assert [r.headers["content-type"] for r in uploads] == [
        "application/octet-stream",
        "text/csv",
        "application/octet-stream",
    ]
    told = capsys.readouterr().err
    assert "don.rtf: Tệp .rtf đã được chuyển sang .docx\n" in told
    assert "bang.csv" not in told


def test_text_attachment_at_the_exact_limit_is_sent(harness, tmp_path, capsys):
    """Evidence of exactly 65536 bytes is accepted, like the server."""
    path = tmp_path / "edge.txt"
    path.write_text("y" * (65536 - len("Attached file: edge.txt\n\n")))
    harness.queue("POST", "/api/v1/harness/chat", (200, chat_reply))
    assert cli.main(["--json", "chat", "--message", "hi", "--attach", str(path)]) == 0
    body = json.loads(harness.requests[-1].content)
    item = body["attachments"][0]
    assert cli_attachments.evidence_bytes(item["name"], item["content"]) == 65536


def test_chat_attach_text_overflow_is_found_before_any_extraction(
    harness, tmp_path, capsys
):
    """A too-large text file fails before a slow PDF upload is spent."""
    paper, big = tmp_path / "p.pdf", tmp_path / "Makefile"
    paper.write_bytes(b"%PDF")
    big.write_bytes(b"y" * 70000)
    argv = ["--json", "chat", "--message", "hi", "--attach", str(paper)]
    assert cli.main(argv + ["--attach", str(big)]) == 2
    assert harness.paths() == ["/status"]


# --- status and client ------------------------------------------------------------------


def test_status_summary_shows_profile_model_voice_and_attachments(harness, capsys):
    """The human summary names every capability; --json keeps the raw body."""
    harness.queue("GET", "/api/v1/harness/voice/status", (200, ready()))
    assert cli.main(["status"]) == 0
    text = capsys.readouterr().out
    assert "profile core" in text and "model approved" in text
    assert "PDF có, ảnh có (tối đa 10 MB, 4 trang quét)" in text
    assert "Giọng nói: bật (đọc chính tả, đọc to) · ready" in text
    assert cli.main(["--json", "status"]) == 0
    assert json.loads(capsys.readouterr().out) == harness.status


def test_status_summary_without_voice_or_vision(harness, capsys):
    """A stack without voice shows its reason and never calls the voice route."""
    harness.status["voice"] = dict(enabled=False, reason="operator_disabled")
    harness.status["attachments"] = dict(pdf=False, image=False)
    assert cli.main(["status"]) == 0
    text = capsys.readouterr().out
    assert "Giọng nói: tắt (operator_disabled)" in text
    assert "chỉ tệp văn bản" in text
    assert harness.paths() == ["/status"]


def test_status_summary_survives_a_voice_group_held_elsewhere(harness, capsys):
    """A busy voice status is shown as its code instead of failing status."""
    harness.queue(
        "GET", "/api/v1/harness/voice/status", (409, {"detail": {"code": "voice_busy"}})
    )
    assert cli.main(["status"]) == 0
    assert "· voice_busy" in capsys.readouterr().out


def test_client_raw_body_keeps_the_credential_and_bounds_the_response():
    """Raw content is sent as-is, Authorization cannot be overridden and limits apply."""
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"pad": "x" * 600000})

    client = ApiClient(
        "http://127.0.0.1:7090", TOKEN, transport=httpx.MockTransport(handler)
    )
    with pytest.raises(ClientError, match="invalid_request_headers"):
        client.request(
            "POST", "/x", content=b"a", headers={"authorization": "Bearer x"}
        )
    assert seen == []
    with pytest.raises(ClientError, match="invalid_server_response"):
        client.request(
            "POST", "/x", content=b"raw", headers={"Content-Type": "audio/wav"}
        )
    assert seen[0].content == b"raw"
    assert seen[0].headers["content-type"] == "audio/wav"
    assert seen[0].headers["authorization"] == "Bearer " + TOKEN
    assert client.request("POST", "/x", content=b"raw", limit=700000)["pad"]


# --- audit finding 37: long Markdown/CSV like the web composer -------------------------------


def text_capable(harness, text=True):
    harness.status["attachments"] = dict(
        pdf=True,
        image=True,
        office=True,
        text=text,
        max_upload_bytes=10485760,
        max_vlm_pages=4,
    )


@pytest.mark.parametrize(
    ("name", "media"), [("doanh-thu.csv", "text/csv"), ("ghi-chu.md", "text/markdown")]
)
def test_long_markdown_or_csv_is_cut_by_the_server_like_the_web(
    harness, tmp_path, capsys, name, media
):
    """A 150 KB CSV or Markdown file is uploaded for extraction instead of being refused."""
    text_capable(harness)
    path = tmp_path / name
    body = ("ngày,doanh thu\n" + "2026-01-01,1000\n" * 10000).encode()
    assert len(body) > 150000
    path.write_bytes(body)
    harness.queue(
        "POST",
        "/api/v1/harness/attachments/extract",
        (200, extracted(name, "ngày,doanh thu\n2026-01-01,1000\n", truncated=True)),
    )
    harness.queue("POST", "/api/v1/harness/chat", (200, chat_reply))
    argv = ["--json", "chat", "--message", "Tổng doanh thu?", "--attach", str(path)]
    assert cli.main(argv) == 0
    upload = next(
        r for r in harness.requests if r.url.path.endswith("/attachments/extract")
    )
    assert upload.content == body
    assert upload.headers["content-type"] == media
    assert upload.headers["x-aevra-filename"] == name
    chat = json.loads(harness.requests[-1].content)
    assert chat["attachments"] == [
        dict(name=name, content="ngày,doanh thu\n2026-01-01,1000\n", cut=True)
    ]
    assert "đã cắt bớt" in capsys.readouterr().err


def test_long_markdown_without_server_text_extraction_stays_refused(
    harness, tmp_path, capsys
):
    text_capable(harness, text=False)
    path = tmp_path / "ghi-chu.md"
    path.write_bytes(b"# a\n" * 40000)
    argv = ["--json", "chat", "--message", "hi", "--attach", str(path)]
    assert cli.main(argv) == 2
    assert error_of(capsys)["error"] == "attachment_too_large"
    assert "/attachments/extract" not in harness.paths()


@pytest.mark.parametrize(
    "name", ["log.txt", "app.log", "data.json", "main.py", "Dockerfile"]
)
def test_long_text_and_code_files_go_to_the_server(harness, tmp_path, capsys, name):
    """Sent whole; the server looks into a file whose name says nothing."""
    text_capable(harness)
    path = tmp_path / name
    path.write_bytes(b"y" * 70000)
    harness.queue(
        "POST",
        "/api/v1/harness/attachments/extract",
        (200, extracted(name, "y" * 100, truncated=True)),
    )
    harness.queue("POST", "/api/v1/harness/chat", (200, chat_reply))
    argv = ["--json", "chat", "--message", "hi", "--attach", str(path)]
    assert cli.main(argv) == 0
    upload = next(
        r for r in harness.requests if r.url.path.endswith("/attachments/extract")
    )
    assert upload.headers["content-type"] == (
        "application/octet-stream" if name == "Dockerfile" else "text/plain"
    )
    assert upload.headers["x-aevra-filename"] == name
    assert len(upload.content) == 70000


def test_attach_command_extracts_markdown_and_csv(harness, tmp_path, capsys):
    text_capable(harness)
    path = tmp_path / "bang.csv"
    path.write_text("a,b\n1,2\n")
    harness.queue(
        "POST",
        "/api/v1/harness/attachments/extract",
        (200, extracted("bang.csv", "a,b\n1,2\n")),
    )
    assert cli.main(["attach", str(path)]) == 0
    assert harness.requests[-1].headers["content-type"] == "text/csv"
    assert cli_attachments.safe_upload_name("bảng: số liệu.CSV") == "bảng_ số liệu.csv"
    text_capable(harness, text=False)
    assert cli.main(["attach", str(path)]) == 6
    assert error_of(capsys)["error"] == "attachments_unavailable"


# --- audit findings 31 and 32: interactive chat survives errors ------------------------------


def test_interactive_chat_skips_blank_input_and_survives_a_failed_turn(
    harness, monkeypatch, tmp_path, capsys
):
    """Blank Enter sends nothing; a failed turn keeps the conversation and the next turn goes."""
    notes = tmp_path / "notes.txt"
    notes.write_text("dữ liệu")
    replies = iter(["chào bạn", "", "   ", "câu hỏi lỗi", "câu hỏi tiếp", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(replies))

    def answer(text):
        return lambda request: dict(
            result=dict(choices=[dict(message=dict(content=text))]), context={}
        )

    harness.queue(
        "POST",
        "/api/v1/harness/chat",
        (200, answer("Xin chào")),
        (503, {"detail": {"code": "inference_busy"}}),
        (200, answer("Trả lời tiếp")),
    )
    assert cli.main(["chat", "--attach", str(notes)]) == 0
    captured = capsys.readouterr()
    bodies = [
        json.loads(r.content) for r in harness.requests if r.url.path.endswith("/chat")
    ]
    assert [b["messages"][-1]["content"] for b in bodies] == [
        "chào bạn",
        "câu hỏi lỗi",
        "câu hỏi tiếp",
    ]
    # The failed turn is not kept: the next request carries only the completed pair.
    assert [m["content"] for m in bodies[2]["messages"]] == [
        "chào bạn",
        "Xin chào",
        "câu hỏi tiếp",
    ]
    assert "Trả lời tiếp" in captured.out
    assert "inference_busy" in captured.err
    assert "Hội thoại vẫn được giữ" in captured.err


def test_interactive_chat_returns_attachments_of_a_failed_turn_to_the_next(
    harness, monkeypatch, tmp_path, capsys
):
    notes = tmp_path / "notes.txt"
    notes.write_text("dữ liệu")
    replies = iter(["một", "hai", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(replies))
    harness.queue(
        "POST",
        "/api/v1/harness/chat",
        (504, {"detail": {"code": "stream_timeout"}}),
        (200, chat_reply),
    )
    assert cli.main(["chat", "--attach", str(notes)]) == 0
    bodies = [
        json.loads(r.content) for r in harness.requests if r.url.path.endswith("/chat")
    ]
    assert bodies[1]["attachments"] == [dict(name="notes.txt", content="dữ liệu")]
    assert "gửi lại ở lượt sau" in capsys.readouterr().err


def test_repeated_non_transient_failure_drops_attachments_after_one_turn(
    harness, monkeypatch, tmp_path, capsys
):
    """Round-2 review: a 422 context_overflow caused by the files must not repeat forever."""
    notes = tmp_path / "notes.txt"
    notes.write_text("dữ liệu")
    replies = iter(["một", "hai", "ba", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(replies))

    harness.queue(
        "POST",
        "/api/v1/harness/chat",
        (422, {"detail": {"code": "context_overflow"}}),
        (200, chat_reply),
        (200, chat_reply),
    )
    assert cli.main(["chat", "--attach", str(notes)]) == 0
    err = capsys.readouterr().err
    bodies = [
        json.loads(r.content) for r in harness.requests if r.url.path.endswith("/chat")
    ]
    assert [bool(b.get("attachments")) for b in bodies] == [True, False, False]
    assert "context_overflow" in err
    assert "Đã bỏ 1 tệp đính kèm" in err
    assert "gửi lại ở lượt sau" not in err


def test_detach_command_drops_carried_attachments_locally(
    harness, monkeypatch, tmp_path, capsys
):
    """A transient failure carries the files; /detach drops them without a server call."""
    notes = tmp_path / "notes.txt"
    notes.write_text("dữ liệu")
    replies = iter(["một", "/detach", "/detach", "hai", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(replies))
    harness.queue(
        "POST",
        "/api/v1/harness/chat",
        (503, {"detail": {"code": "inference_busy"}}),
        (200, chat_reply),
    )
    assert cli.main(["chat", "--attach", str(notes)]) == 0
    err = capsys.readouterr().err
    bodies = [
        json.loads(r.content) for r in harness.requests if r.url.path.endswith("/chat")
    ]
    assert len(bodies) == 2
    assert bodies[0]["attachments"] and "attachments" not in bodies[1]
    assert [m["content"] for m in bodies[1]["messages"]] == ["hai"]
    assert "nhập /detach để bỏ chúng" in err
    assert "Đã bỏ 1 tệp đính kèm; lượt sau sẽ không gửi chúng." in err
    assert "Không có tệp đính kèm nào đang chờ gửi." in err


def test_an_upload_that_finds_the_machine_busy_is_explained():
    text = cli.failed_turn_text("attachment_busy")
    assert text.startswith("Máy đang nhận nhiều tệp cùng lúc. Hãy thử lại sau ít phút.")


def test_one_shot_chat_still_fails_with_the_code(harness, capsys):
    harness.queue(
        "POST", "/api/v1/harness/chat", (503, {"detail": {"code": "inference_busy"}})
    )
    assert cli.main(["chat", "--message", "hi"]) == 6
    assert error_of(capsys)["error"] == "inference_busy"


def test_interactive_answer_cannot_drive_the_terminal(harness, monkeypatch, capsys):
    """Model text is escaped like every other CLI output (OSC title, screen clear)."""
    replies = iter(["hi", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(replies))
    hostile = "xin chao \x1b]0;pwned\x07\x1b[2J"
    harness.queue(
        "POST",
        "/api/v1/harness/chat",
        (
            200,
            lambda request: dict(
                result=dict(choices=[dict(message=dict(content=hostile))]),
                context={},
            ),
        ),
    )
    assert cli.main(["chat"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out
    assert "xin chao \\u001b]0;pwned\\u0007\\u001b[2J" in out


@pytest.mark.parametrize(
    "name, counts, expected",
    [
        ("a.pdf", {}, ["còn 36 trang quét đang đọc tiếp"]),
        ("a.pdf", dict(state="waiting"), ["còn 36 trang quét đang đọc tiếp"]),
        (
            "a.pdf",
            dict(state="storage_full"),
            ["36 trang quét chưa đọc (hết chỗ lưu)"],
        ),
        ("a.pdf", dict(state="done"), ["36 trang quét chưa đọc"]),
        ("a.pdf", dict(read=40, state="done"), []),
        (
            "a.pdf",
            dict(read=198, scanned=200, unreadable=2, over_limit=150, state="done"),
            [
                "2 trang quét không đọc được",
                "150 trang quét vượt giới hạn nên không đọc",
            ],
        ),
        ("a.docx", dict(scanned=8), ["còn 4 hình đang đọc tiếp"]),
    ],
)
def test_notes_say_how_many_pages_are_read_later(name, counts, expected):
    """The counts of a kept file replace the plain "chưa đọc" note."""
    pages = dict(
        total=40, scanned=40, read=4, unreadable=0, over_limit=0, state="reading"
    )
    result = extracted(name, pages=dict(pages, **counts), omitted_pages=[5, 6])
    assert cli_attachments.document_notes(result) == expected
    assert cli_attachments.document_notes(dict(result, pages=None)) == [
        "2 trang quét chưa đọc"
    ]
