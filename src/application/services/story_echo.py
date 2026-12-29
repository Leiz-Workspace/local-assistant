"""Find what a story says over and over in its telling (ADR-249).

Every scene is an answer of its own, and CORE reaches for the same picture in each: measured
2026-12-29, 2 to 12 % of the words of seven stories stood in a run of five that an earlier
paragraph already had ("chiếc khăn lụa xanh đang", "tiếng tim tôi đập"). Pure functions.
"""

import re

SPOKEN = re.compile(r"\s*[-–—]")
RUN = 5


def words(line):
    """The words of a paragraph as they are compared."""
    return re.findall(r"[^\W_]+", line.casefold())


def telling(lines):
    """The paragraphs of the narrator; people may well say a thing again."""
    return [line for line in lines if not SPOKEN.match(line)]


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
