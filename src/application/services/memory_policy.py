"""Pure rules shared by the memory store, the extractor and the routes (ADR-207).

Kinds and origins, the taint gate, the secret filter, entry text normalization and the
match keys used for deduplication and grounding. Nothing here reads files or logs text.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from uuid import UUID

from src.application.services import capabilities

KINDS = ("about_user", "preference", "project", "fact")
KIND_RANK = {kind: rank for rank, kind in enumerate(KINDS)}
ORIGINS = ("auto", "explicit", "owner_edit")
GLOBAL_SCOPE = "global"
SCOPE_PATTERN = re.compile(r"^(?:global|project:[0-9a-f-]{36})$")
MAX_ENTRY_CHARS = 500
# The Markdown note behind an entry (ADR-262).
MAX_NOTE_CHARS = 2000

# Tools whose output is not outside content: the host computes it, or it only creates a file
# from the user's own request (capability registry; doc.create_pdf and deck.create_pptx were
# made untainted by the owner's D3 decision, ADR-210 §19 question 3).
UNTAINTED_AGENT_TOOLS = capabilities.untainted_agent()
UNTAINTED_EXPLICIT_TOOLS = capabilities.untainted_explicit()


class MemoryError(Exception):
    """Carry a finite memory failure code and HTTP status, never the memory text."""

    def __init__(self, code: str, status: int = 422):
        self.code, self.status = code, status
        super().__init__(code)


def _field(step, name):
    if isinstance(step, Mapping):
        return step.get(name)
    return getattr(step, name, None)


def turn_tainted(*, attachments: int, explicit_tool: str | None, agent_steps) -> bool:
    """Return whether the turn could read text that is not the user's own words (section 3.3)."""
    if isinstance(attachments, int) and attachments > 0:
        return True
    if explicit_tool is not None and explicit_tool not in UNTAINTED_EXPLICIT_TOOLS:
        return True
    for step in agent_steps or ():
        if (
            _field(step, "state") == "completed"
            and _field(step, "tool") not in UNTAINTED_AGENT_TOOLS
        ):
            return True
    return False


def fold(text: str) -> str:
    """Casefold and strip Vietnamese diacritics (đ becomes d), keeping every other character."""
    decomposed = unicodedata.normalize("NFD", text.casefold())
    stripped = "".join(
        char for char in decomposed if unicodedata.category(char) != "Mn"
    )
    return stripped.replace("đ", "d")


_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_JWT = re.compile(r"\beyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}")
_PROVIDER_TOKENS = tuple(
    re.compile(pattern)
    for pattern in (
        r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}",
        r"\bgh[pousr]_[A-Za-z0-9]{20,}",
        r"\bgithub_pat_\w{20,}",
        r"\bxox[abprs]-[\w-]{10,}",
        r"\bAKIA[0-9A-Z]{16}\b",
        r"\bAIza[\w-]{30,}",
        r"\bhvs\.[\w-]{20,}",
        r"\bglpat-[\w-]{20,}",
    )
)
# Matched on folded text, so "Mật khẩu là ..." and "MAT KHAU: ..." are the same.
_ASSIGN = r"\s*(?:la\b|:|=|is\b)\s*"
# Up to four qualifier words between the keyword and "là": "mật khẩu wifi nhà mình là ...".
_QUALIFIERS = r"(?:\s+[^\s:=]{1,24}){0,4}?"
_CREDENTIAL = re.compile(
    r"\b(?:password|passwd|pwd|passcode|pass|pw|mk|mat khau|ma pin|pin|otp|token"
    r"|api[ _]?key|apikey|secret|khoa bi mat|private key|seed phrase|recovery phrase)\b"
    + _ASSIGN
    + r"\S{4,}"
)
# Unambiguous credential words take qualifiers with any value of four or more characters.
_CREDENTIAL_QUALIFIED = re.compile(
    r"\b(?:password|passwd|passcode|mat khau|ma pin|ma bao mat|ma otp|api[ _]?key|apikey"
    r"|khoa bi mat|private key|seed phrase|recovery phrase)\b"
    + _QUALIFIERS
    + _ASSIGN
    + r"\S{4,}"
)
# Short or everyday words ("pass" also means "hand over") need a value that looks like a
# credential: a digit or symbol, or one unbroken run of eight or more characters.
_CREDENTIAL_SHORT = re.compile(
    r"\b(?:pass|pwd|pw|mk|otp|token|secret)\b"
    + _QUALIFIERS
    + _ASSIGN
    + r"(?:\S*(?:\d|_|[^\w\s])\S*|\S{8,})"
)
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
# A bank name or "của mình" may sit between the keyword and the number: "STK VCB: 0123...".
_BANK = re.compile(
    r"(?:so tai khoan|\bstk\b|\bso tk\b|tai khoan ngan hang|\btk ngan hang|bank account"
    r"|account number|\biban\b)(?:\s+[^\s\d:=]{1,24}){0,4}?\s*(?:la\b|:|=|is\b)?\s*"
    r"(?:[a-z]{2})?\d[\d\s.-]{5,}"
)
_ENTROPY = re.compile(r"[A-Za-z0-9_\-+/=]{32,}")


