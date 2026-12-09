"""Host tool stubs for prior turns (ADR-208 §4.2.2): closed schema, placement and validation."""

import json
import logging

import pytest
from pydantic import ValidationError

from apps.harness import routes
from apps.harness.routes import TOOL_STUB_NAMES, ChatInput
from src.application.services.context_stubs import (
    STUB_HEADER,
    StubError,
    apply_tool_stubs,
    filter_rows,
    stub_text,
)

LOGGER = logging.getLogger(__name__)
ARTIFACT = "1b2c3d4e-0000-4000-8000-000000000001"
MESSAGES = [
    {"role": "user", "content": "Tìm giá đồng hôm nay"},
    {"role": "assistant", "content": "Giá đồng là 9.1 USD/kg."},
    {"role": "user", "content": "Tạo file docx tóm tắt"},
    {"role": "assistant", "content": "Đã tạo file."},
    {"role": "user", "content": "Cảm ơn"},
]


def call(tool="web.search", state="done", **extra):
    return {"tool": tool, "state": state, **extra}


def test_stub_is_appended_to_the_history_user_message_only():
    """A referenced user row gets one host block; other rows are the same objects."""
    rows = [
        {"message": 0, "calls": [call()]},
        {
            "message": 2,
            "calls": [call("doc.create_docx", artifacts=[ARTIFACT])],
        },
    ]
    result, spans = apply_tool_stubs(MESSAGES, rows)
    assert result[1] is MESSAGES[1] and result[4] is MESSAGES[4]
    assert result[0]["content"] == (
        MESSAGES[0]["content"]
        + "\n\n"
        + STUB_HEADER
        + '\n[{"tool":"web.search","state":"done"}]'
    )
    stub = result[2]["content"][spans[2][0] : spans[2][1]]
    assert json.loads(stub.split("\n", 3)[3]) == [
        {"tool": "doc.create_docx", "state": "done", "artifacts": [ARTIFACT]}
    ]
    assert spans[0] == (len(MESSAGES[0]["content"]), len(result[0]["content"]))


def test_stub_keeps_call_order_and_omits_empty_keys():
    text = stub_text(
        [
            call("web.fetch", "failed", code="fetch_blocked"),
            call(),
            call("calc", code=None),
        ]
    )
    rows = json.loads(text.split("\n", 3)[3])
    assert rows == [
        {"tool": "web.fetch", "state": "failed", "code": "fetch_blocked"},
        {"tool": "web.search", "state": "done"},
        {"tool": "calc", "state": "done"},
    ]


@pytest.mark.parametrize(
    "row",
    [
        {"message": 4, "calls": [call()]},  # the current message
        {"message": 1, "calls": [call()]},  # an assistant row
        {"message": 0, "calls": [call(state="running")]},
        {"message": 0, "calls": [call()] * 9},
        {"message": 0, "calls": [call(artifacts=[ARTIFACT] * 5)]},
        {"message": 0, "calls": []},
        {"message": 0, "calls": [call(tool="Web Search")]},
        {"message": 0, "calls": [call(code="Bad Code")]},
        {"message": 0, "calls": [call(artifacts=["not-a-uuid"])]},
        {"message": 0, "calls": [{**call(), "text": "model text"}]},
    ],
    ids=[
        "current",
        "assistant",
        "running",
        "nine_calls",
        "five_artifacts",
        "empty",
        "bad_name",
        "bad_code",
        "bad_artifact",
        "extra_key",
    ],
)
def test_invalid_rows_are_refused(row):
    with pytest.raises(StubError) as caught:
        apply_tool_stubs(MESSAGES, [row])
    assert caught.value.code == "turn_tools_invalid"


def test_duplicate_rows_are_refused():
    with pytest.raises(StubError):
        apply_tool_stubs(
            MESSAGES,
            [{"message": 0, "calls": [call()]}, {"message": 0, "calls": [call()]}],
        )


def test_unknown_tool_names_are_dropped_and_counted():
    """Names outside the allowed set (MCP tools included) never reach the prompt."""
    rows, dropped = filter_rows(
        [
            {"message": 0, "calls": [call("mcp.github.search"), call()]},
            {"message": 2, "calls": [call("mcp.other")]},
        ],
        TOOL_STUB_NAMES,
    )
    assert dropped == 2
    assert rows == [{"message": 0, "calls": [call()]}]
    result, spans = apply_tool_stubs(
        MESSAGES, [{"message": 0, "calls": [call("x.y")]}], {"web.search"}
    )
    assert result == MESSAGES and spans == {}


def test_tool_stub_names_are_the_catalog_and_tool_commands():
    assert "web.search" in TOOL_STUB_NAMES and "memory.remember" in TOOL_STUB_NAMES
    assert "search" in TOOL_STUB_NAMES and "edit-docx" in TOOL_STUB_NAMES
    assert not any(name.startswith("mcp") for name in TOOL_STUB_NAMES)


def body(**extra):
    return {"messages": MESSAGES, **extra}


@pytest.mark.parametrize(
    "turn_tools",
    [
        [{"message": 4, "calls": [call()]}],
        [{"message": 1, "calls": [call()]}],
        [{"message": 0, "calls": [call()]}, {"message": 0, "calls": [call()]}],
        [{"message": 9, "calls": [call()]}],
    ],
    ids=["current", "assistant", "duplicate", "out_of_range"],
)
def test_chat_input_refuses_misplaced_rows(turn_tools):
    with pytest.raises(ValidationError) as caught:
        ChatInput.model_validate(body(turn_tools=turn_tools))
    assert routes.validation_code(caught.value.errors(), "x") == "turn_tools_invalid"


@pytest.mark.parametrize(
    "calls",
    [
        [call(state="running")],
        [call()] * 9,
        [call(artifacts=[ARTIFACT] * 5)],
    ],
    ids=["running", "nine_calls", "five_artifacts"],
)
def test_chat_input_refuses_call_shapes(calls):
    with pytest.raises(ValidationError):
        ChatInput.model_validate(body(turn_tools=[{"message": 0, "calls": calls}]))


def test_chat_options_pass_admitted_stub_rows_only():
    """chat_options sends rows with known names and canonical ids; no rows, no key."""
    parsed = ChatInput.model_validate(
        body(
            turn_tools=[
                {
                    "message": 2,
                    "calls": [
                        call("doc.create_docx", artifacts=[ARTIFACT.upper()]),
                        call("mcp.x"),
                    ],
                }
            ]
        )
    )

    class Service:
        def installed(self, *args):
            raise AssertionError

    options, _ = routes.chat_options(parsed, "owner", Service())
    assert options["turn_tools"] == [
        {
            "message": 2,
            "calls": [
                {
                    "tool": "doc.create_docx",
                    "state": "done",
                    "code": None,
                    "artifacts": [ARTIFACT],
                }
            ],
        }
    ]
    plain, _ = routes.chat_options(ChatInput.model_validate(body()), "owner", Service())
    assert "turn_tools" not in plain and "compact" not in plain
    only_unknown = ChatInput.model_validate(
        body(turn_tools=[{"message": 0, "calls": [call("mcp.x")]}])
    )
    options, _ = routes.chat_options(only_unknown, "owner", Service())
    assert "turn_tools" not in options
    LOGGER.info("test_context_stub_options_verified")
