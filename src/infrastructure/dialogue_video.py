"""Make one spoken clip: CORE's script, preset voices, drawn people, filmed shots, subtitles (ADR-235).

The video model makes silent pictures only, so the clip is put together from parts the host
already has. While CORE is up:

1. CORE writes the script (apps/harness/dialogue_writer.py);
2. the reading model reads every line with its own preset voice (dialogue_voices.py), a second
   one may say it again with feeling in that voice (expressive_voices.py), and the measured
   lengths fix the length of every shot;
3. the image model draws one picture of everyone, then edits it into a close picture of each
   person, so faces, clothes and room stay the same.

Background music, when asked for, is made after the pictures (apps/harness/clip_music.py).

Then, behind the owner's approval card, the host broker films all shots in one run of the video
worker while CORE is paused. Back in the app the sound track, the subtitles and the frames become
one MP4, with the music under the voices. With the Wan2.2 film the mouths move but do not follow the
words; the talking film (talking_film.py, ADR-245) hears the sound of the clip and moves them with it.

The class offers GenerationJobs what WanVideoBackend offers for a silent clip. Logs carry counts,
codes and seconds only.
"""

import asyncio
import json
import logging
import os
import secrets
import struct
import zlib
from dataclasses import dataclass, field, replace

from src.application.ports.media_generation import (
    GeneratedMedia,
    GenerationError,
    GenerationRequest,
    MediaInput,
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
# Head and shoulders, and no gesture: asked for a movement in a still picture, the image model draws
# two moments of it at once, which is one arm too many (ADR-235 §3.2).
CLOSE_PROMPT = (
    "Head and shoulders portrait of one person of the first image, {look}, alone in the frame, the "
    "room behind softly blurred. The face is large and sharp, the arms hang relaxed below the "
    "picture. Mouth slightly open, natural expression, looking slightly off camera. Same face, "
    "hair, clothes, place and light as in the first image. No text."
)
SOLO_PROMPT = (
    "Reframe the first image as a head and shoulders portrait of the same person, the place behind "
    "softly blurred. The face is large and sharp, the arms hang relaxed below the picture. Mouth "
    "slightly open, natural expression. Same face, hair, clothes, place and light. No text."
)
LONGER_NOTE = "Clip này dài hơn mức quay được khẩu hình khớp lời, nên miệng nhân vật chỉ cử động chung chung."
# What the talking film is told. How far the lips move is set by the strength of the sound in its
# config, hardly by these words (ADR-245 §4).
HEARD_PROMPT = (
    "{look} chats quietly with someone beside the camera. {action} Subtle, natural mouth "
    "movements, the lips open only slightly. Static camera, natural motion."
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


def worker_seconds(config, frames):
    """Return the time this many frames may take; a model that names its own cost uses that."""
    base = config.envelope.get("base_seconds", WORKER_BASE_SECONDS)
    return base + round(
        config.envelope.get("frame_seconds", WORKER_FRAME_SECONDS) * frames
    )


def clip_limits(config):
    """Return (longest shot, longest clip) of the video model in frames."""
    envelope = config.envelope
    if "shot_frames" in envelope:
        return envelope["shot_frames"], envelope["max_frames"]
    longest = video.frame_count(envelope["max_seconds"], envelope["fps"])
    return longest, video.MAX_SHOT_FRAMES_TOTAL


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
    # The backend that films it, and its pinned model.
    film: object = field(repr=False)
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
    # One sentence for the approval card, when the owner should know something first.
    note: str = ""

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
        return worker_seconds(self.config, self.frames)

    def track(self):
        """Return the voices of the whole clip as s16 mono samples, exactly as long as its frames."""
        fps = self.config.envelope["fps"]
        try:
            return sound_track(
                self.parts, line_starts(self.shots, fps), self.frames, fps
            )
        except ValueError:
            raise GenerationError("video_output_invalid") from None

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
        longer=None,
        environ=None,
        randbelow=secrets.randbelow,
    ):
        """Bind the video backend, the image backend, the script writer and the voices.

        ``longer`` films the clips that are too long for ``film``.
        """
        self.film, self.longer, self.image_backend = film, longer, image_backend
        self.writer, self.voices = writer, voices
        self.environ = os.environ if environ is None else environ
        self.randbelow = randbelow

    @property
    def exclusive_seconds(self):
        """Return the longest approved worker time, for the page's estimate."""
        longest = [WORKER_BASE_SECONDS]
        for film in filter(None, (self.film, self.longer)):
            try:
                config = film.config()
            except video.ConfigError:
                # /status names the reason; the estimate must not break it.
                continue
            longest.append(worker_seconds(config, clip_limits(config)[1]))
        return max(longest)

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
        script = await self.writer(request.prompt)
        parts = await self.voices(
            [
                (
                    script.people[line.speaker].voice,
                    script.people[line.speaker].speed,
                    line.text,
                    line.delivery,
                )
                for line in script.lines
            ]
        )
        film, config, parts, shots = self.fitting(request, script, parts)
        dirs = await asyncio.to_thread(film.find_files, config)
        command = film.uv()
        if dirs is None or not command:
            raise GenerationError("video_unavailable")
        plan = DialoguePlan(
            request=request,
            film=film,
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
            note="" if film is self.film else LONGER_NOTE,
        )
        film.check_disk(job_root, plan.frames_bytes)
        film.check_work_root(plan.frames_bytes)
        LOGGER.info(
            "dialogue_video_planned model=%s people=%d lines=%d shots=%d frames=%d",
            config.model_id,
            len(script.people),
            len(script.lines),
            len(shots),
            plan.frames,
        )
        return plan

    def fitting(self, request, script, parts):
        """Return the first (film, config, voices, shots) that holds the whole talk, or refuse.

        The plain reading, which is often shorter, comes before the longer film: lips that follow
        the words are worth more than the feeling in the voice.
        """
        speakers = [line.speaker for line in script.lines]
        readings = [found for found in (parts, getattr(parts, "plain", None)) if found]
        for film in filter(None, (self.film, self.longer)):
            try:
                config = film.config()
            except video.ConfigError:
                continue
            if (request.width, request.height) not in config.sizes():
                continue
            longest, most = clip_limits(config)
            for found in readings:
                shots = plan_shots(
                    speakers,
                    [len(part) / 2 / SAMPLE_RATE for part in found],
                    config.envelope["fps"],
                    longest,
                )
                frames = sum(shot.frames for shot in shots)
                if len(shots) <= video.MAX_SHOTS and frames <= most:
                    return film, config, found, shots
        raise GenerationError("dialogue_too_long")

    async def draw(self, request, inputs=()):
        """Draw or edit one picture; return (PNG bytes, model id) or a finite failure."""
        return await video.draw_picture(self.image_backend, request, inputs)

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
        reference = video.picture_reference(wide)
        pictures = [wide]
        for index, person in enumerate(script.people):
            self.film.report(progress, "first_frame", index + 1, total)
            close, _ = await self.draw(
                GenerationRequest(
                    kind="image_edit",
                    prompt=(SOLO_PROMPT if solo else CLOSE_PROMPT).format(
                        look=person.look.rstrip(".")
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
        hears = getattr(plan.film, "hears", False)
        line = None
        for index, shot in enumerate(plan.shots):
            if shot.line is not None:
                line = script.lines[shot.line]
            if shot.person is None:
                motion = SOLO_MOTION if solo else WIDE_MOTION
                prompt = motion.format(setting=script.setting)
            else:
                prompt = (HEARD_PROMPT if hears else TALK_PROMPT).format(
                    look=script.people[shot.person].look.rstrip("."),
                    action=line.action.rstrip(".") + ".",
                )
            row = dict(prompt=prompt, frames=shot.frames, seed=plan.seed + 100 + index)
            if hears:
                # Only the person in the picture may move their lips.
                row["speaking"] = shot.person is not None
            rows.append(row)
        return plan.film.shots_body(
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
        if getattr(plan.film, "hears", False):
            video.write_private(
                job_dir / video.JOB_VOICES, pcm16_wav(plan.track(), SAMPLE_RATE)
            )

    async def finish(self, plan, job_dir, progress=None):
        """Put frames, voices and subtitles together into the MP4."""
        receipt = plan.film.check_receipt(job_dir / video.JOB_RECEIPT, self.body(plan))
        frames_path = job_dir / video.JOB_FRAMES
        if not video.frames_ready(frames_path, plan.frames_bytes):
            raise GenerationError("video_output_invalid")
        request, fps = plan.request, plan.config.envelope["fps"]
        if plan.film.label:
            await plan.film.label_frames(
                frames_path, request.width, request.height, plan.frames
            )
        self.film.report(progress, "muxing")
        starts = line_starts(plan.shots, fps)
        video.write_private(job_dir / SOUND_NAME, pcm16_wav(plan.track(), SAMPLE_RATE))
        text = subtitles(
            plan.script, starts, plan.lengths, request.width, request.height
        )
        video.write_private(job_dir / SUBTITLE_NAME, text.encode("utf-8"))
        content, muxed = await plan.film.encode(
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
            ai_label=bool(plan.film.label),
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


def create_dialogue_backend(
    film, image_backend, writer, voices, environ=None, longer=None
):
    """Return (backend or None, readiness); with the flag off only the flag is read."""
    backend = DialogueVideoBackend(
        film, image_backend, writer, voices, longer=longer, environ=environ
    )
    if film is None and flag_enabled(backend.environ):
        readiness = video.VideoReadiness(False, "video_unavailable")
    else:
        readiness = backend.readiness()
    LOGGER.info(
        "dialogue_video_readiness ready=%s reason=%s", readiness.ready, readiness.reason
    )
    return (backend if readiness.ready else None), readiness
