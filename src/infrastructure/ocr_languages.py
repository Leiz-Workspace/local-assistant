"""Resolve and validate the Tesseract language set used by page OCR."""

import functools
import logging
import os
import re
import subprocess

from src.application.services.file_storage_policy import StoragePolicyError

logger = logging.getLogger(__name__)
TESSERACT = "/usr/bin/tesseract"
ENV_NAME = "ASSISTANT_OCR_LANGS"
PREFERRED = "vie+eng"
FALLBACK = "eng"
MAX_LENGTH = 64
# One or more tesseract language codes (ASCII letters, digits, underscore) joined by
# '+'. fullmatch with \Z-equivalent semantics rejects a trailing newline as well.
PATTERN = re.compile(r"[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*")
_warned_missing = set()


class OcrLanguageError(StoragePolicyError):
    """Report an operator-supplied language set that is not a safe tesseract value."""

    def __init__(self):
        """Use a stable code; the detail never echoes the rejected value."""
        super().__init__("ocr_languages_invalid", 503)
        self.detail = (
            f"{ENV_NAME} must be tesseract language codes (ASCII letters, digits, "
            f"underscore) joined by '+', at most {MAX_LENGTH} characters, e.g. vie+eng"
        )


def is_valid(value):
    """Return whether value is an allowlisted tesseract language expression."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= MAX_LENGTH
        and value.isascii()
        and PATTERN.fullmatch(value) is not None
    )


def validate(value):
    """Return value unchanged or raise OcrLanguageError."""
    if not is_valid(value):
        logger.warning(
            "ocr_languages_rejected source=%s length=%d",
            ENV_NAME,
            len(value) if isinstance(value, str) else -1,
        )
        raise OcrLanguageError()
    return value


def list_languages():
    """Ask the local tesseract for its installed traineddata names; empty on any failure."""
    try:
        result = subprocess.run(
            [TESSERACT, "--list-langs"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
            check=False,
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return frozenset()
    if result.returncode:
        return frozenset()
    # Tesseract 4+ prints to stdout, older builds to stderr; the first line is a header.
    text = (result.stdout or b"") + b"\n" + (result.stderr or b"")
    names = set()
    for line in text.decode("utf-8", "replace").splitlines():
        name = line.strip()
        if name and is_valid(name):
            names.add(name)
    return frozenset(names)


@functools.lru_cache(maxsize=1)
def installed_languages():
    """Detect installed languages once per process."""
    return list_languages()


@functools.lru_cache(maxsize=1)
def default_languages():
    """Prefer Vietnamese plus English when vie is installed, otherwise English alone."""
    installed = installed_languages()
    if "vie" in installed:
        logger.info("ocr_languages_selected langs=%s source=detected", PREFERRED)
        return PREFERRED
    logger.warning(
        "ocr_languages_fallback langs=%s reason=vie_traineddata_missing "
        "hint=install_tesseract-ocr-vie",
        FALLBACK,
    )
    return FALLBACK


def resolve_languages(environ=None):
    """Return the validated override from the environment or the detected default."""
    environ = os.environ if environ is None else environ
    value = environ.get(ENV_NAME)
    if value is None or value == "":
        return default_languages()
    validate(value)
    missing = sorted(set(value.split("+")) - installed_languages())
    if missing and value not in _warned_missing:
        _warned_missing.add(value)
        logger.warning(
            "ocr_languages_override_not_installed langs=%s missing=%s",
            value,
            "+".join(missing),
        )
    return value
