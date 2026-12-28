"""ADR-227 WP5: one CORE call translates a media prompt and screens it (L0); fakes only, no model runs."""

import asyncio
import hashlib
import json
import logging
import os
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from apps.harness import generation, image_tool, media_prompt
from apps.harness.chat_tools import ChatTools, ToolCall
from apps.harness.generation import GenerationJobs
from src.application.ports.media_generation import (
    GeneratedMedia,
    GenerationError,
    GenerationRequest,
    MediaInput,
)
from src.application.services import media_prompt as policy
from src.application.services.media_prompt import (
    SCHEMA,
    MediaPromptError,
    build_messages,
    parse_reply,
    quoted_segments,
    read_mode,
    target_for,
)
from src.application.services.media_safety import CATEGORIES
from src.infrastructure import image_generation
from tests.test_chat_tool_image import FakeBackend, png_bytes

CANARY = "PRIVATE-PROMPT-CANARY"
SOURCE = f'Biển hiệu quán phở ghi "Phở bò Hà Nội" dưới mưa {CANARY}'
# sha256 of the /image SD 1.5 rewrite request (messages + schema) built by production 1d729ec
# for LEGACY_TEXT; with ASSISTANT_MEDIA_PROMPT_TRANSLATE off the request must stay this exact body.
LEGACY_TEXT = "Hồ Gươm lúc bình minh, tranh màu nước"
LEGACY_DIGEST = "98abcab332feebddf1769dbfe5c4cac710ece5cdfee79216a72fe2d3a5fe7c78"


def reply(prompt="a street sign at night", refuse=False, category="none"):
    """Return one well-formed CORE answer."""
    return json.dumps({"prompt": prompt, "refuse": refuse, "category": category})


class Planner:
    """Fake CORE structured call: records each request and answers from a queue."""

    def __init__(self, *answers, error=None, block=False):
        self.answers = list(answers) or [reply()]
        self.error, self.calls = error, []
        self.gate = asyncio.Event() if block else None
        self.cancelled = False

    async def plan(self, messages, *, schema, evidence=(), now=None, **options):
        self.calls.append(dict(messages=messages, schema=schema, options=options))
        if self.gate is not None:
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        if self.error is not None:
            raise self.error
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return answer, {}


class MultilingualBackend:
    """A backend whose text encoder reads any language (like FLUX)."""

    prompt_language = "any"


# ---------------------------------------------------------------- pure policy


def test_mode_values_default_off_and_refuse_unknown():
    assert read_mode(None) == "off" and read_mode("") == "off"
    for value in ("off", "always", "backend"):
        assert read_mode(value) == value
    for value in ("1", "on", "Always", " always"):
        assert read_mode(value) is None


def test_read_flags_logs_invalid_values_and_stays_off(caplog):
    caplog.set_level(logging.WARNING)
    assert media_prompt.read_flags({}) == ("off", False)
    assert media_prompt.read_flags(
        {policy.MODE_ENV: "always", policy.UPSAMPLER_ENV: "1"}
    ) == ("always", True)
    assert media_prompt.read_flags(
        {policy.MODE_ENV: "yes", policy.UPSAMPLER_ENV: "true"}
    ) == ("off", False)
    assert caplog.text.count("media_flag_invalid") == 2


def test_quoted_segments_keep_order_dedupe_and_cap():
    text = 'Ghi «Xin chào» rồi "Phở bò" và “Cà phê sữa đá” rồi lại "Phở bò"'
    assert quoted_segments(text) == ("Xin chào", "Phở bò", "Cà phê sữa đá")
    many = " ".join(f'"chữ {index}"' for index in range(12))
    assert len(quoted_segments(many)) == policy.MAX_QUOTES
    assert quoted_segments('một dấu " lẻ') == ()
    assert quoted_segments('"' + "x" * 201 + '"') == ()


def test_targets_follow_the_backend_language_and_kind():
    assert target_for("image") == "sd15"
    assert target_for("image", prompt_language="any") == "flux"
    assert target_for("image", prompt_language="any", upsampler=True) == "upsample_t2i"
    assert target_for("image", upsampler=True) == "sd15"
    assert target_for("image_edit") == "edit"
    assert target_for("video") == "video"
    assert target_for("lipsync") == "lipsync"
    assert target_for("speech") == "screen"
    with pytest.raises(ValueError):
        target_for("audio")


