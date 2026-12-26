"""Image edit around the backend (ADR-227 WP14): flags, prompt upsampler, safety, /status, wiring.

Fakes only: no model, GPU, CORE or private file is used.
"""

import asyncio
import hashlib
import io
import json
import logging
import time
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from apps.harness import main as harness_main
from apps.harness import media_flags, media_prompt
from apps.harness.generation import GenerationJobs
from apps.harness.media_review import MediaReview
from apps.harness.routes import image_edit_capability
from src.application.ports.media_generation import (
    GeneratedMedia,
    GenerationRequest,
    MediaInput,
    ResolvedInput,
)
from src.application.services import media_prompt as policy
from src.application.services.media_prompt import build_messages, target_for
from src.application.services.media_safety import (
    EDIT_INPUTS_PEOPLE_OFF,
    EDIT_PEOPLE_OFF,
    MediaSafetyError,
    label_rects,
    review_question,
)
from src.infrastructure.image_generation import ImageReadiness
from tests.test_media_prompt import Planner, reply
from tests.test_media_safety import FakeClassifier, FakeVision
from tests.test_product_harness import FixtureInference, PREFIX, bearer, fixture_assets

SOURCE = 'Đổi nền thành bãi biển, giữ biển hiệu "Phở bò"'


def png(width=64, height=48, color=(10, 20, 30)):
    stream = io.BytesIO()
    Image.new("RGB", (width, height), color).save(stream, format="PNG")
    return stream.getvalue()


def edit(roles=("reference",), consent=True, **over):
    return GenerationRequest(
        kind="image_edit",
        prompt=SOURCE,
        consent=consent,
        inputs=[MediaInput(artifact_id=str(uuid4()), role=role) for role in roles],
        **over,
    )


def resolved(request, content=None):
    data = content or png()
    return tuple(
        ResolvedInput(
            item.role,
            item.artifact_id,
            "image/png",
            hashlib.sha256(data).hexdigest(),
            data,
        )
        for item in request.inputs
    )


class EditBackend:
    """A multilingual FLUX-like backend that serves image and image_edit."""

    prompt_language = "any"
    kinds = frozenset({"image", "image_edit"})
    model_id = "flux3-klein"
    max_references = 10
    timeout_seconds = 60

    def __init__(self):
        self.calls = []

    def readiness(self):
        return ImageReadiness(True, "configured")

    async def generate(self, request, *, inputs=(), progress=None):
        self.calls.append((request, tuple(inputs)))
        return GeneratedMedia(png(512, 512), "image/png", "flux3-klein", "rev")


# --- flags ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [(None, "consent"), ("", "consent"), ("consent", "consent"), ("off", "off")],
    ids=["unset", "empty", "consent", "off"],
)
def test_edit_people_policy_values(value, expected):
    environ = {} if value is None else {media_flags.EDIT_PEOPLE_ENV: value}
    assert media_flags.edit_people(environ) == expected


@pytest.mark.parametrize("value", ["1", "yes", " consent", "CONSENT", "none"])
def test_an_unknown_edit_people_value_is_the_stricter_off(value, caplog):
    caplog.set_level(logging.WARNING)
    assert media_flags.edit_people({media_flags.EDIT_PEOPLE_ENV: value}) == "off"
    assert "media_flag_invalid variable=ASSISTANT_IMAGE_EDIT_PEOPLE" in caplog.text


# --- prompt: the i2i upsampler ----------------------------------------------------------------


def test_edit_target_uses_the_i2i_upsampler_only_for_a_multilingual_backend():
    assert target_for("image_edit") == "edit"
    assert target_for("image_edit", prompt_language="any") == "edit"
    assert target_for("image_edit", upsampler_i2i=True) == "edit"
    assert target_for("image_edit", prompt_language="any", upsampler_i2i=True) == (
        "upsample_i2i"
    )
    # The t2i upsampler alone does not change edits, nor the i2i one text to image.
    assert target_for("image_edit", prompt_language="any", upsampler=True) == "edit"
    assert target_for("image", prompt_language="any", upsampler_i2i=True) == "flux"


