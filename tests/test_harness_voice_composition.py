"""Exercise harness voice composition: flag, preconditions, boundary, fake runtime, admission and shutdown (ADR-201 S4)."""

import asyncio
import hashlib
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from apps.harness import browser
from apps.harness.assets import PIN, VERSION
from apps.harness.main import compose
from src.application.services import gpu_admission
from src.application.services.voice_pipeline import VoiceError
from src.infrastructure.voice import manifest
from src.infrastructure.voice.audio import encode_wave

PREFIX = "/api/v1/harness"
VOICE = PREFIX + "/voice"
BASE = "http://127.0.0.1:7090"
UI = {"Origin": BASE, "X-Harness-UI": "1"}
PROJECT = Path(__file__).resolve().parents[1]
VOICE_ROUTES = {
    ("GET", VOICE + "/status"),
    ("POST", VOICE + "/prepare"),
    ("POST", VOICE + "/release"),
    ("POST", VOICE + "/transcribe"),
    ("POST", VOICE + "/speak"),
    ("POST", VOICE + "/cancel"),
}
# Distinctive content that must never reach a log line.
TRANSCRIPT = "xin chao ban dang doc chinh ta zqx-transcript"
SPOKEN = "Day la cau tra loi can doc to zqx-spoken."
AUDIO = "UklGRnF4LWF1ZGlvLWJhc2U2NA=="
WAV = encode_wave(b"\0\0" * 16000)


class FixtureInference:
    """Answer chat without any model; an optional gate holds a completion or stream open."""

    def __init__(self):
        """Start with no gate and no recorded calls."""
        self.calls, self.gate, self.started = [], None, asyncio.Event()

    async def complete(self, messages, **options):
        """Return one fixed answer after the optional gate."""
        self.calls.append("complete")
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        return {
            "choices": [{"message": {"content": "fixture"}, "finish_reason": "stop"}]
        }, {"input_tokens": 1}

    async def stream(self, messages, **options):
        """Emit one delta, then wait on the optional gate before finishing."""
        self.calls.append("stream")
        yield b'data: {"choices":[{"delta":{"content":"fixture"}}]}\n\n'
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        yield b"data: [DONE]\n\n"


class FakeRuntime:
    """Stand in for native VAD/ASR/TTS workers and record lifecycle order without models."""

    def __init__(self, harness, settings, owner, admission, lease):
        """Keep the manifest, owner and residency lease the session handed over."""
        self.harness, self.settings, self.owner = harness, settings, owner
        self.admission, self.lease = admission, lease
        self.calls, self.closed = [], False

    async def start(self):
        """Become ready without importing any model SDK."""
        await asyncio.sleep(0)

    def health(self):
        """Report the configured health state."""
        if self.harness.unhealthy:
            raise VoiceError("dependency_failed")

    async def transcribe(self, raw, identity):
        """Record one admitted WAV and return a fixed transcript after the optional gate."""
        self.calls.append(("transcribe", len(raw), identity))
        await self.wait()
        return dict(transcript=TRANSCRIPT, stages=dict(asr=0.01))

    async def speak(self, text, identity):
        """Record one admitted text chunk and return fixed audio after the optional gate."""
        self.calls.append(("speak", text, identity))
        await self.wait()
        return dict(audio_base64=AUDIO, sample_count=16000, stages=dict(tts=0.01))

    async def ask(self, raw, identity):
        """Voice conversation is not composed into the harness."""
        raise AssertionError("mode C is not enabled")

    async def wait(self):
        """Hold the operation open while a test gate is set."""
        self.harness.started.set()
        if self.harness.gate is not None:
            try:
                await self.harness.gate.wait()
            except asyncio.CancelledError:
                self.harness.events.append("operation_cancelled")
                raise

    async def close(self):
        """Prove the residency lease is still held until the runtime has joined."""
        assert self.admission.residency is self.lease
        if self.harness.close_gate is not None:
            self.harness.events.append("voice_runtime_closing")
            await self.harness.close_gate.wait()
        if self.harness.close_fails:
            raise RuntimeError("unjoined")
        self.closed = True
        self.harness.events.append("voice_runtime_closed")


class Harness:
    """Build and record fake runtimes for one composed app."""

    def __init__(self):
        """Start healthy, ungated and with an empty event log."""
        self.runtimes, self.events = [], []
        self.gate, self.started = None, asyncio.Event()
        self.unhealthy = self.close_fails = False
        self.close_gate = None

    def __call__(self, settings, owner, admission, lease):
        """Create one fake runtime bound to the loaded product manifest."""
        runtime = FakeRuntime(self, settings, owner, admission, lease)
        self.runtimes.append(runtime)
        return runtime


def fixture_assets(tmp_path):
    """Write a minimal pinned UI asset tree with a matching receipt."""
    assets = tmp_path / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    index = b"<html><head></head><body>PINNED_UI_FIXTURE</body></html>"
    (assets / "index.html").write_bytes(index)
    (assets / "receipt.json").write_text(
        json.dumps(
            {
                "files": {"index.html": hashlib.sha256(index).hexdigest()},
                "source_pin": PIN,
                "version": VERSION,
            }
        )
    )
    return assets


