"""The office templates the app may use now: the files in configs/ and the ones the owner added.

The JSON files are the source and are always there. Templates the owner added live in PostgreSQL
(ADR-239); the store hands them over with ``install``, and one with the id of a bundled template
takes its place. Every body passes the same check as a file before it is used.
"""

import logging

from src.application.services import (
    deck_design,
    deck_outlines,
    document_templates,
    editions,
    sheet_templates,
    writing_templates,
)

LOGGER = logging.getLogger(__name__)
LIBRARIES = {
    "word": document_templates,
    "writing": writing_templates,
    "sheet": sheet_templates,
    "deck": deck_design,
}
CHECKS = {
    "word": document_templates.check_template,
    "writing": writing_templates.check_template,
    "sheet": sheet_templates.check_template,
    "deck": lambda body, source: (
        deck_outlines.check_outline(body, source)
        if is_outline(body)
        else deck_design.check_design(body)
    ),
}
KINDS = tuple(LIBRARIES)
_added = {kind: {} for kind in KINDS}


def is_outline(body):
    """True for the outline of a deck; a look has colors and no slides (ADR-242)."""
    return "slides" in body


def bundled(kind):
    """The templates of one kind from the files of this release.

    The looks and the outlines of decks are both stored as "deck", the kind the table knows.
    """
    if kind == "deck":
        return {**deck_design.library(), **deck_outlines.library()}
    return LIBRARIES[kind].library()


def checked(kind, body):
    """One template body that passed the check of its kind; raises when it does not."""
    if kind not in KINDS or not isinstance(body, dict):
        raise ValueError("template_kind")
    CHECKS[kind](body, "added")
    return body


def install(rows):
    """Use the owner's templates, given as ``(kind, body)``; return how many were refused."""
    found, refused = {kind: {} for kind in KINDS}, 0
    for kind, body in rows:
        try:
            found[kind][body["id"]] = checked(kind, body)
        except Exception as error:
            refused += 1
            LOGGER.warning(
                "office_template_refused kind=%s error=%s", kind, type(error).__name__
            )
    _added.update(found)
    return refused


def usable(kind):
    """The templates of one kind for the running edition, by id: "outline" is one more kind."""
    if kind not in ("deck", "outline"):
        return editions.allowed({**bundled(kind), **_added[kind]})
    held = editions.allowed({**bundled("deck"), **_added["deck"]})
    return {
        key: body
        for key, body in held.items()
        if is_outline(body) == (kind == "outline")
    }
