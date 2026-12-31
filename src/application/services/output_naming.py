"""Host-chosen names for the files a files-layout program wrote (ADR-222 §12.2).

The host, not the program, names every kept output. A program's own name is kept only when
the user typed it: its folded token sequence occurs contiguously in one raw ``role=user``
message (never attachment text) and it is not a short generic word. Every other output is
named after the user's input, ``<base> - bản sửa.<ext>`` (or ``- kết quả`` when no input has
that suffix), so a name an injected instruction chose never reaches the user or the model.

Pure functions: no store, no logging, no I/O.
"""

from __future__ import annotations

import re
import unicodedata

from src.application.services.assistant_prompt import INVISIBLE
from src.application.services.file_claim_guard import fold

EDIT_LABEL = " - bản sửa"
RESULT_LABEL = " - kết quả"
DEFAULT_BASE = "Aevra"
# With " - bản sửa 12.xlsx" it stays within the 120 bytes a mounted file may have.
BASE_BYTES = 90
# What older files were cut to.
OLD_BASE_BYTES = 60
NAME_BYTES = 255
KEEP_TOKENS = 2
KEEP_CHARS = 6
# A label an earlier host name already carries, with its collision number.
HOST_LABEL = re.compile(r"(?: - (?:bản sửa|kết quả)(?: \d+)?)+$")
# The collision number of a host copy, and the most earlier copies worth naming.
COPY_NUMBER = re.compile(r"(?<= - bản sửa) (?P<number>[2-9]|[1-9]\d{1,2})$")
COPIES = 100
# Invisible and bidi characters (assistant_prompt.INVISIBLE covers U+202A–202E, U+2066–2069).
HIDDEN = re.compile("[" + INVISIBLE + "]")
# Characters a download name may not carry (artifact_store.display_name) and controls.
UNSAFE = re.compile(r'[/\\:%*?"<>|\x00-\x1f\x7f-\x9f]')
TOKEN = re.compile(r"[^\W_]+")


def name_tokens(text):
    """The folded word tokens of a text: ``_``, ``-``, ``.`` and other punctuation separate."""
    return TOKEN.findall(fold(text))


def split_suffix(name):
    """(stem, lower-case suffix) of a file name; the suffix is "" without a dot."""
    if "." not in name.strip(".") or name.endswith("."):
        return name, ""
    stem, suffix = name.rsplit(".", 1)
    return stem, suffix.lower()


def user_named(stem, user_texts):
    """True when the user typed ``stem``: its tokens occur contiguously in one message.

    A stem of one short token ("sua", "out") is never kept, so a generic word of the request
    ("sửa số …") cannot choose an output name.
    """
    wanted = name_tokens(stem)
    if not wanted:
        return False
    if (
        len(wanted) < KEEP_TOKENS
        and len(unicodedata.normalize("NFC", stem)) < KEEP_CHARS
    ):
        return False
    size = len(wanted)
    for text in user_texts or ():
        if not isinstance(text, str):
            continue
        tokens = name_tokens(text)
        if any(
            tokens[index : index + size] == wanted
            for index in range(len(tokens) - size + 1)
        ):
            return True
    return False


def utf8_cut(text, limit):
    """The longest prefix of ``text`` within ``limit`` UTF-8 bytes."""
    return text.encode("utf-8")[: max(limit, 0)].decode("utf-8", "ignore")


def clean_base(stem):
    """An input stem as a name base: no host label, hidden or unsafe characters, ≤90 bytes."""
    text = unicodedata.normalize("NFC", HIDDEN.sub("", str(stem)))
    text = " ".join(UNSAFE.sub(" ", text).split())
    text = HOST_LABEL.sub("", text).strip()
    whole, text = text, utf8_cut(text, BASE_BYTES)
    if len(text) < len(whole) and whole[len(text)].isalnum() and " " in text:
        # "tháng 1-2027" was cut to "tháng 1-2", another month (measured 2026-12-31).
        text = text.rsplit(" ", 1)[0]
    text = text.rstrip(" .-")
    return text.lstrip(".") or DEFAULT_BASE


def input_name(item):
    """(name, original) of one input: a CodeInput, or a plain name (an upload)."""
    if isinstance(item, str):
        return item, True
    return str(getattr(item, "name", "")), getattr(item, "kind", "files") == "files"


