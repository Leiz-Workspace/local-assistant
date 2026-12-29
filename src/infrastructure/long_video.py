"""Film a silent clip of 6 to 30 seconds as several shots of one place (ADR-227 §17).

The video model films at most five seconds at a time, so a longer clip is put together. While
CORE is up:

1. CORE turns the owner's words into one place, one subject and the shots
   (apps/harness/shot_writer.py);
2. the image model draws the first picture and edits it into the opening picture of every other
   shot, so place, light and style stay the same. A clip of a place alone is cut out of one larger
   picture instead: an edit that moves the camera draws another shore under another sun.

Then, behind the owner's approval card, the host broker films all shots in one run of the video
worker while CORE is paused, and the frames become one MP4.

A clip of one shot, or one that starts from the owner's picture, goes to WanVideoBackend
untouched. Logs carry counts only.
"""

import asyncio
import io
import json
import logging
from dataclasses import dataclass, field, replace

from src.application.ports.media_generation import (
    VIDEO_MAX_SECONDS,
    VIDEO_SHOT_SECONDS,
    GenerationRequest,
    MediaInput,
    shot_count,
)
from src.infrastructure import video_generation as video
from src.infrastructure.media_mux import MAX_REVIEW_FRAMES, review_places

LOGGER = logging.getLogger(__name__)
# The approved worker time: loading the models, then each shot. The slowest five-second clip took
# 293 s with the models loaded once (VID-001), so every shot has room to spare.
WORKER_BASE_SECONDS = 300
WORKER_SHOT_SECONDS = 200
WIDE_PROMPT = "Wide shot: {picture}. {subject}. {setting}. One single photo, no text."
VIEW_PROMPT = (
    "Show the same place as in the first image from another camera position. {view}: {picture}. "
    "Keep the same {subject}, and the same place, weather, light, colours and picture style as "
    "in the first image. One single photo, no text."
)
# The image model keeps the framing of the first picture unless it is told how much to move:
# two shots that look alike join as a jump.
VIEW_WORDS = {
    "medium shot": (
        "medium shot, the camera much closer than in the first image, the main subject is large "
        "and fills half of the frame"
    ),
    "close-up": "close-up, the camera very close",
}
# What every shot of a place shows of its one picture: how much of it, and where that part lies between
# the left and right and the top and bottom edge. No two neighbours look alike, and the last shot
# steps back.
WHOLE = (1.0, 0.5, 0.5)
PARTS = (
    (0.7, 0.1, 0.55),
    (0.55, 0.5, 0.55),
    (0.7, 0.9, 0.55),
    (0.6, 0.25, 0.55),
)
LAST_PART = (0.9, 0.5, 0.5)
# A place is drawn with the longest side the image model may draw, so that its parts stay sharp.
LONGEST_SIDE, SIDE_STEP = 1024, 64
FILM_PROMPT = (
    "{motion}. {subject}. {setting}. Smooth natural motion, steady camera, no cuts."
)


def worker_seconds(shots):
    """Return the wall time the owner approves for a clip of this many shots."""
    return WORKER_BASE_SECONDS + WORKER_SHOT_SECONDS * shots


def split_seconds(seconds):
    """Return the whole seconds of every shot, as even as possible and the longer ones first."""
    count = shot_count(seconds)
    each, longer = divmod(seconds, count)
    return tuple(each + (index < longer) for index in range(count))


def large_size(width, height):
    """Return the largest picture size of nearly the same shape."""
    scale = LONGEST_SIDE / max(width, height)
    return tuple(
        round(side * scale / SIDE_STEP) * SIDE_STEP for side in (width, height)
    )


def cuts(total):
    """Return the parts of the picture that ``total`` shots show, in their order."""
    if total == 2:
        # Stepping back at once would show nearly the same picture again.
        return WHOLE, PARTS[1]
    return WHOLE, *PARTS[: total - 2], LAST_PART


