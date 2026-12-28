"""Verify the media generation port v2 and its job manager with fakes only (ADR-227 WP10).

No model, worker, GPU, CORE or app is used: backends are in-process fakes and the artifact store
is a private temporary directory.
"""

import asyncio
import hashlib
import logging
import os
import threading
import time
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from apps.harness import generation, media_flags
from apps.harness.generation import (
    GenerationJobs,
    job_seconds,
    request_options,
    screening,
)
from apps.harness.main import compose
from apps.harness.service import HarnessError
from src.application.ports import media_generation as port
from src.application.ports.media_generation import (
    KIND_LIMITS,
    VIDEO_SIZE_PRESETS,
    GeneratedMedia,
    GenerationError,
    GenerationRequest,
    MediaInput,
    ResolvedInput,
)
from src.application.services.media_names import media_artifact_name, slug
from src.application.services.media_safety import SCREEN_KINDS
from src.infrastructure.artifact_store import ArtifactStore
from tests.test_product_harness import FixtureInference, PREFIX, bearer, fixture_assets

PROMPT = "Con mèo PRIVATE-PROMPT-CANARY trên mái nhà"
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 64
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
V1_OPTION_KEYS = {"kind", "width", "height", "seed", "seconds", "fps"}


def ticking():
    """Return strictly increasing timestamps so store ordering is deterministic."""
    state = {"n": 0}

    def clock():
        state["n"] += 1
        return f"2026-12-18T00:00:00.{state['n']:06d}+00:00"

    return clock


@pytest.fixture
def store(tmp_path):
    """Open a private artifact store without a free-space reserve."""
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    opened = ArtifactStore(root, free_reserve_bytes=0, clock=ticking())
    yield opened
    opened.close()


def video_request(**override):
    """Return a valid text-to-video request with the given fields replaced."""
    values = dict(kind="video", prompt=PROMPT, seconds=2, fps=16)
    values.update(override)
    return GenerationRequest(**values)


def media_input(identifier, role):
    """Name one stored item as a request input."""
    return MediaInput(artifact_id=str(identifier), role=role)


class V2Backend:
    """Return fixed bytes for any v2 kind and record what the job manager passed."""

    def __init__(
        self,
        content=MP4,
        mime="video/mp4",
        details=None,
        *,
        block=False,
        timeout_seconds=None,
        error=None,
    ):
        """Keep the planned answer; ``block`` waits until released or cancelled."""
        self.content, self.mime = content, mime
        self.details = {"duration_seconds": 2.0} if details is None else details
        self.wait = asyncio.Event() if block else None
        self.error = error
        self.calls, self.cancelled = [], False
        if timeout_seconds is not None:
            self.timeout_seconds = timeout_seconds

    async def generate(self, request, *, inputs=(), progress=None):
        """Report progress, optionally block, then return or raise the planned result."""
        self.calls.append((request, inputs))
        if progress is not None:
            progress("loading")
            progress("denoising", 1, 4)
        try:
            if self.wait is not None:
                await self.wait.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.error is not None:
            raise self.error
        if progress is not None:
            progress("denoising", 4, 4)
        return GeneratedMedia(
            self.content, self.mime, "fixture-model", "fixture-rev", self.details
        )


class LegacyImageBackend:
    """Accept only the v1 call ``generate(request)``, like the SD 1.5 adapter."""

    def __init__(self):
        """Count calls."""
        self.calls = 0

    async def generate(self, request):
        """Return one fixture PNG."""
        self.calls += 1
        return GeneratedMedia(PNG, "image/png", "fixture-sd", "fixture-rev")


async def passthrough(request, result, inputs):
    """Stand in for the ADR-227 WP12 review hook: keep the result unchanged."""
    return result


async def screened(owner, request, inputs):
    """Stand in for the ADR-227 L0 prepare hook: keep the request unchanged."""
    return request


def jobs_for(kind, backend, store=None, **options):
    """Build a job manager with one kind wired and switched on.

    Screened kinds get a pass-through review and a pass-through prepare hook marked as the L0
    screen (a given prepare hook is marked too), as the product wiring requires.
    """
    options.setdefault("review", passthrough)
    if kind in SCREEN_KINDS:
        options["prepare"] = screening(options.get("prepare") or screened)
    return GenerationJobs(
        asyncio.Lock(),
        backends={kind: backend},
        enabled_kinds={"image", kind},
        store=store,
        **options,
    )


async def finished(jobs, owner, identifier):
    """Wait for the job task and return its public row."""
    await asyncio.gather(jobs.tasks[identifier], return_exceptions=True)
    return jobs.get(owner, identifier)


# ---------------------------------------------------------------- port v2 request schema


def test_image_request_keeps_the_v1_defaults_and_option_keys():
    """A v1 image request validates to 512x512 and records exactly the v1 option keys."""
    request = GenerationRequest(kind="image", prompt="fixture")
    assert (request.width, request.height) == (512, 512)
    assert request.inputs == [] and request.consent is False
    assert set(request_options(request)) == V1_OPTION_KEYS
    assert GenerationRequest.model_validate_json(
        '{"kind":"image","prompt":"fixture","width":1024,"height":256}'
    ).width == (1024)


@pytest.mark.parametrize(
    "override",
    [
        {"width": 513},
        {"width": 1088},
        {"height": 1280},
        {"seconds": 2, "fps": 8},
        {"speech_text": "xin chào"},
        {"consent": True},
        {"prompt": None},
        {"prompt": "   "},
        {"inputs": [{"artifact_id": str(uuid4()), "role": "reference"}]},
        {"model": "other"},
        {"path": "/etc/passwd"},
    ],
)
def test_image_request_refuses_out_of_envelope_fields(override):
    """Image keeps the v1 envelope and accepts no input, speech, consent, model or path."""
    with pytest.raises(ValidationError):
        GenerationRequest.model_validate(
            {"kind": "image", "prompt": "fixture", **override}
        )


@pytest.mark.parametrize("size", [*VIDEO_SIZE_PRESETS, (256, 256), (704, 1280)])
def test_video_accepts_multiples_of_32_up_to_1280_by_720(size):
    """The presets 832x480, 480x832 and 1280x704 and other 32-multiples within 1280x720 pass."""
    width, height = size
    request = video_request(width=width, height=height)
    assert (request.width, request.height) == size


