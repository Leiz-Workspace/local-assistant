"""Extract bounded static UTF-8 web text without executing or retrieving page-controlled resources."""

import logging
import re
from urllib.parse import urljoin

from lxml import etree

from src.application.services.web_fetch_policy import (
    FETCH_BODY_BYTES,
    WebFetchError,
    public_url,
)

logger = logging.getLogger(__name__)
MAX_TEXT_BYTES = 131072
MAX_NODES = 65536
# One damaged byte in a long page is a fault of that page; more of them mean another encoding.
BYTES_PER_DAMAGE = 10000
# The text a reader sees may hold more of it, but not in every sentence.
TEXT_BYTES_PER_DAMAGE = 1000
CHARSETS = frozenset({"utf-8", "utf8", "ascii", "us-ascii"})
META_CHARSET = re.compile(r"charset\s*=\s*[\"']?\s*([^\s;,\"']*)", re.IGNORECASE)
# libxml2 silently drops elements nested deeper than 256 when recovering, so a deeper page is refused.
MAX_DEPTH = 256
TRUNCATED_MARKER = " [… đã cắt bớt: trang dài hơn giới hạn văn bản]"
OMITTED = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "iframe",
        "frame",
        "frameset",
        "object",
        "embed",
        "svg",
        "canvas",
        "nav",
        "header",
        "footer",
    }
)
# An article or main header holds the page headline, not site chrome.
CONTENT_SECTIONS = frozenset({"article", "main"})
# Controls are removed only inside a <form>; ASP.NET WebForms and SharePoint wrap the
# whole page in one <form>, so the form's own text is kept. Outside a form they stay text.
# A mark stands between two cells of a row. Without it the strength of the French at Điện Biên Phủ
# ran on from the other column and was given to the Vietnamese (measured 2026-12-29).
CELLS = frozenset({"td", "th"})
MOST_SIDE, SIDE_NAME = 300, 30
FORM_CONTROLS = frozenset({"input", "select", "textarea", "button", "option"})


class DenyExternalResources(etree.Resolver):
    """Reject any parser attempt to resolve a local file, external entity or network resource."""

    def resolve(self, url, public_id, context):
        """Stop resource resolution without exposing the supplied location in diagnostics."""
        logger.info("web_fetch_external_parser_resource_denied")
        raise WebFetchError("web_fetch_html_invalid")


def bounded_text(value, maximum, *, clip=False):
    """Return normalized text within its encoded budget; refuse overflow unless clip asks for a marked word-boundary prefix."""
    text = " ".join(value.split())
    if not text:
        raise WebFetchError("web_fetch_text_empty")
    if len(text.encode("utf-8")) <= maximum:
        return text
    if not clip:
        raise WebFetchError("web_fetch_text_limit")
    room = maximum - len(TRUNCATED_MARKER.encode("utf-8"))
    head = text.encode("utf-8")[:room].decode("utf-8", "ignore")
    # Prefer the last word boundary; a page without one in the second half is cut at a character.
    cut = head.rfind(" ")
    if cut > len(head) // 2:
        head = head[:cut]
    head = head.rstrip()
    if not head:
        raise WebFetchError("web_fetch_text_limit")
    logger.info(
        "web_fetch_text_truncated original_bytes=%d kept_bytes=%d",
        len(text.encode("utf-8")),
        len(head.encode("utf-8")),
    )
    return head + TRUNCATED_MARKER


def readable_html(raw, encoding):
    """Return UTF-8 bytes without NUL, marking a few damaged places U+FFFD as browsers do."""
    try:
        if "\x00" not in raw.decode(encoding, errors="strict"):
            return raw
    except UnicodeDecodeError:
        if encoding != "utf-8":
            raise
    text = raw.decode("utf-8", errors="replace").replace("\x00", "\ufffd")
    damaged = text.count("\ufffd") - raw.count("\ufffd".encode())
    if damaged * BYTES_PER_DAMAGE > len(raw):
        raise WebFetchError("web_fetch_html_invalid")
    logger.info("web_fetch_damaged_bytes_marked count=%d", damaged)
    return text.encode()