def product_manifest(tmp_path, **overrides):
    """Write a private product-purpose manifest over a disposable non-neural artifact tree."""
    assets = tmp_path / "voice-assets"
    assets.mkdir(parents=True, exist_ok=True)
    (assets / "neutral.txt").write_text("neutral non-neural test data")
    raw = (assets / "neutral.txt").read_bytes()
    value = dict(
        purpose=manifest.PRODUCT,
        production_activation=True,
        pins=manifest.PINS,
        paths={name: str(assets) for name in manifest.PATHS},
        source_sha256={"src/infrastructure/voice/__init__.py": "0" * 64},
        inventory={
            str(assets): {
                "neutral.txt": {
                    "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }
            }
        },
        reading_binding={
            "speaker_sha256": "a" * 64,
            "reference_codes_sha256": "b" * 64,
        },
    )
    value.update(overrides)
    path = tmp_path / "voice-manifest.json"
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    return path


def enable_voice(monkeypatch, path):
    """Set the explicit single-worker product voice configuration."""
    monkeypatch.setenv("ASSISTANT_VOICE_ENABLED", "1")
    monkeypatch.setenv("WEB_CONCURRENCY", "1")
    monkeypatch.setenv("ASSISTANT_VOICE_PURPOSE", manifest.PRODUCT)
    monkeypatch.setenv("ASSISTANT_VOICE_MANIFEST", str(path))


def build(tmp_path, monkeypatch, *, voice=True, **options):
    """Compose the harness with fixture inference and, when asked, fake-runtime voice."""
    if voice:
        enable_voice(monkeypatch, product_manifest(tmp_path))
    harness, inference = Harness(), FixtureInference()
    app = compose(
        FastAPI(),
        inference=inference,
        asset_root=fixture_assets(tmp_path),
        voice_runtime=harness,
        **options,
    )
    return app, harness, inference


def client(app, port=49001):
    """Open a direct-loopback ASGI client for the composed app."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", port)),
        base_url=BASE,
    )


async def pair(browser_client, settings, index=0):
    """Pair one browser client through the bearer bootstrap and the cookie exchange."""
    response = await browser_client.post(
        PREFIX + "/ui-pairings", headers=settings["headers"][index], json={}
    )
    assert response.status_code == 200
    response = await browser_client.post(
        "/ui/pairings", headers=UI, json={"code": response.json()["code"]}
    )
    assert response.status_code == 200


async def ready(browser_client, headers=UI):
    """Prepare voice and wait until the fake group reports ready."""
    response = await browser_client.post(VOICE + "/prepare", headers=headers)
    assert response.status_code == 202, response.text
    for _ in range(50):
        status = (await browser_client.get(VOICE + "/status", headers=headers)).json()
        if status["state"] == "ready":
            return status
        await asyncio.sleep(0)
    raise AssertionError(status)


async def transcribe(browser_client, operation=None, headers=UI, content=WAV):
    """Submit one WAV for dictation."""
    return await browser_client.post(
        VOICE + "/transcribe",
        headers={
            **headers,
            "Content-Type": "audio/wav",
            "X-Voice-Id": operation or str(uuid4()),
        },
        content=content,
    )


async def speak(browser_client, text=SPOKEN, operation=None, headers=UI):
    """Submit one text chunk for read-aloud."""
    return await browser_client.post(
        VOICE + "/speak",
        headers={**headers, "X-Voice-Id": operation or str(uuid4())},
        json={"text": text},
    )


def code(response):
    """Return the finite error code of a refused request."""
    return response.json()["detail"]["code"]


def route_set(app):
    """List every method and path pair the app publishes, including lazily included routers."""
    return {
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items()
        for method in methods
    }


PROBE = """
import json, sys
from fastapi import FastAPI
from apps.harness.main import compose
app = compose(FastAPI())
routes = sorted([m.upper(), p] for p, ms in app.openapi()["paths"].items() for m in ms)
voice = [m for m in sys.modules if m in {
    "apps.harness.voice",
    "src.infrastructure.voice.native",
    "src.infrastructure.voice.manifest",
    "src.application.services.voice_session",
    "src.application.services.gpu_admission",
}]
print(json.dumps(dict(routes=routes, voice=voice)))
"""


# The browser routes already repeat operation ids across methods; that is not under test here.
@pytest.mark.filterwarnings("ignore:Duplicate Operation ID:UserWarning")
@pytest.mark.parametrize("flag", [None, "0"])
def test_flag_off_keeps_route_set_and_imports_no_voice_module(
    tmp_path, monkeypatch, auth_settings, flag
):
    """Unset or 0 composes exactly the previous routes and never imports the voice stack."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("ASSISTANT_VOICE", "AEVRA_"))
    }
    if flag is not None:
        env["ASSISTANT_VOICE_ENABLED"] = flag
    result = subprocess.run(
        [sys.executable, "-c", PROBE],
        cwd=PROJECT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    probe = json.loads(result.stdout.strip().splitlines()[-1])
    assert probe["voice"] == []
    off = {tuple(item) for item in probe["routes"]}
    assert not any("/voice" in path for _, path in off)
    enabled, _, _ = build(tmp_path, monkeypatch)
    assert route_set(enabled) == off | VOICE_ROUTES


@pytest.mark.asyncio
async def test_permissions_policy_follows_voice_composition(
    tmp_path, monkeypatch, auth_settings
):
    """Documents deny the microphone without voice and allow only same-origin use with it."""
    plain, _, _ = build(tmp_path / "off", monkeypatch, voice=False)
    async with plain.router.lifespan_context(plain), client(plain) as http:
        response = await http.get("/")
        assert response.status_code == 200
        assert (
            response.headers["permissions-policy"]
            == "microphone=(), camera=(), geolocation=()"
        )
    composed, _, _ = build(tmp_path, monkeypatch)
    async with composed.router.lifespan_context(composed), client(composed) as http:
        response = await http.get("/")
        assert (
            response.headers["permissions-policy"]
            == "microphone=(self), camera=(), geolocation=()"
        )
        assert response.headers["x-frame-options"] == "DENY"


def test_policy_helper_requires_the_exact_composition_marker():
    """Only the literal marker set by compose_voice relaxes the microphone policy."""
    app = FastAPI()
    assert browser.permissions_policy(app) == browser.MICROPHONE_DENIED
    app.state.voice_composed = "yes"
    assert browser.permissions_policy(app) == browser.MICROPHONE_DENIED
    app.state.voice_composed = True
    assert browser.permissions_policy(app) == browser.MICROPHONE_SELF


@pytest.mark.parametrize(
    "variable,value,expected",
    [
        ("ASSISTANT_VOICE_ENABLED", "true", "voice_flag_invalid"),
        ("ASSISTANT_VOICE_ENABLED", " 1", "voice_flag_invalid"),
        ("WEB_CONCURRENCY", None, "voice_requires_single_worker"),
        ("WEB_CONCURRENCY", "2", "voice_requires_single_worker"),
        ("ASSISTANT_VOICE_PURPOSE", None, "voice_product_purpose_required"),
        (
            "ASSISTANT_VOICE_PURPOSE",
            "integration_evaluation",
            "voice_product_purpose_required",
        ),
        ("ASSISTANT_VOICE_MANIFEST", None, "voice_manifest_required"),
        (
            "ASSISTANT_VOICE_MANIFEST",
            "relative/manifest.json",
            "voice_manifest_required",
        ),
        ("ASSISTANT_AUTH_FILE", None, "voice_auth_file_required"),
    ],
)
def test_startup_preconditions_refuse_composition(
    tmp_path, monkeypatch, auth_settings, variable, value, expected
):
    """Every missing or wrong voice precondition stops composition before routes exist."""
    enable_voice(monkeypatch, product_manifest(tmp_path))
    if value is None:
        monkeypatch.delenv(variable, raising=False)
    else:
        monkeypatch.setenv(variable, value)
    with pytest.raises(RuntimeError, match=expected):
        compose(FastAPI(), inference=FixtureInference())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["permissions", "evaluation_purpose", "activation_off", "locked"]
)
async def test_unloadable_or_locked_manifest_stops_startup(
    tmp_path, monkeypatch, auth_settings, case
):
    """A manifest the product purpose cannot load, or one another worker holds, stops the lifespan."""
    app, harness, _ = build(tmp_path, monkeypatch)
    path = Path(os.environ["ASSISTANT_VOICE_MANIFEST"])
    held = None
    if case == "permissions":
        path.chmod(0o644)
    elif case == "evaluation_purpose":
        product_manifest(
            tmp_path, purpose=manifest.EVALUATION, production_activation=False
        )
    elif case == "activation_off":
        product_manifest(tmp_path, production_activation=False)
    else:
        held = manifest.VoiceManifest.load(path, purposes=(manifest.PRODUCT,))
    try:
        with pytest.raises((ValueError, BlockingIOError)):
            async with app.router.lifespan_context(app):
                pass
    finally:
        if held is not None:
            held.close()
    assert not harness.runtimes


