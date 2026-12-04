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


def page():
    main = (
        "Name Height City Country. 1 Alpha Tower 828 m Dubai. 2 Beta Tower 678.9 m "
        "Kuala Lumpur. 3 Gamma Tower 632 m Shanghai. Tallest buildings by height and city. "
    )
    later = (
        "Pinnacle table. Tallest buildings by pinnacle height and city. 1 Alpha Tower 829.8 m "
        "Dubai. 2 Beta Tower 680.1 m Kuala Lumpur. 3 Gamma Tower 632 m Shanghai. "
    )
    return "Intro. " + FILLER[:1500] + main + FILLER * 3 + later + FILLER * 3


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
    kept, cut = page_excerpt(text, 6000, phrases, terms)
    assert cut
    assert "678.9" in kept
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


def test_words_that_gather_past_the_head_still_move_the_cut():
    text = (
        "Overview mentions economy once. "
        + FILLER * 3
        + "Economy. The economy grew; the economy employs; economy figures: GDP 50 billion. "
        + FILLER * 2
    )
    kept, cut = page_excerpt(text, 4000, (), ("economy",))
    assert cut and "GDP 50 billion" in kept