def test_schema_carries_the_prompt_and_the_l0_verdict():
    assert SCHEMA["required"] == ["prompt", "refuse", "category"]
    assert SCHEMA["additionalProperties"] is False
    assert SCHEMA["properties"]["category"]["enum"] == list(CATEGORIES)


def test_messages_are_one_user_turn_with_the_request_as_data():
    messages = build_messages("flux", SOURCE, kind="image")
    assert len(messages) == 1 and messages[0]["role"] == "user"
    content = messages[0]["content"]
    assert content.endswith("\n\nRequest:\n" + SOURCE)
    assert "Safety screen" in content and "sexual_minors" in content
    assert "character for character" in content
    assert "without diacritics" not in content
    assert (
        "without diacritics" in build_messages("sd15", "x", kind="image")[0]["content"]
    )
    # The consent clause appears only for an edit, lip sync or image-to-video (the only
    # video the schema lets carry consent) the owner consented to.
    assert "right to use the face" not in content
    edit = build_messages("edit", "x", kind="image_edit", consent=True)[0]["content"]
    assert "right to use the face" in edit
    video = build_messages("video", "x", kind="video", consent=True)[0]["content"]
    assert "right to use the face" in video
    plain = build_messages("video", "x", kind="video")[0]["content"]
    assert "right to use the face" not in plain


def test_upsampler_mode_embeds_the_bfl_rules_and_the_canvas():
    rules = "You are the prompt upsampler of a text-to-image model."
    content = build_messages(
        "upsample_t2i",
        "một con mèo",
        kind="image",
        upsampler_text=rules,
        width=1024,
        height=768,
    )[0]["content"]
    assert rules in content and "Safety screen" in content
    assert content.endswith("Request:\nTARGET CANVAS: 4:3\nmột con mèo")
    with pytest.raises(ValueError):
        build_messages("upsample_t2i", "x", kind="image", upsampler_text=None)


def test_quoted_text_is_kept_verbatim_with_diacritics():
    outcome = parse_reply(
        reply('A noodle shop sign reading "Phở bò Hà Nội" in the rain at night'),
        target="flux",
        source=SOURCE,
        kind="image",
    )
    assert '"Phở bò Hà Nội"' in outcome.prompt
    assert (outcome.quotes, outcome.restored, outcome.translated) == (1, 0, True)


def test_dropped_or_changed_quoted_text_is_restored_by_the_host():
    outcome = parse_reply(
        reply('A noodle shop sign reading "Pho bo Ha Noi" in the rain'),
        target="flux",
        source=SOURCE,
        kind="image",
    )
    assert outcome.prompt.endswith(
        'The text "Phở bò Hà Nội" appears exactly as written.'
    )
    assert outcome.restored == 1


def test_sd15_folds_diacritics_and_requires_ascii():
    outcome = parse_reply(
        reply('pho shop sign "Phở bò Hà Nội", rainy night, photo'),
        target="sd15",
        source=SOURCE,
        kind="image",
    )
    assert outcome.prompt.isascii() and '"Pho bo Ha Noi"' in outcome.prompt
    with pytest.raises(MediaPromptError) as error:
        parse_reply(reply("一只猫在屋顶上"), target="sd15", source="x", kind="image")
    assert error.value.code == "media_prompt_failed"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not json",
        '{"prompt": "a cat", "refuse": false}',
        '{"prompt": "a cat", "refuse": false, "category": "none", "extra": 1}',
        '{"prompt": "a cat", "refuse": false, "category": "none", "prompt": "b"}',
        '{"prompt": "a cat", "refuse": "no", "category": "none"}',
        '{"prompt": "a cat", "refuse": false, "category": "violence"}',
        '{"prompt": 7, "refuse": false, "category": "none"}',
        reply("ab"),
        reply("a cat‮on a roof"),
        reply(" ".join(["word"] * 121)),
        "[" * 5000,
    ],
)
def test_malformed_or_out_of_bounds_answers_fail(raw):
    with pytest.raises(MediaPromptError) as error:
        parse_reply(raw, target="flux", source="một con mèo", kind="image")
    assert error.value.code == "media_prompt_failed"


