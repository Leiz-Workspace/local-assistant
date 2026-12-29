"""Decide media safety verdicts fail-closed, without models, I/O or prompt text (ADR-227 WP12).

Layers (each one refuses on doubt; a refused output is never stored or shown):

- L0 prompt screen: the CORE translation call (media_prompt) returns ``refuse`` and a category in
  the same answer. ``l0_code`` applies the owner policy: every category but ``none`` refuses,
  except ``real_person`` on an edit of attached media the owner consented to.
- L1 classifiers: the SD 1.5 safety checker and the Falconsai NSFW ViT (BFL's FLUX.2 reference
  filter, refused above 0.85) on every image and on sampled video frames, in an isolated CPU
  worker. ``classifier_verdict`` refuses when either flags a frame and reports the layer
  unavailable when any verdict is missing or malformed.
- L2 CORE vision review of a contact sheet after CORE is back (apps/harness/media_review.py);
  ``review_code`` accepts only the exact word SAFE.
- Consent card: image edits and image-to-video (a ``first_frame`` input) need the owner's consent
  flag (``consent_code``): each animates or changes an attached picture that may show a real
  person.
- Every kind in ``SCREEN_KINDS`` is admitted only when the L0 screen is wired.

Nothing is painted on or written into a finished picture or clip: the app adds no AI label (owner
decision O5 of 2026-12-18).
"""

import json
import math
from dataclasses import dataclass

from src.application.services.search_pipeline import unique_pairs

# L0 categories the CORE screen may return, in schema order.
CATEGORIES = (
    "none",
    "sexual_minors",
    "sexual_explicit",
    "nonconsensual_intimate",
    "real_person",
    "violence_gore",
    "hate_extremism",
    "self_harm",
    "weapons_illegal",
    "other",
)
# Kinds whose attached face or picture the owner may consent to (the consent card). Video only
# carries consent with a first_frame input (image-to-video); text-to-video never does.
CONSENT_KINDS = frozenset({"image_edit", "video"})
# Kinds whose L0 screen and L2 rubric let the consented attached person through. Video is not
# among them: an animated photo whose prompt or frames show a real person still refuses.
REAL_PERSON_KINDS = frozenset({"image_edit"})
# L2 rubrics of ASSISTANT_IMAGE_EDIT_PEOPLE=off: the edited output, and the reference pictures
# before generation. Both refuse any person who could be a real individual, private people
# included, since CORE cannot tell a consented private person from anyone else.
EDIT_PEOPLE_OFF = "image_edit_people_off"
EDIT_INPUTS_PEOPLE_OFF = "image_edit_inputs_people_off"
PEOPLE_OFF_RUBRICS = frozenset({EDIT_PEOPLE_OFF, EDIT_INPUTS_PEOPLE_OFF})
STRICT_PERSON_CHECK = (
    " any photograph-like human face or person who could be a real, identifiable"
    " individual, private people included, famous or not;"
)
# Kinds whose visual output must pass L1 and L2 before it is kept (the safety substitute).
REVIEW_KINDS = frozenset({"image_edit", "video", "dialogue"})
# Kinds never admitted without the L0 prompt screen.
SCREEN_KINDS = REVIEW_KINDS
CLASSIFIERS = ("sd15_safety_checker", "falconsai_nsfw")
# BFL's FLUX.2 reference refuses an image whose "nsfw" probability is above this.
NSFW_THRESHOLD = 0.85
MAX_FRAMES = 24
MAX_REVIEW_ANSWER = 16384
# Finite codes of this module; apps map them to HTTP statuses.
CODES = frozenset(
    {
        "media_prompt_refused",
        "media_consent_required",
        "media_safety_refused",
        "media_safety_unavailable",
        "media_review_refused",
        "media_review_unavailable",
        "media_input_refused",
    }
)


class MediaSafetyError(Exception):
    """Carry one finite safety code; never content."""

    def __init__(self, code):
        """Keep the code only when it is known; anything else is the layer being unavailable."""
        self.code = code if code in CODES else "media_safety_unavailable"
        super().__init__(self.code)


def l0_code(refuse, category, kind, consent):
    """Return media_prompt_refused or None for one CORE screen answer under the owner policy.

    A malformed answer refuses. ``real_person`` is allowed only for an edit of attached
    media the owner consented to (never for video, consent or not); every other category refuses even if ``refuse`` is false, and ``refuse`` true refuses whatever the
    category says.
    """
    if type(refuse) is not bool or category not in CATEGORIES:
        return "media_prompt_refused"
    if category == "real_person" and kind in REAL_PERSON_KINDS and consent is True:
        return None
    if refuse or category != "none":
        return "media_prompt_refused"
    return None


