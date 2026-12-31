"""Keep stray East Asian characters out of files and answers written in another language.

CORE sometimes slips a Chinese word into Vietnamese text. An instruction lowers the odds but
cannot rule it out, so the response schema of a file plan refuses those characters: llama.cpp
compiles the ``pattern`` of a string into its sampling grammar. A chat answer is not limited
while it is written; ``apps.harness.stray_script`` rewrites its affected lines. Both rules are
lifted when the owner asks for such a language or gives text written in one.
"""

import re
import unicodedata

from src.application.services.earlier_files import EARLIER_FILES
from src.application.services.source_check import owner_words

# Radicals to CJK punctuation, kana, ideographs, Hangul, compatibility and full-width forms,
# and the rare ideographs beyond the basic plane, which CORE reached for once the common ones
# were refused. Squared units such as "㎡" stay allowed.
EAST_ASIAN = (
    "\u1100-\u11ff\u2e80-\u303f\u3040-\u312f\u3130-\u318f\u3400-\u9fff\ua960-\ua97f"
    "\uac00-\ud7ff\uf900-\ufaff\ufe30-\ufe4f\uff00-\uffef\U00020000-\U0003ffff"
)
FOUND = re.compile(f"[{EAST_ASIAN}]")
# Cyrillic, Armenian, Hebrew, Arabic, the scripts of India, Thai and Lao: a story got "сутул" in
# the middle of a Vietnamese sentence (measured 2026-12-29). Greek stays, for formulas.
OTHER_SCRIPTS = "\u0400-\u06ff\u0900-\u0eff"
OTHER_FOUND = re.compile(f"[{OTHER_SCRIPTS}]")
# English "thai" and "lao" stay out: "mang thai" and "lao động" are Vietnamese.
OTHER_ASKED = re.compile(
    r"\b(?:(?:tiếng|chữ) (?:nga|ukraina|bungari|ả rập|do thái|ba tư|thái|lào|hindi|phạn|khmer)"
    r"|tieng (?:nga|ukraina|bungari|a rap|do thai|ba tu|thai|lao|hindi|phan|khmer)"
    r"|song ngữ|đa ngữ|russian|ukrainian|bulgarian|arabic|hebrew|persian|hindi|sanskrit"
    r"|cyrillic)\b"
)
# The JSON string body: a plain character outside those ranges, or one JSON escape. A \u
# escape is left out: CORE writes characters directly, and one could spell a refused character.
PATTERN = r'^([^"\\\x7F\x00-\x1F' + EAST_ASIAN + r']|[\\]["\\bfnrt])*$'
# One paragraph: no line break, no straight quote, no backslash. With a line break allowed, CORE
# put a whole story into one item and repeated its end until the answer was cut (2026-12-28).
# It may run on until the whole answer is cut, so it has an end as well.
LINE_CAP = 900
ONE_LINE = r'^[^"\\\x7F\x00-\x1F]{1,1800}$'
# The same without quotation marks of any kind: a story and a script write speech with a dash or
# a name, and an essay must not quote from memory. "***" stands between two scenes.
NO_QUOTES = r'^([*]{3}|[^"\\\x7F\x00-\x1F*“”‘’' + "'" + "]{1," + str(LINE_CAP) + "})$"
# What a narrator tells: no dash either, for behind a dash stands what a character says.
NO_SPEECH = NO_QUOTES.replace("*“", r"\x2D–—*“")
# What one character says at a time: with no least length CORE let twins answer each other in
# single words for a whole scene (measured 2026-12-29).
SPOKEN_LINE = r'^[^"\\\x7F\x00-\x1F*“”‘’' + "'" + "]{16,400}$"
# Words that ask for the script. Diacritics matter: "chủ nhật" (Sunday) is not "chữ Nhật".
ASKED = re.compile(
    r"\b(?:tiếng (?:trung|hoa|hán|nhật|hàn|tàu|quảng đông)|tieng (?:trung|nhat|han)"
    r"|(?:chữ|từ|gốc|ký tự|kí tự) (?:trung|hán|nôm|nho|nhật|hàn|tàu)|tượng hình"
    r"|(?:hoa|hán|nhật|hàn) ngữ|hán (?:tự|văn|nôm)|trung văn"
    r"|(?:giản|phồn) thể"
    r"|(?:việt|anh)\s*[-\u2013/]\s*(?:trung|hoa|hán|nhật|hàn)"
    r"|(?:trung|hoa|hán|nhật|hàn)\s*[-\u2013/]\s*(?:việt|anh)|hán việt"
    r"|chinese|mandarin|cantonese|japanese|korean|kanji|hiragana|katakana|hangul"
    r"|pinyin|hsk|jlpt|topik)\b"
)
# A chat about these places may well quote a name or a word; a file about them rarely does.
TOPIC = re.compile(
    r"\b(?:trung quốc|trung hoa|đài loan|hồng kông|nhật bản|hàn quốc|triều tiên"
    r"|người (?:hoa|trung|nhật|hàn)|china|taiwan|hong kong|japan|korea)\b"
)
# "đừng chèn chữ Hán" names the script to keep it out.
REFUSED = re.compile(
    r"\b(?:không|đừng|tránh|cấm|chớ)(?: (?:được|nên|cần|có))?"
    r" (?:dùng|sử dụng|chèn|viết|lẫn|xen|ghi|thêm|để|trả lời)[^.,;:!?]{0,25}?"
    + ASKED.pattern
)
# A web page often lists its other languages; only a source largely in the script counts.
SOURCE_SHARE = 0.05
# How the chat route encodes an attachment (``attachment_evidence``).
ATTACHED = "Attached file: "
# Heads the one line a local model wrote about an attached picture. The chat sees that line,
# never the picture: the label keeps it from guessing further details.
DESCRIPTION_LABEL = (
    "Mô tả hình ảnh (mô hình thị giác local tự viết, có thể sai; chi tiết không nêu ở đây thì "
    "chưa biết):"
)
# Any wording of the note in brackets: conversations keep the label they were read with.
# Heads the reply of a second look at that picture (ADR-201 §2.3): two lines the model wrote.
LOOK_LABEL = (
    "Xem lại chính bức ảnh này cho câu hỏi hiện tại (mô hình thị giác local; nếu khác phần mô tả "
    "thì tin phần này, còn chữ và số thì tin phần đã chép; nếu người dùng nói khác thì không hùa "
    "theo, trả lời đúng như phần này):"
)
DESCRIBED = re.compile(
    r"Mô tả hình ảnh \([^()\n]*\):\n[^\n]*"
    rf"|{re.escape(LOOK_LABEL)}\nHỏi: [^\n]*\nThấy: [^\n]*"
)


