"""Whether the user's own latest message asks to edit a file (ADR-230 §16).

Read on turns that offer ``file.edit_plan`` only. It never reads file or tool text, and it
grants nothing: it lets the loop ask once more for the edit call and keeps an answer from
claiming an edit that never ran.
"""

from __future__ import annotations

import re
import unicodedata

from src.application.services.file_claim_guard import fold

# ADR-230 §16: the user's own words ask for an edit. Accented text is matched accented, so
# "đội" is not "đổi"; only text typed without accents is matched folded.
EDIT_WORDS = (
    "thêm|chèn|chen|sửa|xóa|xoá|bỏ|gỡ|thay|đổi|cập nhật|chỉnh|điều chỉnh|nhân đôi|nhân bản|"
    "sao chép|hoán đổi|đảo|chuyển|dời|đưa|điền|ghi|định dạng|gộp|tách"
)
EDIT_ENGLISH = (
    "add|insert|edit|update|change|replace|delete|remove|rename|duplicate|swap|move|fix|"
    "correct|format"
)
EDIT_ASK = re.compile(rf"\b(?:{EDIT_WORDS}|{EDIT_ENGLISH})\b")
EDIT_ASK_PLAIN = re.compile(rf"\b(?:{fold(EDIT_WORDS)}|{EDIT_ENGLISH})\b")
# A question is an edit request only when it is a polite one ("sửa giúp mình được không?").
POLITE_ASK = re.compile(
    r"\b(?:giup|gium|dum|ho|duoc khong|duoc chu|nhe|please|can you|could you)\b"
)
HOW_ASK = re.compile(
    r"\b(?:lam sao|the nao|cach|bang cach nao|how|why|tai sao|vi sao)\b"
)
# Quoted text and file names are content, not the request's own words.
QUOTED_SPAN = re.compile(r"\"[^\"]*\"|“[^”]*”|‘[^’]*’|«[^»]*»|`[^`]*`")


def asks_edit(text) -> bool:
    """True when the user's own message asks to change a file (ADR-230 §16)."""
    if not isinstance(text, str) or not text.strip():
        return False
    spoken = unicodedata.normalize("NFC", QUOTED_SPAN.sub(" ", text)).lower()
    plain = fold(spoken)
    if "?" in spoken and (HOW_ASK.search(plain) or not POLITE_ASK.search(plain)):
        return False
    if plain == " ".join(spoken.split()):
        return EDIT_ASK_PLAIN.search(plain) is not None
    return EDIT_ASK.search(spoken) is not None
