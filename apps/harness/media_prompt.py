"""Translate and screen media prompts with one CORE call before any GPU pause (ADR-227 WP5).

/image and every generation job send the owner's words once to CORE, which returns the English
prompt and the L0 verdict together; a refusal stops the job before any worker. Without a CORE
that answers this call no picture and no clip is made.

Text-to-image prompts for a multilingual (FLUX) backend follow BFL's published upsampler rules
(system_prompts.json, pinned by SHA-256), and edit prompts for a multilingual edit backend (FLUX 3)
the same file's i2i rules. Without that file the plain prompt task is used.

The call runs under the CORE admission the caller already holds (a chat turn or a job), so it
always happens while CORE is up, before any exclusive GPU window. Audit lines carry counts and
codes only, never the request or the English prompt.
"""

import asyncio
import hashlib
import json
import logging
import os
import stat
import time
from pathlib import Path

from apps.harness import core_pool
from apps.harness.generation import CURRENT_JOB, screening
from apps.harness.media_review import INPUT_REVIEW_SECONDS, INPUT_SCREEN_SECONDS
from src.application.ports.media_generation import VIDEO_SHOT_SECONDS, GenerationError
from src.application.services.media_prompt import (
    KIND_TARGETS,
    SCREEN_TARGETS,
    MediaPromptError,
    SCHEMA,
    build_messages,
    parse_reply,
    source_text,
    target_for,
)
from src.application.services.media_safety import consent_code

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
PROMPT_SECONDS = 60
# The prepare hook makes one CORE call, allowed twice its usual time, then runs the L1 input
# screen under its own bound; this slack covers consent and input bookkeeping.
PREPARE_SLACK_SECONDS = 20
# BFL's FLUX prompt upsampler rules (black-forest-labs/flux-3-image-klein-pup, Apache-2.0).
UPSAMPLER_REVISION = "a57899549f8f6f64c6c4d88db30827d496ff76d0"
UPSAMPLER_SHA256 = "b5da3ed8bc04ab59dbdb747930f7dbff847e868903fed8028f85ee1a4ac82fb4"
UPSAMPLER_BYTES = 12602
UPSAMPLER_PATHS = (
    ROOT / "models/image/flux3-klein-pup-prompts/system_prompts.json",
    ROOT / "models/candidates/image/flux3-klein-pup-prompts/system_prompts.json",
)
UPSAMPLER_KEYS = ("t2i", "i2i", "t2i_bbox", "i2i_bbox")


def load_upsampler(paths=UPSAMPLER_PATHS):
    """Return BFL's t2i upsampler rules from the first pinned copy, or None."""
    modes = load_upsampler_modes(paths)
    return None if modes is None else modes["t2i"]


def load_upsampler_modes(paths=UPSAMPLER_PATHS):
    """Return {"t2i": text, "i2i": text} from the first pinned copy, or None.

    The file must be a regular non-symlink file of the pinned size and SHA-256 holding a JSON
    object whose t2i and i2i entries are text. The bbox variants are not used.
    """
    for path in paths:
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_size != UPSAMPLER_BYTES:
                continue
            data = os.read(descriptor, UPSAMPLER_BYTES + 1)
        except OSError:
            continue
        finally:
            os.close(descriptor)
        if hashlib.sha256(data).hexdigest() != UPSAMPLER_SHA256:
            LOGGER.warning("media_prompt_upsampler_mismatch")
            continue
        try:
            value = json.loads(data)
        except ValueError:
            continue
        if (
            isinstance(value, dict)
            and isinstance(value.get("t2i"), str)
            and isinstance(value.get("i2i"), str)
        ):
            return {"t2i": value["t2i"], "i2i": value["i2i"]}
    return None


def kind_language(backend):
    """Return the backend's declared prompt language: "any" or "en" (the default)."""
    value = getattr(backend, "prompt_language", "en")
    return "any" if value == "any" else "en"


def backend_words(backend):
    """Return the backend's declared prompt word cap, or None."""
    value = getattr(backend, "prompt_words", None)
    return value if type(value) is int and 1 <= value <= 1000 else None


