"""Make one spoken clip: CORE's script, preset voices, drawn people, filmed shots, subtitles (ADR-235).

The Wan2.2 model makes silent pictures only, so the clip is put together from parts the host
already has. While CORE is up:

1. CORE writes the script (apps/harness/dialogue_writer.py);
2. the reading model reads every line with its own preset voice (dialogue_voices.py), and the
   measured lengths fix the length of every shot;
3. the image model draws one picture of everyone, then edits it into a close picture of each
   person, so faces, clothes and room stay the same.

Background music, when asked for, is made after the pictures (apps/harness/clip_music.py).

Then, behind the owner's approval card, the host broker films all shots in one run of the video
worker while CORE is paused. Back in the app the sound track, the subtitles and the frames become
one MP4, with the music under the voices. The mouths move but do not follow the words: lip sync was dropped (ADR-227 §16).

The class offers GenerationJobs what WanVideoBackend offers for a silent clip. Logs carry counts,
codes and seconds only.
"""

import asyncio
import hashlib
import json
import logging
import os
import secrets
import struct
import zlib
from dataclasses import dataclass, field, replace
from uuid import uuid4

from src.application.ports.media_generation import (
    GeneratedMedia,
    GenerationError,
    GenerationRequest,
    MediaInput,
    ResolvedInput,
)
from src.application.services.dialogue_script import (
    line_starts,
    plan_shots,
    sound_track,
    subtitles,
    SAMPLE_RATE,
)
from src.application.services.media_audio import pcm16_wav
from src.infrastructure import video_generation as video

LOGGER = logging.getLogger(__name__)
FLAG = "ASSISTANT_DIALOGUE_VIDEO_ENABLED"
READINESS_REASONS = (
    "dialogue_video_disabled",
    "dialogue_pictures_unavailable",
    "dialogue_voice_unavailable",
)
CODES = frozenset(
    {
        "dialogue_script_failed",
        "dialogue_too_long",
        "dialogue_too_many_lines",
        "dialogue_line_too_long",
        "dialogue_voice_unavailable",
        "dialogue_voice_busy",
        "dialogue_voice_failed",
        "dialogue_voice_invalid",
        "dialogue_voice_timeout",
    }
)
MODEL_ID = "aevra-dialogue-v1"
SOUND_NAME, SUBTITLE_NAME = "sound.wav", "lines.ass"
# The approved worker time: loading the models, then the measured cost of each frame (ADR-235 §6).
WORKER_BASE_SECONDS = 420
WORKER_FRAME_SECONDS = 1.6
WIDE_PROMPT = (
    "{setting} Exactly {count} in the picture and nobody else, facing each other and talking: "
    "{looks}. Wide shot, every face clearly visible, no text."
)
CLOSE_PROMPT = (
    "Zoom in on one person of the first image: {look}. Medium close-up with only this one person "
    "in the frame, nobody beside or behind. {action} Speaking to someone outside the frame, "
    "natural expression, looking slightly off camera. Keep the same face, hair, clothes, place "
    "and light as in the first image. No text."
)
SOLO_PROMPT = (
    "Reframe the first image as a medium close-up of the same person. {action} Speaking, natural "
    "expression. Keep the same face, hair, clothes, place and light. No text."
)
TALK_PROMPT = (
    "{look} is speaking, lips moving naturally with the words. {action} "
    "Static camera, natural motion."
)
WIDE_MOTION = (
    "{setting} Everyone stays in place and listens calmly, only turning the head a little to "
    "look at each other, hands resting, faces uncovered. Static camera, natural motion."
)
SOLO_MOTION = (
    "{setting} The person stays in place and looks around calmly, hands resting, face "
    "uncovered. Static camera, natural motion."
)


def flag_enabled(environ):
    """Read the opt-in flag; only exactly "1" turns spoken clips on."""
    return environ.get(FLAG, "0") == "1"


def middle_frames(shots):
    """Return the frame in the middle of every shot, counted over the whole clip."""
    places, start = [], 0
    for shot in shots:
        places.append(start + shot.frames // 2)
        start += shot.frames
    return places


def png_picture(raw, width, height):
    """Return one RGB24 frame as a PNG without metadata."""
    if len(raw) != 3 * width * height:
        raise ValueError("frame")
    step = 3 * width
    # Filter type 0 in front of every row.
    rows = b"".join(b"\0" + raw[at : at + step] for at in range(0, len(raw), step))

    def chunk(kind, data):
        checksum = zlib.crc32(kind + data)
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows, 1))
        + chunk(b"IEND", b"")
    )


