"""The folded text of what a new file is written from, folded once.

Every paragraph and cell of a plan is checked against the same few sources. Folding goes
through each character, and four long files were folded again for each of 120 texts: the app
stood still for more than ten seconds (measured 2026-12-31).
"""

from functools import lru_cache

from src.application.services.file_claim_guard import fold

# A plan is checked against at most a few texts: the user's words, the files, both together.
SOURCES = 4


@lru_cache(maxsize=SOURCES)
def source_fold(text):
    """``fold`` of a source."""
    return fold(text)
