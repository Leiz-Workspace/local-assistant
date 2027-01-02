"""Google needs a new sign-in (live 2027-01-02).

Asked for the events of the week, the model called four Google tools that all failed for the
same reason, searched the web for the user's calendar and listed news as the events. One refused
sign-in now ends Google and the web for the turn, and the answer says what the user has to do.
"""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.application.services.agent_loop import (
    FAILED_SIGN_IN,
    SIGN_IN_ANSWER,
    AgentLoop,
    failed_text,
    with_sign_in,
    without_google,
)
from src.application.services.tool_registry import ToolRegistry
from tests.test_agent_create_tools import ReadyTools
from tests.test_connector_registry import FakeTurn, manifest
from tests.test_o3_loop import core  # noqa: F401  (pytest fixture)

CATALOG = tuple(
    {"name": name, "effect": "R"}
    for name in ("calc", "web.search", "web.fetch", "file.grep", "google.sheets.read")
)
REFUSED = {
    "tool": "google.sheets.read",
    "state": "failed",
    "code": "google_reauth_required",
}


def reply(tool=None, text="", args=None):
    """One raw model reply: a call of ``tool`` or an answer."""
    if tool is None:
        return {"finish_reason": "stop", "message": {"content": text}}
    function = {"name": tool, "arguments": json.dumps(args)}
    return {
        "finish_reason": "tool_calls",
        "message": {
            "content": "",
            "tool_calls": [{"id": "call_1", "type": "function", "function": function}],
        },
    }


@pytest.mark.parametrize("code", ["google_reauth_required", "connector_not_connected"])
@pytest.mark.parametrize("effect", ["R", "A", "W"])
def test_a_refused_sign_in_says_what_to_do(code, effect):
    spec = SimpleNamespace(effect=effect, slot="connector", name="google.gmail.x")
    assert failed_text(spec, code) == FAILED_SIGN_IN
    assert "Kết nối lại" in FAILED_SIGN_IN


def test_google_and_the_web_leave_the_turn_and_the_rest_stays():
    assert [item["name"] for item in without_google(CATALOG, [REFUSED])] == [
        "calc",
        "file.grep",
    ]
    # The other half of the message may need the web (review 2027-01-02).
    for asked, kept in (
        ("Xem lịch hôm nay của tôi và thời tiết Hà Nội", True),
        ("Đọc thư mới nhất của tôi", False),
    ):
        names = [row["name"] for row in without_google(CATALOG, [REFUSED], asked)]
        assert ("web.search" in names) is kept
        assert not any(name.startswith("google.") for name in names)


@pytest.mark.parametrize(
    "step",
    [
        None,
        {**REFUSED, "code": "google_not_found"},
        {**REFUSED, "code": "google_rate_limited"},
        {**REFUSED, "state": "completed", "code": None},
    ],
)
def test_any_other_step_keeps_the_tools_and_the_answer(step):
    history = [step] if step else []
    assert without_google(CATALOG, history) == CATALOG
    assert with_sign_in("Xong.", history) == "Xong."


def test_the_line_is_added_once():
    told = with_sign_in("Chưa đọc được lịch.", [REFUSED])
    assert told == "Chưa đọc được lịch." + SIGN_IN_ANSWER
    assert with_sign_in(told, [REFUSED]) == told
    own = "Bạn mở Plugins rồi bấm Kết nối lại nhé."
    assert with_sign_in(own, [REFUSED]) == own


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["google_reauth_required", "connector_not_connected"])
async def test_the_loop_stops_asking_google_and_tells_the_user(core, code):  # noqa: F811
    owner = uuid4()
    registry = ToolRegistry(
        ReadyTools(),
        owner,
        connectors=FakeTurn(manifest(owner), fail=code),
        connector_names=("google.sheets.read",),
    )
    core["replies"].append(
        reply("google.sheets.read", args={"file_id": "1A2B3C4D5E6F7G8H9I0J"})
    )
    core["replies"].append(reply(text="Chưa đọc được bảng."))
    result = await AgentLoop(core["inference"], registry).run(
        [{"role": "user", "content": "đọc google sheets"}]
    )
    first, second = (
        {tool["function"]["name"] for tool in body.get("tools") or ()}
        for body in core["bodies"][:2]
    )
    assert {"google.sheets.read", "web.search"} <= first
    assert not any(name.startswith(("google.", "web.")) for name in second)
    assert FAILED_SIGN_IN in json.dumps(core["bodies"][1], ensure_ascii=False)
    assert result.answer == "Chưa đọc được bảng." + SIGN_IN_ANSWER


@pytest.mark.parametrize("word", ["kèm", "cùng", "và", "với"])
def test_the_web_stays_for_the_other_half_of_a_message(word):
    catalog = [{"name": name} for name in ("google.calendar.list", "web.search")]
    asked = f"Xem lịch hôm nay của tôi {word} thời tiết Hà Nội"
    left = without_google(catalog, [REFUSED], asked)
    assert [item["name"] for item in left] == ["web.search"]
    assert without_google(catalog, [REFUSED], "Xem lịch hôm nay của tôi") == ()
