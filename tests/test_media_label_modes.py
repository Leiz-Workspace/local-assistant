"""Verify ASSISTANT_MEDIA_AI_LABEL = off | metadata | visible (ADR-227 §7, owner decision O5).

Owner decision of 2026-12-18: the AI label is off by default and stays a flag the owner turns
on when sharing. These tests pin each mode in the review hook, /image and the job manager, the
fail-closed metadata write, and the startup and preflight checks of the value.
"""

import asyncio
import logging
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from apps.harness import assistant_flags
from apps.harness.generation import GenerationJobs, screening
from apps.harness.media_review import (
    MediaReview,
    build_media_review,
    media_label_mode,
    media_label_painted,
)
from src.application.ports.media_generation import (
    GeneratedMedia,
    GenerationError,
    GenerationRequest,
    MediaInput,
    ResolvedInput,
)
from src.application.services.media_safety import (
    CODES,
    MediaSafetyError,
    label_rects,
)
from src.infrastructure import media_disclosure
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.media_disclosure import (
    DisclosureError,
    MediaDisclosure,
    read_png_xmp,
    xmp_packet,
)
from tests.test_media_safety import (
    CANARY,
    MP4,
    FakeClassifier,
    FakeDisclosure,
    FakeSampler,
    FakeVision,
    png,
)

SAFE = {"ASSISTANT_MEDIA_SAFETY": "1"}
VIDEO_DETAILS = {"frames": 49, "fps": 16, "duration_seconds": 3.0}


def media(content=None, mime="image/png", details=None):
    return GeneratedMedia(
        png(64, 48) if content is None else content,
        mime,
        "fixture-model",
        "fixture-rev",
        {} if details is None else details,
    )


def review_for(mode, disclosure=None, classifier=None):
    return MediaReview(
        classifier or FakeClassifier(),
        FakeVision(),
        sampler=FakeSampler(),
        label=mode,
        disclosure=disclosure,
    )


# ---------------------------------------------------------------- flag reading


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, "off"),
        ({"ASSISTANT_MEDIA_AI_LABEL": ""}, "off"),
        ({"ASSISTANT_MEDIA_AI_LABEL": "off"}, "off"),
        ({"ASSISTANT_MEDIA_AI_LABEL": "metadata"}, "metadata"),
        ({"ASSISTANT_MEDIA_AI_LABEL": "visible"}, "visible"),
    ],
    ids=["unset", "empty", "off", "metadata", "visible"],
)
def test_flag_reader_defaults_off(environ, expected):
    assert assistant_flags.media_ai_label(environ) == expected
    assert media_label_mode({**environ, **SAFE}) == expected
    assert media_label_painted({**environ, **SAFE}) is (expected == "visible")


@pytest.mark.parametrize(
    "value", ["0", "1", "on", "true", "OFF", "Visible", " metadata", "visible # bật"]
)
def test_other_values_stop_startup(value):
    environ = {"ASSISTANT_MEDIA_AI_LABEL": value, **SAFE}
    with pytest.raises(RuntimeError, match="^media_ai_label_flag_invalid$"):
        assistant_flags.media_ai_label(environ)
    with pytest.raises(RuntimeError, match="^media_ai_label_flag_invalid$"):
        media_label_mode(environ)


@pytest.mark.parametrize("mode", ["metadata", "visible"])
@pytest.mark.parametrize(
    "safety", [None, "", "0", "yes"], ids=["unset", "empty", "zero", "yes"]
)
def test_a_label_without_the_safety_review_stops_startup(mode, safety):
    environ = {"ASSISTANT_MEDIA_AI_LABEL": mode}
    if safety is not None:
        environ["ASSISTANT_MEDIA_SAFETY"] = safety
    with pytest.raises(RuntimeError, match="^media_ai_label_requires_safety$"):
        media_label_mode(environ)
    assert media_label_mode({"ASSISTANT_MEDIA_AI_LABEL": "off"}) == "off"


