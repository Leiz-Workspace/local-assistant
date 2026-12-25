"""Keep stray East Asian characters out of files written in another language.

CORE sometimes slips a Chinese word into Vietnamese text. An instruction lowers the odds but
cannot rule it out, so the response schema itself refuses those characters: llama.cpp turns
the ``pattern`` of a string into its sampling grammar. The rule is lifted when the owner asks
for such a language or gives text written in one.
"""

import re
import unicodedata

# Radicals to CJK punctuation, kana, ideographs, Hangul, compatibility and full-width forms.
EAST_ASIAN = (
    "\u1100-\u11ff\u2e80-\u303f\u3040-\u30ff\u3130-\u318f\u3400-\u9fff\ua960-\ua97f"
    "\uac00-\ud7ff\uf900-\ufaff\uff00-\uffef"
)
FOUND = re.compile(f"[{EAST_ASIAN}]")
# The JSON string body: a plain character outside those ranges, or one JSON escape. A \u
# escape is left out: CORE writes characters directly, and one could spell a refused character.
PATTERN = r'^([^"\\\x7F\x00-\x1F' + EAST_ASIAN + r']|[\\]["\\bfnrt])*$'
# Words that ask for the script. Diacritics matter: "chủ nhật" (Sunday) is not "chữ Nhật".
ASKED = re.compile(
    r"\b(?:tiếng (?:trung|hoa|hán|nhật|hàn|quảng đông)|tieng (?:trung|nhat|han)"
    r"|chữ (?:trung|hán|nôm|nhật|hàn)|(?:hoa|hán|nhật|hàn) ngữ|hán tự|trung văn"
    r"|(?:giản|phồn) thể"
    r"|(?:việt|anh)\s*[-\u2013/]\s*(?:trung|hoa|hán|nhật|hàn)"
    r"|(?:trung|hoa|hán|nhật|hàn)\s*[-\u2013/]\s*(?:việt|anh)|hán việt"
    r"|chinese|mandarin|cantonese|japanese|korean|kanji|hiragana|katakana|hangul"
    r"|pinyin|hsk|jlpt|topik)\b"
)
# A web page often lists its other languages; only a source largely in the script counts.
SOURCE_SHARE = 0.05


def normal(text):
    """Return the text composed, in lower case and with single spaces."""
    return " ".join(unicodedata.normalize("NFC", text).lower().split())


def wants_east_asian(words, sources=()):
    """Tell whether the file may hold East Asian characters.

    ``words`` is what the owner wrote or attached: one such character, or a word that asks
    for the script, is enough. ``sources`` are read results, judged by their share.
    """
    if any(FOUND.search(text) or ASKED.search(normal(text)) for text in words):
        return True
    return any(
        len(FOUND.findall(text)) > SOURCE_SHARE * len(text) for text in sources if text
    )


def without_east_asian(schema):
    """Return a copy of a response schema whose free strings refuse East Asian characters."""
    if type(schema) is list:
        return [without_east_asian(item) for item in schema]
    if type(schema) is not dict:
        return schema
    if schema.get("type") == "string" and not {"enum", "const", "pattern"} & set(
        schema
    ):
        return {**schema, "pattern": PATTERN}
    return {key: without_east_asian(value) for key, value in schema.items()}
