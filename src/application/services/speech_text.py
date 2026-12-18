"""Split the owner's words into bounded pieces for the preset-voice reading worker (ADR-227 WP16).

The retained Truc Ly reading path (src/infrastructure/voice) takes at most eight sentences of at
most 256 normalized characters and 20 s of audio per call, and refuses control characters. Text
normalization (numbers, dates) can lengthen a sentence several times, so pieces stay far below
those limits: whole sentences grouped up to PIECE_CHARS characters and PIECE_SENTENCES sentences,
a long sentence split at clause commas, then at word boundaries. Nothing is translated or
rewritten; only whitespace is collapsed.
"""

import re
import unicodedata

PIECE_CHARS = 160
PIECE_SENTENCES = 4
MAX_PIECES = 12
SENTENCE_END = re.compile(r"(?<=[.!?…;:])\s+")
CLAUSE_END = re.compile(r"(?<=,)\s+")
SPACE = re.compile(r"\s+")


def clean(text):
    """Collapse whitespace; refuse other control or format characters."""
    if type(text) is not str:
        raise ValueError("speech_text_invalid")
    for char in text:
        if char in "\n\r\t":
            continue
        if unicodedata.category(char) in ("Cc", "Cf", "Cs", "Co", "Cn"):
            raise ValueError("speech_text_invalid")
    value = SPACE.sub(" ", text).strip()
    if not value:
        raise ValueError("speech_text_invalid")
    return value


def split_long(sentence, limit):
    """Split one over-long sentence at clause commas, then at word boundaries."""
    parts = []
    for clause in CLAUSE_END.split(sentence):
        if len(clause) <= limit:
            parts.append(clause)
            continue
        current = ""
        for word in clause.split(" "):
            if len(word) > limit:
                raise ValueError("speech_text_invalid")
            candidate = f"{current} {word}".strip()
            if len(candidate) > limit:
                parts.append(current)
                current = word
            else:
                current = candidate
        if current:
            parts.append(current)
    return parts


def speech_pieces(
    text, *, limit=PIECE_CHARS, sentences=PIECE_SENTENCES, max_pieces=MAX_PIECES
):
    """Return the ordered pieces to synthesize, or raise ValueError with a finite reason."""
    value = clean(text)
    units = []
    for sentence in SENTENCE_END.split(value):
        units.extend(
            split_long(sentence, limit) if len(sentence) > limit else [sentence]
        )
    pieces, current, count = [], "", 0
    for unit in units:
        candidate = f"{current} {unit}".strip()
        if current and (len(candidate) > limit or count >= sentences):
            pieces.append(current)
            current, count = unit, 1
        else:
            current, count = candidate, count + 1
    if current:
        pieces.append(current)
    if len(pieces) > max_pieces:
        raise ValueError("speech_text_too_long")
    return tuple(pieces)