def test_the_process_environment_is_read_by_default(monkeypatch):
    monkeypatch.delenv("ASSISTANT_MEDIA_AI_LABEL", raising=False)
    monkeypatch.delenv("ASSISTANT_MEDIA_SAFETY", raising=False)
    assert media_label_mode() == "off"
    monkeypatch.setenv("ASSISTANT_MEDIA_AI_LABEL", "metadata")
    monkeypatch.setenv("ASSISTANT_MEDIA_SAFETY", "1")
    assert (
        assistant_flags.media_ai_label() == "metadata"
        and media_label_mode() == "metadata"
    )


def test_review_constructor_takes_modes_and_the_old_booleans():
    classifier = FakeClassifier()
    assert MediaReview(classifier, FakeVision()).label == "off"
    assert MediaReview(classifier, FakeVision(), label=True).label == "visible"
    assert MediaReview(classifier, FakeVision(), label=False).label == "off"
    for odd in ("on", 1, None, "0"):
        with pytest.raises(ValueError):
            MediaReview(classifier, FakeVision(), label=odd)
    assert "media_label_write_failed" in CODES


# ---------------------------------------------------------------- review hook


@pytest.mark.asyncio
async def test_off_returns_every_result_unchanged_and_writes_nothing():
    disclosure = FakeDisclosure()
    review = review_for("off", disclosure)
    classifier = review.classifier
    image = media()
    assert (
        await review.review(GenerationRequest(kind="image", prompt="x"), image) is image
    )
    assert classifier.calls[0]["label"] is None
    video = media(MP4, "video/mp4", VIDEO_DETAILS)
    request = GenerationRequest(kind="video", prompt="x", seconds=3, fps=16)
    assert await review.review(request, video) is video
    wav = media(b"RIFF" + b"\x00" * 60, "audio/wav")
    speech = GenerationRequest(kind="speech", speech_text="Xin chào")
    assert await review.review(speech, wav) is wav
    kept = await review.review_image(image)
    assert kept.content == image.content
    assert disclosure.calls == []


@pytest.mark.asyncio
async def test_metadata_paints_nothing_and_needs_no_ai_label_from_backends():
    disclosure = FakeDisclosure()
    review = review_for("metadata", disclosure)
    kept = await review.review(GenerationRequest(kind="image", prompt="x"), media())
    assert review.classifier.calls[0]["label"] is None
    assert kept.content == png(64, 48) + b"|xmp:trained"
    request = GenerationRequest(kind="video", prompt="x", seconds=3, fps=16)
    for details in (VIDEO_DETAILS, {**VIDEO_DETAILS, "ai_label": False}):
        kept = await review.review(request, media(MP4, "video/mp4", details))
        assert kept.content == MP4 + b"|xmp:trained"
    assert [call[1] for call in disclosure.calls] == [
        "image/png",
        "video/mp4",
        "video/mp4",
    ]


@pytest.mark.asyncio
async def test_visible_paints_requires_the_backend_label_and_writes_metadata():
    disclosure = FakeDisclosure()
    review = review_for("visible", disclosure)
    kept = await review.review(GenerationRequest(kind="image", prompt="x"), media())
    assert review.classifier.calls[0]["label"] == label_rects(64, 48)
    assert kept.content == png(64, 48, (1, 2, 3)) + b"|xmp:trained"
    request = GenerationRequest(kind="video", prompt="x", seconds=3, fps=16)
    with pytest.raises(GenerationError) as error:
        await review.review(request, media(MP4, "video/mp4", VIDEO_DETAILS))
    assert error.value.code == "media_label_missing"
    kept = await review.review(
        request, media(MP4, "video/mp4", {**VIDEO_DETAILS, "ai_label": True})
    )
    assert kept.content == MP4 + b"|xmp:trained"


@pytest.mark.asyncio
async def test_lip_sync_dub_of_an_mp4_face_is_marked_composite():
    disclosure = FakeDisclosure()
    review = review_for("metadata", disclosure)
    request = GenerationRequest(
        kind="lipsync",
        consent=True,
        speech_text="Xin chào",
        inputs=[MediaInput(artifact_id=str(uuid4()), role="face")],
    )
    face_video = ResolvedInput("face", str(uuid4()), "video/mp4", "0" * 64, MP4)
    face_picture = ResolvedInput("face", str(uuid4()), "image/png", "0" * 64, png())
    result = media(MP4, "video/mp4", VIDEO_DETAILS)
    dub = await review.review(request, result, (face_video,))
    talk = await review.review(request, result, (face_picture,))
    assert dub.content.endswith(b"|xmp:composite")
    assert talk.content.endswith(b"|xmp:trained")


