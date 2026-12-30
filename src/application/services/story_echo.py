"""Find what a story says over and over in its telling (ADR-249).

Every scene is an answer of its own, and CORE reaches for the same picture in each: measured
2026-12-29, 2 to 12 % of the words of seven stories stood in a run of five that an earlier
paragraph already had ("chiếc khăn lụa xanh đang", "tiếng tim tôi đập"). Pure functions.
"""

import re

SPOKEN = re.compile(r"\s*[-–—]")
RUN = 5
# How a Vietnamese syllable without any mark can be spelt.
SYLLABLE = re.compile(
    r"(?:ngh?|nh|ch|gh|gi|kh|ph|qu|th|tr|[bcdghklmnprstvx])?[aeiouy]{1,3}(?:ch|ng|nh|[cmnpt])?"
)
# A text with more words of another language than this is written in that language.
FOREIGN_TEXT = 0.05


def words(line):
    """The words of a paragraph as they are compared."""
    return re.findall(r"[^\W_]+", line.casefold())


def telling(lines):
    """The paragraphs of the narrator; people may well say a thing again."""
    return [line for line in lines if not SPOKEN.match(line)]


def strays(lines, known=""):
    """The words of ``lines`` that no Vietnamese spelling allows and ``known`` does not have.

    CORE slips into English inside a Vietnamese sentence: "sharper than any knife", "Bà Six",
    "tiệm Bakery" (three of three stories, 2026-12-30). ``known`` is the request and the outline,
    whose foreign names and things ("vali", "logo") belong to the story.
    """
    said = [word for line in lines for word in words(line)]
    held = set(words(known))
    found = {
        word
        for word in said
        if word.isascii()
        and word.isalpha()
        and len(word) > 1
        and word not in held
        and not SYLLABLE.fullmatch(word)
    }
    if sum(word in found for word in said) > FOREIGN_TEXT * len(said):
        return []
    return sorted(found)


def runs(line, size):
    """The runs of ``size`` words of a paragraph, sentence by sentence."""
    for sentence in re.split(r"[.!?…;:]+", line):
        said = words(sentence)
        for start in range(len(said) - size + 1):
            yield tuple(said[start : start + size])


def echo(lines, before):
    """The share of the words of ``lines`` that stand in a run an earlier paragraph has."""
    held = {run for line in telling(before) for run in runs(line, RUN)}
    heard = total = 0
    for line in telling(lines):
        for sentence in re.split(r"[.!?…;:]+", line):
            said = words(sentence)
            hit = [False] * len(said)
            for start in range(len(said) - RUN + 1):
                if tuple(said[start : start + RUN]) in held:
                    hit[start : start + RUN] = [True] * RUN
            heard, total = heard + sum(hit), total + len(said)
        held.update(runs(line, RUN))
    return heard / total if total else 0.0