@pytest.mark.asyncio
async def test_browser_dictation_and_read_aloud_with_fake_runtime(
    tmp_path, monkeypatch, auth_settings
):
    """A paired browser prepares, dictates and reads aloud through the product manifest."""
    app, harness, inference = build(tmp_path, monkeypatch)
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        status = (await http.get(VOICE + "/status", headers=UI)).json()
        assert status["state"] == "idle" and not harness.runtimes
        assert status["capabilities"]["conversation"] is False
        product = (await http.get(PREFIX + "/status", headers=UI)).json()
        assert product["voice"]["dictation"] and product["voice"]["read_aloud"]
        status = await ready(http)
        assert status["operations_remaining"] == {"speak": 24, "transcribe": 24}
        runtime = harness.runtimes[0]
        assert runtime.owner == auth_settings["principals"][0]
        assert runtime.settings.purpose == manifest.PRODUCT
        assert runtime.settings.stat_cache is True
        operation = str(uuid4())
        response = await transcribe(http, operation)
        assert response.status_code == 200
        body = response.json()
        assert body["transcript"] == TRANSCRIPT and body["id"] == operation
        assert runtime.calls[0] == ("transcribe", len(WAV), operation)
        response = await speak(http)
        assert response.status_code == 200 and response.json()["audio_base64"] == AUDIO
        assert runtime.calls[1][:2] == ("speak", SPOKEN)
        assert inference.calls == []
        status = (await http.get(VOICE + "/status", headers=UI)).json()
        assert status["operations_remaining"] == {"speak": 23, "transcribe": 23}
        response = await http.post(VOICE + "/release", headers=UI)
        assert response.status_code == 200 and response.json() == {"code": "released"}
        status = (await http.get(VOICE + "/status", headers=UI)).json()
        assert status["state"] == "idle" and status["released"] == "owner"
        assert runtime.closed and app.state.harness_voice.admission.residency is None


@pytest.mark.asyncio
async def test_status_reports_voice_disabled_without_composition(
    tmp_path, monkeypatch, auth_settings
):
    """The product status names voice as disabled and voice paths are not served."""
    app, _, _ = build(tmp_path, monkeypatch, voice=False)
    async with app.router.lifespan_context(app), client(app) as http:
        headers = auth_settings["headers"][0]
        status = (await http.get(PREFIX + "/status", headers=headers)).json()
        assert status["voice"]["enabled"] is False
        response = await http.get(VOICE + "/status", headers=headers)
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "unsupported_capability"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("vram_low", "vram_low"),
        ("operator_disabled", "operator_disabled"),
        ("gpu_unknown", "gpu_unknown"),
        ("", None),
        ("VRAM_LOW", None),
        ("vram_low ", None),
        ("<script>", None),
    ],
)
async def test_status_names_the_stack_guard_reason_for_voice_off(
    tmp_path, monkeypatch, auth_settings, value, expected
):
    """aevra-stack's reason for starting without voice reaches /status only from a finite set (S7)."""
    monkeypatch.setenv("ASSISTANT_VOICE_OFF_REASON", value)
    app, _, _ = build(tmp_path, monkeypatch, voice=False)
    async with app.router.lifespan_context(app), client(app) as http:
        headers = auth_settings["headers"][0]
        voice = (await http.get(PREFIX + "/status", headers=headers)).json()["voice"]
        assert voice["enabled"] is False and voice["reason"] == expected