def base_and_label(inputs, suffix):
    """The base and label of a host name for an output with ``suffix``.

    The base is the stem of the user's first original input with that suffix, else of the
    first input, else ``Aevra``; the label is " - bản sửa" when an input has the suffix.
    """
    listed = [input_name(item) for item in inputs or ()]
    listed = [(name, original) for name, original in listed if name]
    same = [name for name, _ in listed if suffix and split_suffix(name)[1] == suffix]
    originals = [name for name, original in listed if original]
    chosen = next(
        (name for name in originals if suffix and split_suffix(name)[1] == suffix),
        None,
    )
    if chosen is None and listed:
        chosen = (originals or [name for name, _ in listed])[0]
    base = clean_base(split_suffix(chosen)[0]) if chosen else DEFAULT_BASE
    return base, EDIT_LABEL if same else RESULT_LABEL


def fitted(stem, tail):
    """``stem + tail`` within NAME_BYTES UTF-8 bytes; the stem is cut, the tail kept."""
    room = NAME_BYTES - len(tail.encode("utf-8"))
    return utf8_cut(stem, room).rstrip(" ") + tail


def unique(stem, dot_suffix, taken, outputs=()):
    """The first free name ``stem[ N]<dot_suffix>`` (N ≥ 2), folded against ``taken``.

    A name is also not free when it contains, or is contained in, one of ``outputs`` (the
    turn's other output names, stored or refused): a refused name inside a stored host name
    ("kết quả.xlsx" in "hop dong - kết quả.xlsx") would make host text name a refused file.
    """
    used = {fold(name) for name in taken or () if isinstance(name, str)}
    nested = [fold(name) for name in outputs or () if isinstance(name, str)]
    nested = [name for name in nested if name]

    def clashes(candidate):
        folded = fold(candidate)
        return folded in used or any(
            folded in other or other in folded for other in nested
        )

    candidate = fitted(stem, dot_suffix)
    number = 2
    while clashes(candidate):
        candidate = fitted(stem, f" {number}{dot_suffix}")
        number += 1
    return candidate


def kept_stem(stem):
    """A user-typed stem as a valid download name: no control, format or unsafe characters.

    Each such character becomes a space, spaces collapse, and leading or trailing spaces and
    dots go, so ``artifact_store.display_name`` accepts the kept name.
    """
    text = unicodedata.normalize("NFC", str(stem))
    text = "".join(
        " " if unicodedata.category(char)[0] == "C" else char for char in text
    )
    text = " ".join(UNSAFE.sub(" ", text).split())
    return text.strip(" .")


def earlier_copies(name):
    """The names of the copies that came before the host copy ``name``.

    "A - bản sửa 3.xlsx" follows "A - bản sửa.xlsx" and "A - bản sửa 2.xlsx". A long
    conversation may no longer name them, and a new copy must not take their names.
    """
    stem, suffix = split_suffix(unicodedata.normalize("NFC", str(name)))
    match = COPY_NUMBER.search(stem)
    if match is None:
        return ()
    last = min(int(match["number"]), COPIES)
    base, dot_suffix = stem[: match.start()], f".{suffix}" if suffix else ""
    return tuple(
        f"{base}{'' if number == 1 else f' {number}'}{dot_suffix}"
        for number in range(1, last)
    )


def host_output_name(program_name, inputs, user_texts, taken, outputs=()):
    """Return (name, renamed) for one output a files-layout program wrote.

    ``inputs`` are the run's inputs (user uploads first), ``user_texts`` the raw text of
    every ``role=user`` message, ``taken`` the names already used (inputs, outputs of this
    turn, names the conversation holds) and ``outputs`` the turn's other output names,
    stored or refused (see ``unique``). ``renamed`` is True when the host chose the name; a
    kept user name is cleaned of characters a download name may not carry and may still
    get a collision number.
    """
    name = unicodedata.normalize("NFC", str(program_name))
    stem, suffix = split_suffix(name)
    dot_suffix = f".{suffix}" if suffix else ""
    if suffix and user_named(stem, user_texts):
        cleaned = kept_stem(stem)
        if cleaned and user_named(cleaned, user_texts):
            kept = unique(cleaned, dot_suffix, taken, outputs)
            return kept, fold(kept) != fold(name)
    base, label = base_and_label(inputs, suffix)
    return unique(base + label, dot_suffix, taken, outputs), True
