"""Name generated media artifacts from the owner's own words without paths or control syntax."""

import re
import unicodedata

SLUG_CHARS = 40


def slug(text):
    """Return an ASCII slug of the text: diacritics dropped, words joined by hyphens, <= 40 chars."""
    if not isinstance(text, str):
        return ""
    folded = unicodedata.normalize("NFKD", text.replace("đ", "d").replace("Đ", "D"))
    plain = "".join(
        character for character in folded if not unicodedata.combining(character)
    )
    words = re.findall(r"[a-z0-9]+", plain.lower())
    result = ""
    for word in words:
        candidate = f"{result}-{word}" if result else word
        if len(candidate) > SLUG_CHARS:
            break
        result = candidate
    if not result and words:
        result = words[0][:SLUG_CHARS]
    return result


def media_artifact_name(prefix, suffix, text):
    """Return ``<prefix>-<slug>.<suffix>``, or ``<prefix>.<suffix>`` when the text has no ASCII word."""
    stem = slug(text)
    return f"{prefix}-{stem}.{suffix}" if stem else f"{prefix}.{suffix}"