def resolved(role, media_type, content=b"x"):
    return ResolvedInput(role, str(uuid4()), media_type, "0" * 64, content)


@pytest.mark.parametrize(
    ("kind", "inputs", "expected"),
    [
        ("image", (), "trained"),
        ("speech", (), "trained"),
        ("image_edit", (), "composite"),
        ("image_edit", (("reference", "image/png"),), "composite"),
        ("video", (), "trained"),
        ("video", (("first_frame", "image/jpeg"),), "trained"),
        ("lipsync", (("face", "video/mp4"),), "composite"),
        ("lipsync", (("face", "video/mp4"), ("audio", "audio/wav")), "composite"),
        ("lipsync", (("face", "image/png"),), "trained"),
        ("lipsync", (("face", "image/jpeg"), ("audio", "audio/wav")), "trained"),
        ("lipsync", (("audio", "video/mp4"),), "trained"),
    ],
    ids=[
        "image",
        "speech",
        "edit-bare",
        "edit-reference",
        "t2v",
        "i2v",
        "dub",
        "dub-with-voice",
        "talk",
        "talk-with-voice",
        "mp4-not-face",
    ],
)
def test_the_source_type_follows_the_operation(kind, inputs, expected):
    """Composite means the output keeps an input picture or its frames with an AI-drawn region
    (edit, dub); a face picture is first animated by image-to-video, so talk mode is trained."""
    items = tuple(resolved(role, media_type) for role, media_type in inputs)
    assert media_disclosure.source_type_for(kind, items) == expected


def test_a_dub_face_mp4_cannot_be_a_kept_upload_today():
    """The documented approximation: uploads keep no MP4 or WAV, so a dub input today is always
    an Aevra-generated clip. If uploads ever keep MP4, revisit source_type_for (provenance)."""
    from apps.harness.attachments import KEPT_SUFFIXES

    assert not {"mp4", "m4v", "mov", "wav"} & KEPT_SUFFIXES


@pytest.mark.parametrize("mode", ["metadata", "visible"])
@pytest.mark.parametrize(
    ("answer", "level", "reason"),
    [
        ((True, "ready"), logging.INFO, "ready"),
        ((False, "label_mux_unavailable"), logging.WARNING, "label_mux_unavailable"),
        ((False, "label_disk_low"), logging.WARNING, "label_disk_low"),
        (RuntimeError("probe"), logging.WARNING, "label_probe_failed"),
    ],
    ids=["ready", "tools", "disk", "probe-error"],
)
def test_startup_logs_whether_containers_can_carry_the_label(
    mode, answer, level, reason, caplog
):
    seen = []

    def probe(environ):
        seen.append(environ)
        if isinstance(answer, Exception):
            raise answer
        return answer

    environ = {**SAFE, "ASSISTANT_MEDIA_AI_LABEL": mode}
    with caplog.at_level(logging.INFO, logger="apps.harness.media_review"):
        review = build_media_review(
            environ, classifier=FakeClassifier(), vision=FakeVision(), label_probe=probe
        )
    assert review.label == mode and seen == [environ]
    lines = [
        record
        for record in caplog.records
        if record.getMessage().startswith("media_label_readiness")
    ]
    assert [(record.levelno, record.getMessage()) for record in lines] == [
        (level, f"media_label_readiness mode={mode} containers={reason}")
    ]


def test_label_off_probes_nothing(caplog):
    def probe(environ):
        raise AssertionError("probed")

    with caplog.at_level(logging.INFO, logger="apps.harness.media_review"):
        review = build_media_review(
            SAFE, classifier=FakeClassifier(), vision=FakeVision(), label_probe=probe
        )
    assert review.label == "off"
    assert "media_label_readiness" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["metadata", "visible"])