def _luhn(digits: str) -> bool:
    total = 0
    for position, char in enumerate(reversed(digits)):
        value = int(char)
        if position % 2:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def secret_reason(text: str) -> str | None:
    """Return the code of the first secret-like value in text, or None (section 3.5)."""
    if not isinstance(text, str) or not text:
        return None
    text = unicodedata.normalize("NFC", text)
    if _PRIVATE_KEY.search(text):
        return "private_key"
    if _JWT.search(text):
        return "jwt"
    if any(pattern.search(text) for pattern in _PROVIDER_TOKENS):
        return "provider_token"
    folded = fold(text)
    if any(
        pattern.search(folded)
        for pattern in (_CREDENTIAL, _CREDENTIAL_QUALIFIED, _CREDENTIAL_SHORT)
    ):
        return "credential_assignment"
    for match in _CARD.finditer(text):
        digits = re.sub(r"[ -]", "", match.group())
        if 13 <= len(digits) <= 19 and _luhn(digits):
            return "card_number"
    if _BANK.search(folded):
        return "bank_account"
    for match in _ENTROPY.finditer(text):
        token = match.group()
        if (
            any(char.isdigit() for char in token)
            and any(char.islower() for char in token)
            and any(char.isupper() for char in token)
        ):
            return "high_entropy"
    return None


def normalize_entry_text(text) -> str:
    """Return NFC single-line entry text, or raise memory_input_invalid / memory_entry_too_long."""
    if not isinstance(text, str):
        raise MemoryError("memory_input_invalid")
    try:
        text.encode("utf-8")
    except UnicodeError:
        raise MemoryError("memory_input_invalid") from None
    value = " ".join(unicodedata.normalize("NFC", text).split())
    if not value or any(unicodedata.category(char) == "Cc" for char in value):
        raise MemoryError("memory_input_invalid")
    if len(value) > MAX_ENTRY_CHARS:
        raise MemoryError("memory_entry_too_long")
    return value


def normalize_note_text(text) -> str:
    """Return the NFC Markdown of a note ("" for none), or raise a finite memory error.

    Lines stay lines; other control characters and secrets are refused.
    """
    if not isinstance(text, str):
        raise MemoryError("memory_input_invalid")
    try:
        text.encode("utf-8")
    except UnicodeError:
        raise MemoryError("memory_input_invalid") from None
    value = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    value = "\n".join(line.expandtabs(4).rstrip() for line in value.split("\n"))
    value = re.sub(r"\n{3,}", "\n\n", value).strip()
    if any(unicodedata.category(char) == "Cc" and char != "\n" for char in value):
        raise MemoryError("memory_input_invalid")
    if len(value) > MAX_NOTE_CHARS:
        raise MemoryError("memory_note_too_long")
    if secret_reason(value) is not None:
        raise MemoryError("memory_secret_refused")
    return value


_FACT_PARTICLES = re.compile(
    r"(?:[\s,]+(?:nhé|nha|nhá|nhen|nghen|ạ))+\s*([.!]*)\s*$", re.IGNORECASE
)
_FACT_SUBJECT = re.compile(
    r"^(?:mình|tôi|tớ|tui)\s+(?!(?:và|với|cùng)\b)", re.IGNORECASE
)
_FACT_POSSESSIVE = re.compile(r"\bcủa\s+(?:mình|tôi|tớ|tui)\b", re.IGNORECASE)


def owner_fact_text(text: str) -> str:
    """Rewrite the user's first-person sentence as a memory entry about the user.

    "Mình thích trà xanh nhé" becomes "Người dùng thích trà xanh.", so the <memory> block
    never reads as Aevra speaking about itself. Only the host's fallback save uses it; text
    without a Vietnamese first-person subject keeps its words.
    """
    value = unicodedata.normalize("NFC", text or "").strip()
    value = _FACT_PARTICLES.sub(lambda match: match.group(1), value).strip()
    value = _FACT_SUBJECT.sub("Người dùng ", value)
    value = _FACT_POSSESSIVE.sub("của người dùng", value)
    if value and value[-1] not in ".!?":
        value += "."
    return value


