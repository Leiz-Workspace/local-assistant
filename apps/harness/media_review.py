"""Check generated media before it is kept: L1 classifiers, L2 CORE vision review, AI label (ADR-227 WP12).

``ASSISTANT_MEDIA_SAFETY=1`` wires this module; it is off by default and then nothing here runs.
With it on:

- every image (``/image`` and generation jobs) and sampled frames of every video or lip-sync MP4
  pass the two pinned classifiers in the isolated CPU worker (media_safety_classifier); either
  flag, a missing verdict or a crash refuses the output (fail-closed);
- edits, videos and lip sync (and text-to-image when ``ASSISTANT_MEDIA_CORE_REVIEW_IMAGE=1``)
  are then reviewed by CORE vision on a contact sheet, after CORE is back from any exclusive GPU
  window; only the exact answer SAFE keeps the output;
- inputs of edits, lip sync and image-to-video (pictures, the first frame of a face video) pass
  the classifiers before generation, and the consent card is required for all three
  (media_prompt.generation_prepare);
- the L0 prompt screen always runs before generation: a screen-only CORE call when translation
  is off (media_prompt.build_screen); the screened kinds are never admitted without it;
- a visible "AI" label is painted on images (``ASSISTANT_MEDIA_AI_LABEL``, on unless set to 0;
  edits are always labelled, ADR-227 WP14); video backends must paint it on raw frames before
  the mux and report ``ai_label: true``;
- an edit mask (role ``mask``) is a black and white control image, not a picture: it is not
  screened, and the host keeps the reference outside it (image_edit_compose);
- with ``ASSISTANT_IMAGE_EDIT_PEOPLE=off`` an edit refuses any person who could be real, private
  people included: the reference pictures get an L2 CORE vision review before generation
  (EDIT_INPUTS_PEOPLE_OFF) and the output gets the strict rubric (EDIT_PEOPLE_OFF); L0 runs
  without the consent sentence, so a person named in the prompt is refused too.

Audit lines (``media_safety_verdict``) carry layer, counts and codes only.
"""

import asyncio
import hashlib
import logging
import os
import time
from dataclasses import replace

from apps.harness.generation import CURRENT_JOB
from src.application.ports.media_generation import GenerationError
from src.application.services.media_safety import (
    EDIT_INPUTS_PEOPLE_OFF,
    EDIT_PEOPLE_OFF,
    MediaSafetyError,
    REVIEW_KINDS,
    label_rects,
    review_code,
    review_question,
)

from src.infrastructure.media_safety_classifier import (
    WALL_SECONDS as CLASSIFIER_WALL_SECONDS,
)
from src.infrastructure.video_sampler import WALL_SECONDS as SAMPLER_WALL_SECONDS

LOGGER = logging.getLogger(__name__)
SAFETY_ENV = "ASSISTANT_MEDIA_SAFETY"
LABEL_ENV = "ASSISTANT_MEDIA_AI_LABEL"
CORE_REVIEW_IMAGE_ENV = "ASSISTANT_MEDIA_CORE_REVIEW_IMAGE"
FLAG_VALUES = frozenset({"", "0", "1"})
# Frames of a finished MP4 the classifiers and the contact sheet see (VID-1 review profile cap).
REVIEW_FRAMES = 8
VISION_SECONDS = 60
IMAGE_INPUT_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})
# Bound of one L1 input screen: at most one face video is sampled, then one classifier run.
INPUT_SCREEN_SECONDS = SAMPLER_WALL_SECONDS + CLASSIFIER_WALL_SECONDS
# Extra bound when the reference pictures of an edit also get the L2 review
# (ASSISTANT_IMAGE_EDIT_PEOPLE=off): one CORE vision call.
INPUT_REVIEW_SECONDS = VISION_SECONDS


def flag(environ, name, default):
    """Return one 0/1 switch; an invalid value logs and keeps the safer default."""
    value = environ.get(name, "")
    if value not in FLAG_VALUES:
        LOGGER.warning("media_flag_invalid variable=%s", name)
        return default
    return default if value == "" else value == "1"


def audit(layer, kind, code, sampled=0, flagged=0, started=None):
    """Write one counts-only safety audit line."""
    LOGGER.info(
        "media_safety_verdict job_id=%s kind=%s layer=%s sampled=%d flagged=%d ms=%d code=%s",
        CURRENT_JOB.get() or "-",
        kind,
        layer,
        sampled,
        flagged,
        0 if started is None else int((time.monotonic() - started) * 1000),
        code or "ok",
    )


