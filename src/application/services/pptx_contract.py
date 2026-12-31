"""Validate the bounded slide-text view a sandboxed PPTX reader returns."""

import logging
from importlib.metadata import version
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.application.services.file_storage_policy import StoragePolicyError

logger = logging.getLogger(__name__)
PPTX_VERSION = "pptx-text-v1:lxml-" + version("lxml")
PPTX_MEDIA = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
MAX_SLIDES = 1000
MAX_PARAGRAPHS = 20000
MAX_READ_BYTES = 8 * 1024 * 1024


class StrictModel(BaseModel):
    """Reject unknown fields and coercion at the worker protocol boundary."""

    model_config = ConfigDict(extra="forbid", strict=True)


# Why a reader does not see a slide or some text (ADR-222 §12.6); only on marked reads.
HiddenKind = Literal["vanish", "low_contrast", "tiny", "zero_size"]


class HiddenParagraph(StrictModel):
    """Hidden text of one paragraph (or table row) and why it is hidden."""

    kind: HiddenKind
    text: str


class SlideView(StrictModel):
    """Carry the native text paragraphs of one slide in presentation order.

    A marked read (mark_hidden) also says whether the slide is hidden in the show and lists
    the hidden text kept out of ``paragraphs``; both keys are absent otherwise.
    """

    slide: int = Field(ge=1, le=MAX_SLIDES)
    paragraphs: list[str] = Field(max_length=MAX_PARAGRAPHS)
    hidden: HiddenKind | None = None
    hidden_paragraphs: list[HiddenParagraph] | None = Field(
        default=None, max_length=MAX_PARAGRAPHS
    )


class PresentationView(StrictModel):
    """Require a versioned read result with bounded slides."""

    processor: str
    slides: list[SlideView] = Field(max_length=MAX_SLIDES)
    # Only on a read with mark_hidden: the pictures the file shows, none of them read.
    pictures: int | None = Field(default=None, ge=0)


def validate_view(payload):
    """Accept only a consistent slide view: numbered from 1 and bounded in paragraphs."""
    try:
        view = PresentationView.model_validate(payload)
        if [item.slide for item in view.slides] != list(range(1, len(view.slides) + 1)):
            raise ValueError("slide_order")
        if (
            sum(
                len(item.paragraphs) + len(item.hidden_paragraphs or ())
                for item in view.slides
            )
            > MAX_PARAGRAPHS
        ):
            raise ValueError("paragraph_limit")
    except (ValidationError, ValueError):
        raise StoragePolicyError("pptx_processing_unavailable", 503) from None
    dumped = view.model_dump()
    if "pictures" not in view.model_fields_set:
        del dumped["pictures"]
    for model, slide in zip(view.slides, dumped["slides"]):
        for key in ("hidden", "hidden_paragraphs"):
            if key not in model.model_fields_set:
                del slide[key]
    return dumped