def test_video_defaults_to_the_first_preset_and_presets_are_fixed():
    """Without a size, video uses 832x480; the preset list is the ADR-227 list."""
    assert VIDEO_SIZE_PRESETS == ((832, 480), (480, 832), (1280, 704))
    request = video_request()
    assert (request.width, request.height) == (832, 480)


@pytest.mark.parametrize(
    "override",
    [
        {"width": 1280, "height": 720},
        {"width": 1312, "height": 704},
        {"width": 1280, "height": 736},
        {"width": 840, "height": 480},
        {"width": 224, "height": 480},
        {"width": 832},
        {"seconds": None},
        {"fps": None},
        {"seconds": 31},
        {"fps": 25},
        {"seconds": 0},
        {"prompt": None},
        {"speech_text": "xin chào"},
        {"consent": True},
        {"inputs": [{"artifact_id": str(uuid4()), "role": "reference"}]},
        {
            "inputs": [
                {"artifact_id": str(uuid4()), "role": "first_frame"},
                {"artifact_id": str(uuid4()), "role": "first_frame"},
            ]
        },
    ],
)
def test_video_refuses_sizes_durations_and_inputs_outside_the_envelope(override):
    """Video needs 32-multiples within 1280x720, 1..30 s, 1..24 fps and at most one first frame."""
    values = {"kind": "video", "prompt": "fixture", "seconds": 2, "fps": 16}
    values.update(override)
    values = {key: value for key, value in values.items() if value is not None}
    with pytest.raises(ValidationError):
        GenerationRequest.model_validate(values)


def test_image_to_video_may_carry_the_consent_card_text_to_video_may_not():
    """consent=true is accepted on video only with a first frame (the picture it animates)."""
    frame = [{"artifact_id": str(uuid4()), "role": "first_frame"}]
    values = {"kind": "video", "prompt": "x", "seconds": 2, "fps": 16}
    request = GenerationRequest.model_validate({**values, "inputs": frame})
    assert request.consent is False
    consented = GenerationRequest.model_validate(
        {**values, "inputs": frame, "consent": True}
    )
    assert consented.consent is True
    assert request_options(consented)["consent"] is True
    with pytest.raises(ValidationError, match="unexpected_consent"):
        GenerationRequest.model_validate({**values, "consent": True})


def test_a_clip_from_the_owners_picture_has_the_length_of_one_shot():
    """Text to video goes up to 30 seconds; a clip that starts from a picture stays at 5."""
    frame = [{"artifact_id": str(uuid4()), "role": "first_frame"}]
    values = {"kind": "video", "prompt": "x", "fps": 16}
    for seconds, options in ((30, {}), (5, {"inputs": frame, "consent": True})):
        request = {**values, "seconds": seconds, **options}
        assert GenerationRequest.model_validate(request).seconds == seconds
    with pytest.raises(ValidationError, match="video_picture_too_long"):
        GenerationRequest.model_validate(
            {**values, "seconds": 6, "inputs": frame, "consent": True}
        )


@pytest.mark.parametrize(
    "value",
    [
        "../../etc/passwd",
        "https://example.invalid/a.png",
        "A3BB189E-8BF9-3888-9912-ACE4E6543002",
        "a3bb189e8bf938889912ace4e6543002xxxx",
        "{a3bb189e-8bf9-3888-9912-ace4e65430}",
        "",
    ],
)
def test_inputs_are_canonical_artifact_ids_never_paths_or_urls(value):
    """The model or client can name an input only by a canonical lower-case UUID."""
    with pytest.raises(ValidationError):
        MediaInput(artifact_id=value, role="reference")


def test_inputs_refuse_extra_fields_duplicates_and_more_than_eleven():
    """Inputs carry no path field, never repeat an id and are at most eleven (10 + mask)."""
    identifier = str(uuid4())
    with pytest.raises(ValidationError):
        MediaInput.model_validate(
            {"artifact_id": identifier, "role": "reference", "path": "/x"}
        )
    with pytest.raises(ValidationError):
        GenerationRequest(
            kind="image_edit",
            prompt="fixture",
            inputs=[
                media_input(identifier, "reference"),
                media_input(identifier, "reference"),
            ],
        )
    with pytest.raises(ValidationError):
        GenerationRequest(
            kind="lipsync",
            consent=True,
            speech_text="xin chào",
            inputs=[media_input(uuid4(), "face") for _ in range(5)],
        )
    with pytest.raises(ValidationError):
        GenerationRequest(
            kind="image_edit",
            prompt="fixture",
            inputs=[media_input(uuid4(), "reference") for _ in range(12)],
        )


def test_image_edit_takes_one_to_ten_references_and_one_trailing_mask():
    """Edit keeps the image envelope: 1-10 references, at most one mask, listed last."""
    one = GenerationRequest(
        kind="image_edit",
        prompt="fixture",
        inputs=[media_input(uuid4(), "reference")],
    )
    assert one.width == 512 and len(one.inputs) == 1
    ten = GenerationRequest(
        kind="image_edit",
        prompt="fixture",
        inputs=[media_input(uuid4(), "reference") for _ in range(10)]
        + [media_input(uuid4(), "mask")],
    )
    assert [item.role for item in ten.inputs][-1] == "mask" and len(ten.inputs) == 11
    for inputs in (
        [],
        [media_input(uuid4(), "reference") for _ in range(11)],
        [media_input(uuid4(), "first_frame")],
        [media_input(uuid4(), "mask")],
        [media_input(uuid4(), "mask"), media_input(uuid4(), "reference")],
        [media_input(uuid4(), "reference")]
        + [media_input(uuid4(), "mask") for _ in range(2)],
    ):
        with pytest.raises(ValidationError):
            GenerationRequest(kind="image_edit", prompt="fixture", inputs=inputs)


@pytest.mark.parametrize(
    "kind, roles, extra",
    [
        ("video", ["mask"], {"seconds": 2, "fps": 16}),
        ("lipsync", ["face", "mask"], {"speech_text": "x", "consent": True}),
        ("image", ["mask"], {}),
    ],
)
def test_mask_role_is_refused_outside_image_edit(kind, roles, extra):
    """Only an edit takes a mask; every other kind refuses the role."""
    body = {"prompt": "x"} if kind != "lipsync" else {}
    with pytest.raises(ValidationError):
        GenerationRequest(
            kind=kind,
            inputs=[media_input(uuid4(), role) for role in roles],
            **body,
            **extra,
        )


