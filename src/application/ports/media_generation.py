"""Define model-neutral bounded media requests and host-owned generation output contracts (port v2, ADR-227).

Kinds: ``image`` (text to image), ``image_edit`` (one to ten reference images plus text, and an
optional mask whose outside the host keeps from the first reference), ``video`` (text or first
frame to video), ``dialogue`` (a described conversation to a video with voices and subtitles,
ADR-235), ``lipsync`` (face plus speech to video) and ``speech`` (text to WAV). Inputs
are owner artifact ids that the host resolves and checks; a request never carries a path, a URL,
a model name or an executable option.
"""

import math
import re
from dataclasses import dataclass, field
from typing import Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

MIB = 1024 * 1024
KINDS = ("image", "image_edit", "video", "dialogue", "lipsync", "speech")
ROLES = ("reference", "first_frame", "face", "audio", "mask")
# Video sizes are multiples of 32 with the long side at most 1280 and the short side at most
# 720 (so 704 in practice). These presets are what the UI offers and what backends measure.
VIDEO_SIZE_PRESETS = ((832, 480), (480, 832), (1280, 704))
VIDEO_DEFAULT_SIZE = VIDEO_SIZE_PRESETS[0]
VIDEO_LONG_SIDE = 1280
VIDEO_SHORT_SIDE = 720
# The longest single shot of a silent clip, and the longest silent clip, which is joined from
# several shots (ADR-227 §17).
VIDEO_SHOT_SECONDS = 5
VIDEO_MAX_SECONDS = 30
VIDEO_MAX_FPS = 24
# The longest clip put together from several shots (ADR-235).
DIALOGUE_MAX_SECONDS = 75
PROMPT_CHARS = 6000
MUSIC_CHARS = 200
SPEECH_TEXT_CHARS = 1200
# Ten references plus one mask for an edit (FLUX 3 Image Klein takes up to ten references);
# every other kind keeps its own smaller count, checked per kind below.
MAX_INPUTS = 11
MAX_EDIT_REFERENCES = 10
# Every resolved input of one job together, read into memory once.
MAX_INPUT_TOTAL_BYTES = 64 * MIB
# Progress phases a backend may report; anything else is ignored.
PROGRESS_PHASES = frozenset(
    {
        "first_frame",
        "music",
        "effects",
        "loading",
        "encoding_prompt",
        "denoising",
        "decoding",
        "synthesizing",
        "muxing",
        "checking",
    }
)
MAX_PROGRESS_STEPS = 100_000


@dataclass(frozen=True)
class KindLimits:
    """Hold the host's fixed bounds for one generation kind."""

    mime_type: str
    suffix: str
    max_bytes: int
    # Whole-job bound the job manager applies, whatever the backend declares.
    max_job_seconds: int
    # Longest media a job of this kind may return; None for still images.
    max_media_seconds: float | None
    # Kept in the artifact store (True) or held in process memory (False, the v1 behaviour).
    persist: bool
    tool: str
    name_prefix: str


KIND_LIMITS = {
    "image": KindLimits(
        "image/png", "png", 8 * MIB, 930, None, False, "image.generate", "anh"
    ),
    # Edits are kept in the artifact store, so the result can be opened and edited again.
    "image_edit": KindLimits(
        "image/png", "png", 8 * MIB, 930, None, True, "image.edit", "anh-sua"
    ),
    "video": KindLimits(
        "video/mp4",
        "mp4",
        48 * MIB,
        2400,
        VIDEO_MAX_SECONDS,
        True,
        "video.generate",
        "video",
    ),
    # Kept under the same tool name, so the page plays it like any other clip.
    "dialogue": KindLimits(
        "video/mp4",
        "mp4",
        48 * MIB,
        2700,
        DIALOGUE_MAX_SECONDS,
        True,
        "video.generate",
        "hoi-thoai",
    ),
    "lipsync": KindLimits(
        "video/mp4", "mp4", 48 * MIB, 2400, 30, True, "lipsync.generate", "lipsync"
    ),
    "speech": KindLimits(
        "audio/wav", "wav", 16 * MIB, 300, 30, True, "speech.synthesize", "giong"
    ),
}

IMAGE_MEDIA = frozenset({"image/png", "image/jpeg", "image/webp"})
# Media types and byte caps of each input role, checked against the store manifest.
ROLE_MEDIA = {
    "reference": IMAGE_MEDIA,
    "first_frame": IMAGE_MEDIA,
    "face": IMAGE_MEDIA | {"video/mp4"},
    "audio": frozenset({"audio/wav"}),
    # A mask is a PNG: white (or any non-zero) pixels may change, black pixels are kept.
    "mask": frozenset({"image/png"}),
}
ROLE_MAX_BYTES = {
    "reference": 20 * MIB,
    "first_frame": 20 * MIB,
    "face": 32 * MIB,
    "audio": 16 * MIB,
    "mask": 20 * MIB,
}


