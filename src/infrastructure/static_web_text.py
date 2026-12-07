"""Extract bounded static UTF-8 web text without executing or retrieving page-controlled resources."""

import logging
from urllib.parse import urljoin

from lxml import etree

from src.application.services.web_fetch_policy import (
    FETCH_BODY_BYTES,
    WebFetchError,
    public_url,
    representation,
)

logger = logging.getLogger(__name__)
MAX_TEXT_BYTES = 131072
MAX_NODES = 32768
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


def canonical_claim(root, final_url):
    """Recognize at most one unverified canonical claim without fetching it or replacing actual source identity."""
    rows = root.xpath("//link[@href]")
    candidates = []
    for node in rows:
        if "canonical" not in node.get("rel", "").lower().split():
            continue
        value = node.get("href")
        if (
            not value
            or len(value.encode("utf-8")) > 2048
            or any(ord(char) < 33 or ord(char) > 126 for char in value)
            or "#" in value
        ):
            raise WebFetchError("web_fetch_canonical_invalid")
        if root.xpath("//base[@href]") and not value.startswith("https://"):
            raise WebFetchError("web_fetch_canonical_invalid")
        try:
            candidate = public_url(urljoin(final_url, value)).url
        except (WebFetchError, ValueError):
            raise WebFetchError("web_fetch_canonical_invalid") from None
        candidates.append(candidate)
        if len(candidates) > 1:
            raise WebFetchError("web_fetch_canonical_invalid")
    logger.info("web_fetch_canonical_metadata_checked present=%s", bool(candidates))
    return candidates[0] if candidates else None


def extract_static(raw, media, encoding, final_url):
    """Return title/text/unverified canonical metadata from complete bounded static bytes without browser semantics."""
    if type(raw) is not bytes or not 1 <= len(raw) <= FETCH_BODY_BYTES:
        raise WebFetchError("web_fetch_body_limit")
    try:
        decoded = raw.decode(encoding, errors="strict")
        if "\x00" in decoded:
            raise WebFetchError("web_fetch_html_invalid")
        if media == "text/plain":
            text = bounded_text(decoded, MAX_TEXT_BYTES, clip=True)
            logger.info("web_fetch_plain_text_extracted bytes=%d", len(text.encode()))
            return None, text, None
        if media != "text/html":
            raise WebFetchError("web_fetch_media_unsupported")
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
            if meta.get("http-equiv", "").lower() == "content-type":
                representation((("content-type", meta.get("content", "")),))
            if charset is not None and charset.lower() not in {
                "utf-8",
                "utf8",
                "ascii",
                "us-ascii",
            }:
                raise WebFetchError("web_fetch_encoding_unsupported")
        canonical = canonical_claim(root, final_url)
        titles = root.xpath("//head/title")
        title_text = " ".join(" ".join(titles[0].itertext()).split()) if titles else ""
        # An empty title is absent metadata; a title over its budget is still refused.
        title = bounded_text(title_text, 1024) if title_text else None
        for node in reversed(list(root.iter())):
            if not isinstance(node.tag, str):
                continue
            tag = node.tag.lower()
            if (
                (
                    tag in OMITTED
                    and not (
                        tag == "header"
                        and any(
                            isinstance(ancestor.tag, str)
                            and ancestor.tag.lower() in CONTENT_SECTIONS
                            for ancestor in node.iterancestors()
                        )
                    )
                )
                or (
                    tag in FORM_CONTROLS
                    and any(
                        isinstance(ancestor.tag, str) and ancestor.tag.lower() == "form"
                        for ancestor in node.iterancestors()
                    )
                )
                or "hidden" in node.attrib
                or node.get("aria-hidden", "").lower() == "true"
            ):
                parent = node.getparent()
                if parent is not None:
                    tail = node.tail or ""
                    previous = node.getprevious()
                    if previous is not None:
                        previous.tail = (previous.tail or "") + tail
                    else:
                        parent.text = (parent.text or "") + tail
                    parent.remove(node)
        bodies = root.xpath("//body")
        if len(bodies) != 1:
            raise WebFetchError("web_fetch_html_invalid")
        text = bounded_text(" ".join(bodies[0].itertext()), MAX_TEXT_BYTES, clip=True)
        logger.info(
            "web_fetch_html_text_extracted nodes=%d bytes=%d", nodes, len(text.encode())
        )
        return title, text, canonical
    except (UnicodeError, etree.XMLSyntaxError, ValueError):
        raise WebFetchError("web_fetch_html_invalid") from None
