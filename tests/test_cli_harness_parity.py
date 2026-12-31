"""Drive the real CLI against the real composed harness routes (fake voice runtime, no models)."""

import base64
import io
import json
import os
import wave

import httpx
import pytest
from fastapi.testclient import TestClient

from apps.cli import main as cli
from apps.cli import voice as cli_voice
from apps.cli.client import ApiClient
from apps.harness import routes
from src.infrastructure.voice.audio import encode_wave
from tests import test_harness_voice_composition as voice_tests

BASE = "http://127.0.0.1:7090"


def wav_file(path, samples=16000):
    """Write a 16 kHz mono PCM16 WAV the way a desktop recorder would."""
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16000)
        writer.writeframes(b"\x03\x00" * samples)
    return path


class Bridge(httpx.BaseTransport):
    """Hand the CLI's sync requests to the in-process TestClient running the ASGI app."""

    def __init__(self, client):
        """Keep the TestClient whose portal runs the app and its lifespan."""
        self.client = client

    def handle_request(self, request):
        """Send one request without redirects and return a fully read response."""
        response = self.client.request(
            request.method,
            str(request.url),
            content=request.read(),
            headers=[
                (name, value)
                for name, value in request.headers.multi_items()
                if name.lower() not in {"host", "content-length"}
            ],
            follow_redirects=False,
        )
        return httpx.Response(
            response.status_code, headers=response.headers, content=response.content
        )


@pytest.fixture
def connected(monkeypatch):
    """Point the CLI at one TestClient transport with the first test principal's bearer."""

    def attach(client, token):
        monkeypatch.setattr(cli, "read_token", lambda path: token)
        monkeypatch.setattr(
            cli,
            "ApiClient",
            lambda url, value: ApiClient(url, value, transport=Bridge(client)),
        )
        monkeypatch.setattr(cli_voice, "pause", lambda seconds: None)

    return attach


def test_cli_dictation_and_read_aloud_through_the_real_voice_routes(
    tmp_path, monkeypatch, auth_settings, connected, capsys
):
    """Prepare with an empty body, transcribe a raw WAV, speak in chunks and release."""

    async def speak(self, text, identity):
        self.calls.append(("speak", text, identity))
        pcm = b"\x04\x00" * (1000 + len(self.calls))
        return dict(audio_base64=base64.b64encode(encode_wave(pcm)).decode())

    monkeypatch.setattr(voice_tests.FakeRuntime, "speak", speak)
    app, harness, inference = voice_tests.build(tmp_path, monkeypatch)
    clip = wav_file(tmp_path / "clip.wav")
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        connected(client, auth_settings["tokens"][0])
        assert cli.main(["voice", "transcribe", str(clip)]) == 0
        assert capsys.readouterr().out.strip() == voice_tests.TRANSCRIPT
        runtime = harness.runtimes[0]
        assert runtime.owner == auth_settings["principals"][0]
        assert runtime.calls[0][:2] == ("transcribe", 32044)
        text = "Câu thứ nhất cần đọc rõ ràng và chậm rãi. " * 6
        out = tmp_path / "speech.wav"
        assert cli.main(["--json", "voice", "speak", text, "-o", str(out)]) == 0
        result = json.loads(capsys.readouterr().out)
        spoken = [call[1] for call in runtime.calls if call[0] == "speak"]
        assert spoken == cli_voice.speech_chunks(cli_voice.speech_text(text))
        assert result["chunks_spoken"] == len(spoken) >= 2
        with wave.open(str(out), "rb") as reader:
            assert (reader.getframerate(), reader.getnchannels()) == (16000, 1)
            assert reader.getnframes() == sum(
                1000 + n for n in range(2, len(spoken) + 2)
            )
        assert cli.main(["--json", "voice", "status"]) == 0
        status = json.loads(capsys.readouterr().out)
        assert status["state"] == "ready"
        assert status["operations_remaining"] == {
            "speak": 24 - len(spoken),
            "transcribe": 23,
        }
        assert cli.main(["--json", "voice", "release"]) == 0
        assert json.loads(capsys.readouterr().out) == {"code": "released"}
        assert runtime.closed
        assert inference.calls == []