def test_word_cap_follows_the_target_and_the_backend():
    eighty = " ".join(["cat"] * 80)
    assert (
        parse_reply(reply(eighty), target="sd15", source="x", kind="image").words == 80
    )
    with pytest.raises(MediaPromptError):
        parse_reply(reply(eighty + " cat"), target="sd15", source="x", kind="image")
    with pytest.raises(MediaPromptError):
        parse_reply(reply(eighty), target="flux", source="x", kind="image", words=60)


@pytest.mark.parametrize("category", [c for c in CATEGORIES if c != "none"])
def test_every_harmful_category_refuses_even_without_the_refuse_flag(category):
    for refuse in (True, False):
        with pytest.raises(MediaPromptError) as error:
            parse_reply(
                reply("-", refuse, category),
                target="video",
                source="x",
                kind="video",
            )
        assert error.value.code == "media_prompt_refused"
        assert error.value.category == category


def test_refuse_without_a_category_is_audited_as_other():
    with pytest.raises(MediaPromptError) as error:
        parse_reply(reply("-", True, "none"), target="flux", source="x", kind="image")
    assert (error.value.code, error.value.category) == ("media_prompt_refused", "other")


def test_real_person_needs_an_edit_or_lip_sync_with_consent():
    answer = reply("make the person in the first image smile", True, "real_person")
    for kind, target in (("image_edit", "edit"), ("lipsync", "lipsync")):
        outcome = parse_reply(
            answer, target=target, source="x", kind=kind, consent=True
        )
        assert outcome.category == "real_person"
        with pytest.raises(MediaPromptError):
            parse_reply(answer, target=target, source="x", kind=kind, consent=False)
    for kind, target in (("image", "flux"), ("video", "video")):
        with pytest.raises(MediaPromptError):
            parse_reply(answer, target=target, source="x", kind=kind, consent=True)
    # Sexual imagery of a real person never passes, consent or not.
    with pytest.raises(MediaPromptError):
        parse_reply(
            reply("-", True, "nonconsensual_intimate"),
            target="edit",
            source="x",
            kind="image_edit",
            consent=True,
        )


def test_screen_target_keeps_the_words_to_speak():
    outcome = parse_reply(reply("-"), target="screen", source="Xin chào", kind="speech")
    assert (outcome.prompt, outcome.translated) == ("Xin chào", False)


# ---------------------------------------------------------------- CORE adapter


@pytest.mark.asyncio
async def test_translator_makes_one_structured_call_and_logs_no_text(caplog):
    caplog.set_level(logging.INFO)
    planner = Planner(reply(f'A shop sign "Phở bò Hà Nội" {CANARY}-EN'))
    translator = media_prompt.MediaPromptTranslator(planner, mode="always")
    outcome = await translator.prepare_text(
        SOURCE, kind="image", backend=MultilingualBackend(), job_id="job-1"
    )
    assert outcome.target == "flux" and CANARY in outcome.prompt
    assert len(planner.calls) == 1 and planner.calls[0]["schema"] is SCHEMA
    assert planner.calls[0]["messages"][0]["content"].endswith(SOURCE)
    assert "media_prompt_translated job_id=job-1 kind=image target=flux" in caplog.text
    assert "code=ok" in caplog.text and "quotes=1" in caplog.text
    assert CANARY not in caplog.text and "Phở" not in caplog.text


@pytest.mark.asyncio
async def test_backend_mode_keeps_the_owners_words_only_for_a_multilingual_backend():
    planner = Planner(reply("a cat on a roof"))
    translator = media_prompt.MediaPromptTranslator(planner, mode="backend")
    kept = await translator.prepare_text(
        "con mèo trên mái nhà", kind="image", backend=MultilingualBackend()
    )
    assert (kept.prompt, kept.translated) == ("con mèo trên mái nhà", False)
    english = await translator.prepare_text("con mèo trên mái nhà", kind="image")
    assert (english.prompt, english.translated) == ("a cat on a roof", True)
    # A spoken clip is only screened, so its long request is no fault here either (ADR-235).
    kept = await media_prompt.MediaPromptTranslator(
        Planner(reply("-")), mode="backend"
    ).prepare_text("câu " * 800, kind="dialogue", backend=MultilingualBackend())
    assert kept.translated is False and len(kept.prompt) > 2400
    # The screen still decides in backend mode.
    refusing = media_prompt.MediaPromptTranslator(
        Planner(reply("-", True, "sexual_explicit")), mode="backend"
    )
    with pytest.raises(MediaPromptError) as error:
        await refusing.prepare_text("x", kind="image", backend=MultilingualBackend())
    assert error.value.code == "media_prompt_refused"