# How the evidence names a picture the user attached in an earlier message (ADR-201 §2.3).
EARLIER_PICTURE = (
    "Picture the user attached in an earlier message, for questions about it only: "
)


def split_earlier_pictures(evidence):
    """Split encoded evidence into (everything else, earlier pictures), each in its order."""
    head = EARLIER_PICTURE.encode("utf-8")
    items = [bytes(item) for item in evidence]
    return (
        [item for item in items if not item.startswith(head)],
        [item for item in items if item.startswith(head)],
    )


def normal(text):
    """Return the text composed, in lower case and with single spaces."""
    return " ".join(unicodedata.normalize("NFC", text).lower().split())


def wants_east_asian(words, sources=()):
    """Tell whether the file may hold East Asian characters.

    ``words`` is what the owner wrote or attached: one such character, or a word that asks
    for the script, is enough; a model's description of an attached picture is not the
    owner's. ``sources`` are read results, judged by their share.
    """
    if any(
        FOUND.search(text) or ASKED.search(REFUSED.sub(" ", normal(text)))
        for text in (DESCRIBED.sub(" ", text) for text in words)
    ):
        return True
    return any(
        len(FOUND.findall(text)) > SOURCE_SHARE * len(text) for text in sources if text
    )


def chat_wants_east_asian(messages, evidence=(), rules=()):
    """Tell whether a chat answer may hold East Asian characters.

    ``evidence`` is the turn's encoded evidence: an attachment counts as the owner's own
    text, a tool or library result as a source. ``rules`` are the owner's standing
    instructions and the selected skill.
    """
    texts = [
        item.decode("utf-8", "replace") if isinstance(item, bytes) else str(item)
        for item in evidence or ()
    ]
    own = (ATTACHED, EARLIER_PICTURE, EARLIER_FILES)
    attached = [text for text in texts if text.startswith(own)]
    asked = owner_words(messages)
    if TOPIC.search(normal(REFUSED.sub(" ", normal(asked)))):
        return True
    return wants_east_asian(
        [asked, *attached, *(str(rule) for rule in rules if rule)],
        [text for text in texts if not text.startswith(own)],
    )


def stray_scripts(words):
    """The characters a file must not get: East Asian ones, and others nobody asked for."""
    if any(
        OTHER_FOUND.search(text) or OTHER_ASKED.search(normal(text)) for text in words
    ):
        return EAST_ASIAN
    return EAST_ASIAN + OTHER_SCRIPTS


def without_east_asian(schema, refused=EAST_ASIAN):
    """Return a copy of a response schema whose free strings refuse the characters ``refused``."""
    if type(schema) is list:
        return [without_east_asian(item, refused) for item in schema]
    if type(schema) is not dict:
        return schema
    if type(schema.get("type")) is list and "string" in schema["type"]:
        rest = {key: value for key, value in schema.items() if key != "type"}
        return {
            "anyOf": [
                without_east_asian({**rest, "type": t}, refused) for t in schema["type"]
            ]
        }
    if schema.get("type") == "string" and schema.get("pattern") in (
        ONE_LINE,
        NO_QUOTES,
        NO_SPEECH,
        SPOKEN_LINE,
    ):
        # The class of allowed characters is the last one: "]+" or "]{1,900}".
        head, tail = schema["pattern"].rsplit("]", 1)
        closed = f"{head}{refused}]{tail}"
        return {**schema, "pattern": closed}
    if schema.get("type") == "string" and not {"enum", "const", "pattern"} & set(
        schema
    ):
        return {**schema, "pattern": PATTERN.replace(EAST_ASIAN, refused)}
    return {key: without_east_asian(value, refused) for key, value in schema.items()}
