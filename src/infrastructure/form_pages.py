"""Find the page each heading of a document landed on, from the PDF made of it (ADR-238)."""

import io
import re

HEADING_LINES = 4


def squeezed(text):
    """The text without spaces, which a PDF puts where it likes."""
    return re.sub(r"\s+", "", text)


def starts_line(heading, lines):
    """Whether some line begins the heading and it ends with a line, wrapped or not."""
    for at in range(len(lines)):
        joined = ""
        for line in lines[at : at + HEADING_LINES]:
            joined += line
            if joined == heading:
                return True
            if not heading.startswith(joined):
                break
    return False


def heading_pages(content, headings):
    """The page number of every heading, in order; raises ValueError when one is not found.

    The worker's PDFs carry no outline, so the headings are looked for as lines of their own. In
    the table of contents a heading is followed by dots and never matches.
    """
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        reader = PdfReader(io.BytesIO(content))
        texts = [
            [squeezed(line) for line in page.extract_text().split("\n") if line.strip()]
            for page in reader.pages
        ]
    except (PyPdfError, KeyError, TypeError) as error:
        raise ValueError("unreadable") from error
    pages, page = [], 0
    for heading in headings:
        wanted = squeezed(heading)
        while page < len(texts) and not starts_line(wanted, texts[page]):
            page += 1
        if page == len(texts):
            raise ValueError("heading_not_found")
        pages.append(page + 1)
    return pages