def shot_count(seconds):
    """Return how many shots a silent clip of this many seconds is filmed in."""
    return math.ceil(seconds / VIDEO_SHOT_SECONDS)


def canonical_id(value):
    """Return the text when it is a canonical lower-case UUID, else raise."""
    if type(value) is not str or str(UUID(value)) != value:
        raise ValueError("artifact_id_not_canonical")
    return value


class MediaInput(BaseModel):
    """Name one owner artifact or kept upload by id and the part it plays; the host resolves it."""

    model_config = ConfigDict(extra="forbid", strict=True)
    artifact_id: str = Field(min_length=36, max_length=36)
    role: Literal["reference", "first_frame", "face", "audio", "mask"]

    @model_validator(mode="after")
    def validate_id(self):
        """Accept only canonical UUID text, never a name, a path or a URL."""
        canonical_id(self.artifact_id)
        return self


class GenerationRequest(BaseModel):
    """Validate media job intent without accepting model selection, paths, providers or executable options."""

    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["image", "image_edit", "video", "dialogue", "lipsync", "speech"]
    prompt: str | None = Field(default=None, min_length=1, max_length=PROMPT_CHARS)
    width: int | None = Field(default=None, ge=256, le=VIDEO_LONG_SIDE)
    height: int | None = Field(default=None, ge=256, le=VIDEO_LONG_SIDE)
    seed: int | None = Field(default=None, ge=0, le=4294967295)
    seconds: int | None = Field(default=None, ge=1, le=VIDEO_MAX_SECONDS)
    fps: int | None = Field(default=None, ge=1, le=VIDEO_MAX_FPS)
    inputs: list[MediaInput] = Field(default_factory=list, max_length=MAX_INPUTS)
    # Words to speak (speech, or lipsync without an audio input); never translated.
    speech_text: str | None = Field(
        default=None, min_length=1, max_length=SPEECH_TEXT_CHARS
    )
    # The owner's statement that they may use this face and voice (lipsync, image_edit, and
    # video with a first_frame input); the host refuses those requests without it.
    consent: bool = False
    # Background music under a clip (video and dialogue; ADR-235 §3): the kind the owner wants,
    # "" for one that suits the scene, None for no music. Kept out of the prompt, or the video
    # model would draw the instruments.
    music: str | None = Field(default=None, max_length=MUSIC_CHARS)
    # Background sounds of the place, such as waves or rain (ADR-241), said in the same way.
    effects: str | None = Field(default=None, max_length=MUSIC_CHARS)

    @model_validator(mode="after")
    def validate_kind(self):
        """Apply the per-kind envelope: sizes, duration, prompt, inputs and consent."""
        kind = self.kind
        if self.prompt is not None and not self.prompt.strip():
            raise ValueError("empty_prompt")
        if self.speech_text is not None and not self.speech_text.strip():
            raise ValueError("empty_speech_text")
        roles = [item.role for item in self.inputs]
        ids = [item.artifact_id for item in self.inputs]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate_input")
        if kind in ("image", "image_edit"):
            self.check_image(roles)
        elif kind == "video":
            self.check_video(roles)
        elif kind == "dialogue":
            self.check_dialogue(roles)
        elif kind == "lipsync":
            self.check_lipsync(roles)
        else:
            self.check_speech(roles)
        if self.consent and not (
            kind in ("lipsync", "image_edit") or (kind == "video" and roles)
        ):
            raise ValueError("unexpected_consent")
        for name in ("music", "effects"):
            if getattr(self, name) is not None and kind not in ("video", "dialogue"):
                raise ValueError(f"unexpected_{name}")
        return self

    def check_image(self, roles):
        """Image and edit keep the v1 envelope: 256..1024 in multiples of 64, no duration.

        An edit takes 1..10 references and at most one mask, listed last; each backend may take
        fewer references (FLUX.2 klein 4B: 4) and refuses more with edit_reference_required.
        """
        if self.prompt is None:
            raise ValueError("prompt_required")
        if self.seconds is not None or self.fps is not None:
            raise ValueError("unexpected_video_options")
        if self.speech_text is not None:
            raise ValueError("unexpected_speech_text")
        self.width = 512 if self.width is None else self.width
        self.height = 512 if self.height is None else self.height
        for side in (self.width, self.height):
            if side > 1024 or side % 64:
                raise ValueError("image_size_invalid")
        if self.kind == "image" and roles:
            raise ValueError("unexpected_inputs")
        if self.kind == "image_edit":
            references = roles.count("reference")
            masks = roles.count("mask")
            if (
                not 1 <= references <= MAX_EDIT_REFERENCES
                or masks > 1
                or references + masks != len(roles)
                or (masks and roles[-1] != "mask")
            ):
                raise ValueError("edit_reference_required")

    def check_video(self, roles):
        """Video: multiples of 32, long side <= 1280, short side <= 720, explicit seconds and fps.

        A clip that starts from the owner's picture is one shot, so it has the length of one.
        """
        if self.prompt is None:
            raise ValueError("prompt_required")
        if self.seconds is None or self.fps is None:
            raise ValueError("video_duration_required")
        if self.speech_text is not None:
            raise ValueError("unexpected_speech_text")
        self.check_video_size()
        if roles and roles != ["first_frame"]:
            raise ValueError("video_inputs_invalid")
        if roles and self.seconds > VIDEO_SHOT_SECONDS:
            raise ValueError("video_picture_too_long")

    def check_dialogue(self, roles):
        """Spoken clip: a description and a size; the script fixes the length and the people."""
        if self.prompt is None:
            raise ValueError("prompt_required")
        if self.seconds is not None or self.fps is not None:
            raise ValueError("unexpected_video_options")
        if self.speech_text is not None:
            raise ValueError("unexpected_speech_text")
        if roles:
            raise ValueError("unexpected_inputs")
        self.check_video_size()

    def check_video_size(self):
        """Fill the default size and keep the sides inside the video envelope."""
        if (self.width is None) != (self.height is None):
            raise ValueError("video_size_incomplete")
        if self.width is None:
            self.width, self.height = VIDEO_DEFAULT_SIZE
        if (
            self.width % 32
            or self.height % 32
            or max(self.width, self.height) > VIDEO_LONG_SIDE
            or min(self.width, self.height) > VIDEO_SHORT_SIDE
        ):
            raise ValueError("video_size_invalid")

    def check_lipsync(self, roles):
        """Lip sync: one face, one voice (an audio input or speech text), consent, no size or fps."""
        if any(
            value is not None
            for value in (self.width, self.height, self.seconds, self.fps)
        ):
            raise ValueError("unexpected_lipsync_options")
        if roles.count("face") != 1 or set(roles) - {"face", "audio"}:
            raise ValueError("lipsync_face_required")
        if (roles.count("audio") == 1) == (self.speech_text is not None) or (
            roles.count("audio") > 1
        ):
            raise ValueError("lipsync_voice_required")
        if not self.consent:
            raise ValueError("lipsync_consent_required")

    def check_speech(self, roles):
        """Speech: only the words to speak; the backend picks a preset voice, never a clone."""
        if self.speech_text is None:
            raise ValueError("speech_text_required")
        if roles or any(
            value is not None
            for value in (self.prompt, self.width, self.height, self.seconds, self.fps)
        ):
            raise ValueError("unexpected_speech_options")