@pytest.mark.asyncio
async def test_composed_voice_ignores_a_stale_off_reason(
    tmp_path, monkeypatch, auth_settings
):
    """A composed voice group reports its own capabilities, never the guard's off reason."""
    monkeypatch.setenv("ASSISTANT_VOICE_OFF_REASON", "vram_low")
    app, _, _ = build(tmp_path, monkeypatch)
    async with app.router.lifespan_context(app), client(app) as http:
        headers = auth_settings["headers"][0]
        voice = (await http.get(PREFIX + "/status", headers=headers)).json()["voice"]
        assert voice["enabled"] is True and "reason" not in voice


@pytest.mark.asyncio
async def test_bearer_caller_uses_voice_under_unrestricted_profile(
    tmp_path, monkeypatch, auth_settings
):
    """Dictation does not depend on the chat model, so the unrestricted stack composes it too."""
    from apps.api.core import deployment

    monkeypatch.setenv("AEVRA_PROFILE", "unrestricted")
    monkeypatch.setenv("AEVRA_ALLOW_TESTING_PROFILE", "1")
    monkeypatch.setenv("AEVRA_MODEL_BASE_URL", "http://127.0.0.1:9")
    deployment.reset_for_tests()
    app, harness, _ = build(tmp_path, monkeypatch)
    headers = auth_settings["headers"][0]
    async with app.router.lifespan_context(app), client(app) as http:
        assert (await http.get(PREFIX + "/status", headers=headers)).json()[
            "profile"
        ] == "unrestricted"
        await ready(http, headers)
        response = await transcribe(http, headers=headers)
        assert response.status_code == 200
        assert harness.runtimes[0].owner == auth_settings["principals"][0]


@pytest.mark.asyncio
async def test_csrf_and_session_checks_run_before_any_body_is_read(
    tmp_path, monkeypatch, auth_settings
):
    """Missing Origin, X-Harness-UI or session, or a foreign Origin, is refused without reading audio."""
    app, harness, _ = build(tmp_path, monkeypatch)
    consumed = []

    async def body():
        """Record any body read by the app."""
        consumed.append(True)
        yield WAV

    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        audio = {"Content-Type": "audio/wav", "X-Voice-Id": str(uuid4())}
        for headers, status in [
            ({}, 403),
            ({"Origin": BASE}, 403),
            ({"X-Harness-UI": "1"}, 403),
            ({"Origin": "http://evil.example", "X-Harness-UI": "1"}, 403),
            ({**UI, "Sec-Fetch-Site": "cross-site"}, 403),
            ({**UI, "X-Forwarded-For": "127.0.0.1"}, 403),
        ]:
            response = await http.post(
                VOICE + "/transcribe", headers={**headers, **audio}, content=body()
            )
            assert response.status_code == status, headers
            response = await http.post(VOICE + "/prepare", headers=headers)
            assert response.status_code == status, headers
        async with client(app, 49002) as anonymous:
            response = await anonymous.post(
                VOICE + "/transcribe", headers={**UI, **audio}, content=body()
            )
            assert response.status_code == 401
            assert code(response) == "ui_session_required"
            response = await anonymous.get(VOICE + "/status")
            assert response.status_code == 401
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.0.2.7", 1234)),
            base_url=BASE,
        ) as remote:
            response = await remote.get(
                VOICE + "/status", headers=auth_settings["headers"][0]
            )
            assert response.status_code == 403
    assert not consumed and not harness.runtimes


@pytest.mark.asyncio
async def test_foreign_owner_cannot_use_status_cancel_or_release_a_group(
    tmp_path, monkeypatch, auth_settings
):
    """Another principal gets voice_busy and cannot touch the resident group."""
    app, harness, _ = build(tmp_path, monkeypatch)
    foreign = auth_settings["headers"][1]
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        await ready(http)
        async with client(app, 49002) as other:
            for method, path, extra in [
                ("GET", "/status", {}),
                ("POST", "/prepare", {}),
                ("POST", "/release", {}),
                ("POST", "/cancel", {"json": {"id": str(uuid4())}}),
            ]:
                response = await other.request(
                    method, VOICE + path, headers=foreign, **extra
                )
                assert response.status_code == 409, path
                assert code(response) == "voice_busy"
            response = await transcribe(other, headers=foreign)
            assert code(response) == "voice_busy"
        assert harness.runtimes[0].calls == [] and not harness.runtimes[0].closed
        assert (await http.get(VOICE + "/status", headers=UI)).json()["state"] == (
            "ready"
        )


@pytest.mark.asyncio
async def test_revocation_releases_the_group_and_closes_the_session(
    tmp_path, monkeypatch, auth_settings
):
    """Removing the principal retires its group at the next watchdog pass and ends browser access."""
    app, harness, _ = build(tmp_path, monkeypatch)
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        await ready(http)
        path = auth_settings["path"]
        rows = json.loads(path.read_text())["principals"]
        path.write_text(json.dumps({"principals": rows[1:]}))
        service = app.state.harness_voice.service
        await service.check()
        assert service.released == "revoked" and harness.runtimes[0].closed
        assert service.admission.residency is None
        response = await http.get(VOICE + "/status", headers=UI)
        assert response.status_code == 401