def match_key(text: str) -> str:
    """Return the comparison key: folded, without punctuation, single spaces."""
    if not isinstance(text, str):
        return ""
    folded = fold(unicodedata.normalize("NFC", text))
    return " ".join(re.sub(r"[^\w\s]|_", " ", folded).split())


def similarity(first: str, second: str) -> float:
    """Return the token Jaccard similarity of two texts' match keys."""
    left, right = set(match_key(first).split()), set(match_key(second).split())
    if not left and not right:
        return 1.0
    return len(left & right) / len(left | right)


# Words that carry no fact on their own (folded forms); grounding needs a real content word.
STOPWORDS = frozenset(
    (
        "the and for are was were with that this you your have has had not but from they"
        " she him her his its our can will would what who how why when where which about"
        " into than then them there their also just very user users name"
        " toi minh ban cua cho voi nay kia nhung cac mot nhe nha khong duoc rat cung thi"
        " hay nhu vay con roi dang nhieu nguoi dung nho giup hoi"
    ).split()
)


def content_tokens(text: str) -> frozenset[str]:
    """Return the match-key tokens of at least three characters that are not stopwords."""
    return frozenset(
        token
        for token in match_key(text).split()
        if len(token) >= 3 and token not in STOPWORDS
    )


# Short function words that cannot ground a fact on their own, even in a word pair.
FUNCTION_WORDS = STOPWORDS | frozenset(
    "la va co o de di ve se da ma a i is am an of to in on at my me be".split()
)


# Specific English and Vietnamese words with the same meaning, matched on match keys. A saved
# entry may be written in the other language than the user's message (the extractor is told
# not to, but a 9B model sometimes does), so these name the same concept on both sides. Only
# narrow nouns are listed: language names and a few common answer-style and occupation
# words; generic verbs such as "like" / "thích" are left out so they never ground a fact on
# their own.
_EQUIVALENTS = tuple(
    (concept, re.compile(pattern))
    for concept, pattern in (
        ("~lang:vi", r"\b(?:vietnamese|tieng viet)\b"),
        ("~lang:en", r"\b(?:english|tieng anh)\b"),
        ("~lang:ja", r"\b(?:japanese|tieng nhat)\b"),
        ("~lang:zh", r"\b(?:chinese|mandarin|tieng trung|tieng hoa)\b"),
        ("~lang:ko", r"\b(?:korean|tieng han)\b"),
        ("~lang:fr", r"\b(?:french|tieng phap)\b"),
        ("~lang:de", r"\b(?:german|tieng duc)\b"),
        ("~short", r"\b(?:short|shorter|concise|brief|ngan gon)\b"),
        ("~detailed", r"\b(?:detailed|in detail|chi tiet)\b"),
        ("~answer", r"\b(?:answers?|repl(?:y|ies)|responses?|tra loi|cau tra loi)\b"),
        ("~engineer", r"\b(?:engineer|ky su)\b"),
        ("~developer", r"\b(?:developer|programmer|lap trinh vien)\b"),
        ("~student", r"\b(?:student|sinh vien|hoc sinh)\b"),
        ("~teacher", r"\b(?:teacher|giao vien)\b"),
        ("~doctor", r"\b(?:doctor|bac si)\b"),
        ("~project", r"\b(?:projects?|du an)\b"),
    )
)


def grounding_keys(text: str) -> frozenset[str]:
    """Return what a saved text must share with the user's words to count as theirs.

    Content tokens, tokens with a digit, and adjacent word pairs whose two words are not
    function words: short Vietnamese facts ("Mình là kỹ sư", "Tôi họ Lê") are built from
    two-letter syllables that content_tokens alone drops. Proper nouns and numbers keep
    their match key in both languages; ``_EQUIVALENTS`` adds a shared concept key for a few
    narrow words, so "I prefer answers in Vietnamese" grounds "Thích trả lời bằng tiếng
    Việt." while an invented fact still shares nothing with the user's words.
    """
    key = match_key(text)
    tokens = key.split()
    pairs = {
        f"{left} {right}"
        for left, right in zip(tokens, tokens[1:])
        if left not in FUNCTION_WORDS and right not in FUNCTION_WORDS
    }
    digits = {token for token in tokens if any(char.isdigit() for char in token)}
    concepts = {concept for concept, pattern in _EQUIVALENTS if pattern.search(key)}
    return content_tokens(text) | pairs | digits | concepts


