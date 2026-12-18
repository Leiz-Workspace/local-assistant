"""ADR-222 §12.5 review: edge cases of the O3 raw tool-call markup strip.

Each test pins one behaviour the strip must have: quoted markup in a legitimate answer
stays, and real call markup does not leak in any of its observed shapes.
"""

import logging

import pytest

from src.application.services.agent_loop import (
    AgentLoop,
    has_call_markup,
    strip_call_markup,
)
from tests.test_o3_loop import O3Script, Registry

RUN = [{"role": "user", "content": "Giải thích định dạng gọi công cụ của Qwen"}]


async def o3_answer(text):
    loop = AgentLoop(
        O3Script([(text, [])]),
        Registry([]),
        mode="auto",
        engine="o3",
        decision_only=True,
    )
    return await loop.run(RUN)


# --- legitimate answers must keep their bytes ---------------------------------------------


def test_inline_code_quoted_json_call_kept():
    """Markup quoted in an inline code span is a mention, not a call."""
    text = (
        'Qwen trả về dạng `<tool_call>{"name": "web.search"}</tool_call>` khi gọi '
        "công cụ. Bạn có thể tách nó bằng regex."
    )
    assert strip_call_markup(text) == text


@pytest.mark.asyncio
async def test_inline_code_unterminated_mention_does_not_truncate_answer():
    """An inline-code mention of an opening tag must not erase the rest of the answer."""
    text = (
        "Ví dụ, chuỗi `<tool_call>{` mở đầu một lệnh gọi.\n\n"
        "Phần còn lại của câu trả lời: hạn hợp đồng là ngày 30/6."
    )
    result = await o3_answer(text)
    assert result.answer == text
    assert result.final_text is True and result.exit == "final_text"


def test_four_backtick_fence_with_inner_fence_kept():
    """A ```` fence that shows a ``` fenced example stays whole."""
    text = (
        "Cách viết trong Markdown:\n````md\n```xml\n"
        '<tool_call>{"name": "x"}</tool_call>\n```\n````\nHết.'
    )
    assert strip_call_markup(text) == text


@pytest.mark.asyncio
async def test_fenced_example_logs_no_markup_audit(caplog):
    """Nothing stripped means no agent_call_markup line: the audit counts real markup."""
    caplog.set_level(logging.INFO)
    text = (
        "Ví dụ:\n```xml\n<tool_call>\n<function=web.search>\n<parameter=query>\nabc\n"
        "</parameter>\n</function>\n</tool_call>\n```"
    )
    result = await o3_answer(text)
    assert result.answer == text
    assert "agent_call_markup" not in caplog.text


# --- call markup must not leak ------------------------------------------------------------


@pytest.mark.asyncio
async def test_close_tag_inside_parameter_value_does_not_leak():
    """A code.run value that contains the literal </tool_call> still removes the block."""
    text = (
        "<tool_call>\n<function=code.run>\n<parameter=code>\n"
        'print("</tool_call>")\n</parameter>\n</function>\n</tool_call>\n'
        "Đây là kết quả."
    )
    result = await o3_answer(text)
    assert "</parameter>" not in result.answer
    assert "print(" not in result.answer
    assert result.answer == "Đây là kết quả."


def test_bare_function_block_with_hyphenated_mcp_name_stripped():
    """MCP binding names may hold '-' (mcp_runtime.BINDING_NAME); the line rule must too."""
    text = (
        "<function=mcp.git-server.git_status>\n<parameter=repo_path>\n/work\n"
        "</parameter>\n</function>"
    )
    assert has_call_markup(text)
    assert strip_call_markup(text) == ""


@pytest.mark.asyncio
async def test_function_block_after_prose_on_same_line_stripped():
    """Prose followed by a structured call on the same line still loses the call."""
    text = (
        "Tôi sẽ tìm. <function=web.search>\n<parameter=query>\nhạn hợp đồng\n"
        "</parameter>\n</function>"
    )
    result = await o3_answer(text)
    assert "<function=" not in result.answer
    assert "<parameter=" not in result.answer


# --- fixes for the review's further shapes ------------------------------------------------


def test_fence_line_with_info_string_does_not_close_fence():
    """A ```py line inside a ``` block opens nothing and closes nothing (CommonMark)."""
    text = '```\n```py\n<tool_call>{"name": "x"}</tool_call>\n```\nHết.'
    assert strip_call_markup(text) == text


def test_json_array_call_stripped():
    text = (
        'Xong.\n<tool_call>\n[{"name": "file.search", "arguments": {}}]\n</tool_call>'
    )
    assert has_call_markup(text)
    assert strip_call_markup(text) == "Xong."


def test_lone_trailing_tool_call_line_stripped():
    text = "Tôi sẽ tìm trong tệp.\n<tool_call>\n"
    assert has_call_markup(text)
    assert strip_call_markup(text) == "Tôi sẽ tìm trong tệp."
    assert not has_call_markup("Mô hình dùng thẻ <tool_call>")


def test_markup_in_other_case_stripped():
    text = "<TOOL_CALL>\n<Function=web.search>\n<parameter=query>\nabc\n</parameter>\n</Function>\n</TOOL_CALL>"
    assert has_call_markup(text)
    assert strip_call_markup(text) == ""


def test_code_span_never_crosses_a_line():
    """A stray backtick before a real call cannot pair with one after it and hide the call."""
    text = (
        "Chạy `code.run\n<tool_call>\n<function=code.run>\n<parameter=code>\nprint(1)\n"
        "</parameter>\n</function>\n</tool_call>\nvà `x` xong."
    )
    assert strip_call_markup(text) == "Chạy `code.run\n\nvà `x` xong."


def test_double_backtick_span_and_unmatched_backtick():
    kept = "Dạng ``<tool_call>{`x`}</tool_call>`` là ví dụ."
    assert strip_call_markup(kept) == kept
    text = 'Giá ` 5. <tool_call>{"name": "x"}</tool_call> hết'
    assert strip_call_markup(text) == "Giá ` 5.  hết"