class MediaPromptTranslator:
    """Own one CORE call per media request: English prompt plus L0 verdict, counts-only audit."""

    def __init__(
        self,
        inference,
        *,
        upsampler=None,
        upsampler_i2i=None,
        clock=None,
    ):
        """Bind the product inference (``plan``) and the optional upsampler rules.

        ``upsampler_i2i`` (BFL's edit rules) is used only for edits of a multilingual backend.
        """
        self.inference, self.upsampler = inference, upsampler
        self.upsampler_i2i = upsampler_i2i
        self.clock = clock

    async def prepare_text(
        self,
        text,
        *,
        kind,
        backend=None,
        consent=False,
        width=None,
        height=None,
        job_id=None,
        references=None,
        check_only=False,
    ):
        """Return a PromptOutcome for the owner's words, or raise MediaPromptError.

        ``references`` is the edit's reference image count (the i2i upsampler names them).
        ``check_only`` asks only for the verdict.
        """
        started = time.monotonic()
        code, category, outcome, target = "media_prompt_failed", None, None, "none"
        language = kind_language(backend)
        chars = len(text) if isinstance(text, str) else 0
        ascii_source = isinstance(text, str) and text.isascii()
        try:
            source = source_text(text)
            target = target_for(
                kind,
                prompt_language=language,
                upsampler=self.upsampler is not None,
                upsampler_i2i=self.upsampler_i2i is not None,
            )
            if check_only:
                target = "check"
            words = backend_words(backend)
            rules = self.upsampler_i2i if target == "upsample_i2i" else self.upsampler
            options = {} if target != "upsample_i2i" else {"references": references}
            messages = build_messages(
                target,
                source,
                kind=kind,
                consent=consent,
                upsampler_text=rules,
                width=width,
                height=height,
                words=words,
                **options,
            )
            raw = await self.ask(messages)
            outcome = parse_reply(
                raw,
                target=target,
                source=source,
                kind=kind,
                consent=consent,
                words=words,
            )
            code, category = "ok", outcome.category
            return outcome
        except MediaPromptError as error:
            code, category = error.code, error.category
            raise
        except asyncio.CancelledError:
            code = "cancelled"
            raise
        finally:
            LOGGER.info(
                "media_prompt_translated job_id=%s kind=%s target=%s "
                "source_chars=%d source_ascii=%s words=%d quotes=%d restored=%d "
                "translated=%s category=%s ms=%d code=%s",
                job_id or "-",
                kind,
                target,
                chars,
                "yes" if ascii_source else "no",
                outcome.words if outcome else 0,
                outcome.quotes if outcome else 0,
                outcome.restored if outcome else 0,
                "yes" if outcome and outcome.translated else "no",
                category or "-",
                int((time.monotonic() - started) * 1000),
                code,
            )

    async def ask(self, messages):
        """Send the one structured CORE call under its 60 s bound; any failure is media_prompt_failed."""
        plan = getattr(self.inference, "plan", None)
        if plan is None:
            raise MediaPromptError("media_prompt_failed")
        now = self.clock() if self.clock is not None else None
        await core_pool.room(self.inference, core_pool.WRITING_TOKENS)
        try:
            async with core_pool.working(PROMPT_SECONDS):
                raw, _ = await plan(messages, schema=SCHEMA, now=now)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Timeout, gateway, transport or an unfinished answer; no text is kept.
            raise MediaPromptError("media_prompt_failed") from None
        return raw


def build_translator(inference, *, upsampler_paths=UPSAMPLER_PATHS):
    """Return the translator, or None when CORE inference has no ``plan`` call to answer it."""
    if inference is None or not hasattr(inference, "plan"):
        LOGGER.warning("media_prompt_unavailable")
        return None
    modes = load_upsampler_modes(upsampler_paths)
    if modes is None:
        LOGGER.warning("media_prompt_upsampler_unavailable")
    LOGGER.info("media_prompt_ready upsampler=%s", "yes" if modes else "no")
    return MediaPromptTranslator(
        inference,
        upsampler=None if modes is None else modes["t2i"],
        upsampler_i2i=None if modes is None else modes["i2i"],
    )


def prepare_seconds(screen, input_review=False):
    """Return the prepare hook's bound: the CORE call, the input screen, and slack.

    ``input_review`` adds one CORE vision call for the L2 review of edit references
    (ASSISTANT_IMAGE_EDIT_PEOPLE=off).
    """
    return (
        2 * PROMPT_SECONDS
        + (INPUT_SCREEN_SECONDS if screen is not None else 0)
        + (INPUT_REVIEW_SECONDS if screen is not None and input_review else 0)
        + PREPARE_SLACK_SECONDS
    )


def generation_prepare(translator, backends, *, screen=None, edit_people="consent"):
    """Return the GenerationJobs prepare hook: consent, L0 translate/screen, then L1 input screen.

    ``translator`` is a MediaPromptTranslator, or None when CORE cannot answer it: then the hook
    refuses every request and is not marked ``screening``, so the job manager admits none of the
    screened kinds. ``screen(request, inputs, job_id)`` is the L1 input check (media_review). The
    hook returns the request with only its prompt replaced; every failure is a GenerationError.
    Its ``timeout_seconds`` is derived from its parts.
    ``edit_people="off"`` (ASSISTANT_IMAGE_EDIT_PEOPLE) screens an edit's prompt as if no consent
    was given, so a person named in it is refused; the screen (media_review) then also reviews
    the reference pictures and refuses any real person in them. The consent card itself is
    still required.
    """

    async def prepare(owner, request, inputs):
        """Run the pre-generation checks while CORE is still up."""
        job_id = CURRENT_JOB.get()
        code = consent_code(
            request.kind, request.consent, attached=bool(request.inputs)
        )
        if code is not None:
            LOGGER.info(
                "media_safety_verdict job_id=%s kind=%s layer=consent sampled=0 "
                "flagged=0 code=%s",
                job_id or "-",
                request.kind,
                code,
            )
            raise GenerationError(code)
        if translator is None:
            raise GenerationError("media_prompt_failed")
        backend = backends.get(request.kind)
        result = request
        consent = request.consent
        options = {}
        if request.kind == "image_edit":
            if edit_people != "consent":
                consent = False
            options["references"] = sum(
                item.role == "reference" for item in request.inputs
            )
        # The shot writer of a longer clip reads the owner's own words (shot_writer.py); one
        # paragraph for a single shot would leave out most of the events.
        long_video = request.kind == "video" and request.seconds > VIDEO_SHOT_SECONDS
        if long_video:
            options["check_only"] = True
        try:
            outcome = await translator.prepare_text(
                request.prompt,
                kind=request.kind,
                backend=backend,
                consent=consent,
                width=request.width,
                height=request.height,
                job_id=job_id,
                **options,
            )
        except MediaPromptError as error:
            raise GenerationError(error.code) from None
        if not long_video and KIND_TARGETS.get(request.kind) not in SCREEN_TARGETS:
            result = request.model_copy(update={"prompt": outcome.prompt})
        if screen is not None:
            await screen(request, inputs, job_id)
        return result

    prepare.timeout_seconds = prepare_seconds(
        screen, input_review=edit_people != "consent"
    )
    return prepare if translator is None else screening(prepare)