# A statement about the memory itself ("Đã xóa thông tin về con mèo khỏi bộ nhớ.", "Removed
# the cat from memory."), not a fact about the user. Matched on ``_operation_key``: "quên"
# (forget) becomes "forget" before folding, so it never reads as "quen" (used to, familiar).
# Such text is never saved: the extractor's update becomes the delete it describes or is
# dropped, and memory.remember refuses it (live CORE run, 2026-12-08).
_MEMORY_WORD = r"(?:bo nho|tri nho|memory|memories)"
# Hardware and technical senses of "bộ nhớ" / "memory" that a real fact names.
_NOT_MEMORY_STORE = (
    r"(?! (?:card|chip|chips|stick|ngoai|dem|cache|ram|trong|may|dien thoai))"
)
_MEMORY_OPERATION = (
    r"(?:xoa|go bo|go|loai bo|luu|ghi lai|ghi nho|ghi|them|cap nhat|dua"
    r"|remov\w*|delet\w*|eras\w*|forg[eo]t\w*|clear\w*|sav\w*|stor\w*|remember\w*"
    r"|updat\w*|wip\w*|add\w*|put|written|wrote|writ\w*)"
)
# What a removal or forget report names when it does not name the memory: "thông tin về con
# mèo", "chuyện con mèo"; "Đã xóa tài khoản Facebook" names something else and is a fact.
_FORGOTTEN_ITEM = r"(?:thong tin|chuyen|du lieu|ghi nho|ghi chu|muc)"
_REMOVAL_VI = r"(?:xoa|forget|go bo|loai bo)"
_META_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        # An operation that moves something into or out of the memory: "Đã xóa ... khỏi bộ
        # nhớ", "Đã lưu CV vào bộ nhớ", "Removed the cat from memory", "Saved to memory".
        # "Building a memory system that stores facts" and "lưu ảnh vào bộ nhớ ngoài" are
        # facts: the memory is not where the operation goes.
        rf"\b{_MEMORY_OPERATION}\b.*\b(?:khoi|vao|trong|from|to|into|out of) "
        rf"(?:the |your |my |long term |aevra s )?{_MEMORY_WORD}\b{_NOT_MEMORY_STORE}",
        r"\bkhoi (?:bo nho|tri nho)\b",
        # The memory as the subject of the operation: "Memory updated ...", "Bộ nhớ đã được
        # cập nhật".
        r"^(?:the |your |my )?(?:bo nho|tri nho|memory|memories) (?:da duoc |duoc |da |vua "
        r"|was |were |has been |have been |is |are )?(?:cap nhat|xoa|luu|updated|cleared"
        r"|saved|deleted|erased|wiped)\b",
        # A report that something was removed or forgotten, without naming the memory.
        rf"^(?:(?:nguoi dung|aevra|tro ly) )?(?:(?:da|vua|duoc) )?{_REMOVAL_VI} "
        rf"(?:het |di |bo )?{_FORGOTTEN_ITEM}\b",
        rf"\b(?:da|vua|duoc) {_REMOVAL_VI} (?:het |di |bo )?{_FORGOTTEN_ITEM}\b",
        rf"\b{_FORGOTTEN_ITEM}\b.*\b(?:da|duoc|bi) {_REMOVAL_VI}$",
        rf"\b{_FORGOTTEN_ITEM}\b.*\b(?:da|vua) (?:duoc|bi) {_REMOVAL_VI}\b",
        r"\b(?:yeu cau|nho|bao|de nghi) (?:aevra |tro ly |ban |em )?(?:forget|xoa|go bo)\b",
        r"^(?:(?:the )?(?:user|aevra|assistant) )?(?:has |have )?"
        r"(?:removed|deleted|erased|forgotten)\b",
        r"\b(?:has|have|had) been (?:removed|deleted|erased|forgotten|cleared)\b",
        r"\b(?:was|were) (?:removed|deleted|erased|forgotten)$",
        r"\b(?:asked|asks|wants?|wanted|requested|requests) (?:aevra |the assistant |you "
        r"|me |us )?to (?:forget|delete|remove|erase)\b",
        r"\bno longer (?:remembered|stored|saved|kept)\b",
        r"\bkhong con (?:duoc )?(?:luu|ghi nho)(?: lai)?(?: (?:nua|trong (?:bo nho|tri nho)))?$",
    )
)


