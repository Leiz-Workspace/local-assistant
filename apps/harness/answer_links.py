"""Remove links and pictures the model invented for a file the harness made (ADR-230 §22).

The real file is on the result card. The model still writes "[a.xlsx](sandbox:/mnt/data/a.xlsx)"
or a web address that never existed, and neither opens. Only the target goes; the text of the
link stays. An address that the user, a document or a search result gave is kept.
"""

import re
from urllib.parse import unquote, urlsplit

TARGET = r"\(((?:[^()\n]|\([^()\n]*\))*)\)"
IMAGE = rf"!\[([^\]\n]*)\]{TARGET}"
# Code is matched first, so an example inside it is never changed.
PIECES = re.compile(
    r"(?P<code>```.*?(?:```|\Z)|~~~.*?(?:~~~|\Z)|`[^`\n]+`)"
    rf"|(?P<image>{IMAGE})"
    rf"|(?P<link>(?<!!)\[((?:{IMAGE}|[^\[\]\n])+)\]{TARGET})",
    re.DOTALL,
)
FILE_NAME = re.compile(
    r"\.(?:docx?|xlsx?|pptx?|csv|tsv|pdf|png|jpe?g|svg|gif|webp|zip|txt|md|json)\b",
    re.IGNORECASE,
)
DOWNLOAD = re.compile(r"\b(?:tải|download)\b", re.IGNORECASE)
# Addresses only a chat product's own sandbox could open.
LOCAL = re.compile(
    r"\s*<?(?:sandbox|attachment|file|artifact|blob|data):", re.IGNORECASE
)
SCHEME = re.compile(r"\s*<?[a-z][a-z0-9+.-]*:", re.IGNORECASE)


def made_up(label, target, known, picture):
    """Whether a target only pretends to be the turn's file."""
    if LOCAL.match(target):
        return True
    if not re.match(r"\s*<?https?://", target, re.IGNORECASE):
        # A bare name ("bieu-do.png") opens nothing; an anchor or mailto: is not a file.
        return not SCHEME.match(target) and bool(picture or FILE_NAME.search(target))
    try:
        host = urlsplit(target.strip().lstrip("<")).hostname
    except ValueError:
        host = None
    if host and host in known:
        return False
    return bool(
        picture or FILE_NAME.search(label + " " + target) or DOWNLOAD.search(label)
    )


JSON_BLOCK = re.compile(r"(?:```|~~~)[a-z]*\s*(\{.*?\})\s*(?:```|~~~)?\s*\Z", re.DOTALL)
ADDRESS = re.compile(r"(?:https?|sandbox|file)://?[^\s\"'<>]+", re.IGNORECASE)


def card_of_file(code, known):
    """Whether a code block is only a made-up file card: {"file_url": "https://…/a.xlsx"}."""
    found = JSON_BLOCK.fullmatch(code)
    if not found or len(found[1]) > 1000:
        return False
    targets = ADDRESS.findall(found[1])
    return bool(targets) and all(made_up("", item, known, False) for item in targets)


def without_made_up_links(answer, known="", stored=True):
    """The answer with every invented file link reduced to its text.

    ``known`` holds what the user wrote and the tools returned. When no file was stored, the
    name in the target is kept beside the text, so the file-claim notice still sees it.
    """
    known = known.casefold()

    def plain(match):
        if match["code"]:
            return "" if card_of_file(match[0], known) else match[0]
        if match["image"]:
            label, target = match[3], match[4]
            if not made_up(label, target, known, True):
                return match[0]
            text = f"*{label.strip()}*" if label.strip() else ""
        else:
            target = match[9]
            text = PIECES.sub(plain, match[6])
            # A link around an invented picture is as invented as the picture.
            if not made_up(text, target, known, text != match[6]):
                return f"[{text}]({target})"
        name = re.split(r"[/\\:]", unquote(target.strip().strip("<>")))[-1].strip()
        if re.match(r"\s*<?https?:", target, re.IGNORECASE):
            return text
        if not stored and FILE_NAME.search(name) and not FILE_NAME.search(text):
            text = f"{text} ({name})".strip()
        return text

    return PIECES.sub(plain, answer)


class LinkStream:
    """The same cleaning for an answer that arrives in pieces.

    A link or a code span never crosses a line, so only the end of the last line waits, from
    its first character that could open one.
    """

    OPENING = re.compile(r"[!\[`~]")
    OPEN_JSON = re.compile(
        r"(?:```|~~~)(?:json)?[ \t]*\n\s*(?:\{(?:(?!```|~~~).)*)?\Z", re.DOTALL
    )

    def __init__(self, known="", stored=True):
        self.known, self.stored = known, stored
        self.raw, self.sent = "", 0

    def feed(self, text, last=False):
        """The cleaned text that may be shown now; ``last`` releases what still waits."""
        self.raw += text
        line = self.raw.rfind("\n") + 1
        opening = None if last else self.OPENING.search(self.raw, line)
        ready = self.raw[: opening.start()] if opening else self.raw
        # A block of JSON waits for its end: it may be a card of a file that does not exist.
        block = None if last else self.OPEN_JSON.search(ready)
        if block:
            ready = ready[: block.start()]
        shown = without_made_up_links(ready, self.known, self.stored)
        new, self.sent = shown[self.sent :], max(self.sent, len(shown))
        return new
