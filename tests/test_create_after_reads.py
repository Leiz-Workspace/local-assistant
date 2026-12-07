"""Requests with a URL and a file read the page first and then create the file (ADR-203 §19).

Live on 2026-12-05 "Đọc trang <URL> rồi làm bảng Excel …" went to web.search instead of
web.fetch, and after search and fetch completed CORE answered with a summary although the
offered sheet.create_xlsx was the only tool left. The creation policy now names the URL rule,
and a step whose remaining tools all create a file after a completed read gets a rule to
call the create tool.
"""

import pytest

from apps.harness.inference import (
    CREATE_ACTION_POLICY,
    CREATE_AFTER_FAILURE_RULE,
    CREATE_AFTER_READS_RULE,
    build_action_request,
    create_after_reads,
)
from src.application.services.agent_loop import CREATE_AFTER, next_catalog
from src.application.services.tool_registry import CREATE_TOOLS
from tests.test_agent_create_tools import entries, names

MESSAGE = [
    {
        "role": "user",
        "content": "Đọc trang https://example.org/a rồi làm bảng Excel 5 tòa nhà cao nhất",
    }
]


def request(catalog, history):
    content, _, _ = build_action_request(
        MESSAGE, catalog=catalog, action_history=history
    )
    return content[-1]["content"]


def test_the_creation_policy_reads_a_given_url_with_fetch():
    assert "When the user's message gives a URL, read that page with web.fetch" in (
        CREATE_ACTION_POLICY
    )
    assert "Người dùng đưa URL -> web.fetch đúng URL đó, không web.search." in (
        CREATE_ACTION_POLICY
    )
    assert CREATE_ACTION_POLICY in request(entries(), [])


def test_the_reads_done_rule_follows_a_completed_fetch_with_only_creation_left():
    history = [
        {"tool": "web.search", "state": "completed"},
        {"tool": "web.fetch", "state": "completed"},
    ]
    catalog = next_catalog(entries(), history)
    assert set(names(catalog)) <= set(CREATE_TOOLS) and names(catalog)
    assert create_after_reads(catalog, history)
    text = request(catalog, history)
    assert CREATE_AFTER_READS_RULE in text and CREATE_AFTER_FAILURE_RULE not in text


@pytest.mark.parametrize("tool", sorted(CREATE_AFTER))
def test_the_rule_needs_a_completed_read_and_only_creation_tools(tool):
    done = [{"tool": tool, "state": "completed"}]
    catalog = next_catalog(entries(), done)
    only_create = set(names(catalog)) <= set(CREATE_TOOLS)
    assert create_after_reads(catalog, done) == only_create
    for state in ("failed", "rejected"):
        assert not create_after_reads(catalog, [{"tool": tool, "state": state}])


def test_the_rule_stays_off_while_another_read_is_offered_or_nothing_is():
    searched = [{"tool": "web.search", "state": "completed"}]
    catalog = next_catalog(entries(), searched)
    assert "web.fetch" in names(catalog)
    assert not create_after_reads(catalog, searched)
    assert CREATE_AFTER_READS_RULE not in request(catalog, searched)
    fetched = [{"tool": "web.fetch", "state": "completed"}]
    reads = [item for item in entries() if item["effect"] == "R"]
    assert not create_after_reads(next_catalog(reads, fetched), fetched)
    assert not create_after_reads([], fetched)
    assert not create_after_reads(entries(), [])
    created = [{"tool": "sheet.create_xlsx", "state": "completed"}]
    assert not create_after_reads(next_catalog(entries(), created), created)