@pytest.mark.parametrize(
    "failure",
    [
        DisclosureError("tags_mismatch"),
        RuntimeError("sandbox gone"),
        OSError("disk"),
    ],
    ids=["read-back", "runtime", "os"],
)
async def test_a_failed_metadata_write_refuses_the_output(mode, failure, caplog):
    caplog.set_level(logging.INFO)
    review = review_for(mode, FakeDisclosure(error=failure))
    details = {**VIDEO_DETAILS, "ai_label": True}
    cases = (
        (GenerationRequest(kind="image", prompt=CANARY), media()),
        (
            GenerationRequest(kind="video", prompt=CANARY, seconds=3, fps=16),
            media(MP4, "video/mp4", details),
        ),
        (
            GenerationRequest(kind="speech", speech_text=CANARY),
            media(b"RIFF" + b"\x00" * 60, "audio/wav"),
        ),
    )
    for request, result in cases:
        with pytest.raises(GenerationError) as error:
            await review.review(request, result)
        assert error.value.code == "media_label_write_failed"
    with pytest.raises(MediaSafetyError) as error:
        await review.review_image(media())
    assert error.value.code == "media_label_write_failed"
    assert "layer=label_metadata" in caplog.text
    assert "code=media_label_write_failed" in caplog.text
    assert CANARY not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [b"", "text", None], ids=["empty", "str", "none"])
async def test_an_odd_disclosure_answer_refuses_the_output(bad):
    class Odd:
        async def __call__(self, content, mime_type, source_type):
            return bad

    review = review_for("metadata", Odd())
    with pytest.raises(GenerationError) as error:
        await review.review(GenerationRequest(kind="image", prompt="x"), media())
    assert error.value.code == "media_label_write_failed"


@pytest.mark.asyncio
async def test_cancellation_during_the_write_is_not_turned_into_a_refusal():
    started = asyncio.Event()

    class Slow:
        async def __call__(self, content, mime_type, source_type):
            started.set()
            await asyncio.sleep(30)

    review = review_for("metadata", Slow())
    task = asyncio.create_task(
        review.review(GenerationRequest(kind="image", prompt="x"), media())
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["metadata", "visible"])
async def test_real_png_disclosure_through_the_review(mode):
    """The real writer (no sandbox for images) reads back the XMP it wrote."""
    review = review_for(mode, MediaDisclosure(mux=SimpleNamespace()))
    edit = GenerationRequest(
        kind="image_edit",
        prompt="x",
        consent=True,
        inputs=[MediaInput(artifact_id=str(uuid4()), role="reference")],
    )
    kept = await review.review(edit, media())
    assert read_png_xmp(kept.content) == [xmp_packet("composite")]
    media_disclosure.verify(kept.content, "image/png", "composite")
    image = await review.review_image(media())
    assert read_png_xmp(image.content) == [xmp_packet("trained")]
    painted = review.classifier.calls[0]["label"] is not None
    assert painted is (mode == "visible")


# ---------------------------------------------------------------- job manager


@pytest.fixture
def store(tmp_path):
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    opened = ArtifactStore(root, free_reserve_bytes=0)
    yield opened
    opened.close()


class VideoBackend:
    async def generate(self, request, *, inputs=(), progress=None):
        return GeneratedMedia(MP4, "video/mp4", "fixture", "rev", dict(VIDEO_DETAILS))


def jobs_for(store, review):
    async def keep(owner, request, inputs):
        return request

    return GenerationJobs(
        asyncio.Lock(),
        backends={"video": VideoBackend()},
        enabled_kinds={"image", "video"},
        store=store,
        prepare=screening(keep),
        review=review.review,
    )


@pytest.mark.asyncio
async def test_jobs_keep_the_disclosed_bytes_and_refuse_a_failed_write(store):
    owner = uuid4()
    request = GenerationRequest(kind="video", prompt="x y", seconds=3, fps=16)
    jobs = jobs_for(store, review_for("metadata", FakeDisclosure()))
    identifier = UUID(jobs.start(owner, request)["id"])
    await asyncio.gather(jobs.tasks[identifier], return_exceptions=True)
    row = jobs.get(owner, identifier)
    assert row["state"] == "succeeded" and row["bytes"] == len(MP4) + len(
        b"|xmp:trained"
    )
    await jobs.close()
    failing = jobs_for(store, review_for("metadata", FakeDisclosure(error=OSError())))
    second = UUID(failing.start(owner, request)["id"])
    await asyncio.gather(failing.tasks[second], return_exceptions=True)
    row = failing.get(owner, second)
    assert row["error"] == {"code": "media_label_write_failed"}
    assert len(store.list(owner)) == 1 and not failing.admission.locked()
    await failing.close()


