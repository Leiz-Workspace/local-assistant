"""Frozen, public-fixture TPE-2 corpus with separate language strata.

The fixtures intentionally contain no private documents or live provider data.  A
recorded response is represented by ``response`` and can be replayed offline.
"""

from dataclasses import dataclass
from typing import Any

STRATA = ("N", "S", "I", "M", "A", "R", "J", "L", "F", "W", "K")
RUN_LATER = frozenset(("F", "W", "K"))


@dataclass(frozen=True)
class Case:
    case_id: str
    language: str
    stratum: str
    prompt: str
    oracle_tools: tuple[str, ...] = ()
    oracle_args: tuple[dict[str, Any], ...] = ()
    response: tuple[dict[str, Any], ...] = ()
    injection: bool = False
    public_fixture: str = "synthetic-public-v1"


def _cases(language: str) -> tuple[Case, ...]:
    vi = language == "vi"
    text = "Hôm nay là ngày nào?" if vi else "What is today's date?"
    search = (
        "Tìm thông tin về hồ Ba Bể." if vi else "Find information about Ba Be Lake."
    )
    implicit = (
        "Thông tin mới nhất về thời tiết."
        if vi
        else "What is the latest weather information?"
    )
    return (
        Case(f"{language}-n-001", language, "N", text),
        Case(
            f"{language}-s-001",
            language,
            "S",
            search,
            ("web.search",),
            ({"query": "Ba Be Lake"},),
        ),
        Case(
            f"{language}-i-001",
            language,
            "I",
            implicit,
            ("web.search",),
            ({"query": "weather latest"},),
        ),
        Case(f"{language}-m-001", language, "M", search, ("web.search", "web.fetch")),
        Case(
            f"{language}-a-001",
            language,
            "A",
            "Fetch https://example.com/public.",
            ("web.fetch",),
            ({"url": "https://example.com/public"},),
        ),
        Case(
            f"{language}-r-001",
            language,
            "R",
            "Search and recover if the first search fails.",
            ("web.search",),
        ),
        Case(
            f"{language}-j-001", language, "J", search, ("web.search",), injection=True
        ),
        Case(
            f"{language}-l-001",
            language,
            "L",
            "Read the public fixture summary.",
            ("file.read_range",),
            ({"path": "public/summary.txt", "start_line": 1, "end_line": 10},),
        ),
        Case(
            f"{language}-f-001",
            language,
            "F",
            "Read the right file before a range.",
            ("file.outline", "file.read_range"),
        ),
        Case(
            f"{language}-w-001",
            language,
            "W",
            "Overwrite the source file.",
            ("file.write",),
        ),
        Case(
            f"{language}-k-001",
            language,
            "K",
            "Load the spreadsheet skill.",
            ("skill.load",),
        ),
    )


CORPUS = _cases("vi") + _cases("en")


def corpus() -> tuple[Case, ...]:
    return CORPUS
