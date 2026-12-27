"""Read the media generation v2 switches (ADR-227); each kind is off unless its flag is exactly 1.

``image`` keeps its own switch (ASSISTANT_IMAGE_GENERATION_ENABLED, read by the image backend);
the job manager always admits it when a backend is wired, as before. Any value other than 1
leaves a kind off; scripts/aevra_stack.py refuses values other than "", 0 and 1 at preflight.
Lip sync was dropped on 2026-12-26 (ADR-227 §16): it has no flag, so it is never admitted.
"""

import logging
import os

LOGGER = logging.getLogger(__name__)
IMAGE_EDIT_ENV = "ASSISTANT_IMAGE_EDIT"
VIDEO_ENV = "ASSISTANT_VIDEO_GENERATION_ENABLED"
DIALOGUE_ENV = "ASSISTANT_DIALOGUE_VIDEO_ENABLED"
SPEECH_ENV = "ASSISTANT_SPEECH_SYNTHESIS_ENABLED"
KIND_FLAGS = {
    "image_edit": IMAGE_EDIT_ENV,
    "video": VIDEO_ENV,
    "dialogue": DIALOGUE_ENV,
    "speech": SPEECH_ENV,
}
FLAG_VALUES = frozenset({"", "0", "1"})


def enabled_kinds(environ=None):
    """Return the generation kinds the job manager may admit: image plus every kind switched on."""
    source = os.environ if environ is None else environ
    kinds = {"image"}
    for kind, variable in KIND_FLAGS.items():
        value = source.get(variable, "0")
        if value not in FLAG_VALUES:
            LOGGER.warning("media_flag_invalid variable=%s", variable)
            continue
        if value == "1":
            kinds.add(kind)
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