def _operation_key(text: str) -> str:
    """The match key with "quên" (forget) spelled "forget", so it differs from "quen"."""
    if not isinstance(text, str):
        return ""
    marked = unicodedata.normalize("NFC", text).casefold()
    return match_key(marked.replace("quên", " forget "))


def meta_statement(text: str) -> bool:
    """True when text talks about memory operations instead of stating a fact about the user."""
    key = _operation_key(text)
    return bool(key) and any(pattern.search(key) for pattern in _META_PATTERNS)


# A sentence that opens by reporting a removal ("Đã quên con mèo Mochi.", "Removed the cat.").
# Wider than meta_statement, so it is read only in a turn whose user asked to forget: there
# such a text is the removal itself, while elsewhere "Quên mang ví hoài" is a real fact.
_REMOVAL_REPORT = tuple(
    re.compile(pattern)
    for pattern in (
        rf"^(?:(?:nguoi dung|aevra|tro ly) )?(?:(?:da|vua|duoc) )?{_REMOVAL_VI}\b",
        rf"\b(?:da|duoc|bi) {_REMOVAL_VI}$",
        r"^(?:(?:the )?(?:user|aevra|assistant) )?(?:has |have )?"
        r"(?:removed|deleted|erased|forgot|forgotten|cleared)\b",
        r"\b(?:was|were) (?:removed|deleted|erased|forgotten|cleared)\b",
    )
)


def removal_report(text: str) -> bool:
    """True for a meta statement or a sentence that opens by reporting a removal."""
    key = _operation_key(text)
    return meta_statement(text) or (
        bool(key) and any(pattern.search(key) for pattern in _REMOVAL_REPORT)
    )


# The user asks to forget something or says it is no longer true; "đừng quên" and "don't
# forget" ask the opposite and never match.
_FORGET_INTENT = tuple(
    re.compile(pattern)
    for pattern in (
        r"(?<!\bdung )(?<!\bkhong )(?<!\bchua )(?<!\bdon t )(?<!\bdo not )(?<!\bnever )"
        r"(?<!\bnot )\bforget\b",
        r"\b(?:xoa|go bo|loai bo)\b.*\b(?:bo nho|tri nho|ghi nho|thong tin|chuyen)\b",
        r"\b(?:remove|delete|erase)\b.*\b(?:memory|remember\w*|that|this|fact)\b",
        r"\bkhong con\b(?:.*\bnua\b| dung\b)",
        r"\bno longer (?:true|the case|valid|correct)\b",
        r"\b(?:is not|isn t|not) true (?:any ?more|now)\b",
    )
)


def forget_intent(text: str) -> bool:
    """True when the user's words ask to forget or say a saved fact no longer holds."""
    key = _operation_key(text)
    return bool(key) and any(pattern.search(key) for pattern in _FORGET_INTENT)


def grounded(text: str, user_texts: Iterable[str]) -> bool:
    """True when text shares a grounding key with at least one of the user's own texts."""
    keys = grounding_keys(text)
    return any(keys & grounding_keys(item or "") for item in user_texts)


def _lowered(text) -> str:
    """NFC, casefolded, typographic apostrophes as "'", single spaces."""
    if not isinstance(text, str):
        return ""
    value = unicodedata.normalize("NFC", text).casefold().replace("’", "'")
    return " ".join(value.split())


