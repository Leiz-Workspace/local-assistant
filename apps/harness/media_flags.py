"""Read the media generation switches (ADR-227): which kinds may run, and people in edits.

Pictures and their edits are always admitted; they exist only when an image backend is wired
(ASSISTANT_IMAGE_GENERATION_ENABLED, read by the image backend). ASSISTANT_VIDEO_GENERATION_ENABLED
is one switch for silent and spoken clips, on only for exactly 1.
"""

import logging
import os

from src.application.services import switches

LOGGER = logging.getLogger(__name__)
VIDEO_ENV = "ASSISTANT_VIDEO_GENERATION_ENABLED"


def video_enabled(environ=None):
    """Return whether clips are switched on; an unknown value logs and reads as off."""
    source = os.environ if environ is None else environ
    if not switches.usable(VIDEO_ENV, source.get(VIDEO_ENV)):
        LOGGER.warning("media_flag_invalid variable=%s", VIDEO_ENV)
    return switches.enabled(VIDEO_ENV, source)


def enabled_kinds(environ=None):
    """Return the generation kinds the job manager may admit when their backend is wired."""
    kinds = {"image", "image_edit"}
    if video_enabled(environ):
        kinds |= {"video", "dialogue"}
    LOGGER.info("media_generation_kinds enabled=%s", ",".join(sorted(kinds)))
    return frozenset(kinds)


# Whether an edit may show a real person (ADR-227 WP14, owner rule 2026-12-17):
# "consent" (default): every edit carries the owner's consent card and a consented real person
# passes the L0 screen and the L2 rubric; "off": real people are refused in edits even with the
# card (the card is still required). Any other value logs and uses "off", the stricter one.
EDIT_PEOPLE_ENV = "ASSISTANT_IMAGE_EDIT_PEOPLE"
EDIT_PEOPLE_VALUES = ("consent", "off")


def edit_people(environ=None):
    """Return the real-person policy for edits: "consent" (default) or "off"."""
    source = os.environ if environ is None else environ
    value = source.get(EDIT_PEOPLE_ENV, "")
    if value == "":
        return "consent"
    if value not in EDIT_PEOPLE_VALUES:
        LOGGER.warning("media_flag_invalid variable=%s", EDIT_PEOPLE_ENV)
        return "off"
    return value