@pytest.mark.parametrize(
    ("values", "valid"),
    [
        ({"roles": ["face", "audio"], "consent": True}, True),
        ({"roles": ["face"], "speech": True, "consent": True}, True),
        ({"roles": ["face"], "speech": True, "consent": True, "prompt": "x"}, True),
        ({"roles": ["face", "audio"], "speech": True, "consent": True}, False),
        ({"roles": ["face"], "consent": True}, False),
        ({"roles": ["face", "audio"]}, False),
        ({"roles": ["audio"], "speech": True, "consent": True}, False),
        ({"roles": ["face", "face"], "speech": True, "consent": True}, False),
        ({"roles": ["face", "audio", "audio"], "consent": True}, False),
        ({"roles": ["face", "reference"], "speech": True, "consent": True}, False),
        ({"roles": ["face"], "speech": True, "consent": True, "fps": 25}, False),
        ({"roles": ["face"], "speech": True, "consent": True, "width": 512}, False),
        ({"roles": ["face"], "speech": True, "consent": True, "seconds": 3}, False),
    ],
)
def test_lipsync_needs_one_face_one_voice_and_consent(values, valid):
    """Lip sync takes exactly one face, one voice (audio input xor speech text) and consent."""
    payload = {
        "kind": "lipsync",
        "inputs": [
            {"artifact_id": str(uuid4()), "role": role} for role in values["roles"]
        ],
        "consent": values.get("consent", False),
    }
    if values.get("speech"):
        payload["speech_text"] = "Xin chào các bạn"
    for key in ("prompt", "fps", "width", "seconds"):
        if key in values:
            payload[key] = values[key]
    if valid:
        GenerationRequest.model_validate(payload)
    else:
        with pytest.raises(ValidationError):
            GenerationRequest.model_validate(payload)


@pytest.mark.parametrize(
    "override",
    [
        {},
        {"prompt": "x"},
        {"width": 512},
        {"seconds": 2},
        {"consent": True},
        {"inputs": [{"artifact_id": str(uuid4()), "role": "audio"}]},
        {"speech_text": " "},
        {"speech_text": "x" * 1201},
    ],
)
def test_speech_takes_only_bounded_words_to_speak(override):
    """Speech takes 1..1200 characters of text and nothing else (preset voice, no clone)."""
    payload = {"kind": "speech", "speech_text": "Xin chào"}
    payload.update(override)
    if not override:
        payload.pop("speech_text")
    with pytest.raises(ValidationError):
        GenerationRequest.model_validate(payload)
    assert GenerationRequest(kind="speech", speech_text="x" * 1200).speech_text


def test_kind_limits_match_the_adr_227_envelope():
    """Video and lip sync run at most 2400 s; images keep 930 s in memory; media is mp4/wav."""
    assert KIND_LIMITS["video"].max_job_seconds == 2400
    assert KIND_LIMITS["lipsync"].max_job_seconds == 2400
    assert KIND_LIMITS["image"].max_job_seconds == 930
    assert KIND_LIMITS["image_edit"].max_job_seconds == 930
    assert {kind: limit.suffix for kind, limit in KIND_LIMITS.items()} == {
        "image": "png",
        "image_edit": "png",
        "video": "mp4",
        "dialogue": "mp4",
        "lipsync": "mp4",
        "speech": "wav",
    }
    # A spoken clip films several shots in one pause (ADR-235).
    assert KIND_LIMITS["dialogue"].max_job_seconds == 2700
    assert KIND_LIMITS["dialogue"].max_media_seconds == 75
    assert not KIND_LIMITS["image"].persist and KIND_LIMITS["video"].persist
    # A silent clip over 5 seconds is joined from several shots (ADR-227 §17).
    assert KIND_LIMITS["video"].max_media_seconds == 30
    assert KIND_LIMITS["lipsync"].max_media_seconds == 30
    assert all(limit.max_bytes <= 48 * 1024**2 for limit in KIND_LIMITS.values())


@pytest.mark.parametrize(
    ("details", "expected"),
    [
        ({"duration_seconds": 2}, 2.0),
        ({"duration_seconds": 2.5}, 2.5),
        ({"duration_seconds": True}, None),
        ({"duration_seconds": 0}, None),
        ({"duration_seconds": -1}, None),
        ({"duration_seconds": float("nan")}, None),
        ({"duration_seconds": float("inf")}, None),
        ({"duration_seconds": "2"}, None),
        ({}, None),
        (None, None),
    ],
)
def test_media_duration_accepts_only_finite_positive_numbers(details, expected):
    """A backend's reported duration is used only when it is a finite positive number."""
    assert port.media_duration(details) == expected


# ---------------------------------------------------------------- flags and names


def test_media_flags_default_off_and_only_exact_one_enables(caplog):
    """Every v2 kind is off by default; only "1" turns one on; other values warn and stay off."""
    assert media_flags.enabled_kinds({}) == {"image"}
    assert media_flags.enabled_kinds(
        {
            "ASSISTANT_VIDEO_GENERATION_ENABLED": "0",
            "ASSISTANT_SPEECH_SYNTHESIS_ENABLED": "",
            "ASSISTANT_IMAGE_EDIT": "0",
        }
    ) == {"image"}
    everything = media_flags.enabled_kinds(
        {variable: "1" for variable in media_flags.KIND_FLAGS.values()}
    )
    assert everything == {"image", "image_edit", "video", "dialogue", "speech"}
    # Lip sync was dropped (ADR-227 §16): its old flag admits nothing.
    assert media_flags.enabled_kinds({"ASSISTANT_LIPSYNC_ENABLED": "1"}) == {"image"}
    caplog.set_level(logging.WARNING, logger=media_flags.__name__)
    for value in ("yes", "true", " 1", "1 # bật", "2"):
        assert media_flags.enabled_kinds(
            {"ASSISTANT_VIDEO_GENERATION_ENABLED": value}
        ) == {"image"}
    assert (
        "media_flag_invalid variable=ASSISTANT_VIDEO_GENERATION_ENABLED" in caplog.text
    )
    assert media_flags.VIDEO_ENV == "ASSISTANT_VIDEO_GENERATION_ENABLED"
    assert media_flags.IMAGE_EDIT_ENV == "ASSISTANT_IMAGE_EDIT"