@pytest.mark.asyncio
async def test_invalid_requests_are_finite_voice_errors(
    tmp_path, monkeypatch, auth_settings
):
    """Bad media, identifiers, sizes and fields map to finite codes; nothing reaches the runtime."""
    app, harness, _ = build(tmp_path, monkeypatch)
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        response = await transcribe(http)
        assert response.status_code == 409 and code(response) == "voice_busy"
        await ready(http)
        operation = str(uuid4())
        cases = [
            dict(headers={**UI, "Content-Type": "audio/ogg", "X-Voice-Id": operation}),
            dict(headers={**UI, "Content-Type": "audio/wav"}),
            dict(headers={**UI, "Content-Type": "audio/wav", "X-Voice-Id": "1"}),
            dict(
                headers={
                    **UI,
                    "Content-Type": "audio/wav",
                    "X-Voice-Id": operation.upper(),
                }
            ),
        ]
        for case in cases:
            response = await http.post(VOICE + "/transcribe", content=WAV, **case)
            assert response.status_code == 422, case
            assert code(response) == "voice_invalid_input"
        duplicate = httpx.Headers(
            [
                ("Origin", BASE),
                ("X-Harness-UI", "1"),
                ("Content-Type", "audio/wav"),
                ("X-Voice-Id", str(uuid4())),
                ("X-Voice-Id", str(uuid4())),
            ]
        )
        response = await http.post(
            VOICE + "/transcribe", headers=duplicate, content=WAV
        )
        assert code(response) == "voice_invalid_input"
        response = await transcribe(http, content=b"RIFF" + b"\0" * 64)
        assert code(response) == "voice_invalid_input"
        response = await transcribe(http, content=b"\0" * (640044 + 1))
        assert code(response) == "voice_invalid_input"
        response = await speak(http, text="a" * 2049)
        assert code(response) == "voice_invalid_input"
        response = await speak(http, text="")
        assert code(response) == "voice_invalid_input"
        response = await http.post(
            VOICE + "/speak",
            headers={
                **UI,
                "X-Voice-Id": str(uuid4()),
                "Content-Type": "application/json",
            },
            content=b'{"text": "\\ud800"}',
        )
        assert code(response) == "voice_invalid_input"
        response = await http.post(
            VOICE + "/speak",
            headers={**UI, "X-Voice-Id": str(uuid4())},
            json={"text": 7},
        )
        assert code(response) == "voice_invalid_input"
        response = await http.post(
            VOICE + "/speak",
            headers={**UI, "X-Voice-Id": str(uuid4())},
            json={"text": SPOKEN, "voice": "other"},
        )
        assert code(response) == "voice_invalid_input"
        response = await http.post(
            VOICE + "/speak",
            headers={**UI, "X-Voice-Id": str(uuid4()), "Content-Type": "text/plain"},
            content=SPOKEN.encode(),
        )
        assert code(response) == "voice_invalid_input"
        response = await http.post(
            VOICE + "/cancel",
            headers={**UI, "Content-Type": "application/json"},
            content=b'{"id":"a","id":"b"}',
        )
        assert code(response) == "voice_invalid_input"
        response = await http.post(VOICE + "/prepare", headers=UI, content=b"x")
        assert response.status_code == 422 and code(response) == "voice_invalid_input"
        response = await http.post(VOICE + "/prepare", headers=UI)
        assert response.status_code == 409 and code(response) == "voice_busy"
        assert harness.runtimes[0].calls == []
        response = await speak(http, text="a" * 2048)
        assert response.status_code == 200


@pytest.mark.asyncio
async def test_early_cancel_refuses_the_operation_and_in_flight_cancel_joins(
    tmp_path, monkeypatch, auth_settings
):
    """A cancelled identifier is never run, and cancelling running work retires the group cleanly."""
    app, harness, _ = build(tmp_path, monkeypatch)
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        await ready(http)
        early = str(uuid4())
        response = await http.post(VOICE + "/cancel", headers=UI, json={"id": early})
        assert response.status_code == 200
        response = await transcribe(http, early)
        assert response.status_code == 409 and code(response) == "voice_closed"
        assert harness.runtimes[0].calls == []
        harness.gate = asyncio.Event()
        operation = str(uuid4())
        pending = asyncio.create_task(transcribe(http, operation))
        await asyncio.wait_for(harness.started.wait(), 5)
        response = await http.post(
            VOICE + "/cancel", headers=UI, json={"id": operation}
        )
        assert response.status_code == 200
        response = await pending
        assert response.status_code == 409 and code(response) == "voice_cancelled"
        assert "operation_cancelled" in harness.events
        service = app.state.harness_voice.service
        assert harness.runtimes[0].closed and service.state == "idle"
        assert not service.admission.poisoned


@pytest.mark.asyncio
async def test_client_disconnect_joins_the_operation_without_quarantine(
    tmp_path, monkeypatch, auth_settings
):
    """A browser that goes away mid-operation cancels it, and the group retires verified."""
    app, harness, _ = build(tmp_path, monkeypatch)
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        await ready(http)
        cookie = http.cookies.get("assistant_harness_session")
        harness.gate = asyncio.Event()
        gone, sent = asyncio.Event(), []
        body = json.dumps({"text": SPOKEN}).encode()
        messages = [{"type": "http.request", "body": body, "more_body": False}]

        async def receive():
            """Deliver the body once, then report the disconnect when the test says so."""
            if messages:
                return messages.pop()
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            """Collect what the app tries to send to the departed client."""
            sent.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": VOICE + "/speak",
            "raw_path": (VOICE + "/speak").encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"127.0.0.1:7090"),
                (b"origin", BASE.encode()),
                (b"x-harness-ui", b"1"),
                (b"cookie", b"assistant_harness_session=" + cookie.encode()),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"x-voice-id", str(uuid4()).encode()),
            ],
            "client": ("127.0.0.1", 49001),
            "server": ("127.0.0.1", 7090),
        }
        request = asyncio.create_task(app(scope, receive, send))
        await asyncio.wait_for(harness.started.wait(), 5)
        gone.set()
        await asyncio.wait_for(request, 5)
        service = app.state.harness_voice.service
        assert "operation_cancelled" in harness.events
        assert harness.runtimes[0].closed and not service.admission.poisoned
        assert service.active is None and service.state == "idle"
        assert sent[0]["status"] == 409
        assert json.loads(sent[1]["body"])["detail"]["code"] == "voice_cancelled"


