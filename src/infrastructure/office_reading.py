"""Rules of an Office file the user gave: size bound, links and chart data (ADR-202 D13)."""

import re
import unicodedata
from dataclasses import replace
from urllib.parse import unquote

from src.application.services.file_storage_policy import (
    DEFAULT_POLICY,
    StoragePolicyError,
)
from src.infrastructure.file_verifier import MAX_WORKER_SOURCE_BYTES

READING = "reading"
OFFICE_RELS = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/",
    "http://purl.oclc.org/ooxml/officeDocument/relationships/",
)
HYPERLINK_TYPES = frozenset(base + "hyperlink" for base in OFFICE_RELS)
PACKAGE_TYPES = frozenset(base + "package" for base in OFFICE_RELS)
CHART_ROOTS = frozenset(
    {
        "{http://schemas.openxmlformats.org/drawingml/2006/chart}chartSpace",
        "{http://purl.oclc.org/ooxml/drawingml/chart}chartSpace",
        "{http://schemas.microsoft.com/office/drawing/2014/chartex}chartSpace",
    }
)
# Where Word, PowerPoint and Excel keep the workbook a chart was drawn from.
CHART_DATA = re.compile(r"(?:word|ppt|xl)/embeddings/[^/]+\.xlsx", re.IGNORECASE)
SCRIPT_SCHEMES = frozenset({"javascript", "vbscript", "data"})


def link_target(target):
    """True for the target of a hyperlink the app may keep: any address but a script.

    Nothing in the app opens a hyperlink and LibreOffice only copies it into the PDF (ADR-202
    D13), so a phone number, a network folder or a neighbour file is as harmless as a web
    page. A program that is clicked could run a script scheme, so it is looked for the way a
    lenient reader would: without spaces, percent escapes or letter case.
    """
    if any(unicodedata.category(character) in ("Cc", "Cs") for character in target):
        return False
    plain = target
    for _ in range(3):
        plain = unquote(plain)
    if any(unicodedata.category(character) == "Cc" for character in plain):
        plain = "".join(c for c in plain if unicodedata.category(c) != "Cc")
    scheme, colon, _ = plain.partition(":")
    return not colon or "".join(scheme.split()).casefold() not in SCRIPT_SCHEMES


def read_arguments(max_file_bytes, reading):
    """The worker arguments of a read with its own size bound or the reading rules."""
    if max_file_bytes is None and not reading:
        return []
    size = DEFAULT_POLICY.max_file_bytes if max_file_bytes is None else max_file_bytes
    if (
        type(size) is not int
        or not DEFAULT_POLICY.chunk_bytes <= size <= MAX_WORKER_SOURCE_BYTES
    ):
        raise StoragePolicyError("invalid_file_size", 422)
    return [str(size), *([READING] if reading else [])]


def read_policy(arguments):
    """(policy, reading) from ``read_arguments``, inside the worker."""
    if not arguments:
        return DEFAULT_POLICY, False
    size, *rules = arguments
    if rules not in ([], [READING]):
        raise ValueError("invalid_read_arguments")
    policy = replace(DEFAULT_POLICY, max_file_bytes=int(size))
    return policy, bool(rules)