def parts_of(picture, total, width, height):
    """Return the opening pictures of ``total`` shots of a place, all cut out of one picture."""
    from PIL import Image

    pictures = []
    with Image.open(io.BytesIO(picture), formats=["PNG"]) as opened:
        whole = opened.convert("RGB")
    fit = min(whole.width / width, whole.height / height)
    for share, across, down in cuts(total):
        wide, high = width * fit * share, height * fit * share
        left, top = (whole.width - wide) * across, (whole.height - high) * down
        part = whole.resize(
            (width, height),
            Image.Resampling.LANCZOS,
            box=(left, top, left + wide, top + high),
        )
        content = io.BytesIO()
        part.save(content, "PNG")
        pictures.append(content.getvalue())
    return tuple(pictures)


@dataclass(frozen=True)
class LongPlan(video.VideoPlan):
    """A clip of several shots: their frame counts, what they show and their opening pictures."""

    shots: tuple = ()
    # {"setting", "subject", "place_only", "shots": [{"view", "picture", "motion"}]} in English.
    scene: dict = field(default_factory=dict, repr=False)
    pictures: tuple = field(default=(), repr=False)

    @property
    def place_only(self):
        """Whether the clip shows a place, nature or the weather, and nobody who acts."""
        return self.scene.get("place_only", False)

    @property
    def worker_seconds(self):
        """Return the wall time the owner approves for the worker."""
        return worker_seconds(len(self.shots))

    @property
    def note(self):
        """Return the sentence the approval card ends with."""
        return (
            f"Video dài {self.request.seconds} giây, gồm {len(self.shots)} cảnh quay nối nhau; "
            "góc máy đổi sau mỗi cảnh."
        )

    @property
    def review_frames(self):
        """Return the frames the safety review looks at: of every shot, those of a short clip."""
        places, start = [], 0
        for frames in self.shots:
            places += [
                start + place for place in review_places(frames, MAX_REVIEW_FRAMES)
            ]
            start += frames
        return places

    def words(self, index):
        """Return the texts that fill the prompts of one shot, without their full stops."""
        texts = dict(
            self.scene["shots"][index],
            setting=self.scene["setting"],
            subject=self.scene["subject"],
        )
        return {name: text.rstrip(".") for name, text in texts.items()}