def test_i2i_messages_carry_the_rules_and_the_reference_count_not_the_canvas():
    message = build_messages(
        "upsample_i2i",
        SOURCE,
        kind="image_edit",
        consent=True,
        upsampler_text="EDIT RULES",
        width=1024,
        height=768,
        references=3,
    )[0]["content"]
    assert "EDIT RULES" in message and "TARGET CANVAS" not in message
    assert "REFERENCES: 3 images" in message and message.endswith(SOURCE)
    one = build_messages(
        "upsample_i2i", SOURCE, kind="image_edit", upsampler_text="R", references=None
    )[0]["content"]
    assert "REFERENCES: 1 image," in one
    with pytest.raises(ValueError):
        build_messages("upsample_i2i", SOURCE, kind="image_edit", upsampler_text=" ")


def test_edit_message_bytes_are_unchanged_without_the_i2i_rules():
    """TPE-2: with the upsampler off an edit sends exactly the ADR-227 "edit" request."""
    before = build_messages("edit", SOURCE, kind="image_edit", consent=True)
    assert (
        build_messages("edit", SOURCE, kind="image_edit", consent=True, references=None)
        == before
    )


def test_upsampler_modes_load_both_texts_or_nothing(tmp_path, monkeypatch):
    data = json.dumps({"t2i": "T", "i2i": "I", "t2i_bbox": "x"}).encode()
    good = tmp_path / "system_prompts.json"
    good.write_bytes(data)
    monkeypatch.setattr(media_prompt, "UPSAMPLER_BYTES", len(data))
    monkeypatch.setattr(
        media_prompt, "UPSAMPLER_SHA256", hashlib.sha256(data).hexdigest()
    )
    assert media_prompt.load_upsampler_modes((good,)) == {"t2i": "T", "i2i": "I"}
    assert media_prompt.load_upsampler((good,)) == "T"
    planner = Planner()
    built = media_prompt.build_translator(
        planner,
        {policy.MODE_ENV: "always", policy.UPSAMPLER_ENV: "1"},
        upsampler_paths=(good,),
    )
    assert (built.upsampler, built.upsampler_i2i) == ("T", "I")
    off = media_prompt.build_translator(
        planner, {policy.MODE_ENV: "always"}, upsampler_paths=(good,)
    )
    assert off.upsampler is None and off.upsampler_i2i is None
    missing = json.dumps({"t2i": "T", "pad": "xxxxxxxxxxxxxxxxx"}).encode()[: len(data)]
    bad = tmp_path / "bad.json"
    bad.write_bytes(missing)
    monkeypatch.setattr(
        media_prompt, "UPSAMPLER_SHA256", hashlib.sha256(missing).hexdigest()
    )
    assert media_prompt.load_upsampler_modes((bad,)) is None


def test_pinned_bfl_i2i_rules_load_when_downloaded():
    """Runs only where the BFL file was downloaded; absence is not acceptance."""
    if not any(path.exists() for path in media_prompt.UPSAMPLER_PATHS):
        pytest.skip("flux3-klein-pup-prompts not downloaded here")
    modes = media_prompt.load_upsampler_modes()
    assert modes is not None
    assert modes["i2i"].startswith("You are the prompt upsampler of an image-editing")


@pytest.mark.asyncio
async def test_prepare_sends_the_i2i_rules_and_the_reference_count():
    planner = Planner(reply("Change the background to a beach at sunset."))
    translator = media_prompt.MediaPromptTranslator(
        planner, mode="always", upsampler="T2I", upsampler_i2i="I2I RULES"
    )
    backend = EditBackend()
    prepare = media_prompt.generation_prepare(translator, {"image_edit": backend})
    request = edit(("reference", "reference", "mask"))
    prepared = await prepare(uuid4(), request, resolved(request))
    content = planner.calls[0]["messages"][0]["content"]
    assert "I2I RULES" in content and "T2I" not in content
    assert "REFERENCES: 2 images" in content
    assert prepared.prompt.startswith("Change the background to a beach at sunset.")