# One-off timed reminders, alarms and timers (second CORE replay, 2026-12-08): "Nhắc mình
# uống nước sau 30 phút" was saved as a memory entry. Aevra has no scheduler, so such a
# request is neither a memory nor something it can do; "đừng nhắc mình về chuyện đó" and
# "don't remind me" ask the opposite and never match. Read with diacritics: "nhạc" (music)
# folds to the same letters as "nhắc".
_PERSON = r"(?:mình|tôi|em|tớ|tui|anh|chị|con|cháu|bọn mình|chúng mình|tụi mình)"
_REMINDER_REQUEST = tuple(
    re.compile(pattern)
    for pattern in (
        r"(?<!đừng )(?<!không )(?<!chưa )(?<!khỏi )\bnhắc(?: nhở)? (?:(?:giúp|hộ|giùm|dùm)"
        rf" )?{_PERSON}\b",
        r"\b(?:đặt|cài|tạo|hẹn|bật|set)(?: (?:giúp|hộ|cho) [^\s,.;!?]+)?(?: một| cái| 1)?"
        r" (?:báo thức|đồng hồ báo thức|hẹn giờ|bộ hẹn giờ|lời nhắc|lịch nhắc|nhắc nhở)\b",
        r"\bbáo thức\b.*(?:\blúc\b|\bvào\b|\bsau\b|\d)",
        r"\bhẹn giờ\b.*(?:\d|\bphút\b|\bgiây\b|\btiếng\b)",
        rf"\bđánh thức {_PERSON}\b",
        r"(?<!don't )(?<!do not )(?<!never )(?<!not )\bremind (?:me|us)\b",
        r"\bset (?:up )?(?:me )?(?:an? |the |my |one )?(?:alarm|timer|reminder)s?\b",
        r"\bwake (?:me|us)(?: up)?\b",
        r"\b(?:alarm|timer|reminder) (?:for|at|in) \d",
    )
)
# An entry text about a reminder, an alarm, a timer or a time from now.
_REMINDER_TEXT = tuple(
    re.compile(pattern)
    for pattern in (
        r"\bnhắc\b(?! (?:đến|tới|lại|tên))",
        r"\bbáo thức\b",
        r"\bhẹn giờ\b",
        r"\bremind(?:er|ers|ed|s)?\b",
        r"\balarms?\b",
        r"\btimers?\b",
        r"\b(?:sau|trong) \d+ ?(?:phút|giờ|tiếng|giây)\b",
        r"\b\d+ ?(?:phút|tiếng|giây) nữa\b",
        r"\bin \d+ ?(?:minutes?|mins?|hours?|hrs?|seconds?|secs?)\b",
    )
)
# Clause breaks: a reminder clause in a longer message does not hide the facts beside it
# ("Đặt báo thức 6h sáng mai, mình hay ngủ quên").
_CLAUSE_BREAK = re.compile(
    r"[,.;!?\n]+|\s(?:và|rồi|còn|nhưng|với lại|and|then|but|also)\s"
)


# A habit, a past event or a dislike in the same clause before the reminder words tells a
# fact about the user, not a request: "Mẹ hay nhắc mình ăn sáng", "Mình hay đặt báo thức
# lúc 6h", "My mom used to remind me", "Coffee helps wake me up", "You remind me of ...".
_REMINDER_HABIT = re.compile(
    r"\b(?:hay|thường|thường xuyên|luôn|luôn luôn|từng|ghét|sợ|mỗi lần|mỗi khi)\b"
    r"|\b(?:usually|always|often|sometimes|used to|tends? to|hates?|helps|whenever)\b"
)
_REMINDER_OF = re.compile(r"^ of\b")


def _reminder_match(value: str, pattern) -> bool:
    for match in pattern.finditer(value):
        clause = _CLAUSE_BREAK.split(value[: match.start()])[-1]
        if _REMINDER_HABIT.search(clause) or _REMINDER_OF.match(value[match.end() :]):
            continue
        return True
    return False


def reminder_request(text: str) -> bool:
    """True when the text asks for a timed reminder, an alarm or a timer.

    Reminder words after a habit, a past event or a dislike in the same clause ("Mẹ hay
    nhắc mình ăn sáng", "My mom used to remind me") state a fact and never match.
    """
    value = _lowered(text)
    return bool(value) and any(
        _reminder_match(value, pattern) for pattern in _REMINDER_REQUEST
    )


def reminder_text(text: str) -> bool:
    """True when an entry text names a reminder, an alarm, a timer or a time from now."""
    value = _lowered(text)
    return bool(value) and (
        reminder_request(value)
        or any(pattern.search(value) for pattern in _REMINDER_TEXT)
    )


def non_reminder_clauses(text: str) -> list[str]:
    """The clauses of the user's message that do not ask for a reminder."""
    return [
        clause
        for clause in _CLAUSE_BREAK.split(text or "")
        if clause.strip() and not reminder_request(clause)
    ]


def one_off_reminder(text: str, latest_user_text: str) -> bool:
    """True when a text to save is a one-off reminder rather than a fact about the user.

    It is one when it asks for a reminder itself, or when the user's latest message asks
    for one and the text names a reminder or is grounded only in the reminder clauses.
    """
    if reminder_request(text):
        return True
    if not reminder_request(latest_user_text):
        return False
    return reminder_text(text) or not grounded(
        text, non_reminder_clauses(latest_user_text)
    )


