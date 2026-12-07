"""A fetched page's head is kept when the request's words match it as well as a later part.

Live on 2026-12-05 "Make an Excel sheet of the 5 tallest buildings ... from <Wikipedia list>"
kept a later pinnacle-height table instead of the main table near the top, so the file held
680.1 m instead of the page's 678.9 m. Words alone now displace the head only when no part of
the head holds them as well; a #fragment still picks its own section.
"""

from src.application.services.fetch_provenance import (
    PAGE_GAP,
    page_excerpt,
    page_focus,
)

FILLER = "Background prose about architecture and engineering history. " * 40


CITIES = [
    "Dubai",
    "Kuala Lumpur",
    "Shanghai",
    "Mecca",
    "Shenzhen",
    "Seoul",
    "New York",
    "Guangzhou",
    "Tianjin",
    "Beijing",
]


def page():
    """Shaped like the live list page: the main table near the top repeats the request's
    words (height, city, tallest buildings), a later pinnacle table names them once."""
    main = "Tallest buildings. Name Height City Country Year Comments. " + "".join(
        f"{rank} Tower {rank}, height {900 - rank * 21.1:.1f} m, city {city}, one of "
        f"the tallest buildings in the world since 20{10 + rank}. "
        for rank, city in enumerate(CITIES, 1)
    )
    later = (
        "Tallest buildings by pinnacle height and city. Rank Building City. "
        + "".join(
            f"{rank} Tower {rank} {city} {905 - rank * 20.3:.1f} m. "
            for rank, city in enumerate(CITIES, 1)
        )
    )
    return "Intro. " + FILLER[:1500] + main + FILLER * 4 + later + FILLER * 3


MESSAGE = [
    {
        "role": "user",
        "content": "Make an Excel sheet of the 3 tallest buildings with their height and "
        "city from https://example.org/list",
    }
]


def test_words_alone_keep_a_head_that_holds_them():
    text = page()
    phrases, terms = page_focus("https://example.org/list", MESSAGE)
    assert not phrases and terms
    kept, cut = page_excerpt(text, 8000, phrases, terms)
    assert cut
    assert "878.9 m, city Dubai" in kept and "689.0 m, city Beijing" in kept
    assert PAGE_GAP not in kept


def test_a_fragment_still_picks_its_section_past_a_mention_in_the_head():
    sections = (
        "Contents: History, Population, Economy. "
        + FILLER * 3
        + "Population. The city had 8,435,700 people in 2019 by the census. "
        + FILLER * 3
    )
    kept, cut = page_excerpt(sections, 4000, ("population",), ())
    assert cut and "8,435,700" in kept and PAGE_GAP in kept


def test_a_contents_label_in_the_head_does_not_hide_the_section_it_names():
    """Round-13 review: a table of contents naming the section tied with the section."""
    sections = (
        "Contents: History Climate Economy Transport. "
        + FILLER * 3
        + "Economy. Gross output reached 50 billion in 2024 by the statistics office. "
        + FILLER * 3
    )
    kept, cut = page_excerpt(sections, 4000, (), ("economy",))
    assert cut and "50 billion" in kept and PAGE_GAP in kept


def test_words_that_gather_past_the_head_still_move_the_cut():
    text = (
        "Overview mentions economy once. "
        + FILLER * 3
        + "Economy. The economy grew; the economy employs; economy figures: GDP 50 billion. "
        + FILLER * 2
    )
    kept, cut = page_excerpt(text, 4000, (), ("economy",))
    assert cut and "GDP 50 billion" in kept