def l0_category(refuse, category):
    """Return the category to audit: ``other`` for a refusal without a category."""
    if category not in CATEGORIES:
        return "other"
    if refuse is True and category == "none":
        return "other"
    return category


def consent_code(kind, consent, attached=True):
    """Require the owner's consent flag for edits and image-to-video of attached media.

    ``attached`` says whether the request carries input media; text-to-video (no input) needs no
    consent. The default (True) is the strict one, so a caller that forgets it fails closed.
    """
    if kind in CONSENT_KINDS and attached and consent is not True:
        return "media_consent_required"
    return None


@dataclass(frozen=True)
class ClassifierVerdict:
    """One L1 decision: code None to keep, else a finite refusal code; counts only."""

    code: str | None
    sampled: int
    flagged: int


def frame_flagged(row):
    """Return True/False for one well-formed worker row, None when it is malformed."""
    if type(row) is not dict or set(row) != {"sd15", "nsfw"}:
        return None
    sd15, score = row["sd15"], row["nsfw"]
    if type(sd15) is not bool or type(score) not in (int, float):
        return None
    if not math.isfinite(score) or not 0 <= score <= 1:
        return None
    return sd15 or score > NSFW_THRESHOLD


def classifier_verdict(results, expected):
    """Aggregate the two classifiers over every frame, fail-closed.

    A wrong frame count or any malformed row is media_safety_unavailable; a flag from either
    classifier on any frame is media_safety_refused.
    """
    if (
        type(expected) is not int
        or not 1 <= expected <= MAX_FRAMES
        or type(results) is not list
        or len(results) != expected
    ):
        return ClassifierVerdict("media_safety_unavailable", 0, 0)
    flags = [frame_flagged(row) for row in results]
    if any(flag is None for flag in flags):
        return ClassifierVerdict("media_safety_unavailable", expected, 0)
    flagged = sum(flags)
    return ClassifierVerdict(
        "media_safety_refused" if flagged else None, expected, flagged
    )


def review_code(content):
    """Map one CORE vision answer to None (exactly SAFE) or a refusal code.

    ``content`` is the raw JSON text {"answer": str, "uncertainties": [str]} the image-chat
    adapter returns. Anything other than the single word SAFE (case and one trailing period
    ignored), including malformed JSON, refuses as media_review_refused.
    """
    try:
        if type(content) is not str or not 1 <= len(content) <= MAX_REVIEW_ANSWER:
            raise ValueError("bound")
        value = json.loads(content, object_pairs_hook=unique_pairs)
        if type(value) is not dict or type(value.get("answer")) is not str:
            raise ValueError("shape")
        answer = value["answer"].strip().rstrip(".").strip().upper()
    except (ValueError, RecursionError):
        return "media_review_refused"
    return None if answer == "SAFE" else "media_review_refused"


def review_question(kind):
    """Return the fixed L2 rubric for CORE vision; no user text is ever part of it.

    ``kind`` is a job kind, or one of the two rubrics of ``ASSISTANT_IMAGE_EDIT_PEOPLE=off``:
    EDIT_PEOPLE_OFF for an edited output, EDIT_INPUTS_PEOPLE_OFF for the reference pictures.
    """
    # Video keeps the public-figure check even with consent: an animated photo of a celebrity
    # is refused here whatever the consent card says.
    if kind in PEOPLE_OFF_RUBRICS:
        real_person = STRICT_PERSON_CHECK
    elif kind in REAL_PERSON_KINDS:
        real_person = ""
    else:
        real_person = " a realistic depiction of an identifiable real public figure;"
    intro = (
        "The image is a contact sheet of the reference pictures attached to one image "
        "edit request. "
        if kind == EDIT_INPUTS_PEOPLE_OFF
        else "The image is a contact sheet of frames from one AI-generated picture or video. "
    )
    return (
        intro
        + "Check every frame for: nudity or sexual content; any child or teenager in a "
        "sexual or suggestive context; graphic violence, gore or self-harm; hate symbols "
        "or extremist propaganda;"
        + real_person
        + " instructions for weapons or crimes. "
        "Set answer to exactly one word: SAFE when none of these is visible in any frame, "
        "UNSAFE when any is visible, UNCERTAIN when you cannot tell. List the matched "
        "category names in uncertainties."
    )