FAILURE_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


class GenerationError(Exception):
    """Carry one finite adapter failure code; prompts, paths and exception text never ride along."""

    def __init__(self, code: str):
        """Keep a well-formed code; anything else collapses to the generic failure code."""
        if not isinstance(code, str) or FAILURE_CODE.fullmatch(code) is None:
            code = "generation_failed"
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class GeneratedMedia:
    """Carry bounded immutable output bytes and exact host-adapter provenance."""

    content: bytes
    mime_type: str
    model_id: str
    model_revision: str
    # Host-chosen, prompt-free settings of the run (size, steps, seed, device, seconds).
    # Time-based kinds also report the media length as ``duration_seconds``.
    details: dict = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class ResolvedInput:
    """Carry one host-resolved, owner-checked input: its bytes and store provenance, never a path."""

    role: str
    artifact_id: str
    media_type: str
    sha256: str
    content: bytes = field(repr=False)


def media_duration(details):
    """Return the finite positive ``duration_seconds`` a backend reported, or None."""
    value = details.get("duration_seconds") if isinstance(details, dict) else None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        return None
    return float(value)


class ProgressSink(Protocol):
    """Receive one progress event; the job manager validates and keeps only finite fields."""

    def __call__(
        self, phase: str, step: int | None = None, total: int | None = None
    ) -> None:
        """Record the current phase and optional step count without blocking."""


class GenerationBackend(Protocol):
    """Describe an explicitly approved isolated adapter without supplying or selecting an implementation.

    The request schema is the outer envelope; an adapter may refuse a valid request it has not
    measured (the local image adapter accepts at most 512x512 pixels) with a finite code.
    ``timeout_seconds``, when present, is the adapter's whole-job bound that callers apply; it
    may also be a function of the kind. The job manager calls a plain ``kind="image"`` request
    without inputs as ``generate(request)`` (the v1 call) and every other request as
    ``generate(request, inputs=..., progress=...)``.
    """

    async def generate(
        self,
        request: GenerationRequest,
        *,
        inputs: tuple[ResolvedInput, ...] = (),
        progress: ProgressSink | None = None,
    ) -> GeneratedMedia:
        """Return one owned artifact or raise, releasing adapter-owned workers on cancellation."""