# The user corrects an earlier fact (second CORE replay: "không còn làm Go nữa, giờ làm Rust"
# was added beside "Làm backend bằng Go."). Strong cues say the old fact stopped holding;
# weak cues ("giờ", "now") only say what holds today.
_STRONG_CORRECTION = re.compile(
    r"\bkhông còn\b|\bchuyển (?:sang|qua)\b|\bđổi (?:sang|qua|thành)\b|\bthay vì\b"
    r"|\bkhông (?:[^\s,.;!?]+ ){1,4}nữa\b|\bnhầm\b|\bsửa lại\b|\bthật ra\b|\bthực ra\b"
    r"|\bno longer\b|\bnot any ?more\b|\bany ?more\b|\bswitched (?:to|over)\b"
    r"|\bswitching to\b|\bchanged to\b|\bmoved (?:to|over)\b|\binstead of\b|\bactually\b"
)
_WEAK_CORRECTION = re.compile(
    r"(?:^|[,;.:!?]\s*|\b(?:mà|nhưng|còn|và|thì) )giờ\b|\bbây giờ\b|\bhiện (?:giờ|tại|nay)\b"
    r"|\bdạo này\b|\bgiờ (?:đã|đang|thì|chỉ)\b|\bnow\b|\bcurrently\b|\bthese days\b"
)


# Words that add a fact beside the saved ones ("Thật ra mình cũng thích chó", "Actually I
# also like dogs"): the message is never a correction, whatever other cue it has.
_ADDITIVE = re.compile(
    r"\bcũng\b|\bthêm\b|\bngoài ra\b|\balso\b|\btoo\b|\bas well\b|\bin addition\b"
)


def correction_cue(text: str) -> str | None:
    """Return "strong" or "weak" when the user's words correct an earlier fact, else None."""
    value = _lowered(text)
    if not value or _ADDITIVE.search(value):
        return None
    if _STRONG_CORRECTION.search(value):
        return "strong"
    if _WEAK_CORRECTION.search(value):
        return "weak"
    return None


def _subject_tokens(text: str) -> frozenset[str]:
    """Match-key words of two or more letters that are not function words ("go" counts)."""
    return frozenset(
        token
        for token in match_key(text).split()
        if len(token) >= 2 and token not in FUNCTION_WORDS
    )


CORRECTION_STRONG_RATIO = 0.5
CORRECTION_WEAK_RATIO = 0.6


def correction_target(text: str, entries, latest_user_text: str, taken=()):
    """The saved entry a new text corrects, or None.

    Only with a correction cue in the user's latest message (none with an additive word such
    as "cũng" / "also"), never an owner's own entry. With a strong cue the entry must share
    a subject word with the new text and either name something the user's message mentions
    that the new text drops (the old value: "Go" in "không còn làm Go nữa"), or share at
    least two words and half of its words. A weak cue needs two shared words and
    CORRECTION_WEAK_RATIO of the entry's words. The best candidate wins.
    """
    cue = correction_cue(latest_user_text)
    if cue is None:
        return None
    new = _subject_tokens(text)
    said = _subject_tokens(latest_user_text)
    best, best_score = None, 0
    for entry in entries:
        if entry.get("origin") == "owner_edit" or entry.get("id") in taken:
            continue
        old = _subject_tokens(entry.get("text") or "")
        shared = old & new
        if not old or not shared:
            continue
        ratio = len(shared) / len(old)
        named = (old & said) - new
        # Without the old value named, one shared word ("thích", "likes") is a parallel
        # fact ("Thích mèo." / "Thích chó."), never the same one.
        if cue == "strong":
            fits = bool(named) or (
                len(shared) >= 2 and ratio >= CORRECTION_STRONG_RATIO
            )
        else:
            fits = len(shared) >= 2 and ratio >= CORRECTION_WEAK_RATIO
        if not fits:
            continue
        score = len(shared) + 2 * len(named)
        if score > best_score or (
            score == best_score
            and (entry.get("updated_at") or "") > (best.get("updated_at") or "")
        ):
            best, best_score = entry, score
    return best


