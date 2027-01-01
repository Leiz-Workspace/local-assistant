"""Tell typed, blank and scanned PDF pages apart, so that every scan is found and no typed page is lost."""

import logging
from collections import Counter

from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure.page_probe import probe_pages

LOGGER = logging.getLogger(__name__)
# A page with this many letters of its own is taken as typed without looking at its pictures.
TYPED_LETTERS = 150
# A page with fewer letters is a scan when pictures cover at least this share of it. An A4 scan
# placed in a Word page under a caption covers 0.49 of it; a page read for nothing costs seconds.
SCAN_SHARE = 0.35
# A typed page with a picture this large is told of; a smaller one is a logo or a stamp. One that
# fills the page is a background, or the scan under good letters.
FIGURE, FIGURE_SHARE, FILLED_SHARE = "figure", 0.05, 0.95
# The largest picture that counts as a letterhead when it is the same on page after page.
STRIP_SHARE = 0.15
# A line on this many pages, and on half of them all, is a banner and says nothing about one page.
BANNER_PAGES = 3


def text_lines(text):
    """List the lines of a page with their white space evened out."""
    return [
        line for line in (" ".join(raw.split()) for raw in text.splitlines()) if line
    ]


def own_letters(pages):
    """Count the letters of each page without the lines that repeat across the pages."""
    lines = {page["page_number"]: text_lines(page["text"]) for page in pages}
    seen = Counter(line for page in lines.values() for line in set(page))
    return {
        number: sum(
            character.isalpha()
            for line in page
            if seen[line] < BANNER_PAGES or seen[line] * 2 < len(pages)
            for character in line
        )
        for number, page in lines.items()
    }


def is_blank(text, marks):
    """Call a page blank when it paints nothing, or only the lone space of an empty paragraph.

    Longer white space may be real letters: some fonts map every glyph to a space against copying.
    """
    return not text.strip() and (
        marks == "none"
        or marks == "text"
        and text != ""
        and all(len(line) <= 1 for line in text.split("\n"))
    )


def probed_pages(source, needed, others, max_file_bytes):
    """The probe of the ``needed`` pages and, unless that is too much for it, of the ``others``."""
    for numbers in dict.fromkeys((tuple(sorted({*needed, *others})), tuple(needed))):
        if not numbers:
            continue
        try:
            return probe_pages(source, list(numbers), max_file_bytes=max_file_bytes)
        except StoragePolicyError as error:
            LOGGER.warning(
                "page_probe_failed pages=%d code=%s", len(numbers), error.code
            )
    return {}


def figure_pages(shares):
    """The pages, of {number: share under pictures}, with a picture that says something."""
    seen = Counter(shares.values())
    return [
        number
        for number, share in shares.items()
        if FIGURE_SHARE <= share < FILLED_SHARE
        and not (
            share <= STRIP_SHARE
            and seen[share] >= BANNER_PAGES
            and seen[share] * 2 >= len(shares)
        )
    ]


def survey(source, pages, *, max_file_bytes):
    """Give each page number of a slice one of typed, blank, no_text, typed_over_scan, figure.

    ``pages`` is what extract_pdf_prefix or extract_pdf_range returned for ``source``. no_text and
    typed_over_scan need the page reader; figure is a typed page with a picture nobody has looked
    at. A failed probe never refuses the file: the text alone decides.
    """
    from apps.harness.attachments import is_scanned

    letters = own_letters(pages)
    found = {
        page["page_number"]: "no_text" if is_scanned(page["text"]) else "typed"
        for page in pages
    }
    texts = {
        page["page_number"]: page["text"]
        for page in pages
        if not page["text"].strip()
        or found[page["page_number"]] == "typed"
        and letters[page["page_number"]] < TYPED_LETTERS
    }
    typed = [number for number, kind in found.items() if kind == "typed"]
    probed = probed_pages(source, list(texts), typed, max_file_bytes)
    for number, page in probed.items():
        if found[number] != "typed":
            if is_blank(texts[number], page["marks"]):
                found[number] = "blank"
        elif number in texts and page["images"] >= SCAN_SHARE:
            found[number] = "typed_over_scan"
    figures = figure_pages(
        {n: page["images"] for n, page in probed.items() if found[n] == "typed"}
    )
    found.update(dict.fromkeys(figures, FIGURE))
    counts = Counter(found.values())
    LOGGER.info(
        "page_survey_completed pages=%d probed=%d no_text=%d typed_over_scan=%d blank=%d "
        "figure=%d",
        len(pages),
        len(probed),
        counts["no_text"],
        counts["typed_over_scan"],
        counts["blank"],
        counts[FIGURE],
    )
    return found