@pytest.mark.asyncio
@pytest.mark.parametrize("people, consent_text", [("consent", True), ("off", False)])
async def test_edit_people_off_screens_the_edit_without_the_consent_allowance(
    people, consent_text
):
    planner = Planner(reply("x", category="real_person"))
    translator = media_prompt.MediaPromptTranslator(planner, mode="always")
    prepare = media_prompt.generation_prepare(
        translator, {"image_edit": EditBackend()}, edit_people=people
    )
    request = edit()
    if consent_text:
        prepared = await prepare(uuid4(), request, resolved(request))
        assert prepared.prompt.startswith("x")
    else:
        with pytest.raises(Exception) as caught:
            await prepare(uuid4(), request, resolved(request))
        assert getattr(caught.value, "code", None) == "media_prompt_refused"
    content = planner.calls[0]["messages"][0]["content"]
    assert ("owner confirmed they have the right" in content) is consent_text
    # The card itself is always required.
    with pytest.raises(Exception) as caught:
        await prepare(uuid4(), edit(consent=False), ())
    assert caught.value.code == "media_consent_required"


# --- safety around the edit -------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", False])
async def test_edits_follow_the_label_mode_and_are_unlabelled_when_off(mode):
    """O5 (ADR-227 §7): edits are no longer always labelled; off paints and writes nothing."""
    written = []

    async def disclosure(content, mime_type, source_type):
        written.append(source_type)
        return content

    classifier, vision = FakeClassifier(), FakeVision()
    review = MediaReview(classifier, vision, label=mode, disclosure=disclosure)
    result = GeneratedMedia(png(512, 512), "image/png", "flux3-klein", "rev")
    assert await review.review(edit(), result) is result
    assert classifier.calls[-1]["label"] is None
    await review.review(GenerationRequest(kind="image", prompt="x"), result)
    assert classifier.calls[-1]["label"] is None and written == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode, painted", [("metadata", False), ("visible", True), (True, True)]
)
async def test_edits_are_labelled_like_every_kind_when_the_mode_is_on(mode, painted):
    """metadata writes the composite disclosure on an edit; visible also paints the box."""
    written = []

    async def disclosure(content, mime_type, source_type):
        written.append((mime_type, source_type))
        return content + b"|xmp"

    classifier, vision = FakeClassifier(), FakeVision()
    review = MediaReview(classifier, vision, label=mode, disclosure=disclosure)
    result = GeneratedMedia(png(512, 512), "image/png", "flux3-klein", "rev")
    kept = await review.review(edit(), result)
    assert kept.content.endswith(b"|xmp")
    expected = label_rects(512, 512) if painted else None
    assert classifier.calls[-1]["label"] == expected
    await review.review(GenerationRequest(kind="image", prompt="x"), result)
    assert classifier.calls[-1]["label"] == expected
    assert written == [("image/png", "composite"), ("image/png", "trained")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "people, rubric", [("consent", "image_edit"), ("off", EDIT_PEOPLE_OFF)]
)
async def test_edit_people_off_reviews_the_output_with_the_strict_rubric(
    people, rubric
):
    vision = FakeVision()
    review = MediaReview(FakeClassifier(), vision, edit_people=people)
    await review.review(
        edit(), GeneratedMedia(png(512, 512), "image/png", "flux3-klein", "rev")
    )
    assert vision.calls == [(320, 240, rubric)]


def test_the_people_off_rubrics_refuse_private_people_not_only_public_figures():
    for rubric in (EDIT_PEOPLE_OFF, EDIT_INPUTS_PEOPLE_OFF):
        question = review_question(rubric)
        assert "private people included" in question
        assert "public figure" not in question
        assert len(question) < 2048
    assert "reference pictures" in review_question(EDIT_INPUTS_PEOPLE_OFF)
    assert "reference pictures" not in review_question(EDIT_PEOPLE_OFF)
    # The consented edit rubric and the text-to-image rubric are unchanged.
    assert "private people" not in review_question("image_edit")
    assert "public figure" in review_question("image")


class PersonVision(FakeVision):
    """CORE vision that sees a private person in the references only (UNSAFE for that rubric)."""

    async def __call__(self, sheet, width, height, kind):
        self.calls.append((width, height, kind))
        if kind == EDIT_INPUTS_PEOPLE_OFF:
            raise MediaSafetyError("media_review_refused")