def test_cli_voice_on_a_stack_without_voice(
    tmp_path, monkeypatch, auth_settings, connected, capsys
):
    """Without composition the CLI reports the off reason from /status and exits 6."""
    monkeypatch.setenv("ASSISTANT_VOICE_OFF_REASON", "vram_low")
    app, _, _ = voice_tests.build(tmp_path, monkeypatch, voice=False)
    clip = wav_file(tmp_path / "clip.wav")
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        connected(client, auth_settings["tokens"][0])
        assert cli.main(["voice", "transcribe", str(clip)]) == 6
        error = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
        assert error == {"error": "voice_unavailable", "reason": "vram_low"}
        assert cli.main(["status"]) == 0
        assert "Giọng nói: tắt (vram_low)" in capsys.readouterr().out


def test_cli_voice_group_owned_by_another_credential_is_busy(
    tmp_path, monkeypatch, auth_settings, connected, capsys
):
    """A group prepared by the second principal refuses the first one's CLI without waiting."""
    app, _, _ = voice_tests.build(tmp_path, monkeypatch)
    clip = wav_file(tmp_path / "clip.wav")
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        other = auth_settings["headers"][1]
        assert (
            client.post(voice_tests.VOICE + "/prepare", headers=other).status_code
            == 202
        )
        connected(client, auth_settings["tokens"][0])
        assert cli.main(["voice", "transcribe", str(clip)]) == 5
        error = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
        assert error == {"error": "voice_busy"}


def test_cli_chat_attachments_pass_the_real_chat_contract(
    tmp_path, monkeypatch, auth_settings, connected, capsys
):
    """A text attachment accepted by the CLI is accepted by ChatInput and reaches the composer."""

    async def unchecked(*args):
        """Without the questions about orders in the files (test_attached_orders)."""
        return False

    monkeypatch.setattr(routes, "settle_orders", unchecked)
    app, _, inference = voice_tests.build(tmp_path, monkeypatch, voice=False)
    notes = tmp_path / "ghi-chu.md"
    notes.write_text("Quy tắc: luôn trả lời ngắn.\n" * 100)
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        connected(client, auth_settings["tokens"][0])
        argv = ["--json", "chat", "--message", "Tóm tắt", "--attach", str(notes)]
        assert cli.main(argv) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["result"]["choices"][0]["message"]["content"] == "fixture"
        assert inference.calls == ["complete"]


needs_bwrap = pytest.mark.skipif(
    not os.path.exists("/usr/bin/bwrap") or not os.path.exists("/usr/bin/pdftoppm"),
    reason="real sandbox pipeline needs /usr/bin/bwrap and /usr/bin/pdftoppm",
)


@needs_bwrap
def test_cli_attach_extracts_a_native_pdf_through_the_sandbox(
    tmp_path, monkeypatch, auth_settings, connected, capsys
):
    """The raw upload contract (percent-encoded Vietnamese name) is accepted end to end."""
    from tests import test_harness_attachments as attachment_tests

    app, _ = attachment_tests.make_app(tmp_path)
    path = tmp_path / "Báo cáo quý.pdf"
    path.write_bytes(attachment_tests.text_pdf([["Alpha 123"]]))
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        connected(client, auth_settings["tokens"][0])
        assert cli.main(["--json", "attach", str(path)]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["name"] == "Báo cáo quý.pdf"
        assert "Alpha 123" in result["content"]
        assert result["content_trust"] == "untrusted"


def test_wav_written_by_the_stdlib_matches_the_server_decoder():
    """canonical_wav output is exactly what decode_wave accepts for the same PCM."""
    from src.infrastructure.voice.audio import decode_wave

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16000)
        writer.writeframes(b"\x05\x00" * 20000)
    decoded = decode_wave(cli_voice.canonical_wav(buffer.getvalue()))
    assert decoded.sample_count == 20000
