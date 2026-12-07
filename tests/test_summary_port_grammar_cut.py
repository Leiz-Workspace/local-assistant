"""A summary string the frozen grammar closed at its bound is never admitted (ADR-192, ADR-203 §18).

The summary v2 schema bounds each text and quote to exactly the host bound, so constrained
decoding closes a longer string there and the cut value still validates. The schema and
history_summary are pinned by the summary v2 campaign, so the gateway port refuses the output.
"""

import json

import httpx
import pytest

from apps.harness.summarizer import GatewaySummarizer, value_at_bound
from src.application.services.history_summary import (
    QUOTE_MAX,
    TEXT_MAX,
    UNCERTAIN_MAX,
)
from tests.test_history_summary import FakeGateway, lynx_output, pressured, reduce


def output(**changes):
    return json.dumps(lynx_output(**changes), ensure_ascii=False)


def test_a_note_text_at_the_bound_is_refused_and_one_below_is_kept():
    assert value_at_bound(output(text="a" * TEXT_MAX))
    assert not value_at_bound(output(text="a" * (TEXT_MAX - 1)))


def test_escaped_astral_characters_count_as_two_grammar_units():
    """80 escaped pairs are 160 grammar units but only 80 Python characters."""
    escaped = "\\ud83d\\ude00" * (TEXT_MAX // 2)
    content = output(text="PLACEHOLDER").replace("PLACEHOLDER", escaped)
    assert len(json.loads(content)["notes"]["p1"][0]["text"]) == TEXT_MAX // 2
    assert value_at_bound(content)
    raw = output(text="😀" * (TEXT_MAX // 2))
    assert not value_at_bound(raw)


def test_quotes_claims_and_uncertain_entries_at_their_bounds_are_refused():
    assert value_at_bound(output(quote="q" * QUOTE_MAX))
    assert not value_at_bound(output(quote="q" * (QUOTE_MAX - 1)))
    claim = dict(pair=1, quotes=["ok"], text="c" * TEXT_MAX)
    assert value_at_bound(output(claims=[claim]))
    data = lynx_output()
    data["uncertain"] = [dict(text="u" * UNCERTAIN_MAX, pairs=[1])]
    assert value_at_bound(json.dumps(data))
    data["uncertain"] = [dict(text="u" * (UNCERTAIN_MAX - 1), pairs=[1])]
    assert not value_at_bound(json.dumps(data))


@pytest.mark.parametrize("content", ["", "not json", "[]", '{"notes": 3}', "{" * 5000])
def test_malformed_output_is_left_to_the_frozen_parser(content):
    assert not value_at_bound(content)


async def run(content):
    def respond(request):
        return httpx.Response(
            200,
            json=dict(
                choices=[dict(message=dict(content=content), finish_reason="stop")],
                usage=dict(completion_tokens=9),
            ),
        )

    async with httpx.AsyncClient(
        base_url="http://fixture", transport=httpx.MockTransport(respond)
    ) as client:
        port = GatewaySummarizer(
            FakeGateway(), client, deadline=1000.0, clock=lambda: 0.0
        )
        return await reduce(pressured(), port=port)


@pytest.mark.asyncio
async def test_a_cut_note_never_reaches_the_answer_context():
    """'gpu-04 was retired' cut after 'gpu-04' would read as a live fact; it is refused."""
    quote = "Lynx agent listens on port 9464"
    cut = ("Lynx agent listens on port 9464 " * 6)[:TEXT_MAX]
    fitted, report = await run(output(text=cut, quote=quote))
    assert report["summary"]["status"] == "invalid_output"
    assert "untrusted_history_summary" not in fitted[-1]["content"]
    fitted, report = await run(output())
    assert report["summary"]["status"] == "applied"


def test_the_v1_control_arm_keeps_its_recorded_behavior():
    """The summary campaign sends v1 outputs through this port; only v2 is checked."""
    item = dict(kind="fact", pair=1, quotes=["q" * QUOTE_MAX], text="a" * TEXT_MAX)
    uncertain = [dict(text="u" * UNCERTAIN_MAX, pairs=[1])]
    assert not value_at_bound(json.dumps(dict(version=1, items=[item], uncertain=[])))
    assert not value_at_bound(
        json.dumps(dict(version=1, items=[], uncertain=uncertain))
    )
    data = lynx_output()
    data["uncertain"] = uncertain
    assert value_at_bound(json.dumps(data))