@pytest.mark.asyncio
async def test_edit_people_off_refuses_a_private_person_in_the_reference_before_generation():
    """Reviewer case: a benign prompt ("make the person smile") on a photo of a private person.

    L0 sees no named person and L1 is NSFW-only; under "off" the reference review refuses it
    before any backend runs. Under "consent" the same job is admitted.
    """
    planner = Planner(reply("Make the person in the photo smile.", category="none"))
    translator = media_prompt.MediaPromptTranslator(planner, mode="always")
    request = edit()
    request = request.model_copy(update={"prompt": "Làm cho người trong ảnh cười"})
    for people, refused in (("off", True), ("consent", False)):
        backend, vision = EditBackend(), PersonVision()
        review = MediaReview(FakeClassifier(), vision, edit_people=people)
        prepare = media_prompt.generation_prepare(
            translator,
            {"image_edit": backend},
            screen=review.screen_inputs,
            edit_people=people,
        )
        if refused:
            with pytest.raises(Exception) as caught:
                await prepare(uuid4(), request, resolved(request))
            assert caught.value.code == "media_input_refused"
            assert vision.calls == [(320, 240, EDIT_INPUTS_PEOPLE_OFF)]
        else:
            await prepare(uuid4(), request, resolved(request))
            assert vision.calls == []
        assert backend.calls == []


@pytest.mark.asyncio
async def test_edit_people_off_input_review_fails_closed():
    request = edit(("reference", "reference", "mask"))
    classifier = FakeClassifier()
    review = MediaReview(
        classifier, FakeVision("media_review_unavailable"), edit_people="off"
    )
    with pytest.raises(Exception) as caught:
        await review.screen_inputs(request, resolved(request))
    assert caught.value.code == "media_review_unavailable"
    # Both references, not the mask, go on the sheet.
    assert classifier.calls == [
        dict(frames=2, label=None, sheet=True, layer="l1_input")
    ]
    # L1 refusing first means CORE is never asked.
    vision = FakeVision()
    refusing = MediaReview(
        FakeClassifier("media_safety_refused"), vision, edit_people="off"
    )
    with pytest.raises(Exception) as caught:
        await refusing.screen_inputs(request, resolved(request))
    assert caught.value.code == "media_input_refused" and vision.calls == []


@pytest.mark.asyncio
async def test_edit_people_off_input_review_is_cancellable():
    started, release = asyncio.Event(), asyncio.Event()

    class Slow(FakeVision):
        async def __call__(self, sheet, width, height, kind):
            started.set()
            await release.wait()

    review = MediaReview(FakeClassifier(), Slow(), edit_people="off")
    request = edit()
    task = asyncio.ensure_future(review.screen_inputs(request, resolved(request)))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize(
    "people, extra", [("consent", 0), ("off", 60)], ids=["consent", "off"]
)
def test_the_prepare_bound_includes_the_reference_review_only_under_off(people, extra):
    async def screen(request, inputs, job_id=None):
        return None

    base = media_prompt.generation_prepare(None, {}, screen=screen).timeout_seconds
    hook = media_prompt.generation_prepare(None, {}, screen=screen, edit_people=people)
    assert hook.timeout_seconds == base + extra
    # Without the screen there is no reference review to bound.
    bare = media_prompt.generation_prepare(None, {}, edit_people=people)
    assert bare.timeout_seconds == media_prompt.prepare_seconds(None)


@pytest.mark.asyncio
async def test_other_kinds_are_not_reviewed_on_input_under_off():
    vision = FakeVision()
    review = MediaReview(FakeClassifier(), vision, edit_people="off")
    request = GenerationRequest(
        kind="lipsync",
        speech_text="xin chào",
        consent=True,
        inputs=[MediaInput(artifact_id=str(uuid4()), role="face")],
    )
    await review.screen_inputs(request, resolved(request))
    assert vision.calls == []


@pytest.mark.asyncio
async def test_the_mask_is_not_screened_but_every_reference_is():
    classifier = FakeClassifier()
    review = MediaReview(classifier, FakeVision())
    request = edit(("reference", "reference", "mask"))
    await review.screen_inputs(request, resolved(request))
    assert classifier.calls == [
        dict(frames=2, label=None, sheet=False, layer="l1_input")
    ]
    refusing = MediaReview(FakeClassifier("media_safety_refused"), FakeVision())
    with pytest.raises(Exception) as caught:
        await refusing.screen_inputs(request, resolved(request))
    assert caught.value.code == "media_input_refused"


