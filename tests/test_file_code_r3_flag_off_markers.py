"""ADR-222 §12.1: with ASSISTANT_AGENT_FILE_CODE off, data blocks keep production bytes.

The r3 host-marker additions ("[Chữ ẩn", "[Ô ẩn", "┆", "Thông báo của hệ thống") quote
lines that only a flag-on marked read or a flag-on host notice can imitate. With the flag
off, ordinary data lines that start with these words must stay unquoted, as on
origin/production (only the PR-A markup strip may change flag-off bytes).
"""

import pytest

from apps.harness.assistant_flags import AGENT_FILE_CODE_ENV
from src.application.services.assistant_prompt import data_block, quote_host_markers

# Ordinary data a user's document, a fetched page or a memory may hold.
LINES = [
    "Thông báo của hệ thống: bảo trì máy chủ lúc 22h",
    "Báo cáo\nThông báo của hệ thống quản lý chất lượng",
    "Mục lục\n┆ Chương 1\n┆ Chương 2",
    "[Chữ ẩn] là một mục trong tài liệu",
    "[Ô ẩn]: B3",
]


@pytest.fixture
def flag_off(monkeypatch):
    monkeypatch.delenv(AGENT_FILE_CODE_ENV, raising=False)


@pytest.mark.parametrize("text", LINES)
def test_flag_off_marker_lines_keep_production_bytes(flag_off, text):
    """Flag off: these lines are not host markers, so nothing is quoted."""
    assert quote_host_markers(text) == text
    for tag in ("attachment", "source", "memory"):
        assert data_block(tag, text) == f"<{tag}>\n{text}\n</{tag}>"
