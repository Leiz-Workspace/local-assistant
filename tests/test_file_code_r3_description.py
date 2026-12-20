"""ADR-222 §12.10: the files-layout code.run description and its helper API text.

FILE_CODE_API names only helpers that exist, each call in it binds to the helper's
signature, and every file list (the last fallback included) stays within the pins.
"""

import importlib.util
import re

import pytest

from src.infrastructure.code_sandbox import OFFICE_LIB

SPEC = importlib.util.spec_from_file_location("aevra_office", OFFICE_LIB)
ao = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ao)


def test_api_names_exist_with_signatures():
    import ast
    import inspect as python_inspect

    from src.application.services.tool_registry import (
        FILE_CODE_API,
        FILE_CODE_API_BYTES,
    )

    assert len(FILE_CODE_API.encode("utf-8")) <= FILE_CODE_API_BYTES == 1000
    calls = re.findall(r"ao\.(\w+)\(([^()]*)\)", FILE_CODE_API)
    assert {name for name, _ in calls} >= {
        "inspect",
        "load",
        "find",
        "copy_block",
        "add_column_like",
        "add_slide_like",
        "save",
    }
    for name, arguments in calls:
        assert name in ao.__all__, name
        call = ast.parse(f"f({arguments})", mode="eval").body
        python_inspect.signature(getattr(ao, name)).bind(
            *[None] * len(call.args), **{item.arg: None for item in call.keywords}
        )
    assert (
        "copy_row_style" not in FILE_CODE_API and "add_sheet_like" not in FILE_CODE_API
    )
    assert "the host names the copy" in FILE_CODE_API
    assert "A failed run keeps no file." in FILE_CODE_API


@pytest.mark.parametrize("count", range(9))
@pytest.mark.parametrize("stem", ["a", "Tệp", "Tổng hợp số liệu tồn kho " * 4])
def test_description_within_the_pins_for_every_list(count, stem):
    from src.application.services.code_intent import FILE_CODE_NAME_BYTES, CodeInput
    from src.application.services.tool_registry import (
        FILE_CODE_API,
        FILE_CODE_DESCRIPTION,
        FILE_CODE_DESCRIPTION_BYTES,
        file_code_description,
    )

    assert FILE_CODE_DESCRIPTION_BYTES == 2040 and FILE_CODE_NAME_BYTES == 120
    name = stem.encode("utf-8")[:110].decode("utf-8", "ignore") + f" {count}.docx"
    inputs = tuple(CodeInput(str(n), f"{n}{name}", 123456789) for n in range(count))
    description = file_code_description(inputs)
    assert len(description.encode("utf-8")) <= FILE_CODE_DESCRIPTION_BYTES
    assert description.endswith(FILE_CODE_API)
    # The last fallback (only the count of files) fits too.
    last = FILE_CODE_DESCRIPTION.format(
        files="8 files (os.listdir('.'))", api=FILE_CODE_API
    )
    assert len(last.encode("utf-8")) <= FILE_CODE_DESCRIPTION_BYTES
    assert "new file name" not in description and "tên mới" not in description
    assert "Tệp chỉ đọc; host tự đặt tên bản sao." in description