def test_media_flags_read_the_process_environment(monkeypatch):
    """Without an explicit mapping the flags come from os.environ."""
    for variable in media_flags.KIND_FLAGS.values():
        monkeypatch.delenv(variable, raising=False)
    assert media_flags.enabled_kinds() == {"image"}
    monkeypatch.setenv("ASSISTANT_VIDEO_GENERATION_ENABLED", "1")
    assert media_flags.enabled_kinds() == {"image", "video"}


def test_stack_guard_checks_the_media_flags_with_the_apps_values():
    """--features refuses the same values the app reads as off (feature_flag_invalid)."""
    from scripts import aevra_stack as guard

    for variable in media_flags.KIND_FLAGS.values():
        assert guard.APP_FLAGS[variable] == media_flags.FLAG_VALUES, variable
    refused = guard.app_flag_refusals({"ASSISTANT_VIDEO_GENERATION_ENABLED": "yes"})
    assert [row.line() for row in refused] == [
        "code=feature_flag_invalid key=ASSISTANT_VIDEO_GENERATION_ENABLED"
    ]
    assert guard.app_flag_refusals({"ASSISTANT_LIPSYNC_ENABLED": "0"}) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Phở bò Hà Nội đẹp", "pho-bo-ha-noi-dep"),
        ("ĐƯỜNG phố Sài Gòn", "duong-pho-sai-gon"),
        ("../../etc/passwd", "etc-passwd"),
        ("ảnh", "anh"),
        ("日本語", ""),
        ("", ""),
        (None, ""),
        ("a" * 60, "a" * 40),
        ("một hai ba bốn năm sáu bảy tám chín mười mười một", None),
    ],
)
def test_slug_is_ascii_bounded_and_path_free(text, expected):
    """Names come from the owner's words without diacritics, paths or control syntax."""
    result = slug(text)
    if expected is not None:
        assert result == expected
    assert len(result) <= 40 and all(c.isalnum() or c == "-" for c in result)
    assert media_artifact_name("video", "mp4", text) == (
        f"video-{result}.mp4" if result else "video.mp4"
    )


# ---------------------------------------------------------------- job manager


def test_unknown_kind_is_refused_at_construction():
    """Only port kinds can be wired."""
    with pytest.raises(ValueError, match="unknown_generation_kind"):
        GenerationJobs(asyncio.Lock(), backends={"audio": V2Backend()})


@pytest.mark.asyncio
async def test_flag_off_kind_is_unavailable_even_with_a_backend(store):
    """A wired backend is not enough: the kind's flag must be on, and kept kinds need a store."""
    owner = uuid4()
    off = GenerationJobs(
        asyncio.Lock(),
        backends={"video": V2Backend()},
        enabled_kinds=media_flags.enabled_kinds({}),
        store=store,
    )
    without_store = jobs_for("video", V2Backend())
    for jobs in (off, without_store):
        assert not jobs.available("video")
        with pytest.raises(HarnessError, match="generation_capability_unavailable"):
            jobs.start(owner, video_request())
        assert not jobs.jobs and not jobs.tasks
        await jobs.close()
    assert store.list(owner) == []


@pytest.mark.asyncio
async def test_legacy_image_job_keeps_the_v1_call_and_memory_artifact(store):
    """With v2 flags off, an image job calls generate(request) and keeps bytes in memory."""
    owner = uuid4()
    backend = LegacyImageBackend()
    jobs = GenerationJobs(
        asyncio.Lock(),
        backends={"image": backend},
        enabled_kinds=media_flags.enabled_kinds({}),
        store=store,
    )
    identifier = UUID(
        jobs.start(owner, GenerationRequest(kind="image", prompt="fixture"))["id"]
    )
    row = await finished(jobs, owner, identifier)
    assert row["state"] == "succeeded" and backend.calls == 1
    assert set(row["options"]) == V1_OPTION_KEYS and "artifact_id" not in row
    assert "progress" not in row
    assert jobs.artifact(owner, identifier).content == PNG
    assert jobs.stored_artifact(owner, identifier) is None
    assert store.list(owner) == []
    await jobs.close()


@pytest.mark.asyncio
async def test_video_job_is_kept_in_the_store_with_progress_and_no_prompt(
    store, caplog
):
    """A video result becomes a tool artifact; the row has its id, progress and no prompt."""
    caplog.set_level(logging.INFO)
    owner, other = uuid4(), uuid4()
    backend = V2Backend(details={"duration_seconds": 2.0, "steps": 4, "prompt": "x"})
    jobs = jobs_for("video", backend, store)
    identifier = UUID(jobs.start(owner, video_request())["id"])
    row = await finished(jobs, owner, identifier)
    assert row["state"] == "succeeded", row
    assert row["mime_type"] == "video/mp4" and row["bytes"] == len(MP4)
    assert row["sha256"] == hashlib.sha256(MP4).hexdigest()
    assert row["progress"] == dict(phase="denoising", step=4, total=4)
    assert row["details"] == {"duration_seconds": 2.0, "steps": 4}
    assert "prompt" not in row["options"] and row["options"]["width"] == 832
    assert row["name"] == "video-con-meo-private-prompt-canary-tren-mai.mp4"
    stored = store.get(owner, UUID(row["artifact_id"]))
    assert stored["media_type"] == "video/mp4" and stored["tool"] == "video.generate"
    assert stored["source"] == "tool" and stored["sha256"] == row["sha256"]
    assert jobs.stored_artifact(owner, identifier) == UUID(row["artifact_id"])
    with pytest.raises(HarnessError, match="generation_artifact_stored"):
        jobs.artifact(owner, identifier)
    with pytest.raises(HarnessError, match="generation_not_found"):
        jobs.get(other, identifier)
    with pytest.raises(HarnessError, match="generation_not_found"):
        jobs.stored_artifact(other, identifier)
    assert not jobs.artifacts
    assert jobs.remove(owner, identifier)["removed"]
    assert store.get(owner, UUID(row["artifact_id"]))["id"] == row["artifact_id"]
    assert "PRIVATE-PROMPT-CANARY" not in caplog.text
    assert "private-prompt-canary" not in caplog.text
    assert "con mèo" not in caplog.text.lower()
    await jobs.close()