class LongVideoBackend:
    """Choose by length: WanVideoBackend for one shot, several joined shots for more."""

    kinds = video.WanVideoBackend.kinds
    prompt_language = video.WanVideoBackend.prompt_language
    prompt_words = video.WanVideoBackend.prompt_words
    exclusive_kind = video.WanVideoBackend.exclusive_kind
    exclusive_seconds = video.WanVideoBackend.exclusive_seconds
    failure_code = staticmethod(video.WanVideoBackend.failure_code)

    def __init__(self, film, image_backend, writer):
        """Bind the video backend, an image backend that can edit, and the shot writer."""
        self.film, self.image_backend, self.writer = film, image_backend, writer

    def timeout_seconds(self, kind="video"):
        """Return the whole-job bound of a clip."""
        return self.film.timeout_seconds(kind)

    async def generate(self, request, *, inputs=(), progress=None):
        """Film one shot without the host broker; more seconds than that are refused there."""
        return await self.film.generate(request, inputs=inputs, progress=progress)

    async def exclusive_plan(self, request, inputs, job_root):
        """Plan a job for the host broker; every refusal known before drawing leaves here."""
        if request.seconds <= VIDEO_SHOT_SECONDS or inputs:
            return await self.film.exclusive_plan(request, inputs, job_root)
        # Everything but the length is checked as for a clip of one shot.
        single = await self.film.exclusive_plan(
            request.model_copy(update={"seconds": VIDEO_SHOT_SECONDS}), (), job_root
        )
        shots = tuple(
            video.frame_count(seconds, request.fps)
            for seconds in split_seconds(request.seconds)
        )
        plan = LongPlan(
            **vars(single)
            | dict(
                request=request,
                frames=sum(shots),
                # Every picture and shot adds to it, and a seed has 32 bits.
                seed=single.seed % 2**31,
                shots=shots,
            )
        )
        self.film.check_disk(job_root, plan.frames_bytes)
        self.film.check_work_root(plan.frames_bytes)
        plan = replace(plan, scene=await self.writer(request.prompt, len(shots)))
        # A request the host would refuse is refused before anything is drawn.
        self.body(plan)
        LOGGER.info("long_video_planned shots=%d frames=%d", len(shots), plan.frames)
        return plan

    async def with_first_frame(self, plan, progress=None):
        """Return the plan with the opening picture of every shot.

        They are edits of the first one, or parts of one larger picture of a place alone.
        """
        if not isinstance(plan, LongPlan):
            return await self.film.with_first_frame(plan, progress)
        width, height = plan.config.first_frame_size(
            plan.request.width, plan.request.height
        )
        shots, place_only = len(plan.shots), plan.place_only
        total = 1 if place_only else shots
        size = large_size(width, height) if place_only else (width, height)
        self.film.report(progress, "first_frame", 1, total)
        first, model = await video.draw_picture(
            self.image_backend,
            GenerationRequest(
                kind="image",
                prompt=WIDE_PROMPT.format(**plan.words(0)),
                width=size[0],
                height=size[1],
                seed=plan.seed,
            ),
        )
        if place_only:
            pictures = await asyncio.to_thread(parts_of, first, shots, width, height)
            return replace(
                plan, picture=pictures[0], pictures=pictures, image_model=model
            )
        reference = video.picture_reference(first)
        pictures = [first]
        for index in range(1, total):
            self.film.report(progress, "first_frame", index + 1, total)
            words = plan.words(index)
            view = VIEW_WORDS.get(words["view"], words["view"]).capitalize()
            prompt = VIEW_PROMPT.format(**words | {"view": view})
            picture, _ = await video.draw_picture(
                self.image_backend,
                GenerationRequest(
                    kind="image_edit",
                    prompt=prompt,
                    width=width,
                    height=height,
                    seed=plan.seed + index,
                    inputs=[
                        MediaInput(artifact_id=reference.artifact_id, role="reference")
                    ],
                    # The host's own drawing, not a picture of the owner.
                    consent=True,
                ),
                (reference,),
            )
            pictures.append(picture)
        return replace(plan, picture=first, pictures=tuple(pictures), image_model=model)

    def body(self, plan):
        """Return the exact worker request of a clip of several shots."""
        rows = [
            dict(
                prompt=FILM_PROMPT.format(**plan.words(index)),
                frames=frames,
                seed=plan.seed + 100 + index,
            )
            for index, frames in enumerate(plan.shots)
        ]
        return self.film.shots_body(
            plan.config, plan.request.width, plan.request.height, rows
        )

    def write_inputs(self, plan, job_dir):
        """Write each shot's first frame and the worker request into the private job directory."""
        if not isinstance(plan, LongPlan):
            return self.film.write_inputs(plan, job_dir)
        for index, picture in enumerate(plan.pictures):
            video.write_private(job_dir / video.JOB_SHOT_FRAME.format(index), picture)
        video.write_private(
            job_dir / video.JOB_REQUEST,
            json.dumps(self.body(plan), ensure_ascii=False).encode("utf-8"),
        )

    async def finish(self, plan, job_dir, progress=None):
        """Build the MP4 from the job directory of a worker that exited with success."""
        if not isinstance(plan, LongPlan):
            return await self.film.finish(plan, job_dir, progress)
        receipt = video.parse_receipt(
            video.read_receipt(job_dir / video.JOB_RECEIPT), 0, self.body(plan), "cuda"
        )
        media = await self.film.package(
            plan, receipt, job_dir / video.JOB_FRAMES, progress
        )
        # For the safety review only; it is never part of the published details.
        return replace(
            media, details=media.details | {"review_frames": plan.review_frames}
        )

    def offer(self):
        """Return what a request may ask for: a clip of one shot, and ``long`` for several."""
        longest = dict(
            seconds=VIDEO_MAX_SECONDS,
            worker_seconds=worker_seconds(shot_count(VIDEO_MAX_SECONDS)),
        )
        return self.film.offer() | {"long": longest}