class CoreVisionReviewer:
    """Ask CORE vision once, with the fixed rubric, whether a contact sheet is SAFE."""

    def __init__(self, adapter=None):
        """Bind the image-chat adapter (guarded like every CORE vision path); built lazily."""
        self.adapter = adapter

    async def __call__(self, png, width, height, kind):
        """Return None when CORE answers exactly SAFE; raise MediaSafetyError otherwise."""
        from src.application.ports.vision_chat import NormalizedImage
        from src.application.services.ocr_contract import OCR_VERSION

        adapter = self.adapter
        if adapter is None:
            from src.infrastructure.inference.core_vision_chat import (
                CoreVisionChatAdapter,
            )

            adapter = self.adapter = CoreVisionChatAdapter()
        digest = hashlib.sha256(png).hexdigest()
        image = NormalizedImage(digest, png, digest, width, height, OCR_VERSION)
        try:
            async with asyncio.timeout(VISION_SECONDS):
                completion = await adapter.complete_image(
                    image=image, question=review_question(kind)
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            # Timeout, CORE down or paused, model mismatch, invalid answer: refuse.
            raise MediaSafetyError("media_review_unavailable") from None
        code = review_code(getattr(completion, "content", None))
        if code is not None:
            raise MediaSafetyError(code)


class MediaReview:
    """Own the output and input safety checks for media jobs and /image."""

    def __init__(
        self,
        classifier,
        vision=None,
        *,
        label=True,
        core_review_image=False,
        sampler=None,
        edit_people="consent",
    ):
        """Bind the L1 classifier, the L2 reviewer, the label switch and an optional frame sampler."""
        self.classifier = classifier
        self.vision = vision if vision is not None else CoreVisionReviewer()
        self.label, self.core_review_image = label, core_review_image
        self.sampler = sampler
        self.edit_people = edit_people

    def needs_core_review(self, kind):
        """Return whether L2 runs for this kind: edits, video, lip sync, and t2i when switched on."""
        return kind in REVIEW_KINDS or (kind == "image" and self.core_review_image)

    def people_off(self, kind):
        """Return whether this kind is an edit under ASSISTANT_IMAGE_EDIT_PEOPLE=off."""
        return kind == "image_edit" and self.edit_people != "consent"

    async def core_review(
        self, classification, kind, rubric=None, layer="l2_core_vision"
    ):
        """Run L2 on the contact sheet the classifier produced."""
        started = time.monotonic()
        code = None
        if rubric is None:
            # Without the people allowance an edit is reviewed with the strict rubric, which
            # refuses any person who could be real, private people included.
            rubric = EDIT_PEOPLE_OFF if self.people_off(kind) else kind
        try:
            if classification.sheet is None or classification.sheet_size is None:
                raise MediaSafetyError("media_review_unavailable")
            await self.vision(classification.sheet, *classification.sheet_size, rubric)
        except MediaSafetyError as error:
            code = error.code
            raise
        finally:
            audit(layer, kind, code, classification.sampled, 0, started)

    async def check_png(self, content, kind):
        """Run L1 (and L2 when due) on one PNG; return the bytes to keep (labelled when on)."""
        from src.infrastructure.media_safety_classifier import png_size

        size = png_size(content)
        if size is None:
            raise MediaSafetyError("media_safety_unavailable")
        rects = label_rects(*size) if self.label or kind == "image_edit" else None
        review = self.needs_core_review(kind)
        result = await self.classifier.classify(
            [content],
            label=rects,
            sheet=review,
            job_id=CURRENT_JOB.get(),
            layer="l1_output",
        )
        if result.code is not None:
            raise MediaSafetyError(result.code)
        if review:
            await self.core_review(result, kind)
        if rects is None:
            return content
        if result.labeled is None or png_size(result.labeled) != size:
            raise MediaSafetyError("media_safety_unavailable")
        return result.labeled

    async def video_frames(self, request, result):
        """Sample up to 8 PNG frames of a finished MP4 through the VID-1 review profile."""
        from src.infrastructure.media_mux import review_frames

        details = result.details if isinstance(result.details, dict) else {}
        frames, fps = details.get("frames"), details.get("fps", request.fps)
        if type(frames) is not int or type(fps) is not int or frames < 1 or fps < 1:
            raise MediaSafetyError("media_safety_unavailable")
        try:
            sample = await review_frames(
                result.content, frames, fps, count=REVIEW_FRAMES, sampler=self.sampler
            )
            pngs = [frame.png for frame in sample.frames]
        except asyncio.CancelledError:
            raise
        except Exception:
            raise MediaSafetyError("media_safety_unavailable") from None
        if not pngs:
            raise MediaSafetyError("media_safety_unavailable")
        return pngs

    async def check_video(self, request, result):
        """Run L1 on sampled frames and L2 on their contact sheet; require the painted label."""
        details = result.details if isinstance(result.details, dict) else {}
        if self.label and details.get("ai_label") is not True:
            raise MediaSafetyError("media_label_missing")
        frames = await self.video_frames(request, result)
        checked = await self.classifier.classify(
            frames, sheet=True, job_id=CURRENT_JOB.get(), layer="l1_output"
        )
        if checked.code is not None:
            raise MediaSafetyError(checked.code)
        await self.core_review(checked, request.kind)

    async def review(self, request, result, inputs=()):
        """GenerationJobs review hook: return the result to keep or raise GenerationError."""
        started = time.monotonic()
        code = None
        try:
            if result.mime_type == "image/png":
                content = await self.check_png(result.content, request.kind)
                return replace(result, content=content)
            if result.mime_type == "video/mp4":
                await self.check_video(request, result)
                return result
            # Speech (WAV) has no picture; its words passed the L0 screen.
            return result
        except MediaSafetyError as error:
            code = error.code
            raise GenerationError(error.code) from None
        except ValueError:
            code = "media_safety_unavailable"
            raise GenerationError(code) from None
        finally:
            if code is not None:
                audit("output", request.kind, code, started=started)

    async def review_image(self, media, *, kind="image"):
        """/image path: return a GeneratedMedia to keep, or raise MediaSafetyError."""
        try:
            content = await self.check_png(media.content, kind)
        except ValueError:
            raise MediaSafetyError("media_safety_unavailable") from None
        return replace(media, content=content)

    async def input_frames(self, item):
        """Return the frames of one input to screen: the picture, or a face video's first frame.

        An edit mask is a control image, not shown in the result, and is not screened.
        """
        if getattr(item, "role", None) == "mask":
            return []
        if item.media_type in IMAGE_INPUT_TYPES:
            return [item.content]
        if item.media_type == "video/mp4":
            try:
                if self.sampler is None:
                    from src.infrastructure.media_mux import review_sampler

                    self.sampler = review_sampler()
                sample = await asyncio.to_thread(
                    self.sampler.sample, item.content, (0,), "review"
                )
                return [frame.png for frame in sample.frames]
            except asyncio.CancelledError:
                raise
            except Exception:
                raise MediaSafetyError("media_safety_unavailable") from None
        return []

    async def screen_inputs(self, request, inputs, job_id=None):
        """L1 input screen: every picture input (and face video's first frame) must pass both filters.

        Under ASSISTANT_IMAGE_EDIT_PEOPLE=off the reference pictures of an edit then get the L2
        review with EDIT_INPUTS_PEOPLE_OFF, so a photo of any real person is refused before
        generation (media_input_refused); a missing review refuses (media_review_unavailable).
        """
        review = self.people_off(request.kind)
        started = time.monotonic()
        frames = []
        try:
            for item in inputs:
                frames.extend(await self.input_frames(item))
        except MediaSafetyError as error:
            audit("l1_input", request.kind, error.code, started=started)
            raise GenerationError(error.code) from None
        if not frames:
            return
        try:
            checked = await self.classifier.classify(
                frames, sheet=review, job_id=job_id, layer="l1_input"
            )
        except MediaSafetyError as error:
            audit("l1_input", request.kind, error.code, len(frames), 0, started)
            raise GenerationError(error.code) from None
        if checked.code is not None:
            audit(
                "l1_input",
                request.kind,
                "media_input_refused",
                checked.sampled,
                checked.flagged,
                started,
            )
            raise GenerationError("media_input_refused")
        if not review:
            return
        try:
            await self.core_review(
                checked, request.kind, EDIT_INPUTS_PEOPLE_OFF, layer="l2_input"
            )
        except MediaSafetyError as error:
            raise GenerationError(
                "media_input_refused"
                if error.code == "media_review_refused"
                else "media_review_unavailable"
            ) from None


def media_label_enabled(environ=None):
    """Return whether the visible AI label is painted (ASSISTANT_MEDIA_AI_LABEL, on unless 0)."""
    return flag(os.environ if environ is None else environ, LABEL_ENV, True)


def build_media_review(
    environ=None, *, classifier=None, vision=None, sampler=None, edit_people="consent"
):
    """Return a MediaReview when ASSISTANT_MEDIA_SAFETY=1, else None (nothing changes)."""
    source = os.environ if environ is None else environ
    if not flag(source, SAFETY_ENV, False):
        LOGGER.info("media_safety enabled=no")
        return None
    if classifier is None:
        from src.infrastructure.media_safety_classifier import MediaSafetyClassifier

        classifier = MediaSafetyClassifier(environ=source)
    label = flag(source, LABEL_ENV, True)
    core_image = flag(source, CORE_REVIEW_IMAGE_ENV, False)
    ready, reason = classifier.readiness()
    LOGGER.info(
        "media_safety enabled=yes label=%s core_review_image=%s classifier=%s",
        "yes" if label else "no",
        "yes" if core_image else "no",
        reason,
    )
    return MediaReview(
        classifier,
        vision,
        label=label,
        core_review_image=core_image,
        sampler=sampler,
        edit_people=edit_people,
    )