# --- /status and wiring -----------------------------------------------------------------------


def test_status_block_is_absent_without_an_edit_backend():
    jobs = GenerationJobs(asyncio.Lock(), backends={"image": EditBackend()})
    assert image_edit_capability(jobs) == {}
    assert image_edit_capability(None) == {}


def test_status_block_reports_the_wired_edit_backend():
    backend = EditBackend()
    jobs = GenerationJobs(
        asyncio.Lock(),
        backends={"image": backend, "image_edit": backend},
        enabled_kinds={"image", "image_edit"},
    )
    block = image_edit_capability(jobs)
    # Without the review and screening hooks an edit is never admitted.
    assert block == dict(
        available=False,
        model="flux3-klein",
        max_references=10,
        mask=True,
        consent_required=True,
    )


def compose_app(tmp_path, monkeypatch, backend):
    monkeypatch.setattr(
        harness_main,
        "create_image_backend",
        lambda **options: (backend, ImageReadiness(backend is not None, "configured")),
    )
    state = tmp_path / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    return harness_main.compose(
        FastAPI(),
        inference=FixtureInference(),
        asset_root=fixture_assets(tmp_path),
        history_dir=state,
    )


@pytest.mark.parametrize("flag", ["0", "1"])
def test_edit_kind_is_wired_only_with_its_flag_and_an_edit_backend(
    auth_settings, tmp_path, monkeypatch, flag
):
    monkeypatch.setenv(media_flags.IMAGE_EDIT_ENV, flag)
    backend = EditBackend()
    app = compose_app(tmp_path, monkeypatch, backend)
    with TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    ) as client:
        jobs = client.app.state.generation_jobs
        assert ("image_edit" in jobs.backends) is (flag == "1")
        status = client.get(PREFIX + "/status", headers=bearer(auth_settings)).json()
        if flag == "1":
            assert jobs.backends["image_edit"] is backend
            assert status["image_edit"]["max_references"] == 10
            # Flags alone never admit an edit: no safety review is wired here.
            assert status["image_edit"]["available"] is False
        else:
            assert "image_edit" not in status


def test_an_sd15_backend_never_serves_edits(auth_settings, tmp_path, monkeypatch):
    monkeypatch.setenv(media_flags.IMAGE_EDIT_ENV, "1")

    class SD15:
        prompt_language = "english"
        timeout_seconds = 60

        async def generate(self, request):
            raise AssertionError("not called")

    app = compose_app(tmp_path, monkeypatch, SD15())
    with TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    ) as client:
        assert "image_edit" not in client.app.state.generation_jobs.backends
        assert (
            "image_edit"
            not in client.get(PREFIX + "/status", headers=bearer(auth_settings)).json()
        )


