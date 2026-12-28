"""Translate and screen media prompts with one CORE call before any GPU pause (ADR-227 WP5).

``ASSISTANT_MEDIA_PROMPT_TRANSLATE`` (off | always | backend, default off until measured):

- off: nothing here runs; /image keeps its SD 1.5 rewrite (image_tool.english_prompt) and the
  job manager gets no prepare hook, so every CORE request stays byte-identical;
- always: /image and every generation job send the owner's words once to CORE, which returns
  the English prompt and the L0 verdict together; a refusal stops the job before any worker;
- backend: the same call, but a backend that declares ``prompt_language == "any"`` receives the
  owner's own words (A/B arm of MODEL-EVAL-IMG-001 only); the screen still decides.

``ASSISTANT_MEDIA_PROMPT_UPSAMPLER=1`` writes text-to-image prompts for a multilingual (FLUX)
backend with BFL's published upsampler rules (system_prompts.json, pinned by SHA-256), and edit
prompts for a multilingual edit backend (FLUX 3) with the same file's i2i rules.

With ``ASSISTANT_MEDIA_SAFETY=1`` and translation off, generation jobs still get the L0 screen:
``build_screen`` returns a screen-only translator (target ``check``) whose call returns only the
verdict, and the owner's prompt goes to the backend unchanged. /image is not affected.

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

from apps.harness.generation import CURRENT_JOB, screening
from apps.harness.media_review import INPUT_REVIEW_SECONDS, INPUT_SCREEN_SECONDS
from src.application.ports.media_generation import VIDEO_SHOT_SECONDS, GenerationError
from src.application.services.media_prompt import (
    KIND_TARGETS,
    MODE_ENV,
    SCREEN_TARGETS,
    UPSAMPLER_ENV,
    MediaPromptError,
    SCHEMA,
    build_messages,
    parse_reply,
    read_mode,
    source_text,
    target_for,
    untranslated,
)
from src.application.services.media_safety import consent_code

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
PROMPT_SECONDS = 60
# The prepare hook screens at most two texts (prompt and lip-sync speech text), then runs the
# L1 input screen under its own bound; this slack covers consent and input bookkeeping.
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


def read_flags(environ=None):
    """Return (mode, upsampler) from the environment; an invalid mode logs and stays off."""
    source = os.environ if environ is None else environ
    mode = read_mode(source.get(MODE_ENV))
    if mode is None:
        LOGGER.warning("media_flag_invalid variable=%s", MODE_ENV)
        mode = "off"
    value = source.get(UPSAMPLER_ENV, "0")
    if value not in ("", "0", "1"):
        LOGGER.warning("media_flag_invalid variable=%s", UPSAMPLER_ENV)
        value = "0"
    return mode, value == "1"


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
        mode="always",
        upsampler=None,
        upsampler_i2i=None,
        clock=None,
    ):
        """Bind the product inference (``plan``), the mode and the optional upsampler rules.

        ``mode="screen"`` asks only for the L0 verdict (target ``check``) and never rewrites.
        ``upsampler_i2i`` (BFL's edit rules) is used only for edits of a multilingual backend.
        """
        if mode not in ("always", "backend", "screen"):
            raise ValueError("media_prompt_mode")
        self.inference, self.mode, self.upsampler = inference, mode, upsampler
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
        ``check_only`` asks only for the verdict, whatever the mode.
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
            if (self.mode == "screen" or check_only) and target != "screen":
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
            if (
                self.mode == "backend"
                and language == "any"
                and target not in SCREEN_TARGETS
            ):
                outcome = untranslated(source, target=target)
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
                "media_prompt_translated job_id=%s kind=%s target=%s mode=%s "
                "source_chars=%d source_ascii=%s words=%d quotes=%d restored=%d "
                "translated=%s category=%s ms=%d code=%s",
                job_id or "-",
                kind,
                target,
                self.mode,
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
        try:
            async with asyncio.timeout(PROMPT_SECONDS):
                raw, _ = await plan(messages, schema=SCHEMA, now=now)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Timeout, gateway, transport or an unfinished answer; no text is kept.
            raise MediaPromptError("media_prompt_failed") from None
        return raw


def build_translator(inference, environ=None, *, upsampler_paths=UPSAMPLER_PATHS):
    """Return a translator when the flag is always/backend and CORE inference exists, else None."""
    mode, upsample = read_flags(environ)
    if mode == "off" or inference is None or not hasattr(inference, "plan"):
        LOGGER.info("media_prompt_translation enabled=no mode=%s", mode)
        return None
    modes = load_upsampler_modes(upsampler_paths) if upsample else None
    if upsample and modes is None:
        LOGGER.warning("media_prompt_upsampler_unavailable")
    LOGGER.info(
        "media_prompt_translation enabled=yes mode=%s upsampler=%s",
        mode,
        "yes" if modes else "no",
    )
    return MediaPromptTranslator(
        inference,
        mode=mode,
        upsampler=None if modes is None else modes["t2i"],
        upsampler_i2i=None if modes is None else modes["i2i"],
    )


def build_screen(inference):
    """Return a screen-only translator (L0 verdict, no rewrite) when CORE inference exists, else None.

    main.py wires it only with ASSISTANT_MEDIA_SAFETY=1 and translation off, so the L0 screen is
    never skipped for generation jobs; without it the screened kinds stay unavailable.
    """
    if inference is None or not hasattr(inference, "plan"):
        LOGGER.warning("media_prompt_screen_unavailable")
        return None
    LOGGER.info("media_prompt_screen enabled=yes")
    return MediaPromptTranslator(inference, mode="screen")


def prepare_seconds(screen, input_review=False):
    """Return the prepare hook's bound: two CORE screens, the input screen, and slack.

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

    ``translator`` is a MediaPromptTranslator (``always``/``backend`` rewrite the prompt,
    ``screen`` only checks it) or None. ``screen(request, inputs, job_id)`` is the optional L1
    input check (media_review). The hook returns the request with only its prompt replaced;
    every failure is a GenerationError. A hook with a translator is marked ``screening`` so the
    job manager admits the screened kinds; its ``timeout_seconds`` is derived from its parts.
    ``edit_people="off"`` (ASSISTANT_IMAGE_EDIT_PEOPLE) screens an edit's prompt as if no consent
    was given, so a person named in it is refused; the screen (media_review) then also reviews
    the reference pictures and refuses any real person in them. The consent card itself is
    still required.
    """
    rewrite = translator is not None and translator.mode != "screen"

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
            if translator is not None and request.prompt is not None:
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
                if (
                    rewrite
                    and not long_video
                    and KIND_TARGETS.get(request.kind) not in SCREEN_TARGETS
                ):
                    result = request.model_copy(update={"prompt": outcome.prompt})
            if translator is not None and request.speech_text is not None:
                await translator.prepare_text(
                    request.speech_text,
                    kind="speech",
                    consent=request.consent,
                    job_id=job_id,
                )
        except MediaPromptError as error:
            raise GenerationError(error.code) from None
        if screen is not None:
            await screen(request, inputs, job_id)
        return result

    prepare.timeout_seconds = prepare_seconds(
        screen, input_review=edit_people != "consent"
    )
    return prepare if translator is None else screening(prepare)