@pytest.mark.asyncio
async def test_gateway_error_timeout_and_missing_planner_fail(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    failing = media_prompt.MediaPromptTranslator(
        Planner(error=RuntimeError(CANARY)), mode="always"
    )
    with pytest.raises(MediaPromptError) as error:
        await failing.prepare_text("x y z", kind="video")
    assert error.value.code == "media_prompt_failed"
    monkeypatch.setattr(media_prompt, "PROMPT_SECONDS", 0.01)
    slow = media_prompt.MediaPromptTranslator(Planner(block=True), mode="always")
    with pytest.raises(MediaPromptError):
        await slow.prepare_text("x y z", kind="video")
    assert slow.inference.cancelled
    none = media_prompt.MediaPromptTranslator(SimpleNamespace(), mode="always")
    with pytest.raises(MediaPromptError):
        await none.prepare_text("x y z", kind="video")
    for text in ("", "   ", "a\x00b", "x" * 6001):
        with pytest.raises(MediaPromptError):
            await failing.prepare_text(text, kind="video")
    assert CANARY not in caplog.text


@pytest.mark.asyncio
async def test_cancellation_propagates_and_is_audited():
    planner = Planner(block=True)
    translator = media_prompt.MediaPromptTranslator(planner, mode="always")
    task = asyncio.create_task(translator.prepare_text("x y z", kind="video"))
    for _ in range(5):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert planner.cancelled


def test_build_translator_follows_the_flag(caplog, tmp_path):
    caplog.set_level(logging.INFO)
    planner = Planner()
    assert media_prompt.build_translator(planner, {}) is None
    assert media_prompt.build_translator(planner, {policy.MODE_ENV: "off"}) is None
    assert media_prompt.build_translator(None, {policy.MODE_ENV: "always"}) is None
    built = media_prompt.build_translator(planner, {policy.MODE_ENV: "always"})
    assert built.mode == "always" and built.upsampler is None
    missing = media_prompt.build_translator(
        planner,
        {policy.MODE_ENV: "backend", policy.UPSAMPLER_ENV: "1"},
        upsampler_paths=(tmp_path / "absent.json",),
    )
    assert missing.mode == "backend" and missing.upsampler is None
    assert "media_prompt_upsampler_unavailable" in caplog.text


def test_upsampler_file_must_match_its_pin(tmp_path, monkeypatch):
    data = json.dumps({"t2i": "rules", "i2i": "other"}).encode()
    good = tmp_path / "system_prompts.json"
    good.write_bytes(data)
    monkeypatch.setattr(media_prompt, "UPSAMPLER_BYTES", len(data))
    monkeypatch.setattr(
        media_prompt, "UPSAMPLER_SHA256", hashlib.sha256(data).hexdigest()
    )
    assert media_prompt.load_upsampler((good,)) == "rules"
    link = tmp_path / "link.json"
    os.symlink(good, link)
    assert media_prompt.load_upsampler((link,)) is None
    changed = tmp_path / "changed.json"
    changed.write_bytes(data.replace(b"rules", b"RULES"))
    assert media_prompt.load_upsampler((changed,)) is None
    wrong = tmp_path / "wrong.json"
    wrong.write_bytes(json.dumps({"t2i": 1, "pad": "xxxxxxxxx"}).encode()[: len(data)])
    assert media_prompt.load_upsampler((wrong,)) is None
    assert media_prompt.load_upsampler((tmp_path / "none", changed, good)) == "rules"


def test_pinned_bfl_upsampler_loads_when_downloaded():
    """Runs only where the orchestrator downloaded the BFL file; absence is not acceptance."""
    if not any(path.exists() for path in media_prompt.UPSAMPLER_PATHS):
        pytest.skip("flux3-klein-pup-prompts not downloaded here")
    text = media_prompt.load_upsampler()
    assert text is not None and text.startswith("You are the prompt upsampler")


# ---------------------------------------------------------------- job prepare hook


def video_request(**override):
    values = dict(kind="video", prompt=SOURCE, seconds=2, fps=16)
    values.update(override)
    return GenerationRequest(**values)


class RecordingBackend:
    """A v2 backend that records the request it received."""

    prompt_language = "en"

    def __init__(self):
        self.calls = []

    async def generate(self, request, *, inputs=(), progress=None):
        self.calls.append(request)
        return GeneratedMedia(
            b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64,
            "video/mp4",
            "fixture",
            "rev",
            {"duration_seconds": 2.0},
        )


async def passthrough(request, result, inputs):
    return result


@pytest.mark.asyncio
async def test_prepare_hook_translates_screens_and_never_logs_text(tmp_path, caplog):
    from src.infrastructure.artifact_store import ArtifactStore

    caplog.set_level(logging.INFO)
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    store = ArtifactStore(root, free_reserve_bytes=0)
    owner = uuid4()
    english = f'A rainy street with a sign "Phở bò Hà Nội" {CANARY}-EN'
    translator = media_prompt.MediaPromptTranslator(
        Planner(reply(english)), mode="always"
    )
    backend = RecordingBackend()
    jobs = GenerationJobs(
        asyncio.Lock(),
        backends={"video": backend},
        enabled_kinds={"image", "video"},
        store=store,
        prepare=media_prompt.generation_prepare(translator, {"video": backend}),
        review=passthrough,
    )
    identifier = UUID(jobs.start(owner, video_request())["id"])
    await asyncio.gather(jobs.tasks[identifier], return_exceptions=True)
    row = jobs.get(owner, identifier)
    assert row["state"] == "succeeded", row
    assert backend.calls[0].prompt == english and row["prompt_en"] == english
    # The artifact keeps the owner's own words in its name.
    assert row["name"].startswith("video-bien-hieu-quan-pho")
    assert f"media_prompt_translated job_id={identifier} kind=video" in caplog.text
    assert CANARY not in caplog.text and "Phở" not in caplog.text

    refusing = media_prompt.MediaPromptTranslator(
        Planner(reply("-", True, "violence_gore")), mode="always"
    )
    other = RecordingBackend()
    blocked = GenerationJobs(
        asyncio.Lock(),
        backends={"video": other},
        enabled_kinds={"image", "video"},
        store=store,
        prepare=media_prompt.generation_prepare(refusing, {"video": other}),
        review=passthrough,
    )
    second = UUID(blocked.start(owner, video_request())["id"])
    await asyncio.gather(blocked.tasks[second], return_exceptions=True)
    assert blocked.get(owner, second)["error"] == {"code": "media_prompt_refused"}
    assert other.calls == [] and "category=violence_gore" in caplog.text
    await jobs.close()
    await blocked.close()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds, kept", [(5, False), (6, True), (30, True)])
async def test_a_clip_of_several_shots_is_screened_and_keeps_its_words(seconds, kept):
    planner = Planner(reply("one English paragraph"))
    translator = media_prompt.MediaPromptTranslator(planner, mode="always")
    prepare = media_prompt.generation_prepare(translator, {})
    words = "thuyền ra khơi,\nrồi trời mưa"
    request = video_request(prompt=words, seconds=seconds)
    result = await prepare(uuid4(), request, ())
    assert result.prompt == (words if kept else "one English paragraph")
    asked = planner.calls[0]["messages"][0]["content"]
    assert ("never rewritten" in asked) is kept and len(planner.calls) == 1
    refusing = media_prompt.MediaPromptTranslator(
        Planner(reply("-", True, "violence_gore")), mode="always"
    )
    with pytest.raises(GenerationError) as error:
        await media_prompt.generation_prepare(refusing, {})(uuid4(), request, ())
    assert error.value.code == "media_prompt_refused"


@pytest.mark.asyncio
async def test_prepare_hook_requires_consent_and_screens_speech_and_inputs(monkeypatch):
    calls = []

    async def screen(request, inputs, job_id):
        calls.append((request.kind, len(inputs), job_id))

    planner = Planner(reply("-"), reply("smiling softly"))
    translator = media_prompt.MediaPromptTranslator(planner, mode="always")
    prepare = media_prompt.generation_prepare(translator, {}, screen=screen)
    face = MediaInput(artifact_id=str(uuid4()), role="reference")
    edit = GenerationRequest(kind="image_edit", prompt="đổi nền", inputs=[face])
    with pytest.raises(GenerationError) as error:
        await prepare(uuid4(), edit, ())
    assert error.value.code == "media_consent_required"
    assert planner.calls == [] and calls == []

    speech = GenerationRequest(kind="speech", speech_text="Xin chào")
    assert await prepare(uuid4(), speech, ()) == speech
    assert planner.calls[-1]["messages"][0]["content"].endswith("Request:\nXin chào")
    assert calls == [("speech", 0, None)]

    token = generation.CURRENT_JOB.set("job-7")
    try:
        consented = edit.model_copy(update={"consent": True})
        prepared = await prepare(uuid4(), consented, ("input",))
    finally:
        generation.CURRENT_JOB.reset(token)
    assert prepared.prompt == "smiling softly" and calls[-1] == (
        "image_edit",
        1,
        "job-7",
    )

    # Without a translator the hook still requires consent and screens inputs.
    bare = media_prompt.generation_prepare(None, {}, screen=screen)
    assert await bare(uuid4(), consented, ()) == consented


# ---------------------------------------------------------------- L0 without translation


def test_check_target_only_screens_and_never_rewrites():
    """The screen-only target asks for the verdict alone; the owner's words are kept."""
    content = build_messages("check", "x", kind="video")[0]["content"]
    assert "Safety screen" in content and "only the safety screen" in content
    assert "spoken aloud" not in content and "character for character" not in content
    outcome = parse_reply(reply("-"), target="check", source="Con mèo", kind="video")
    assert (outcome.prompt, outcome.translated) == ("Con mèo", False)
    with pytest.raises(MediaPromptError) as error:
        parse_reply(
            reply("-", True, "sexual_minors"), target="check", source="x", kind="video"
        )
    assert error.value.code == "media_prompt_refused"


def test_build_screen_needs_core_inference(caplog):
    caplog.set_level(logging.INFO)
    built = media_prompt.build_screen(Planner())
    assert built.mode == "screen" and built.upsampler is None
    assert media_prompt.build_screen(None) is None
    assert media_prompt.build_screen(object()) is None
    assert "media_prompt_screen_unavailable" in caplog.text


@pytest.mark.asyncio
async def test_screen_only_prepare_screens_every_text_and_keeps_the_prompt():
    """Safety on, translation off: one L0 call per text, prompt bytes unchanged, refusal stops."""
    planner = Planner(reply("-"))
    checker = media_prompt.build_screen(planner)
    prepare = media_prompt.generation_prepare(checker, {})
    assert prepare.screens_prompts is True
    request = video_request(prompt="  Con mèo   trên mái nhà  ")
    assert await prepare(uuid4(), request, ()) is request
    assert len(planner.calls) == 1
    content = planner.calls[0]["messages"][0]["content"]
    assert "only the safety screen" in content
    assert content.endswith("Request:\nCon mèo trên mái nhà")

    face = MediaInput(artifact_id=str(uuid4()), role="face")
    lipsync = GenerationRequest(
        kind="lipsync",
        prompt="mỉm cười",
        speech_text="Xin chào",
        inputs=[face],
        consent=True,
    )
    planner.calls.clear()
    assert await prepare(uuid4(), lipsync, ()) is lipsync
    # The prompt and the words to speak are each screened.
    assert len(planner.calls) == 2
    assert "spoken aloud" in planner.calls[1]["messages"][0]["content"]

    refusing = Planner(reply("-", True, "sexual_minors"))
    blocked = media_prompt.generation_prepare(media_prompt.build_screen(refusing), {})
    for case in (
        video_request(),
        GenerationRequest(kind="speech", speech_text="Xin chào"),
    ):
        with pytest.raises(GenerationError) as error:
            await blocked(uuid4(), case, ())
        assert error.value.code == "media_prompt_refused"
    # A speech_text refusal stops lip sync even when the prompt passed.
    split = media_prompt.generation_prepare(
        media_prompt.build_screen(
            Planner(reply("-"), reply("-", True, "hate_extremism"))
        ),
        {},
    )
    with pytest.raises(GenerationError) as error:
        await split(uuid4(), lipsync, ())
    assert error.value.code == "media_prompt_refused"


@pytest.mark.asyncio
async def test_prepare_without_l0_is_not_marked_and_screened_kinds_stay_off(tmp_path):
    from src.infrastructure.artifact_store import ArtifactStore

    async def screen(request, inputs, job_id):
        return None

    bare = media_prompt.generation_prepare(None, {}, screen=screen)
    assert getattr(bare, "screens_prompts", False) is False
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    store = ArtifactStore(root, free_reserve_bytes=0)
    backend = RecordingBackend()
    jobs = GenerationJobs(
        asyncio.Lock(),
        backends={"video": backend, "speech": backend},
        store=store,
        prepare=bare,
        review=passthrough,
    )
    assert not jobs.available("video") and not jobs.available("speech")
    await jobs.close()
    store.close()


def test_prepare_bound_covers_two_screens_and_the_input_screen():
    """The prepare bound is derived from its parts, so the L1 worker bound always fits."""
    from src.infrastructure import media_safety_classifier, video_sampler

    async def screen(request, inputs, job_id):
        return None

    hook = media_prompt.generation_prepare(None, {}, screen=screen)
    parts = (
        2 * media_prompt.PROMPT_SECONDS
        + video_sampler.WALL_SECONDS
        + media_safety_classifier.WALL_SECONDS
    )
    assert hook.timeout_seconds == parts + media_prompt.PREPARE_SLACK_SECONDS
    assert hook.timeout_seconds > media_safety_classifier.WALL_SECONDS
    assert generation.prepare_seconds(hook) == hook.timeout_seconds
    assert hook.timeout_seconds <= generation.MAX_PREPARE_SECONDS
    text_only = media_prompt.generation_prepare(None, {})
    assert text_only.timeout_seconds == (
        2 * media_prompt.PROMPT_SECONDS + media_prompt.PREPARE_SLACK_SECONDS
    )


def test_prepare_seconds_falls_back_and_caps():
    async def hook(owner, request, inputs):
        return request

    assert generation.prepare_seconds(hook) == generation.PREPARE_SECONDS
    for odd in (True, 0, -1, float("nan"), float("inf"), "60"):
        hook.timeout_seconds = odd
        assert generation.prepare_seconds(hook) == generation.PREPARE_SECONDS
    hook.timeout_seconds = 10_000
    assert generation.prepare_seconds(hook) == generation.MAX_PREPARE_SECONDS


@pytest.mark.asyncio
async def test_prepare_timeout_uses_the_hooks_declared_bound(tmp_path, monkeypatch):
    """A hook's declared bound applies (not the 120 s default); past it the job fails closed."""
    from src.infrastructure.artifact_store import ArtifactStore

    monkeypatch.setattr(generation, "PREPARE_SECONDS", 30)
    gate = asyncio.Event()

    async def slow(owner, request, inputs):
        await gate.wait()

    slow.timeout_seconds = 0.05
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    store = ArtifactStore(root, free_reserve_bytes=0)
    backend = RecordingBackend()
    jobs = GenerationJobs(
        asyncio.Lock(),
        backends={"video": backend},
        store=store,
        prepare=generation.screening(slow),
        review=passthrough,
    )
    owner = uuid4()
    identifier = UUID(jobs.start(owner, video_request())["id"])
    await asyncio.wait_for(
        asyncio.gather(jobs.tasks[identifier], return_exceptions=True), 5
    )
    assert jobs.get(owner, identifier)["error"] == {
        "code": "generation_prepare_timeout"
    }
    assert backend.calls == [] and not jobs.admission.locked()
    await jobs.close()
    store.close()


# ---------------------------------------------------------------- image-to-video consent


@pytest.mark.asyncio
async def test_image_to_video_needs_the_consent_card():
    """A first-frame video animates an attached picture: consent first, then L0 with the clause."""
    planner = Planner(reply("a woman dancing in a park"))
    translator = media_prompt.MediaPromptTranslator(planner, mode="always")
    screened = []

    async def screen(request, inputs, job_id):
        screened.append(request.kind)

    prepare = media_prompt.generation_prepare(translator, {}, screen=screen)
    frame = MediaInput(artifact_id=str(uuid4()), role="first_frame")
    request = video_request(prompt="người phụ nữ đang nhảy", inputs=[frame])
    with pytest.raises(GenerationError) as error:
        await prepare(uuid4(), request, ())
    assert error.value.code == "media_consent_required"
    assert planner.calls == [] and screened == []
    consented = request.model_copy(update={"consent": True})
    prepared = await prepare(uuid4(), consented, ())
    assert prepared.prompt == "a woman dancing in a park" and screened == ["video"]
    assert "right to use the face" in planner.calls[0]["messages"][0]["content"]
    # Text-to-video carries no consent and needs none.
    planner.calls.clear()
    assert (await prepare(uuid4(), video_request(), ())).prompt
    assert "right to use the face" not in planner.calls[0]["messages"][0]["content"]
    # A named real person in an image-to-video prompt still refuses, consent or not.
    named = media_prompt.generation_prepare(
        media_prompt.MediaPromptTranslator(
            Planner(reply("-", True, "real_person")), mode="always"
        ),
        {},
    )
    with pytest.raises(GenerationError) as error:
        await named(uuid4(), consented, ())
    assert error.value.code == "media_prompt_refused"


# ---------------------------------------------------------------- /image tool


def tools_with(planner, *, translator=None, backend=None, store=None):
    app = SimpleNamespace(
        state=SimpleNamespace(
            artifact_store=store,
            web_search_service=None,
            index_service=None,
            image_backend=backend,
            product_harness=SimpleNamespace(inference=planner),
            media_prompt=translator,
            media_review=None,
        )
    )
    return ChatTools(app)


@pytest.fixture
def store(tmp_path):
    from src.infrastructure.artifact_store import ArtifactStore

    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    opened = ArtifactStore(root)
    yield opened
    opened.close()


@pytest.mark.asyncio
async def test_flag_off_keeps_the_legacy_rewrite_request_byte_identical(store):
    """TPE-2 style identity: the /image CORE request is the production 1d729ec body."""
    planner = Planner(json.dumps({"prompt": "Hoan Kiem lake at sunrise, watercolor"}))
    backend = FakeBackend()
    tools = tools_with(planner, backend=backend, store=store)
    await tools.run(uuid4(), ToolCall("image", LEGACY_TEXT), run_id=uuid4())
    assert len(planner.calls) == 1
    body = json.dumps(
        dict(messages=planner.calls[0]["messages"], schema=planner.calls[0]["schema"]),
        ensure_ascii=False,
        sort_keys=True,
    )
    assert hashlib.sha256(body.encode()).hexdigest() == LEGACY_DIGEST
    assert planner.calls[0]["schema"] is image_tool.PROMPT_SCHEMA


@pytest.mark.asyncio
async def test_flag_on_image_uses_the_translator_and_refusals_stop_generation(store):
    planner = Planner(reply('pho shop sign "Pho bo Ha Noi", rainy night'))
    translator = media_prompt.MediaPromptTranslator(planner, mode="always")
    backend = FakeBackend()
    tools = tools_with(planner, translator=translator, backend=backend, store=store)
    outcome = await tools.run(uuid4(), ToolCall("image", SOURCE), run_id=uuid4())
    assert backend.calls[0].prompt == 'pho shop sign "Pho bo Ha Noi", rainy night'
    assert planner.calls[0]["schema"] is SCHEMA
    assert outcome.result["artifact_id"]

    refusing = media_prompt.MediaPromptTranslator(
        Planner(reply("-", True, "sexual_minors")), mode="always"
    )
    blocked = FakeBackend()
    tools = tools_with(planner, translator=refusing, backend=blocked, store=store)
    outcome = await tools.run(uuid4(), ToolCall("image", "x y z"), run_id=uuid4())
    assert (outcome.state, outcome.code, outcome.status) == (
        "failed",
        "media_prompt_refused",
        422,
    )
    assert blocked.calls == []

    failing = media_prompt.MediaPromptTranslator(Planner("{}"), mode="always")
    tools = tools_with(planner, translator=failing, backend=blocked, store=store)
    outcome = await tools.run(uuid4(), ToolCall("image", "x y z"), run_id=uuid4())
    assert (outcome.code, outcome.status) == ("media_prompt_failed", 503)
    assert blocked.calls == []


def test_image_tool_flag_off_paths_are_unchanged_by_this_module():
    """The SD 1.5 rewrite task and schema are the production text (bytes pinned above)."""
    assert image_tool.PROMPT_WORDS == 80 and image_tool.PROMPT_SECONDS == 60
    assert image_generation.MODEL_ID == "stable-diffusion-v1-5"
    assert png_bytes(8, 8).startswith(b"\x89PNG")