@pytest.mark.asyncio
async def test_video_first_frame_is_resolved_by_id_and_passed_as_bytes(store):
    """The host reads the owner's kept upload and hands bytes plus provenance, never a path."""
    owner = uuid4()
    upload = store.put(owner, PNG, name="mèo.png", kind="files", source="upload")
    backend = V2Backend()
    jobs = jobs_for("video", backend, store)
    request = video_request(inputs=[media_input(upload["id"], "first_frame")])
    identifier = UUID(jobs.start(owner, request)["id"])
    row = await finished(jobs, owner, identifier)
    assert row["state"] == "succeeded", row
    ((seen, inputs),) = backend.calls
    assert seen.inputs == request.inputs
    assert inputs == (
        ResolvedInput("first_frame", upload["id"], "image/png", upload["sha256"], PNG),
    )
    assert not hasattr(inputs[0], "path")
    assert row["options"]["inputs"] == [
        dict(artifact_id=upload["id"], role="first_frame")
    ]
    await jobs.close()


@pytest.mark.asyncio
async def test_inputs_of_another_owner_wrong_type_or_too_large_are_refused_at_start(
    store, monkeypatch
):
    """Foreign or absent ids look the same (404); type 415 and size 413 refuse before a job."""
    owner, other = uuid4(), uuid4()
    foreign = store.put(other, PNG, name="a.png", kind="files", source="upload")
    text = store.put(owner, b"hello", name="a.md", tool="doc.create_text")
    own_png = store.put(owner, PNG, name="b.png", kind="files", source="upload")
    jobs = jobs_for("video", V2Backend(), store)
    cases = [
        (foreign["id"], "generation_input_missing"),
        (str(uuid4()), "generation_input_missing"),
        (text["id"], "generation_input_unsupported"),
    ]
    for identifier, code in cases:
        with pytest.raises(HarnessError, match=code):
            jobs.start(
                owner, video_request(inputs=[media_input(identifier, "first_frame")])
            )
    monkeypatch.setitem(port.ROLE_MAX_BYTES, "first_frame", len(PNG) - 1)
    with pytest.raises(HarnessError, match="generation_input_too_large") as caught:
        jobs.start(
            owner, video_request(inputs=[media_input(own_png["id"], "first_frame")])
        )
    assert caught.value.status == 413
    monkeypatch.setitem(port.ROLE_MAX_BYTES, "first_frame", 20 * 1024**2)
    monkeypatch.setattr(generation, "MAX_INPUT_TOTAL_BYTES", len(PNG) - 1)
    with pytest.raises(HarnessError, match="generation_input_too_large"):
        jobs.start(
            owner, video_request(inputs=[media_input(own_png["id"], "first_frame")])
        )
    assert not jobs.jobs and not jobs.tasks
    no_store = jobs_for("image_edit", V2Backend(PNG, "image/png", {}))
    with pytest.raises(HarnessError, match="generation_capability_unavailable"):
        no_store.start(
            owner,
            GenerationRequest(
                kind="image_edit",
                prompt="x",
                inputs=[media_input(own_png["id"], "reference")],
            ),
        )
    await jobs.close()
    await no_store.close()


@pytest.mark.asyncio
async def test_input_removed_or_changed_before_the_read_fails_the_job(store, tmp_path):
    """An input removed while queued is missing; changed bytes are refused, nothing is stored."""
    owner = uuid4()
    first = store.put(owner, PNG, name="a.png", kind="files", source="upload")
    second = store.put(owner, PNG + b"x", name="b.png", kind="files", source="upload")
    backend = V2Backend()
    jobs = jobs_for("video", backend, store)
    await jobs.admission.acquire()
    removed = UUID(
        jobs.start(
            owner, video_request(inputs=[media_input(first["id"], "first_frame")])
        )["id"]
    )
    changed = UUID(
        jobs.start(
            owner, video_request(inputs=[media_input(second["id"], "first_frame")])
        )["id"]
    )
    store.remove(owner, UUID(first["id"]), "files")
    content = tmp_path / "state" / "files" / str(owner) / second["id"]
    os.chmod(content, 0o600)
    content.write_bytes(b"\x89PNG tampered!" + b"\x00" * 59)
    jobs.admission.release()
    assert (await finished(jobs, owner, removed))["error"] == {
        "code": "generation_input_missing"
    }
    assert (await finished(jobs, owner, changed))["error"] == {
        "code": "generation_input_unavailable"
    }
    assert backend.calls == [] and store.list(owner) == []
    assert not jobs.admission.locked()
    await jobs.close()


@pytest.mark.asyncio
async def test_lipsync_and_speech_results_are_kept_with_their_names(store, caplog):
    """Lip sync reads a stored face video and logs consent; speech becomes a WAV artifact."""
    caplog.set_level(logging.INFO)
    owner = uuid4()
    face = store.put(owner, MP4, name="mat.mp4", tool="video.generate")
    lipsync = V2Backend(details={"duration_seconds": 12.5})
    jobs = GenerationJobs(
        asyncio.Lock(),
        backends={"lipsync": lipsync, "speech": V2Backend(WAV, "audio/wav")},
        enabled_kinds={"image", "lipsync", "speech"},
        store=store,
        prepare=screening(screened),
        review=passthrough,
    )
    request = GenerationRequest(
        kind="lipsync",
        inputs=[media_input(face["id"], "face")],
        speech_text="Xin chào PRIVATE-SPEECH-CANARY",
        consent=True,
    )
    identifier = UUID(jobs.start(owner, request)["id"])
    row = await finished(jobs, owner, identifier)
    assert row["state"] == "succeeded", row
    assert row["name"] == "lipsync-xin-chao-private-speech-canary.mp4"
    assert row["options"]["consent"] is True and "speech_text" not in row["options"]
    assert lipsync.calls[0][1][0].media_type == "video/mp4"
    assert "consent=yes" in caplog.text
    speech = UUID(
        jobs.start(owner, GenerationRequest(kind="speech", speech_text="Xin chào"))[
            "id"
        ]
    )
    row = await finished(jobs, owner, speech)
    assert row["state"] == "succeeded", row
    assert row["name"] == "giong-xin-chao.wav"
    assert store.get(owner, UUID(row["artifact_id"]))["media_type"] == "audio/wav"
    assert "PRIVATE-SPEECH-CANARY" not in caplog.text
    await jobs.close()


