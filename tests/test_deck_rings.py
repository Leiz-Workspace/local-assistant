"""A deck about a cycle shows the whole ring once (ADR-247)."""

import asyncio
import copy
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from apps.harness import deck_rings, deck_shows, file_pictures
from src.application.services.deck_forms import deck_forms
from src.application.services.office_plan_contract import validate_plan

NAMES = ["Trứng", "Ấu trùng", "Nhộng", "Bướm trưởng thành"]
DECK = dict(
    title="Vòng đời của bướm",
    slides=[
        dict(layout="title", title="Vòng đời của bướm", subtitle="Lớp 4"),
        dict(
            layout="bullets", title="Mục tiêu", bullets=["Biết 4 giai đoạn", "Yêu bướm"]
        ),
        dict(
            layout="two_column",
            title="Giai đoạn 1 và 2",
            heads=["Trứng", "Ấu trùng (Sâu)"],
            left=["Nằm trên lá cây"],
            right=["Ăn lá để lớn"],
        ),
        dict(
            layout="two_column",
            title="Giai đoạn 3 và 4",
            heads=["Nhộng", "Bướm trưởng thành"],
            left=["Treo trên cành"],
            right=["Hút mật và đẻ trứng"],
        ),
        dict(layout="bullets", title="Ghi nhớ", bullets=["Bướm giúp cây kết trái"]),
    ],
)
SAID = dict(
    subject="vòng đời của bướm",
    kind="life_cycle",
    whole_deck="yes",
    stages=[dict(name=name, what="việc của giai đoạn này") for name in NAMES],
    title="Bốn giai đoạn",
    before="slide_3",
)


class Core:
    def __init__(self, said):
        self.said, self.asked = said, []

    async def plan(self, messages, schema=None, now=None):
        self.asked.append((messages, schema))
        if isinstance(self.said, BaseException):
            raise self.said
        return json.dumps(self.said), {}


def ask(said, plan=DECK, fixed=False):
    core = Core(said)
    state = SimpleNamespace(product_harness=SimpleNamespace(inference=core))
    tools = SimpleNamespace(app=SimpleNamespace(state=state), clock=datetime.now)
    call = SimpleNamespace(identifier="a", owner_text="")
    return asyncio.run(deck_rings.ring(tools, call, plan, fixed)), core


def test_a_life_told_two_stages_at_a_time_gets_one_page_with_the_ring():
    before = copy.deepcopy(DECK)
    found, core = ask(SAID)
    plan = deck_rings.with_page(DECK, *found)
    assert DECK == before
    assert [slide["title"] for slide in plan["slides"]][1:4] == [
        "Mục tiêu",
        "Bốn giai đoạn",
        "Giai đoạn 1 và 2",
    ]
    form, pairs = deck_forms(plan["slides"])[2]
    assert form == "cycle" and [head for head, _ in pairs] == NAMES
    assert "Hút mật" in core.asked[0][0][0]["content"]
    validate_plan("pptx", plan)


def test_a_slide_that_lists_the_stages_becomes_the_ring_and_takes_no_picture():
    listed = dict(
        layout="bullets",
        title="Vòng đời",
        bullets=[f"{name}: một giai đoạn" for name in NAMES],
    )
    deck = {**DECK, "slides": [*DECK["slides"][:2], listed, *DECK["slides"][2:]]}
    found, _ = ask(SAID, deck)
    assert found == (2, None, False)
    marked = deck_rings.with_page(deck, *found)
    assert len(marked["slides"]) == len(deck["slides"])
    assert 2 in file_pictures.places("pptx", deck, 1)
    assert 2 not in file_pictures.places("pptx", marked, 1)
    # The question about icons does not take the ring back.
    loose = dict(after_last="ends", other_order="still_right", show="plain", icons=[])
    answer = {f"slide_{place + 1}": loose for place in range(9)}
    slides = {2: marked["slides"][2]}
    assert deck_shows.shown(marked, slides, answer)["slides"][2]["show"] == "cycle"


def test_an_exact_number_of_slides_is_kept():
    found, core = ask({**SAID, "instead": "slide_2"}, fixed=True)
    plan = deck_rings.with_page(DECK, *found)
    assert len(plan["slides"]) == len(DECK["slides"])
    page = plan["slides"][1]
    assert page["show"] == "cycle"
    # What the slide said is not lost: it is what the speaker reads.
    gone = DECK["slides"][1]
    assert all(text in page["notes"] for text in (gone["title"], *gone["bullets"]))
    # Neither the cover, nor two columns, nor the last page gives way.
    messages, schema = core.asked[0]
    assert schema["properties"]["instead"]["enum"] == ["slide_2"]
    assert "instead:" in messages[0]["content"]
    _, core = ask(SAID)
    assert "instead" not in core.asked[0][1]["properties"]
    assert "instead:" not in core.asked[0][0][0]["content"]


def test_a_deck_of_that_number_without_a_list_to_give_keeps_its_slides():
    assert ask({**SAID, "instead": "none"}, fixed=True)[0] is None


@pytest.mark.parametrize(
    "change",
    [
        dict(kind="history"),
        dict(kind="one_time_process"),
        dict(whole_deck="no"),
        dict(stages=SAID["stages"][:2]),
        dict(stages=[*SAID["stages"], dict(name="Trứng", what="lại từ đầu")]),
        # The deck never speaks of it.
        dict(stages=[*SAID["stages"], dict(name="Hóa thạch", what="nằm trong đá")]),
        dict(stages=[]),
    ],
)
def test_what_is_no_cycle_of_the_deck_gets_no_ring(change):
    assert ask({**SAID, **change})[0] is None


@pytest.mark.parametrize("before, place", [("slide_1", 1), ("slide_5", 4)])
def test_the_ring_never_stands_before_the_cover_or_after_the_last_page(before, place):
    assert ask({**SAID, "before": before})[0][0] == place


@pytest.mark.parametrize("failure", [RuntimeError("down"), TimeoutError(), {}])
def test_a_deck_is_made_without_the_answer(failure):
    assert ask(failure)[0] is None


def test_a_cancelled_turn_stays_cancelled():
    with pytest.raises(asyncio.CancelledError):
        ask(asyncio.CancelledError())