# The user's message points at earlier content instead of stating the fact ("nhớ giúp mình
# những điều trên", "remember what I just said"): a model text from history is then
# expected not to share the user's words, and only the owner can confirm it.
_EARLIER_REFERENCE = tuple(
    re.compile(pattern)
    for pattern in (
        r"\b(?:điều|những điều|mấy điều|cái|mấy cái|nội dung|thông tin|chuyện|ý|những ý"
        r"|các ý|mấy ý)(?: đó| này| ấy| trên| vừa rồi| bên trên| ở trên)\b",
        r"\bnhững gì\b",
        r"\b(?:ở|bên) trên\b",
        r"\bvừa (?:nói|kể|viết|gửi|nhắc)\b",
        r"\bthe above\b|\babove (?:info|information|points|facts|notes)\b",
        r"\bwhat (?:i|you) (?:just )?(?:said|wrote|told|found|mentioned|sent)\b",
        r"\b(?:remember|save|store|keep) (?:all )?(?:this|that|it|these|those|them)"
        r"(?: for me)?(?: please)?\s*[.!]*$",
        r"\b(?:all|everything) (?:of )?(?:this|that|above)\b",
    )
)


def refers_to_earlier(text: str) -> bool:
    """True when the user's message asks to remember earlier content it does not restate."""
    value = _lowered(text)
    return bool(value) and any(pattern.search(value) for pattern in _EARLIER_REFERENCE)


# Language of a short entry text, by its function words; proper nouns ("Đà Nẵng", "Leiz")
# are read in both languages and decide nothing.
_EN_WORDS = frozenset(
    "is am are was the a an of to in at on for with as and likes like prefers prefer"
    " loves works work lives live wants want uses use user name named called has have"
    " his her their my i answers answer reply replies short concise detailed"
    " building developing working studying project".split()
)
_VI_WORDS = frozenset(
    "là ở và của thích có được người dùng đang làm tên bằng với cho không muốn sống"
    " học dự án trả lời ngắn gọn chi tiết gọi rất hay thường đã sẽ một những các"
    " em anh chị mình tôi".split()
)


def text_language(text: str) -> str | None:
    """Return "vi", "en" or None from the function words of a short text."""
    words = set(re.findall(r"[^\W\d_]+", _lowered(text)))
    vi, en = bool(words & _VI_WORDS), bool(words & _EN_WORDS)
    if vi and not en:
        return "vi"
    if en and not vi:
        return "en"
    return None


def specific_keys(text: str) -> frozenset[str]:
    """Content tokens, tokens with a digit and concept keys: no word pairs."""
    tokens = match_key(text).split()
    digits = {token for token in tokens if any(char.isdigit() for char in token)}
    key = match_key(text)
    concepts = {concept for concept, pattern in _EQUIVALENTS if pattern.search(key)}
    return content_tokens(text) | digits | concepts


def cross_language_match(first: str, second: str) -> bool:
    """True for two texts in different languages that name the same specific thing.

    Used only between texts of one turn: both paraphrase the same user message, so a shared
    proper noun, number or concept ("Leiz", "Python", "~lang:vi") marks one fact written
    twice ("Tên là Leiz." / "Name is Leiz.").
    """
    left, right = text_language(first), text_language(second)
    if left is None or right is None or left == right:
        return False
    return bool(specific_keys(first) & specific_keys(second))


def idf_weights(documents: Iterable[frozenset[str]]) -> dict[str, float]:
    """Return a smoothed inverse document frequency for every token of the documents."""
    rows = list(documents)
    counts: dict[str, int] = {}
    for row in rows:
        for token in row:
            counts[token] = counts.get(token, 0) + 1
    total = len(rows)
    return {
        token: math.log((total + 1) / (count + 1)) + 1.0
        for token, count in counts.items()
    }


@dataclass(frozen=True)
class MemoryTurn:
    """What the tool registry needs to save or propose memory in one agent turn."""

    owner: UUID
    conversation_id: UUID | None
    turn_id: UUID | None
    attachments: int = 0
    explicit: bool = False
    # The user's own latest and previous messages; a save must be grounded in them.
    user_texts: tuple[str, ...] = ()
    # True when the post-turn extractor runs for this turn (core profile with MemoryJobs):
    # a memory.remember text not grounded in the user's words is then left to it, which
    # writes the fact from those words, instead of becoming a proposal (ADR-207 §16).
    extractor: bool = False


@dataclass(frozen=True)
class CompletedTurn:
    """What routes hand to MemoryJobs.turn_completed after a finished turn."""

    owner: UUID
    conversation_id: UUID | None
    turn_id: UUID | None
    user_text: str
    previous_user_text: str
    tainted: bool
    explicit: bool
    agent_saved: bool
    # The texts memory.remember saved or proposed in this turn: the extractor never saves or
    # proposes a paraphrase of them again (one turn, one card).
    agent_texts: tuple[str, ...] = ()