@pytest.mark.parametrize(
    ("content", "mime", "details", "override"),
    [
        (MP4, "video/webm", {"duration_seconds": 2}, {}),
        (b"\x00" * 64, "video/mp4", {"duration_seconds": 2}, {}),
        (MP4, "video/mp4", {}, {}),
        (MP4, "video/mp4", {"duration_seconds": 2.6}, {}),
        (MP4, "video/mp4", {"duration_seconds": 2.5}, {"max_bytes": len(MP4) - 1}),
        (b"", "video/mp4", {"duration_seconds": 2}, {}),
    ],
)
@pytest.mark.asyncio
async def test_invalid_results_fail_closed_and_store_nothing(
    store, monkeypatch, content, mime, details, override
):
    """Wrong type, container, missing or excessive duration, or size: nothing is published."""
    if override:
        monkeypatch.setitem(
            KIND_LIMITS, "video", replace(KIND_LIMITS["video"], **override)
        )
    owner = uuid4()
    jobs = jobs_for("video", V2Backend(content, mime, details), store)
    identifier = UUID(jobs.start(owner, video_request())["id"])
    row = await finished(jobs, owner, identifier)
    assert row["state"] == "failed"
    assert row["error"] == {"code": "generation_output_invalid"}
    assert store.list(owner) == [] and not jobs.artifacts
    await jobs.close()


@pytest.mark.asyncio
async def test_duration_at_the_cap_plus_slack_is_accepted(store):
    """A 2 s request may return up to 2.5 s (encoder padding, frame rounding)."""
    owner = uuid4()
    jobs = jobs_for("video", V2Backend(details={"duration_seconds": 2.5}), store)
    identifier = UUID(jobs.start(owner, video_request())["id"])
    assert (await finished(jobs, owner, identifier))["state"] == "succeeded"
    await jobs.close()


@pytest.mark.asyncio
async def test_backend_generation_errors_keep_their_finite_code(store):
    """A backend code (e.g. video_safety_refused) is kept; prompts never ride along."""
    owner = uuid4()
    jobs = jobs_for(
        "video", V2Backend(error=GenerationError("video_safety_refused")), store
    )
    identifier = UUID(jobs.start(owner, video_request())["id"])
    row = await finished(jobs, owner, identifier)
    assert row["error"] == {"code": "video_safety_refused"}
    assert store.list(owner) == []
    jobs.backends["video"] = V2Backend(error=RuntimeError(PROMPT))
    second = UUID(jobs.start(owner, video_request())["id"])
    assert (await finished(jobs, owner, second))["error"] == {
        "code": "generation_failed"
    }
    await jobs.close()


class SlowBackend:
    """Declare a long whole-job bound."""

    timeout_seconds = 5000


def test_job_seconds_caps_each_kind_and_accepts_a_per_kind_function():
    """The backend bound is capped per kind (2400 s video/lipsync, 930 s images)."""
    assert job_seconds(SlowBackend(), "video") == 2400
    assert job_seconds(SlowBackend(), "lipsync") == 2400
    assert job_seconds(SlowBackend(), "image") == 930
    assert job_seconds(SlowBackend(), "speech") == 300
    assert job_seconds(SlowBackend()) == 930

    class PerKind:
        def timeout_seconds(self, kind):
            return {"video": 1800, "image": 600}[kind]

    assert job_seconds(PerKind(), "video") == 1800
    assert job_seconds(PerKind(), "image") == 600
    assert job_seconds(PerKind(), "lipsync") == generation.DEFAULT_JOB_SECONDS
    for odd in (True, 0, -5, float("nan"), float("inf"), "900", None):
        backend = type("Odd", (), {"timeout_seconds": odd})()
        assert job_seconds(backend, "video") == generation.DEFAULT_JOB_SECONDS
    assert job_seconds(object(), "video") == generation.DEFAULT_JOB_SECONDS


@pytest.mark.asyncio
async def test_job_timeout_cancels_the_backend_and_stores_nothing(store, monkeypatch):
    """A job past its bound fails as generation_timeout after the backend saw cancellation."""
    bounds = []

    def short(backend, kind="image"):
        bounds.append((kind, generation.KIND_LIMITS[kind].max_job_seconds))
        return 0.05

    monkeypatch.setattr(generation, "job_seconds", short)
    owner = uuid4()
    backend = V2Backend(block=True)
    jobs = jobs_for("video", backend, store)
    identifier = UUID(jobs.start(owner, video_request())["id"])
    row = await finished(jobs, owner, identifier)
    assert row["error"] == {"code": "generation_timeout"} and backend.cancelled
    assert bounds == [("video", 2400)]
    assert store.list(owner) == [] and not jobs.admission.locked()
    await jobs.close()


@pytest.mark.asyncio
async def test_cancel_while_running_joins_the_backend_and_releases_admission(store):
    """Cancelling a running v2 job joins the adapter, keeps nothing and frees the admission."""
    owner = uuid4()
    backend = V2Backend(block=True)
    jobs = jobs_for("video", backend, store)
    identifier = UUID(jobs.start(owner, video_request())["id"])
    for _ in range(20):
        await asyncio.sleep(0)
    assert jobs.get(owner, identifier)["state"] == "running"
    assert jobs.get(owner, identifier)["progress"] == dict(
        phase="denoising", step=1, total=4
    )
    with pytest.raises(HarnessError, match="generation_active"):
        jobs.remove(owner, identifier)
    assert (await jobs.cancel(owner, identifier))["state"] == "cancelled"
    assert backend.cancelled and store.list(owner) == []
    assert not jobs.admission.locked()
    assert jobs.remove(owner, identifier)["removed"]
    await jobs.close()


class GatedStore:
    """Wrap a store so put blocks in its thread until the test opens the gate."""

    def __init__(self, inner):
        """Hold the real store and a gate."""
        self.inner, self.gate, self.entered = (
            inner,
            threading.Event(),
            threading.Event(),
        )

    def put(self, *arguments, **options):
        """Wait for the gate, then write for real."""
        self.entered.set()
        assert self.gate.wait(10)
        return self.inner.put(*arguments, **options)

    def __getattr__(self, name):
        """Delegate everything else."""
        return getattr(self.inner, name)


@pytest.mark.asyncio
async def test_cancel_during_publish_removes_the_written_artifact(store):
    """A publish cancelled mid-write joins the write and deletes what it wrote."""
    owner = uuid4()
    gated = GatedStore(store)
    jobs = jobs_for("video", V2Backend(), gated)
    identifier = UUID(jobs.start(owner, video_request())["id"])
    deadline = time.monotonic() + 5
    while not gated.entered.is_set():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.01)
    assert jobs.get(owner, identifier)["state"] == "publishing"
    cancelling = asyncio.create_task(jobs.cancel(owner, identifier))
    await asyncio.sleep(0.05)
    assert not cancelling.done()
    gated.gate.set()
    assert (await cancelling)["state"] == "cancelled"
    assert store.list(owner) == [] and not jobs.admission.locked()
    await jobs.close()


