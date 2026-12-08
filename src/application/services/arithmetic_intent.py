"""Recognise a user message that is only an arithmetic expression (ADR-203 §18, roadmap 1.3).

The agent loop proposes calc with this expression when the model answers such a message
directly instead of calling calc (live 2026-12-08: CORE added two 13-digit numbers digit by
digit in its reasoning). Only the user's own words are read, never tool results, and the
match is deliberately narrow: a short ask phrase around a body made of numbers, operators
and parentheses. Anything else (dates, phone numbers, prose with numbers) returns None and
the model's answer stands.
"""

import re
import unicodedata

# The longest expression the host proposes; calc itself accepts up to 1024 characters.
MAX_EXPRESSION_CHARS = 256

# Ask words before the expression: "tính giúp mình", "cho mình hỏi", "what is", ...
_LEAD = re.compile(
    r"^(?:(?:bạn\s+ơi|ơi|hãy|làm\s+ơn|please|cho\s+(?:tôi|mình|em)\s+hỏi|"
    r"giúp\s+(?:tôi|mình|em)|hỏi\s+chút)[\s,:]+)*"
    r"(?:(?:tính|tinh)(?:\s+(?:giúp|hộ|dùm|giup|ho))?(?:\s+(?:tôi|mình|em|toi|minh))?|"
    r"calculate|compute|evaluate|what\s+is|what's|how\s+much\s+is)?[\s,:]*"
)
# Ask words after it: "= ?", "bằng bao nhiêu", "là mấy vậy", "equals what", ...
_TRAIL = re.compile(
    r"[\s,]*(?:=\s*)?"
    r"(?:(?:bằng|là|được|bang|la|duoc)\s+(?:bao\s+nhiêu|mấy|bao\s+nhieu|may)|"
    r"equals?(?:\s+what)?)?"
    r"(?:\s*(?:vậy|thế|nhỉ|nhé|nha|ạ|à|vay|the|nhi|nhe))*"
    r"[\s?.!=]*$"
)
_BODY = re.compile(r"[0-9\s.,+\-*/×÷−()^%xX]+")
# A binary operator between two operands; "x" counts only between numbers ("12 x 7").
_OPERATOR = re.compile(r"[\d)%]\s*(?:\*\*|[+\-*/×÷−^]|[xX])\s*[-+−(]*\s*\.?\d")
# "2026-12-08", "8/12/2026" or "8.12.2026" read as dates, not as subtraction or division.
_DATE = re.compile(r"^\s*\d{1,4}\s*([-/.])\s*\d{1,2}\s*\1\s*\d{1,4}\s*$")
# A number written with a leading zero ("0912-345-678") is a phone number or code.
_LEADING_ZERO = re.compile(r"(?<![\d.,])0\d")


def arithmetic_expression(text):
    """Return the expression when the whole message only asks to evaluate it, else None."""
    if not isinstance(text, str):
        return None
    line = unicodedata.normalize("NFC", text).strip()
    if not line or "\n" in line or len(line) > MAX_EXPRESSION_CHARS * 2:
        return None
    lowered = line.lower()
    if len(lowered) != len(line):
        # The ask phrases are matched on the lowered text and cut from the original.
        return None
    start = _LEAD.match(lowered).end()
    end = _TRAIL.search(lowered, start).start()
    body = line[start:end].strip()
    if (
        not body
        or len(body) > MAX_EXPRESSION_CHARS
        or not _BODY.fullmatch(body)
        or not _OPERATOR.search(body)
        or _DATE.match(body)
        or _LEADING_ZERO.search(body)
        or body.count("(") != body.count(")")
    ):
        return None
    return body
