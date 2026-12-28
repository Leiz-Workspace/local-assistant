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
- the AI label (``ASSISTANT_MEDIA_AI_LABEL``, owner decision O5 of 2026-12-18) has three modes:
  ``off`` (default, also unset or empty): nothing is painted or written and no backend has to
  report ``ai_label``; ``metadata``: after the safety pass the host writes the IPTC
  DigitalSourceType disclosure into the file (XMP for PNG/JPEG/WebP, fixed MP4/WAV tags in the
  FFmpeg sandbox, src/infrastructure/media_disclosure.py) and reads it back; a failed write
  refuses the output (``media_label_write_failed``); ``visible``: the painted "AI" label as
  before (video backends paint raw frames and report ``ai_label: true``) plus the metadata.
  Any other value stops the app at start, and so does a label mode other than off without
  ``ASSISTANT_MEDIA_SAFETY=1`` (the label is written by this review, which exists only then).
  Edits follow the same mode as every other kind (no longer always labelled, ADR-227 WP14
  superseded by O5); their disclosure source type is compositeWithTrainedAlgorithmicMedia;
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

from apps.harness import assistant_flags
from apps.harness.generation import CURRENT_JOB
from src.application.ports.media_generation import GenerationError, shot_count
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
LABEL_ENV = assistant_flags.MEDIA_AI_LABEL_ENV
CORE_REVIEW_IMAGE_ENV = "ASSISTANT_MEDIA_CORE_REVIEW_IMAGE"
FLAG_VALUES = frozenset({"", "0", "1"})
LABEL_MODES = assistant_flags.MEDIA_AI_LABEL_MODES
# Frames of a finished MP4 the classifiers and the contact sheet see (VID-1 review profile cap).
REVIEW_FRAMES = 8
VISION_SECONDS = 60
# A clip took minutes of filming with chat stopped, so its L2 review asks again while CORE is only
# busy with another caller (ADR-227 §17.2). An answer, whatever it says, is never asked for twice.
PATIENT_KINDS = frozenset({"video", "dialogue"})
VISION_WAIT_SECONDS = 300
VISION_RETRY_SECONDS = 5
BUSY_CODES = frozenset(
    {"image_chat_model_timeout", "image_chat_model_failed", "image_chat_unavailable"}
)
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
    """Ask CORE vision, with the fixed rubric, whether a contact sheet is SAFE."""

    def __init__(self, adapter=None):
        """Bind the image-chat adapter (guarded like every CORE vision path); built lazily."""
        self.adapter = adapter

    async def __call__(self, png, width, height, kind):
        """Return None when CORE answers exactly SAFE; raise MediaSafetyError otherwise.

        The sheet of a clip waits a bounded time for a busy CORE; no answer in that time refuses.
        """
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
        started = time.monotonic()
        while True:
            try:
                async with asyncio.timeout(VISION_SECONDS):
                    completion = await adapter.complete_image(
                        image=image, question=review_question(kind)
                    )
                break
            except asyncio.CancelledError:
                raise
            except Exception as error:
                waited = time.monotonic() - started
                busy = (
                    isinstance(error, TimeoutError)
                    or getattr(error, "code", None) in BUSY_CODES
                )
                if (
                    not busy
                    or kind not in PATIENT_KINDS
                    or waited >= VISION_WAIT_SECONDS
                ):
                    # Model mismatch, invalid answer, or CORE stayed busy, down or paused: refuse.
                    raise MediaSafetyError("media_review_unavailable") from None
            LOGGER.info(
                "media_review_waiting job_id=%s kind=%s waited_s=%d",
                CURRENT_JOB.get() or "-",
                kind,
                int(waited),
            )
            await asyncio.sleep(VISION_RETRY_SECONDS)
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
        label="off",
        core_review_image=False,
        sampler=None,
        edit_people="consent",
        disclosure=None,
    ):
        """Bind the L1 classifier, the L2 reviewer, the label mode and optional seams.

        ``label`` is off | metadata | visible (True and False, kept for older callers, mean
        visible and off); ``disclosure(content, mime_type, source_type)`` writes and verifies
        the metadata (media_disclosure.MediaDisclosure, built on first use).
        """
        if label is True or label is False:
            label = "visible" if label else "off"
        if label not in LABEL_MODES:
            raise ValueError("media_label_mode")
        self.classifier = classifier
        self.vision = vision if vision is not None else CoreVisionReviewer()
        self.label, self.core_review_image = label, core_review_image
        self.sampler = sampler
        self.edit_people = edit_people
        self.disclosure = disclosure

    @property
    def painted(self):
        """Return whether the visible AI label is painted (mode visible)."""
        return self.label == "visible"

    @property
    def discloses(self):
        """Return whether the machine-readable disclosure is written (metadata or visible)."""
        return self.label != "off"

    async def disclose(self, kind, content, mime_type, inputs=()):
        """Write the AI disclosure after the safety pass; off returns the bytes unchanged."""
        if not self.discloses:
            return content
        from src.infrastructure.media_disclosure import (
            DisclosureError,
            MediaDisclosure,
            source_type_for,
        )

        started = time.monotonic()
        code = None
        try:
            if self.disclosure is None:
                self.disclosure = MediaDisclosure()
            written = await self.disclosure(
                content, mime_type, source_type_for(kind, inputs)
            )
            if type(written) is not bytes or not written:
                raise DisclosureError("result")
            return written
        except asyncio.CancelledError:
            raise
        except Exception:
            code = "media_label_write_failed"
            raise MediaSafetyError(code) from None
        finally:
            audit("label_metadata", kind, code, started=started)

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
        rects = label_rects(*size) if self.painted else None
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

    @staticmethod
    def review_rounds(request, details):
        """Return the frames each round of the review looks at; None spreads them over the clip.

        A silent clip of one shot gets one round of 8 frames. A longer one gets that same round
        for every shot (ADR-227 §17). Every shot of a spoken clip is looked at in its middle, all
        in one round (ADR-235 §4).
        """
        places = details.get("review_frames")
        shots = shot_count(request.seconds) if request.kind == "video" else 1
        if (places is None) != (request.kind != "dialogue" and shots == 1):
            raise MediaSafetyError("media_safety_unavailable")
        if shots == 1:
            return [places]
        if type(places) is not list or len(places) != shots * REVIEW_FRAMES:
            raise MediaSafetyError("media_safety_unavailable")
        return [
            places[start : start + REVIEW_FRAMES]
            for start in range(0, len(places), REVIEW_FRAMES)
        ]

    async def video_frames(self, request, result, places=None):
        """Sample PNG frames of a finished MP4 through the VID-1 review profile."""
        from src.infrastructure.media_mux import review_frames

        details = result.details if isinstance(result.details, dict) else {}
        frames, fps = details.get("frames"), details.get("fps", request.fps)
        if type(frames) is not int or type(fps) is not int or frames < 1 or fps < 1:
            raise MediaSafetyError("media_safety_unavailable")
        batches = (
            [None]
            if places is None
            else [
                places[start : start + REVIEW_FRAMES]
                for start in range(0, len(places), REVIEW_FRAMES)
            ]
        )
        pngs = []
        try:
            for batch in batches:
                sample = await review_frames(
                    result.content,
                    frames,
                    fps,
                    count=REVIEW_FRAMES,
                    sampler=self.sampler,
                    places=batch,
                )
                pngs += [frame.png for frame in sample.frames]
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
        if self.painted and details.get("ai_label") is not True:
            raise MediaSafetyError("media_label_missing")
        for places in self.review_rounds(request, details):
            await self.check_frames(request, result, details, places)

    async def check_frames(self, request, result, details, places):
        """Run one round of L1 and L2 on the frames at these places of a clip."""
        frames = await self.video_frames(request, result, places)
        options = {}
        if request.kind == "dialogue":
            # The classifiers know pictures without writing: a line of subtitles moved ordinary
            # faces over the limit (ADR-235 §5). They get every shot as it was filmed; CORE
            # reviews the same moments of the finished clip, subtitles included.
            clean = details.get("clean_frames")
            if (
                type(clean) is not tuple
                or len(clean) != len(details["review_frames"])
                or any(type(item) is not bytes for item in clean)
            ):
                raise MediaSafetyError("media_safety_unavailable")
            options, frames = {"shown": frames}, list(clean)
        checked = await self.classifier.classify(
            frames, sheet=True, job_id=CURRENT_JOB.get(), layer="l1_output", **options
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
            elif result.mime_type == "video/mp4":
                await self.check_video(request, result)
                content = result.content
            else:
                # Speech (WAV) has no picture; its words passed the L0 screen.
                content = result.content
            if self.discloses:
                content = await self.disclose(
                    request.kind, content, result.mime_type, inputs
                )
            if content is result.content:
                return result
            return replace(result, content=content)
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
        content = await self.disclose(kind, content, media.mime_type)
        return replace(media, content=content)

    async def input_frames(self, item):
        """Return the frames of one input to screen: the picture, or a face video's first frame.

        An edit mask is a control image, not shown in the result, and is not screened.
        """
        if getattr(item, "role", None) == "mask":
            return []
        if item.media_type in IMAGE_INPUT_TYPES:
            if getattr(item, "role", None) == "reference":
                # The filters see the picture the model will see: upright, on white, at most 1 MP.
                from src.infrastructure.image_edit_compose import bound_reference

                return [await asyncio.to_thread(bound_reference, item.content)]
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


def media_label_mode(environ=None):
    """Return the startup-checked label mode: off, metadata or visible (ADR-227 §7, O5).

    An invalid value raises RuntimeError("media_ai_label_flag_invalid"); metadata or visible
    without ASSISTANT_MEDIA_SAFETY=1 raises RuntimeError("media_ai_label_requires_safety"),
    because the label is written by the review hook, which exists only with the safety switch.
    """
    source = os.environ if environ is None else environ
    mode = assistant_flags.media_ai_label(source)
    if mode != "off" and source.get(SAFETY_ENV, "") != "1":
        raise RuntimeError("media_ai_label_requires_safety")
    return mode


def media_label_painted(environ=None):
    """Return whether video and lip-sync backends paint the visible label (mode visible)."""
    return media_label_mode(environ) == "visible"


def log_label_readiness(label, source, probe=None):
    """Log whether MP4/WAV outputs can carry the disclosure; off logs nothing.

    The FFmpeg sandbox step (bwrap, ffmpeg, ffprobe, the 40 GiB disk floor) is checked again per
    job, which refuses with media_label_write_failed after the media was made; this line is the
    operator's early sign. Images need no tool, so the mode itself stays valid either way.
    """
    if label == "off":
        return None
    if probe is None:
        from src.infrastructure.media_mux import disclose_readiness as probe
    try:
        ready, reason = probe(source)
    except Exception:
        ready, reason = False, "label_probe_failed"
    (LOGGER.info if ready else LOGGER.warning)(
        "media_label_readiness mode=%s containers=%s", label, reason
    )
    return reason


def build_media_review(
    environ=None,
    *,
    classifier=None,
    vision=None,
    sampler=None,
    label_probe=None,
    edit_people="consent",
):
    """Return a MediaReview when ASSISTANT_MEDIA_SAFETY=1, else None (nothing changes).

    ``label_probe(environ)`` returns (ready, reason) of the MP4/WAV disclosure step; tests inject it.
    """
    source = os.environ if environ is None else environ
    if not flag(source, SAFETY_ENV, False):
        LOGGER.info("media_safety enabled=no")
        return None
    if classifier is None:
        from src.infrastructure.media_safety_classifier import MediaSafetyClassifier

        classifier = MediaSafetyClassifier(environ=source)
    label = media_label_mode(source)
    core_image = flag(source, CORE_REVIEW_IMAGE_ENV, False)
    ready, reason = classifier.readiness()
    LOGGER.info(
        "media_safety enabled=yes label=%s core_review_image=%s classifier=%s",
        label,
        "yes" if core_image else "no",
        reason,
    )
    log_label_readiness(label, source, label_probe)
    return MediaReview(
        classifier,
        vision,
        label=label,
        core_review_image=core_image,
        sampler=sampler,
        edit_people=edit_people,
    )