def clean_frames(path, places, width, height):
    """Return these frames of the filmed clip as PNG files, before anything is written on them."""
    size, found = 3 * width * height, []
    with open(path, "rb") as stream:
        for place in places:
            stream.seek(place * size)
            found.append(png_picture(stream.read(size), width, height))
    return tuple(found)


@dataclass(frozen=True)
class DialoguePlan:
    """One spoken clip on its way: the script, its sound, its shots and, once drawn, its pictures."""

    request: GenerationRequest = field(repr=False)
    config: object = field(repr=False)
    dirs: dict = field(repr=False)
    command: str
    script: object = field(repr=False)
    parts: tuple = field(repr=False)
    shots: tuple
    seed: int
    # The wide picture first, then one per person; empty until drawn.
    pictures: tuple = field(default=(), repr=False)
    image_model: str | None = None
    # A WAV as long as the clip, when background music was asked for and could be made.
    music: bytes | None = field(default=None, repr=False)

    @property
    def seconds(self):
        """Return the length of the clip."""
        return self.frames / self.config.envelope["fps"]

    @property
    def picture(self):
        """Return the opening picture, or None until the pictures are drawn."""
        return self.pictures[0] if self.pictures else None

    @property
    def lengths(self):
        """Return the seconds of every spoken line."""
        return [len(part) / 2 / SAMPLE_RATE for part in self.parts]

    @property
    def frames(self):
        """Return the frame count of the whole clip."""
        return sum(shot.frames for shot in self.shots)

    @property
    def frames_bytes(self):
        """Return the exact size of the worker's rgb24 frame file."""
        return self.request.width * self.request.height * 3 * self.frames

    @property
    def worker_seconds(self):
        """Return the wall time the owner approves for the worker."""
        return WORKER_BASE_SECONDS + round(WORKER_FRAME_SECONDS * self.frames)

    def shown(self):
        """Return the script the page shows before and after the clip is made."""
        return self.script.shown()