def canonical_claim(root, final_url):
    """Return the page's one valid unverified canonical claim, else None; never fetched or used as identity."""
    based = bool(root.xpath("//base[@href]"))
    claim = None
    for node in root.xpath("//link[@href]"):
        if "canonical" not in node.get("rel", "").lower().split():
            continue
        value = node.get("href")
        if (
            not value
            or len(value.encode("utf-8")) > 2048
            or any(ord(char) < 33 or ord(char) > 126 for char in value)
            or "#" in value
            or (based and not value.startswith("https://"))
            or claim not in (None, value)
        ):
            logger.info("web_fetch_canonical_claim_ignored")
            return None
        claim = value
    try:
        canonical = public_url(urljoin(final_url, claim)).url if claim else None
    except (WebFetchError, ValueError):
        canonical = None
    logger.info("web_fetch_canonical_metadata_checked present=%s", bool(canonical))
    return canonical


def dropped(node, in_content=False, in_form=False):
    """True for an element that is never page text, given whether it lies in an article or a form."""
    tag = node.tag.lower() if isinstance(node.tag, str) else ""
    return bool(tag) and (
        (tag in OMITTED and not (tag == "header" and in_content))
        or (tag in FORM_CONTROLS and in_form)
        or "hidden" in node.attrib
        or node.get("aria-hidden", "").lower() == "true"
    )


def content_flags(node, in_content, in_form):
    """Return the two flags of ``dropped`` for the children of an element."""
    tag = node.tag.lower() if isinstance(node.tag, str) else ""
    return in_content or tag in CONTENT_SECTIONS, in_form or tag == "form"


def page_body(root):
    """Return the one body that is page text, with its flags, in one pass over the tree.

    The root itself is never dropped: some pages hide it until their script has run.
    A misplaced </html> gives the document a second root, which may hold the body.
    """
    found = []
    stack = [(top, False, False) for top in root.xpath("/*")]
    while stack:
        node, in_content, in_form = stack.pop()
        if node.getparent() is not None and dropped(node, in_content, in_form):
            continue
        if isinstance(node.tag, str) and node.tag.lower() == "body":
            found.append((node, in_content, in_form))
            if len(found) > 1:
                break
        flags = content_flags(node, in_content, in_form)
        stack.extend((child, *flags) for child in node)
    if len(found) != 1:
        raise WebFetchError("web_fetch_html_invalid")
    return found[0]


def cell_text(cell):
    """The words of one cell, without styles and scripts."""
    texts = []
    for node in cell.iter():
        if node.tag not in OMITTED:
            texts.append(node.text or "")
        if node is not cell:
            texts.append(node.tail or "")
    return " ".join(" ".join(texts).split())


def said_by(node, sides):
    """The start of the first row above a cell when its table sets two sides against each other.

    The losses at Điện Biên Phủ stood far below the names of the two armies and were given to
    the wrong one (measured 2026-12-29). ``sides`` keeps the names, read once for each table.
    """
    row = node.getparent()
    if row is None or [cell.tag for cell in row] != ["td", "td"]:
        return ""
    group = row.getparent()
    if group not in sides:
        first = next(
            (
                line
                for line in group
                if line.tag == "tr" and [cell.tag for cell in line] == ["td", "td"]
            ),
            row,
        )
        names = [cell_text(cell) for cell in first]
        fit = all(0 < len(name) <= MOST_SIDE for name in names)
        short = [f"{name} "[: SIDE_NAME + 1].rsplit(" ", 1)[0] for name in names]
        sides[group] = (first, short if fit and short[0] != short[1] else None)
    first, names = sides[group]
    return f"({names[row.index(node)]})" if names and row is not first else ""


def next_cell(node):
    """Whether a table cell follows another one of its row."""
    before = node.getprevious() if node.tag in CELLS else None
    return before is not None and before.tag in CELLS