@pytest.mark.asyncio
async def test_chat_is_not_blocked_while_voice_is_resident(
    tmp_path, monkeypatch, auth_settings
):
    """Voice binds no chat inference path and chat holds no voice admission, either way round."""
    app, harness, inference = build(tmp_path, monkeypatch)
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        await ready(http)
        assert gpu_admission._coordinator is None
        response = await http.post(
            "/v1/chat/completions",
            headers=UI,
            json={
                "messages": [{"role": "user", "content": "xin chao"}],
                "stream": True,
            },
        )
        assert response.status_code == 200 and b"fixture" in response.content
        assert inference.calls == ["stream"]
        product = app.state.product_harness
        await product.admission.acquire()
        try:
            response = await transcribe(http)
            assert response.status_code == 200
        finally:
            product.admission.release()
        assert app.state.harness_voice.service.state == "ready"


@pytest.mark.asyncio
async def test_chat_cancel_never_quarantines_voice(
    tmp_path, monkeypatch, auth_settings
):
    """Cancelling a chat stream or a run leaves the voice group ready and its admission healthy."""
    app, harness, inference = build(tmp_path, monkeypatch)
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        await ready(http)
        inference.gate = asyncio.Event()
        stream = asyncio.create_task(
            http.post(
                "/v1/chat/completions",
                headers=UI,
                json={
                    "messages": [{"role": "user", "content": "xin chao"}],
                    "stream": True,
                },
            )
        )
        await asyncio.wait_for(inference.started.wait(), 5)
        stream.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stream
        inference.started.clear()
        async with client(app, 49002) as bearer:
            headers = auth_settings["headers"][0]
            run = await bearer.post(
                PREFIX + "/runs",
                headers=headers,
                json={"workspace_id": str(uuid4()), "task": "Wait"},
            )
            assert run.status_code == 200, run.text
            await asyncio.wait_for(inference.started.wait(), 5)
            cancelled = await bearer.post(
                PREFIX + "/runs/" + run.json()["id"] + "/cancel", headers=headers
            )
            assert cancelled.json()["state"] == "cancelled"
        voice = app.state.harness_voice
        assert not voice.admission.poisoned and voice.service.state == "ready"
        response = await transcribe(http)
        assert response.status_code == 200


@pytest.mark.asyncio
async def test_idle_release_after_120_seconds(tmp_path, monkeypatch, auth_settings):
    """A ready group without activity for 120 s is released and reports the reason."""
    app, harness, _ = build(tmp_path, monkeypatch)
    now = [1000.0]
    app.state.harness_voice.service.clock = lambda: now[0]
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        await ready(http)
        service = app.state.harness_voice.service
        now[0] += 119
        await service.check()
        assert service.state == "ready" and not harness.runtimes[0].closed
        now[0] += 1
        await service.check()
        status = (await http.get(VOICE + "/status", headers=UI)).json()
        assert status["state"] == "idle" and status["released"] == "idle"
        assert harness.runtimes[0].closed and service.admission.residency is None


@pytest.mark.asyncio
async def test_unhealthy_runtime_is_retired_with_its_reason(
    tmp_path, monkeypatch, auth_settings
):
    """A crossed GPU floor or exited worker retires voice and the status shows why."""
    app, harness, _ = build(tmp_path, monkeypatch)
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        await ready(http)
        harness.unhealthy = True
        await app.state.harness_voice.service.check()
        status = (await http.get(VOICE + "/status", headers=UI)).json()
        assert status["released"] == "unhealthy" and status["state"] == "idle"


@pytest.mark.asyncio
async def test_shutdown_closes_voice_before_the_chat_coordinator(
    tmp_path, monkeypatch, auth_settings
):
    """Voice workers join and the manifest lock is released before product.close runs."""
    app, harness, _ = build(tmp_path, monkeypatch)
    path = Path(os.environ["ASSISTANT_VOICE_MANIFEST"])
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        await ready(http)
        product = app.state.product_harness
        original = product.close
        settings = app.state.harness_voice.settings
        settings_close = settings.close

        async def close_product():
            """Record when the chat coordinator closes."""
            harness.events.append("product_closed")
            await original()

        def close_manifest():
            """Record when the manifest lock is released."""
            harness.events.append("manifest_closed")
            settings_close()

        product.close = close_product
        settings.close = close_manifest
    assert harness.events == [
        "voice_runtime_closed",
        "manifest_closed",
        "product_closed",
    ]
    assert app.state.harness_voice.service.closed
    manifest.VoiceManifest.load(path, purposes=(manifest.PRODUCT,)).close()


@pytest.mark.asyncio
async def test_recordings_are_heard_with_the_voice_models_and_stop_before_them(
    tmp_path, monkeypatch, auth_settings
):
    """The worker starts after the manifest is loaded and ends before its lock is released."""
    from apps.harness import recording_jobs

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    app, harness, _ = build(tmp_path, monkeypatch, history_dir=state)
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        jobs, uploads = app.state.recording_jobs, app.state.uploads
        paths = app.state.harness_voice.settings.paths
        assert jobs.voice_paths() is paths
        assert set(recording_jobs.speech_text.PLACES) <= set(paths)
        assert jobs.gpu is app.state.harness_voice.admission and not jobs._worker.done()
        # Uploads on their way are no recordings of anybody.
        assert uploads.root.parent == jobs.root
        close = jobs.close

        async def closing():
            """Record when the worker of the recordings closes."""
            await close()
            harness.events.append("recordings_closed")

        jobs.close = closing
        await ready(http)
    assert harness.events == ["recordings_closed", "voice_runtime_closed"]
    assert jobs._worker.done()
    assert app.state.recording_jobs is None and app.state.uploads is None