class DialogueVideoBackend:
    """Turn a request for a conversation into one MP4 with voices and subtitles."""

    kinds = ("dialogue",)
    # The script writer reads the user's own language; the request is screened, never rewritten.
    prompt_language = "any"
    exclusive_kind = "video"
    model_id = MODEL_ID

    def __init__(
        self,
        film,
        image_backend,
        writer,
        voices,
        *,
        environ=None,
        randbelow=secrets.randbelow,
    ):
        """Bind the video backend, the image backend, the script writer and the voices."""
        self.film, self.image_backend = film, image_backend
        self.writer, self.voices = writer, voices
        self.environ = os.environ if environ is None else environ
        self.randbelow = randbelow

    @property
    def exclusive_seconds(self):
        """Return the longest approved worker time, for the page's estimate."""
        return WORKER_BASE_SECONDS + round(
            WORKER_FRAME_SECONDS * video.MAX_SHOT_FRAMES_TOTAL
        )

    def timeout_seconds(self, kind="dialogue"):
        """Return the whole-job bound of a clip."""
        return self.film.timeout_seconds()

    def readiness(self):
        """Report the first unmet prerequisite as a finite reason, or "configured"."""
        if not flag_enabled(self.environ):
            return video.VideoReadiness(False, "dialogue_video_disabled")
        if "image_edit" not in getattr(self.image_backend, "kinds", ()):
            return video.VideoReadiness(False, "dialogue_pictures_unavailable")
        if self.voices is None or self.writer is None:
            return video.VideoReadiness(False, "dialogue_voice_unavailable")
        return self.film.readiness()

    async def exclusive_plan(self, request, inputs, job_root):
        """Write the script, read it aloud and fix the shots; draw nothing yet."""
        readiness = await asyncio.to_thread(self.readiness)
        if not readiness.ready:
            LOGGER.warning("dialogue_video_refused reason=%s", readiness.reason)
            raise GenerationError("video_unavailable")
        config = self.film.config()
        if (
            request.kind != "dialogue"
            or inputs
            or (request.width, request.height) not in config.sizes()
            or config.first_frame_size(request.width, request.height) is None
        ):
            raise GenerationError("video_request_invalid")
        dirs = await asyncio.to_thread(self.film.find_files, config)
        command = self.film.uv()
        if dirs is None or not command:
            raise GenerationError("video_unavailable")
        script = await self.writer(request.prompt)
        parts = await self.voices(
            [
                (
                    script.people[line.speaker].voice,
                    script.people[line.speaker].speed,
                    line.text,
                )
                for line in script.lines
            ]
        )
        envelope = config.envelope
        shots = plan_shots(
            [line.speaker for line in script.lines],
            [len(part) / 2 / SAMPLE_RATE for part in parts],
            envelope["fps"],
            video.frame_count(envelope["max_seconds"], envelope["fps"]),
        )
        plan = DialoguePlan(
            request=request,
            config=config,
            dirs=dirs,
            command=command,
            script=script,
            parts=tuple(parts),
            shots=shots,
            # Every picture and shot adds to it, and a seed has 32 bits.
            seed=self.randbelow(2**31)
            if request.seed is None
            else request.seed % 2**31,
        )
        if len(shots) > video.MAX_SHOTS or plan.frames > video.MAX_SHOT_FRAMES_TOTAL:
            raise GenerationError("dialogue_too_long")
        self.film.check_disk(job_root, plan.frames_bytes)
        self.film.check_work_root(plan.frames_bytes)
        LOGGER.info(
            "dialogue_video_planned people=%d lines=%d shots=%d frames=%d",
            len(script.people),
            len(script.lines),
            len(shots),
            plan.frames,
        )
        return plan

    async def draw(self, request, inputs=()):
        """Draw or edit one picture; return (PNG bytes, model id) or a finite failure."""
        try:
            if inputs:
                result = await self.image_backend.generate(request, inputs=inputs)
            else:
                result = await self.image_backend.generate(request)
        except GenerationError as error:
            LOGGER.warning("dialogue_picture_refused image_code=%s", error.code)
            raise GenerationError(
                "video_busy"
                if error.code == "image_busy"
                else "video_first_frame_failed"
            ) from None
        except asyncio.CancelledError:
            raise
        except Exception:
            raise GenerationError("video_first_frame_failed") from None
        if (
            type(result) is not GeneratedMedia
            or result.mime_type != "image/png"
            or not 1 <= len(result.content) <= video.MAX_FIRST_FRAME_BYTES
        ):
            raise GenerationError("video_first_frame_failed")
        return result.content, str(result.model_id)[:64]

    async def with_first_frame(self, plan, progress=None):
        """Return the plan with its pictures: everyone together, then each person close."""
        if plan.pictures:
            return plan
        request, script = plan.request, plan.script
        width, height = plan.config.first_frame_size(request.width, request.height)
        total = 1 + len(script.people)
        self.film.report(progress, "first_frame", 0, total)
        looks = "; ".join(
            f"({index}) {person.look.rstrip('.')}"
            for index, person in enumerate(script.people, 1)
        )
        solo = len(script.people) == 1
        wide, model = await self.draw(
            GenerationRequest(
                kind="image",
                prompt=WIDE_PROMPT.format(
                    setting=script.setting,
                    count="one person" if solo else f"{len(script.people)} people",
                    looks=looks,
                ),
                width=width,
                height=height,
                seed=plan.seed,
            )
        )
        reference = ResolvedInput(
            "reference",
            str(uuid4()),
            "image/png",
            hashlib.sha256(wide).hexdigest(),
            wide,
        )
        pictures = [wide]
        for index, person in enumerate(script.people):
            self.film.report(progress, "first_frame", index + 1, total)
            close, _ = await self.draw(
                GenerationRequest(
                    kind="image_edit",
                    prompt=(SOLO_PROMPT if solo else CLOSE_PROMPT).format(
                        look=person.look.rstrip("."),
                        # The picture is of their first line; the film moves on from there.
                        action=next(
                            line.action.rstrip(".") + "."
                            for line in script.lines
                            if line.speaker == index
                        ),
                    ),
                    width=width,
                    height=height,
                    seed=plan.seed + 1 + index,
                    inputs=[
                        MediaInput(artifact_id=reference.artifact_id, role="reference")
                    ],
                    consent=True,
                ),
                (reference,),
            )
            pictures.append(close)
        return replace(plan, pictures=tuple(pictures), image_model=model)

    def body(self, plan):
        """Return the exact worker request of a plan."""
        script, rows = plan.script, []
        solo = len(script.people) == 1
        line = None
        for index, shot in enumerate(plan.shots):
            if shot.line is not None:
                line = script.lines[shot.line]
            if shot.person is None:
                motion = SOLO_MOTION if solo else WIDE_MOTION
                prompt = motion.format(setting=script.setting)
            else:
                prompt = TALK_PROMPT.format(
                    look=script.people[shot.person].look.rstrip("."),
                    action=line.action.rstrip(".") + ".",
                )
            rows.append(
                dict(prompt=prompt, frames=shot.frames, seed=plan.seed + 100 + index)
            )
        return self.film.shots_body(
            plan.config, plan.request.width, plan.request.height, rows
        )

    def write_inputs(self, plan, job_dir):
        """Write each shot's first frame and the worker request into the private job directory."""
        for index, shot in enumerate(plan.shots):
            place = 0 if shot.person is None else 1 + shot.person
            video.write_private(
                job_dir / video.JOB_SHOT_FRAME.format(index), plan.pictures[place]
            )
        video.write_private(
            job_dir / video.JOB_REQUEST,
            json.dumps(self.body(plan), ensure_ascii=False).encode("utf-8"),
        )

    async def finish(self, plan, job_dir, progress=None):
        """Put frames, voices and subtitles together into the MP4."""
        receipt = video.parse_receipt(
            video.read_receipt(job_dir / video.JOB_RECEIPT), 0, self.body(plan), "cuda"
        )
        frames_path = job_dir / video.JOB_FRAMES
        if not video.frames_ready(frames_path, plan.frames_bytes):
            raise GenerationError("video_output_invalid")
        request, fps = plan.request, plan.config.envelope["fps"]
        if self.film.label:
            await self.film.label_frames(
                frames_path, request.width, request.height, plan.frames
            )
        self.film.report(progress, "muxing")
        starts = line_starts(plan.shots, fps)
        try:
            track = sound_track(plan.parts, starts, plan.frames, fps)
        except ValueError:
            raise GenerationError("video_output_invalid") from None
        video.write_private(job_dir / SOUND_NAME, pcm16_wav(track, SAMPLE_RATE))
        text = subtitles(
            plan.script, starts, plan.lengths, request.width, request.height
        )
        video.write_private(job_dir / SUBTITLE_NAME, text.encode("utf-8"))
        content, muxed = await self.film.encode(
            frames_path,
            request.model_copy(update={"fps": fps}),
            plan.config,
            plan.frames,
            audio=job_dir / SOUND_NAME,
            subtitles=job_dir / SUBTITLE_NAME,
            music=plan.music,
        )
        places = middle_frames(plan.shots)
        try:
            clean = await asyncio.to_thread(
                clean_frames, frames_path, places, request.width, request.height
            )
        except (OSError, ValueError):
            raise GenerationError("video_output_invalid") from None
        details = dict(
            width=request.width,
            height=request.height,
            frames=plan.frames,
            fps=fps,
            duration_seconds=round(plan.frames / fps, 4),
            shots=len(plan.shots),
            lines=len(plan.script.lines),
            people=len(plan.script.people),
            seed=plan.seed,
            device="cuda",
            seconds=round(float(receipt["seconds"]), 3),
            ai_label=bool(self.film.label),
            peak_cuda_reserved_mib=receipt["peak_cuda_reserved_mib"],
            peak_rss_mib=receipt["peak_rss_mib"],
            mp4_bytes=int(muxed.get("bytes", len(content))),
            # For the safety review only: neither is ever part of the published details.
            review_frames=places,
            clean_frames=clean,
        )
        return GeneratedMedia(
            content, "video/mp4", MODEL_ID, plan.config.revision, details=details
        )

    failure_code = staticmethod(video.WanVideoBackend.failure_code)

    async def generate(self, request, *, inputs=(), progress=None):
        """A spoken clip runs only as an approved exclusive job."""
        raise GenerationError("video_exclusive_required")

    def offer(self):
        """Return the sizes and the frame rate a request may ask for."""
        offer = self.film.offer()
        return dict(sizes=offer["sizes"], fps=offer["fps"])


def create_dialogue_backend(film, image_backend, writer, voices, environ=None):
    """Return (backend or None, readiness); with the flag off only the flag is read."""
    backend = DialogueVideoBackend(film, image_backend, writer, voices, environ=environ)
    if film is None and flag_enabled(backend.environ):
        readiness = video.VideoReadiness(False, "video_unavailable")
    else:
        readiness = backend.readiness()
    LOGGER.info(
        "dialogue_video_readiness ready=%s reason=%s", readiness.ready, readiness.reason
    )
    return (backend if readiness.ready else None), readiness
