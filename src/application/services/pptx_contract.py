"""Validate the bounded slide-text view a sandboxed PPTX reader returns."""

import logging
from importlib.metadata import version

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


class SlideView(StrictModel):
    """Carry the native text paragraphs of one slide in presentation order."""

    slide: int = Field(ge=1, le=MAX_SLIDES)
    paragraphs: list[str] = Field(max_length=MAX_PARAGRAPHS)


class PresentationView(StrictModel):
    """Require a versioned read result with bounded slides."""

    processor: str
    slides: list[SlideView] = Field(max_length=MAX_SLIDES)


def validate_view(payload):
    """Accept only a consistent slide view: numbered from 1 and bounded in paragraphs."""
    try:
        view = PresentationView.model_validate(payload)
        if [item.slide for item in view.slides] != list(range(1, len(view.slides) + 1)):
            raise ValueError("slide_order")
        if sum(len(item.paragraphs) for item in view.slides) > MAX_PARAGRAPHS:
            raise ValueError("paragraph_limit")
    except (ValidationError, ValueError):
        raise StoragePolicyError("pptx_processing_unavailable", 503) from None
    return view.model_dump()