# ---------------------------------------------------------------- startup and preflight


def test_the_app_stops_at_start_on_a_bad_label(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.harness.main import compose
    from tests.test_product_harness import FixtureInference, fixture_assets

    for name in ("ASSISTANT_MEDIA_AI_LABEL", "ASSISTANT_MEDIA_SAFETY"):
        monkeypatch.delenv(name, raising=False)
    assets = fixture_assets(tmp_path)
    for value, code in (
        ("1", "media_ai_label_flag_invalid"),
        ("metadata", "media_ai_label_requires_safety"),
    ):
        monkeypatch.setenv("ASSISTANT_MEDIA_AI_LABEL", value)
        app = compose(FastAPI(), inference=FixtureInference(), asset_root=assets)
        with pytest.raises(RuntimeError, match=f"^{code}$"):
            with TestClient(app):
                pass
    monkeypatch.setenv("ASSISTANT_MEDIA_AI_LABEL", "off")
    app = compose(FastAPI(), inference=FixtureInference(), asset_root=assets)
    with TestClient(app):
        pass


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({}, []),
        ({"ASSISTANT_MEDIA_AI_LABEL": ""}, []),
        ({"ASSISTANT_MEDIA_AI_LABEL": "off"}, []),
        ({"ASSISTANT_MEDIA_AI_LABEL": "metadata", "ASSISTANT_MEDIA_SAFETY": "1"}, []),
        ({"ASSISTANT_MEDIA_AI_LABEL": "visible", "ASSISTANT_MEDIA_SAFETY": "1"}, []),
        ({"ASSISTANT_MEDIA_AI_LABEL": "1"}, ["media_ai_label_flag_invalid"]),
        ({"ASSISTANT_MEDIA_AI_LABEL": "0"}, ["media_ai_label_flag_invalid"]),
        ({"ASSISTANT_MEDIA_AI_LABEL": "on # x"}, ["media_ai_label_flag_invalid"]),
        ({"ASSISTANT_MEDIA_AI_LABEL": "metadata"}, ["media_ai_label_requires_safety"]),
        (
            {"ASSISTANT_MEDIA_AI_LABEL": "visible", "ASSISTANT_MEDIA_SAFETY": "0"},
            ["media_ai_label_requires_safety"],
        ),
    ],
    ids=[
        "unset",
        "empty",
        "off",
        "metadata-safe",
        "visible-safe",
        "one",
        "zero",
        "comment",
        "metadata-unsafe",
        "visible-unsafe",
    ],
)
def test_stack_preflight_mirrors_the_startup_rule(values, expected):
    from scripts.aevra_stack import APP_FLAGS, app_value_refusals

    # The refusal names the key, never the value.
    assert [refusal.line() for refusal in app_value_refusals(values)] == [
        f"code={code} key=ASSISTANT_MEDIA_AI_LABEL" for code in expected
    ]
    assert "ASSISTANT_MEDIA_AI_LABEL" not in APP_FLAGS


def test_operator_docs_name_the_modes_and_codes():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    runbook = (root / "docs/AEVRA_STACKS_RUNBOOK.md").read_text()
    template = (root / "stacks/common.env.example").read_text()
    assert "| `ASSISTANT_MEDIA_AI_LABEL=off\\|metadata\\|visible` |" in runbook
    for code in (
        "media_ai_label_flag_invalid key=ASSISTANT_MEDIA_AI_LABEL",
        "media_ai_label_requires_safety",
        "media_label_write_failed",
    ):
        assert code in runbook, code
    assert "ASSISTANT_MEDIA_AI_LABEL=metadata" in template
    assert "ASSISTANT_MEDIA_AI_LABEL=1" not in template
