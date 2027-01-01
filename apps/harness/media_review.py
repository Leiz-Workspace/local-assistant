"""Check generated media before it is kept: L1 classifiers and the L2 CORE vision review (ADR-227 WP12).

The app always wires this module:

- every image (``/image`` and generation jobs) and sampled frames of every clip pass the two
  pinned classifiers in the isolated CPU worker (media_safety_classifier); either flag, a missing
  verdict or a crash refuses the output (fail-closed);
- edits and clips are then reviewed by CORE vision on a contact sheet, after CORE is back from any
  exclusive GPU window; only the exact answer SAFE keeps the output;
- input pictures of edits and image-to-video pass the classifiers before generation, and the
  consent card is required for both (media_prompt.generation_prepare);
- the L0 prompt screen always runs before generation (media_prompt);
- an edit mask (role ``mask``) is a black and white control image, not a picture: it is not
  screened, and the host keeps the reference outside it (image_edit_compose);
- with ``ASSISTANT_IMAGE_EDIT_PEOPLE=off`` an edit refuses any person who could be real, private
  people included: the reference pictures get an L2 CORE vision review before generation
  (EDIT_INPUTS_PEOPLE_OFF) and the output gets the strict rubric (EDIT_PEOPLE_OFF); L0 runs
  without the consent sentence, so a person named in the prompt is refused too.

The review returns the bytes it was given: nothing is painted on or written into them.
Audit lines (``media_safety_verdict``) carry layer, counts and codes only.
"""

import asyncio
import hashlib
import logging
import os
import time

from apps.api.core.deployment import active_model
from apps.harness.core_pool import (
    PLACES,
    SMALL_TOKENS,
    WAIT_SECONDS,
    room,
    working,
)
from apps.harness.generation import CURRENT_JOB
from src.application.ports.media_generation import GenerationError, shot_count
from src.application.services.media_safety import (
    EDIT_INPUTS_PEOPLE_OFF,
    EDIT_PEOPLE_OFF,
    MediaSafetyError,
    REVIEW_KINDS,
    review_code,
    review_question,
)

from src.infrastructure.media_safety_classifier import (
    WALL_SECONDS as CLASSIFIER_WALL_SECONDS,
)
from src.infrastructure.video_sampler import WALL_SECONDS as SAMPLER_WALL_SECONDS

LOGGER = logging.getLogger(__name__)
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
# Bound of one L1 input screen: one classifier run, with the sampler's time as margin.
INPUT_SCREEN_SECONDS = SAMPLER_WALL_SECONDS + CLASSIFIER_WALL_SECONDS
# Extra bound when the reference pictures of an edit also get the L2 review
# (ASSISTANT_IMAGE_EDIT_PEOPLE=off): one CORE vision call and its wait for room.
INPUT_REVIEW_SECONDS = VISION_SECONDS + (0 if PLACES == 1 else WAIT_SECONDS)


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

    def bound(self):
        """Return the adapter, bound to the model this stack runs."""
        if self.adapter is None:
            from src.infrastructure.inference.core_vision_chat import (
                CoreVisionChatAdapter,
            )

            model = active_model()
            self.adapter = CoreVisionChatAdapter(
                expected_model=model["model_id"],
                profile=model["profile"],
                endpoint=model["base_url"],
            )
        return self.adapter

    async def __call__(self, png, width, height, kind):
        """Return None when CORE answers exactly SAFE; raise MediaSafetyError otherwise.

        The sheet of a clip waits a bounded time for a busy CORE; no answer in that time refuses.
        """
        from src.application.ports.vision_chat import NormalizedImage
        from src.application.services.ocr_contract import OCR_VERSION

        adapter = self.bound()
        digest = hashlib.sha256(png).hexdigest()
        image = NormalizedImage(digest, png, digest, width, height, OCR_VERSION)
        started = time.monotonic()
        patience = VISION_WAIT_SECONDS if kind in PATIENT_KINDS else WAIT_SECONDS
        while True:
            try:
                left = max(0, patience - (time.monotonic() - started))
                if not await room(adapter, SMALL_TOKENS, min(left, WAIT_SECONDS)):
                    raise TimeoutError
                async with working(VISION_SECONDS):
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
        sampler=None,
        edit_people="consent",
    ):
        """Bind the L1 classifier, the L2 reviewer, the frame sampler and the policy for people."""
        self.classifier = classifier
        self.vision = vision if vision is not None else CoreVisionReviewer()
        self.sampler = sampler
        self.edit_people = edit_people

    def needs_core_review(self, kind):
        """Return whether L2 runs for this kind: edits and clips."""
        return kind in REVIEW_KINDS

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
        """Run L1 (and L2 when due) on one PNG; return the checked bytes."""
        from src.infrastructure.media_safety_classifier import png_size

        if png_size(content) is None:
            raise MediaSafetyError("media_safety_unavailable")
        review = self.needs_core_review(kind)
        result = await self.classifier.classify(
            [content],
            sheet=review,
            job_id=CURRENT_JOB.get(),
            layer="l1_output",
        )
        if result.code is not None:
            raise MediaSafetyError(result.code)
        if review:
            await self.core_review(result, kind)
        return content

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
        """Run L1 on sampled frames of a clip and L2 on their contact sheet."""
        details = result.details if isinstance(result.details, dict) else {}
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
                await self.check_png(result.content, request.kind)
            elif result.mime_type == "video/mp4":
                await self.check_video(request, result)
            else:
                raise MediaSafetyError("media_safety_unavailable")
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
            await self.check_png(media.content, kind)
        except ValueError:
            raise MediaSafetyError("media_safety_unavailable") from None
        return media

    async def input_frames(self, item):
        """Return the picture of one input to screen; any other media is refused.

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
        raise MediaSafetyError("media_safety_unavailable")

    async def screen_inputs(self, request, inputs, job_id=None):
        """L1 input screen: every picture input must pass both filters.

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


def build_media_review(
    environ=None,
    *,
    classifier=None,
    vision=None,
    sampler=None,
    edit_people="consent",
):
    """Return the app's MediaReview; without its classifier files every check refuses."""
    source = os.environ if environ is None else environ
    if classifier is None:
        from src.infrastructure.media_safety_classifier import MediaSafetyClassifier

        classifier = MediaSafetyClassifier(environ=source)
    _, reason = classifier.readiness()
    LOGGER.info("media_safety classifier=%s", reason)
    return MediaReview(classifier, vision, sampler=sampler, edit_people=edit_people)