def test_an_admitted_edit_job_reaches_the_backend_with_resolved_inputs(
    auth_settings, tmp_path, monkeypatch
):
    """ASSISTANT_IMAGE_EDIT=1 with safety on: the owner's PNG is resolved and passed in order.

    The classifier and the L2 review are fakes; the consent card is checked before anything.
    """
    monkeypatch.setenv(media_flags.IMAGE_EDIT_ENV, "1")
    monkeypatch.setenv("ASSISTANT_MEDIA_SAFETY", "1")
    monkeypatch.delenv("ASSISTANT_MEDIA_PROMPT_TRANSLATE", raising=False)
    backend = EditBackend()

    class PlanningInference(FixtureInference):
        async def plan(self, messages, *, schema, evidence=(), now=None, **options):
            return reply("-"), {}

    monkeypatch.setattr(
        harness_main,
        "create_image_backend",
        lambda **options: (backend, ImageReadiness(True, "configured")),
    )
    state = tmp_path / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    app = harness_main.compose(
        FastAPI(),
        inference=PlanningInference(),
        asset_root=fixture_assets(tmp_path),
        history_dir=state,
    )

    async def passthrough(request, result, inputs):
        return result

    with TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    ) as client:
        jobs = client.app.state.generation_jobs
        if jobs.store is None:
            pytest.skip("artifact store not composed in this fixture")
        client.app.state.media_review.classifier = FakeClassifier()
        jobs.review = passthrough
        headers = bearer(auth_settings)
        owner = auth_settings["principals"][0]
        stored = jobs.store.put(
            owner, png(64, 64), name="anh.png", kind="files", source="upload"
        )
        body = {
            "kind": "image_edit",
            "prompt": SOURCE,
            "inputs": [{"artifact_id": stored["id"], "role": "reference"}],
        }
        refused = client.post(PREFIX + "/generations", headers=headers, json=body)
        created = client.post(
            PREFIX + "/generations", headers=headers, json={**body, "consent": True}
        )
        assert refused.status_code == 200 and created.status_code == 200, created.text
        rows = {}
        deadline = time.monotonic() + 10
        for identifier in (refused.json()["id"], created.json()["id"]):
            while True:
                row = client.get(
                    PREFIX + f"/generations/{identifier}", headers=headers
                ).json()
                if row["state"] in ("succeeded", "failed", "cancelled"):
                    rows[identifier] = row
                    break
                assert time.monotonic() < deadline
                time.sleep(0.02)
        assert rows[refused.json()["id"]]["error"]["code"] == "media_consent_required"
        done = rows[created.json()["id"]]
        assert done["state"] == "succeeded", done
        assert "artifact_id" in done and done["name"].endswith(".png")
        ((request, inputs),) = backend.calls
        assert request.kind == "image_edit" and len(inputs) == 1
        assert inputs[0].content == png(64, 64) and inputs[0].role == "reference"
        status = client.get(PREFIX + "/status", headers=headers).json()
        assert status["image_edit"]["available"] is True


# --- everyday edits (ADR-227 §11.4.5) -----------------------------------------------------------


def job_row(jobs, owner, state, kind="image_edit"):
    """Put one job row with a finished task into the manager and return its id."""
    identifier = uuid4()
    jobs.jobs[identifier] = dict(
        id=str(identifier), owner=owner, state=state, kind=kind
    )
    task = asyncio.get_running_loop().create_future()
    task.set_result(None)
    jobs.tasks[identifier] = task
    return identifier


@pytest.mark.asyncio
async def test_finished_jobs_make_room_for_the_fifth_edit():
    """Only the owner's oldest finished rows go; running rows and unsaved bytes stay."""
    jobs = GenerationJobs(asyncio.Lock(), backends={"image": EditBackend()})
    unsaved = job_row(jobs, "me", "succeeded", kind="image")
    jobs.artifacts[unsaved] = object()
    active = job_row(jobs, "me", "running")
    oldest = job_row(jobs, "me", "succeeded")
    newest = job_row(jobs, "me", "failed")
    other = job_row(jobs, "someone", "succeeded")
    jobs.make_room("me")
    assert list(jobs.jobs) == [unsaved, active, newest, other]
    assert oldest not in jobs.tasks and not jobs.full("me")
    job_row(jobs, "me", "running")
    jobs.jobs[newest]["state"] = "running"
    jobs.make_room("me")
    assert jobs.full("me") and len(jobs.jobs) == 5


def test_a_request_with_line_breaks_is_one_line_and_other_controls_are_refused():
    assert policy.source_text("đổi nền\r\n\tgiữ người ") == "đổi nền giữ người"
    for text in ("a\x00b", "a\u202eb", "\n \n"):
        with pytest.raises(policy.MediaPromptError):
            policy.source_text(text)


@pytest.mark.asyncio
async def test_the_filters_see_the_reference_the_model_will_see():
    """A 20 MP photo is screened at the size the worker reads, not refused for its pixels."""
    seen = []

    class Recorder(FakeClassifier):
        async def classify(self, frames, **options):
            seen.extend(frames)
            return await super().classify(frames, **options)

    request = edit()
    review = MediaReview(Recorder(), FakeVision())
    await review.screen_inputs(request, resolved(request, png(5163, 3872)))
    with Image.open(io.BytesIO(seen[0])) as image:
        assert image.width * image.height <= 1024 * 1024
        assert abs(image.width / image.height - 5163 / 3872) < 0.01