@pytest.mark.asyncio
async def test_unverified_voice_retirement_quarantines_but_still_closes_chat(
    tmp_path, monkeypatch, auth_settings
):
    """A runtime that cannot join keeps the manifest lock and quarantines voice; chat still closes."""
    app, harness, _ = build(tmp_path, monkeypatch)
    path = Path(os.environ["ASSISTANT_VOICE_MANIFEST"])
    closed = []
    with pytest.raises(Exception):
        async with app.router.lifespan_context(app), client(app) as http:
            await pair(http, auth_settings)
            await ready(http)
            product = app.state.product_harness
            original = product.close

            async def close_product():
                """Record that the chat coordinator still closes."""
                closed.append(True)
                await original()

            product.close = close_product
            harness.close_fails = True
    voice = app.state.harness_voice
    assert closed == [True] and voice.admission.poisoned
    with pytest.raises(BlockingIOError):
        manifest.VoiceManifest.load(path, purposes=(manifest.PRODUCT,))
    voice.settings.close()


@pytest.mark.asyncio
async def test_logs_hold_no_audio_transcript_text_or_credentials(
    tmp_path, monkeypatch, auth_settings, caplog
):
    """Structured voice logs carry codes and counts, never content or secrets."""
    caplog.set_level(logging.DEBUG)
    app, harness, _ = build(tmp_path, monkeypatch)
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        await ready(http)
        assert (await transcribe(http)).status_code == 200
        assert (await speak(http)).status_code == 200
        assert code(await speak(http, text="a" * 4000)) == "voice_invalid_input"
        cookie = http.cookies.get("assistant_harness_session")
        await http.post(VOICE + "/release", headers=UI)
    text = caplog.text
    assert "harness_voice_composed" in text and "harness_voice_closed" in text
    assert "route=/api/v1/harness/voice/transcribe status=200" in text
    assert "route=/api/v1/harness/voice/speak status=422" in text
    for secret in [
        TRANSCRIPT,
        SPOKEN,
        AUDIO,
        "a" * 64,
        cookie,
        *auth_settings["tokens"],
        str(Path(os.environ["ASSISTANT_VOICE_MANIFEST"])),
    ]:
        assert secret not in text


def test_voice_session_runs_only_product_operations():
    """The harness session is built with product budgets, so the D74 turn is not reachable."""
    from apps.harness.voice import HarnessVoice
    from src.application.services.voice_session import PRODUCT_BUDGETS

    voice = HarnessVoice(Path("/nonexistent/manifest.json"), Harness())
    assert voice.service.budgets is PRODUCT_BUDGETS
    assert "turn" not in voice.service.budgets.operations
    with pytest.raises(VoiceError):
        voice.build_runtime(uuid4(), voice.admission, object())


@pytest.mark.asyncio
async def test_close_without_start_is_safe(tmp_path):
    """Closing a never-started voice owner joins nothing and releases nothing it does not hold."""
    from apps.harness.voice import HarnessVoice

    voice = HarnessVoice(tmp_path / "manifest.json", Harness())
    await voice.close()
    assert voice.service.closed and not voice.admission.poisoned


@pytest.mark.asyncio
async def test_close_lets_a_watchdog_stop_in_progress_finish(tmp_path, monkeypatch):
    """Shutdown during an idle release waits for that retirement instead of cancelling it."""
    from apps.api.voice_identity import Actor
    from apps.harness import voice as harness_voice

    monkeypatch.setattr(harness_voice, "WATCH_SECONDS", 0.01)
    now = [1000.0]
    harness = Harness()
    path = product_manifest(tmp_path)
    voice = harness_voice.HarnessVoice(path, harness, clock=lambda: now[0])
    voice.service.valid = lambda actor: True
    await voice.start()
    owner = Actor(uuid4(), "a" * 64)
    await voice.service.prepare(owner)
    await voice.service.preparation
    harness.close_gate = asyncio.Event()
    now[0] += 121
    for _ in range(500):
        if "voice_runtime_closing" in harness.events:
            break
        await asyncio.sleep(0.01)
    assert harness.events == ["voice_runtime_closing"]
    closing = asyncio.create_task(voice.close())
    for _ in range(5):
        await asyncio.sleep(0.01)
    assert not closing.done() and voice.service.closed
    harness.close_gate.set()
    await asyncio.wait_for(closing, 2)
    assert harness.events == ["voice_runtime_closing", "voice_runtime_closed"]
    assert harness.runtimes[0].closed and voice.watcher is None
    assert not voice.admission.poisoned and voice.admission.residency is None
    assert voice.service.error is None
    manifest.VoiceManifest.load(path, purposes=(manifest.PRODUCT,)).close()


@pytest.mark.asyncio
async def test_close_wakes_an_idle_watchdog_promptly(tmp_path, monkeypatch):
    """A sleeping watchdog with a long interval exits as soon as close starts."""
    from apps.harness import voice as harness_voice

    monkeypatch.setattr(harness_voice, "WATCH_SECONDS", 60)
    voice = harness_voice.HarnessVoice(product_manifest(tmp_path), Harness())
    await voice.start()
    await asyncio.sleep(0)
    await asyncio.wait_for(voice.close(), 2)
    assert voice.service.closed and voice.watcher is None
    assert not voice.admission.poisoned


def test_native_runtime_receives_the_active_profile_llama_port(monkeypatch):
    """The product runtime is bound to the active profile's loopback llama port."""
    from apps.api.core import deployment, model_config
    from apps.harness import voice as harness_voice
    from src.infrastructure.voice import native

    monkeypatch.setattr(deployment, "active_profile", lambda: "unrestricted")
    monkeypatch.setattr(
        model_config,
        "get_model_profile",
        lambda profile: {"profile": profile, "base_url": "http://127.0.0.1:8080"},
    )
    assert harness_voice.stack_llama_port() == 8080
    seen = []

    class Recorder:
        """Capture the constructor arguments without loading anything."""

        def __init__(self, settings, owner, admission, lease, llama_port=None):
            """Record the llama port."""
            seen.append(llama_port)

    monkeypatch.setattr(native, "NativeRuntime", Recorder)
    harness_voice.native_runtime(object(), uuid4(), object(), object())
    assert seen == [8080]