@pytest.mark.asyncio
async def test_store_refusal_keeps_the_store_code(store, monkeypatch):
    """A quota or type refusal of the store fails the job with the store's code."""
    owner = uuid4()
    monkeypatch.setattr(store, "quota", len(MP4) - 1)
    jobs = jobs_for("video", V2Backend(), store)
    identifier = UUID(jobs.start(owner, video_request())["id"])
    row = await finished(jobs, owner, identifier)
    assert row["state"] == "failed" and row["error"]["code"] == "artifact_too_large"
    await jobs.close()


@pytest.mark.asyncio
async def test_admission_wait_is_bounded(store, monkeypatch):
    """A queued v2 job waits at most ADMISSION_SECONDS for the CORE admission."""
    monkeypatch.setattr(generation, "ADMISSION_SECONDS", 0.05)
    owner = uuid4()
    backend = V2Backend()
    jobs = jobs_for("video", backend, store)
    await jobs.admission.acquire()
    identifier = UUID(jobs.start(owner, video_request())["id"])
    row = await finished(jobs, owner, identifier)
    jobs.admission.release()
    assert row["error"] == {"code": "generation_busy"} and backend.calls == []
    await jobs.close()


@pytest.mark.asyncio
async def test_prepare_hook_may_change_only_the_prompt(store):
    """prepare() rewrites the prompt the backend sees; anything else fails the job."""
    owner = uuid4()
    seen = []

    async def translate(owner_id, request, inputs):
        seen.append((owner_id, inputs))
        return request.model_copy(update={"prompt": "a cat on a roof"})

    backend = V2Backend()
    jobs = jobs_for("video", backend, store, prepare=translate)
    identifier = UUID(jobs.start(owner, video_request())["id"])
    row = await finished(jobs, owner, identifier)
    assert row["state"] == "succeeded", row
    assert backend.calls[0][0].prompt == "a cat on a roof"
    assert seen == [(owner, ())] and "prompt" not in row["options"]
    # The artifact is named from the owner's own words, not the translation.
    assert row["name"].startswith("video-con-meo")

    async def widen(owner_id, request, inputs):
        return request.model_copy(update={"seconds": 8})

    async def wrong_type(owner_id, request, inputs):
        return {"prompt": "x"}

    async def refuse(owner_id, request, inputs):
        raise GenerationError("media_prompt_refused")

    for hook, code in (
        (widen, "generation_prepare_invalid"),
        (wrong_type, "generation_prepare_invalid"),
        (refuse, "media_prompt_refused"),
    ):
        other = V2Backend()
        failing = jobs_for("video", other, store, prepare=hook)
        identifier = UUID(failing.start(owner, video_request())["id"])
        assert (await finished(failing, owner, identifier))["error"] == {"code": code}
        assert other.calls == []
        await failing.close()
    await jobs.close()


@pytest.mark.asyncio
async def test_prepare_timeout_and_cancellation(store, monkeypatch):
    """A slow prepare fails with its own code; cancelling during prepare runs no backend."""
    monkeypatch.setattr(generation, "PREPARE_SECONDS", 0.05)
    owner = uuid4()
    stuck = asyncio.Event()

    async def slow(owner_id, request, inputs):
        await stuck.wait()

    backend = V2Backend()
    jobs = jobs_for("video", backend, store, prepare=slow)
    identifier = UUID(jobs.start(owner, video_request())["id"])
    assert (await finished(jobs, owner, identifier))["error"] == {
        "code": "generation_prepare_timeout"
    }
    monkeypatch.setattr(generation, "PREPARE_SECONDS", 30)
    second = UUID(jobs.start(owner, video_request())["id"])
    for _ in range(10):
        await asyncio.sleep(0)
    assert jobs.get(owner, second)["state"] == "preparing"
    assert (await jobs.cancel(owner, second))["state"] == "cancelled"
    assert backend.calls == [] and not jobs.admission.locked()
    await jobs.close()


@pytest.mark.asyncio
async def test_progress_keeps_only_known_phases_and_bounded_counts(store):
    """Unknown phases, booleans, negatives, totals of 0 and steps past the total are ignored."""
    owner = uuid4()
    reports = []

    class Reporter(V2Backend):
        async def generate(self, request, *, inputs=(), progress=None):
            for event in (
                ("denoising", 3, 10),
                ("secret-phase", 1, 2),
                ("denoising", True, 10),
                ("denoising", -1, 10),
                ("denoising", 11, 10),
                ("denoising", 1, 0),
                ("denoising", 1, 10**9),
                ("denoising", 1.5, 10),
            ):
                progress(*event)
                reports.append(dict(jobs.get(owner, identifier)["progress"]))
            return GeneratedMedia(MP4, "video/mp4", "m", "r", {"duration_seconds": 2.0})

    jobs = jobs_for("video", Reporter(), store)
    identifier = UUID(jobs.start(owner, video_request())["id"])
    row = await finished(jobs, owner, identifier)
    assert row["state"] == "succeeded"
    assert all(
        report == dict(phase="denoising", step=3, total=10) for report in reports
    )
    sink = jobs.progress_sink(identifier, jobs.jobs[identifier])
    sink("muxing")
    assert jobs.get(owner, identifier)["progress"]["phase"] == "denoising"
    await jobs.close()


@pytest.mark.asyncio
async def test_close_cancels_running_v2_jobs_and_refuses_new_ones(store):
    """Shutdown joins a running video job, keeps nothing and refuses later starts."""
    owner = uuid4()
    backend = V2Backend(block=True)
    jobs = jobs_for("video", backend, store)
    identifier = UUID(jobs.start(owner, video_request())["id"])
    for _ in range(10):
        await asyncio.sleep(0)
    await jobs.close()
    assert jobs.get(owner, identifier)["state"] == "cancelled" and backend.cancelled
    assert store.list(owner) == []
    with pytest.raises(HarnessError, match="generation_capability_unavailable"):
        jobs.start(owner, video_request())


# ---------------------------------------------------------------- HTTP surface