def visible_text(body, in_content=False, in_form=False):
    """Yield the body's texts in page order in one pass, leaving the tree as it is.

    Removing elements instead copied the text behind them once per element: a 450 KB page of
    empty menus then needed more memory than the host has (2026-12-27).
    """
    # The text on both sides of a dropped element is one run, so it collects in ``parts``.
    parts, sides = [], {}
    # (element, inside an article, inside a form, leaving): an explicit stack, not recursion.
    stack = [(body, in_content, in_form, False)]
    while stack:
        node, in_content, in_form, leaving = stack.pop()
        if not leaving and node is not body and dropped(node, in_content, in_form):
            parts.append(node.tail or "")
            continue
        if parts:
            yield "".join(parts)
        if leaving:
            parts = [node.tail or ""] if node is not body else []
            continue
        if next_cell(node):
            yield "|"
        if node.tag == "td" and (name := said_by(node, sides)):
            yield name
        parts = [node.text or ""]
        stack.append((node, in_content, in_form, True))
        flags = content_flags(node, in_content, in_form)
        stack.extend((child, *flags, False) for child in reversed(node))


def extract_static(raw, media, encoding, final_url):
    """Return title/text/unverified canonical metadata from complete bounded static bytes without browser semantics."""
    if type(raw) is not bytes or not 1 <= len(raw) <= FETCH_BODY_BYTES:
        raise WebFetchError("web_fetch_body_limit")
    try:
        if media == "text/plain":
            decoded = raw.decode(encoding, errors="strict")
            if "\x00" in decoded:
                raise WebFetchError("web_fetch_html_invalid")
            text = bounded_text(decoded, MAX_TEXT_BYTES, clip=True)
            logger.info("web_fetch_plain_text_extracted bytes=%d", len(text.encode()))
            return None, text, None
        if media != "text/html":
            raise WebFetchError("web_fetch_media_unsupported")
        page = readable_html(raw, encoding)
        damaged, raw = page is not raw, page
        # Recovery tolerates common production markup faults (duplicate ids, stray end tags);
        # network access, external resources, node count, depth and body count stay bounded.
        parser = etree.HTMLPullParser(
            events=("start", "end"),
            encoding="utf-8",
            no_network=True,
            recover=True,
            huge_tree=False,
            remove_comments=True,
            remove_pis=True,
        )
        parser.resolvers.add(DenyExternalResources())
        nodes = depth = 0

        def count_events():
            """Bound element count and nesting depth before the tree is used."""
            nonlocal nodes, depth
            for event, _element in parser.read_events():
                if event == "end":
                    depth -= 1
                    continue
                nodes += 1
                depth += 1
                if nodes > MAX_NODES or depth > MAX_DEPTH:
                    raise WebFetchError("web_fetch_html_invalid")

        for offset in range(0, len(raw), 8192):
            parser.feed(raw[offset : offset + 8192])
            count_events()
        root = parser.close()
        count_events()
        if root is None:
            raise WebFetchError("web_fetch_html_invalid")
        for meta in root.xpath("//meta"):
            charset = meta.get("charset")
            if charset is None and meta.get("http-equiv", "").lower() == "content-type":
                # The response already named the media type; the page may only name its charset.
                named = META_CHARSET.search(meta.get("content", ""))
                charset = named[1] if named else None
            if charset is not None and charset.lower() not in CHARSETS:
                raise WebFetchError("web_fetch_encoding_unsupported")
        canonical = canonical_claim(root, final_url)
        titles = root.xpath("//head/title")
        title_text = " ".join(" ".join(titles[0].itertext()).split()) if titles else ""
        # An empty title is absent metadata; a title over its budget is still refused.
        title = bounded_text(title_text, 1024) if title_text else None
        text = " ".join(visible_text(*page_body(root)))
        if damaged and text.count("\ufffd") * TEXT_BYTES_PER_DAMAGE > len(
            text.encode()
        ):
            raise WebFetchError("web_fetch_html_invalid")
        text = bounded_text(text, MAX_TEXT_BYTES, clip=True)
        logger.info(
            "web_fetch_html_text_extracted nodes=%d bytes=%d", nodes, len(text.encode())
        )
        return title, text, canonical
    except (UnicodeError, etree.XMLSyntaxError, ValueError):
        raise WebFetchError("web_fetch_html_invalid") from None