@pytest.mark.parametrize(
    "base_url, port",
    [
        ("http://127.0.0.1", 80),
        ("https://localhost", 443),
        ("http://[::1]:18080", 18080),
    ],
)
def test_llama_port_defaults_follow_the_scheme(monkeypatch, base_url, port):
    """A base URL without an explicit port uses the scheme's default port."""
    from apps.api.core import deployment, model_config
    from apps.harness import voice as harness_voice

    monkeypatch.setattr(deployment, "active_profile", lambda: "core")
    monkeypatch.setattr(
        model_config, "get_model_profile", lambda profile: {"base_url": base_url}
    )
    assert harness_voice.stack_llama_port() == port


def test_unreadable_model_config_disables_the_llama_allowance(monkeypatch, caplog):
    """Without a readable profile no llama port is passed, so the 1 GiB budget applies."""
    from apps.api.core import deployment, model_config
    from apps.harness import voice as harness_voice

    def refuse():
        """Fail like an invalid AEVRA_PROFILE."""
        raise model_config.ModelConfigError("invalid_deployment_profile")

    monkeypatch.setattr(deployment, "active_profile", refuse)
    with caplog.at_level("WARNING"):
        assert harness_voice.stack_llama_port() is None
    assert "harness_voice_llama_port_unavailable" in caplog.text


# --- GPU lease shared with image generation (ADR-204) ----------------------------------------


def test_image_lease_is_lent_only_while_voice_leaves_the_gpu_free():
    """The admission lends one image lease when idle and none while voice holds or may hold the GPU."""
    from apps.harness.voice import HarnessGPUAdmission

    admission = HarnessGPUAdmission()
    lease = admission.try_image_lease()
    assert lease is not None and admission.try_image_lease() is None
    admission.release_image_lease(lease)
    assert admission.short is None
    residency = admission.acquire()
    assert admission.try_image_lease() is None
    admission.release(residency)
    admission.calls[object()] = 1
    assert admission.try_image_lease() is None
    admission.calls.clear()
    admission.quarantine()
    assert admission.try_image_lease() is None and admission.short is None


def test_voice_residency_is_refused_during_an_image_lease_with_the_busy_error(caplog):
    """Prepare's acquire raises the existing AdmissionBusy while an image job holds the GPU."""
    from apps.harness.voice import HarnessGPUAdmission

    admission = HarnessGPUAdmission()
    lease = admission.try_image_lease()
    with pytest.raises(gpu_admission.AdmissionBusy, match="gpu_busy"):
        admission.acquire()
    assert admission.residency is None and not admission.poisoned
    assert "gpu_residency_denied reason=image_job" in caplog.text
    admission.release_image_lease(object())
    assert admission.short is lease
    assert "gpu_image_lease_release_mismatch" in caplog.text
    admission.release_image_lease(lease)
    residency = admission.acquire()
    admission.release(residency)
    assert admission.residency is None and not admission.poisoned


def test_voice_admission_is_unchanged_without_an_image_lease():
    """Without an image lease acquire, release and quarantine behave exactly as GPUAdmission."""
    from apps.harness.voice import HarnessGPUAdmission

    for admission in (HarnessGPUAdmission(), gpu_admission.GPUAdmission()):
        lease = admission.acquire()
        with pytest.raises(gpu_admission.AdmissionBusy, match="gpu_busy"):
            admission.acquire()
        admission.release(lease)
        with pytest.raises(gpu_admission.AdmissionBusy, match="unverified"):
            admission.release(object())
        assert admission.poisoned
        with pytest.raises(gpu_admission.AdmissionBusy, match="gpu_busy"):
            admission.acquire()


@pytest.mark.asyncio
async def test_composed_voice_hands_its_admission_to_the_image_backend(
    tmp_path, monkeypatch, auth_settings
):
    """main.py injects the voice admission; Prepare is voice_gpu_busy during an image GPU lease."""
    from src.infrastructure import image_generation

    received = []

    def factory(**options):
        received.append(options)
        return None, image_generation.ImageReadiness(False, "image_generation_disabled")

    monkeypatch.setattr("apps.harness.main.create_image_backend", factory)
    app, harness, _ = build(tmp_path, monkeypatch)
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        admission = app.state.harness_voice.admission
        assert received == [dict(gpu_coordinator=admission)]
        lease = admission.try_image_lease()
        response = await http.post(VOICE + "/prepare", headers=UI)
        assert response.status_code == 409 and code(response) == "voice_gpu_busy"
        status = (await http.get(VOICE + "/status", headers=UI)).json()
        assert status["state"] == "idle" and not harness.runtimes
        assert admission.residency is None and not admission.poisoned
        admission.release_image_lease(lease)
        await ready(http)
        assert admission.try_image_lease() is None
        response = await transcribe(http)
        assert response.status_code == 200
        response = await http.post(VOICE + "/release", headers=UI)
        assert response.status_code == 200
        lease = admission.try_image_lease()
        assert lease is not None
        admission.release_image_lease(lease)


@pytest.mark.asyncio
async def test_image_backend_gets_no_coordinator_without_voice(tmp_path, monkeypatch):
    """With voice disabled the backend factory is called exactly as before, with no arguments."""
    from src.infrastructure import image_generation

    received = []

    def factory(*args, **options):
        received.append((args, options))
        return None, image_generation.ImageReadiness(False, "image_generation_disabled")

    monkeypatch.setattr("apps.harness.main.create_image_backend", factory)
    monkeypatch.delenv("ASSISTANT_VOICE_ENABLED", raising=False)
    app, _, _ = build(tmp_path, monkeypatch, voice=False)
    async with app.router.lifespan_context(app):
        assert getattr(app.state, "harness_voice", None) is None
    assert received == [((), {})]
