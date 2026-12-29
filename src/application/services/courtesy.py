"""Tell a greeting or thanks from a message that something in the conversation answers."""

import re

from src.application.services.creation_intent import LETTER
from src.application.services.passage_guard import fold

GREETING_WORDS = frozenset(
    "chào xin hello hi hey cảm ơn cám thanks thank you bye tạm biệt good morning night "
    "afternoon evening".split()
)
_WORD = re.compile(rf"{LETTER}+(?:'{LETTER}+)?")

# Words that only soften a greeting or thanks, folded; "có" and "ok" are answers, not courtesy.
_COURTESY = frozenset(fold(word) for word in GREETING_WORDS) | frozenset(
    "ban nhe nha nhieu a em anh chi minh toi rat lam very much so you".split()
)


def only_courtesy(text) -> bool:
    """Whether the text only greets or thanks, so nothing in the conversation answers it."""
    words = _WORD.findall(fold(text)) if isinstance(text, str) else []
    known = {fold(word) for word in GREETING_WORDS}
    return any(word in known for word in words) and _COURTESY.issuperset(words)