def harness_app(tmp_path):
    """Compose the harness with a private state directory (no image backend, flags off)."""
    state = tmp_path / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    return compose(
        FastAPI(),
        inference=FixtureInference(),
        asset_root=fixture_assets(tmp_path),
        history_dir=state,
    )


@pytest.mark.parametrize("flag", ["0", "1"])
def test_api_refuses_v2_kinds_without_a_wired_backend(
    auth_settings, tmp_path, monkeypatch, flag
):
    """Flags alone wire nothing: every v2 kind answers 503 and no job is kept."""
    for variable in media_flags.KIND_FLAGS.values():
        monkeypatch.setenv(variable, flag)
    app = harness_app(tmp_path)
    face = str(uuid4())
    bodies = [
        {"kind": "video", "prompt": "x", "seconds": 2, "fps": 16},
        {
            "kind": "image_edit",
            "prompt": "x",
            "inputs": [{"artifact_id": face, "role": "reference"}],
        },
        {
            "kind": "lipsync",
            "inputs": [{"artifact_id": face, "role": "face"}],
            "speech_text": "xin chào",
            "consent": True,
        },
        {"kind": "speech", "speech_text": "xin chào"},
    ]
    with TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    ) as client:
        headers = bearer(auth_settings)
        for body in bodies:
            response = client.post(PREFIX + "/generations", headers=headers, json=body)
            assert response.status_code == 503, body
            assert response.json()["detail"]["code"] == (
                "generation_capability_unavailable"
            )
        invalid = client.post(
            PREFIX + "/generations",
            headers=headers,
            json={
                "kind": "video",
                "prompt": "x",
                "seconds": 2,
                "fps": 16,
                "width": 1000,
                "height": 480,
            },
        )
        assert invalid.status_code == 422
        assert client.get(PREFIX + "/generations", headers=headers).json() == []


def test_compose_safety_on_translation_off_still_runs_the_l0_screen(
    auth_settings, tmp_path, monkeypatch
):
    """ASSISTANT_MEDIA_SAFETY=1 with translation at its default off: video still gets L0.

    /image keeps its legacy path (no translator in app.state), but generation jobs get a
    screen-only CORE call; a refused prompt never reaches the backend.
    """
    monkeypatch.setenv("ASSISTANT_MEDIA_SAFETY", "1")
    monkeypatch.delenv("ASSISTANT_MEDIA_PROMPT_TRANSLATE", raising=False)
    monkeypatch.setenv(media_flags.KIND_FLAGS["video"], "1")
    calls = []

    class PlanningInference(FixtureInference):
        """Fixture CORE with the structured call; every screen answer refuses."""

        async def plan(self, messages, *, schema, evidence=(), now=None, **options):
            calls.append(messages)
            return (
                '{"prompt": "-", "refuse": true, "category": "sexual_minors"}',
                {},
            )

    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700, exist_ok=True)
    app = compose(
        FastAPI(),
        inference=PlanningInference(),
        asset_root=fixture_assets(tmp_path),
        history_dir=state_dir,
    )
    with TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    ) as client:
        state = client.app.state
        jobs = state.generation_jobs
        assert state.media_prompt is None and state.media_review is not None
        assert jobs.prepare.screens_prompts is True
        backend = V2Backend()
        jobs.backends["video"] = backend
        jobs.review = passthrough
        headers = bearer(auth_settings)
        created = client.post(
            PREFIX + "/generations",
            headers=headers,
            json={"kind": "video", "prompt": PROMPT, "seconds": 2, "fps": 16},
        )
        assert created.status_code == 200, created.text
        identifier = created.json()["id"]
        deadline = time.monotonic() + 10
        while True:
            row = client.get(
                PREFIX + f"/generations/{identifier}", headers=headers
            ).json()
            if row["state"] in ("succeeded", "failed", "cancelled"):
                break
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert row["state"] == "failed" and row["error"] == {
            "code": "media_prompt_refused"
        }
        assert backend.calls == [] and len(calls) == 1
        assert "only the safety screen" in calls[0][0]["content"]


def test_compose_safety_on_without_core_screen_keeps_screened_kinds_off(
    tmp_path, monkeypatch
):
    """Without a CORE structured call there is no L0, so video and speech stay unavailable."""
    monkeypatch.setenv("ASSISTANT_MEDIA_SAFETY", "1")
    monkeypatch.delenv("ASSISTANT_MEDIA_PROMPT_TRANSLATE", raising=False)
    for kind in ("video", "speech"):
        monkeypatch.setenv(media_flags.KIND_FLAGS[kind], "1")
    app = harness_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)):
        jobs = app.state.generation_jobs
        jobs.backends.update(video=V2Backend(), speech=V2Backend(WAV, "audio/wav"))
        assert getattr(jobs.prepare, "screens_prompts", False) is False
        assert not jobs.available("video") and not jobs.available("speech")


def test_api_downloads_a_stored_video_only_for_its_owner(auth_settings, tmp_path):
    """GET /generations/{id}/artifact streams the kept MP4 to its owner, 404 to anyone else."""
    app = harness_app(tmp_path)
    with TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    ) as client:
        state = client.app.state
        state.generation_jobs = GenerationJobs(
            state.product_harness.admission,
            backends={"video": V2Backend()},
            enabled_kinds={"image", "video"},
            store=state.artifact_store,
            prepare=screening(screened),
            review=passthrough,
        )
        headers = bearer(auth_settings)
        created = client.post(
            PREFIX + "/generations",
            headers=headers,
            json={"kind": "video", "prompt": PROMPT, "seconds": 2, "fps": 16},
        )
        assert created.status_code == 200, created.text
        identifier = created.json()["id"]
        deadline = time.monotonic() + 10
        while True:
            row = client.get(
                PREFIX + f"/generations/{identifier}", headers=headers
            ).json()
            if row["state"] in ("succeeded", "failed", "cancelled"):
                break
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert row["state"] == "succeeded", row
        response = client.get(
            PREFIX + f"/generations/{identifier}/artifact", headers=headers
        )
        assert response.status_code == 200
        assert response.content == MP4
        assert response.headers["content-type"] == "video/mp4"
        assert "attachment" in response.headers["content-disposition"]
        other = client.get(
            PREFIX + f"/generations/{identifier}/artifact",
            headers=bearer(auth_settings, 1),
        )
        assert other.status_code == 404
