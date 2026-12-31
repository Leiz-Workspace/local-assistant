"""A file plan cannot hold stray East Asian characters unless the owner needs them."""

import json
import re
from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness.chat_tools import parse_command
from apps.harness.document_tools import plan_schema, write_plan
from src.application.services.document_templates import fields_schema, library
from src.application.services.edit_plan_contract import response_schema as edit_schema
from src.application.services.office_plan_contract import response_schema
from src.application.services.plan_script import (
    DESCRIPTION_LABEL,
    EAST_ASIAN,
    OTHER_SCRIPTS,
    PATTERN,
    stray_scripts,
    wants_east_asian,
    without_east_asian,
)
from tests.test_document_tools import DOCUMENT_PLAN, Planner


def strings(schema):
    """Yield every free string node of a schema."""
    if type(schema) is list:
        for item in schema:
            yield from strings(item)
    elif type(schema) is dict:
        if schema.get("type") == "string" and "enum" not in schema:
            yield schema
        for value in schema.values():
            yield from strings(value)


def parsed(text, **fields):
    call = parse_command([{"role": "user", "content": text}])
    call.evidence = fields.pop("evidence", ())
    for key, value in fields.items():
        setattr(call, key, value)
    return call


@pytest.mark.parametrize(
    "text",
    [
        "Độ đàn hồi của da, 100% – “tốt” (α, β, €, ½, →, ☒) 😀",
        'Xuống dòng\nvà "ngoặc kép" với dấu \\ và\ttab',
        "Привет, ภาษาไทย, العربية",
        "",
    ],
)
def test_the_pattern_accepts_other_text_as_json(text):
    body = json.dumps(text, ensure_ascii=False)[1:-1]
    assert re.fullmatch(PATTERN, body)


@pytest.mark.parametrize(
    "text", ["độ 弹性 của da", "カタカナ", "ひらがな", "한국어", "，", "\\u5f39", "𣲵"]
)
def test_the_pattern_refuses_east_asian_text(text):
    assert not re.fullmatch(PATTERN, text)


def test_a_union_with_text_is_closed_too():
    closed = without_east_asian({"type": ["string", "number"]})
    assert closed == {
        "anyOf": [{"type": "string", "pattern": PATTERN}, {"type": "number"}]
    }


@pytest.mark.parametrize("suffix", ["docx", "xlsx", "pptx"])
def test_every_free_string_of_a_file_edit_is_closed(suffix):
    text = json.dumps(without_east_asian(edit_schema(suffix)))
    listed = text.count('"type": "string", "enum"')
    assert text.count('"type": "string"') - listed == text.count('"pattern"') > 0
    assert '["string"' not in text


@pytest.mark.parametrize("kind", ["docx", "md", "xlsx", "csv", "pptx"])
def test_every_free_string_of_a_plan_is_closed(kind):
    plain = response_schema(kind)
    before = json.dumps(plain)
    closed = without_east_asian(plain)
    nodes = list(strings(closed))
    assert nodes and all(node["pattern"] == PATTERN for node in nodes)
    assert json.dumps(plain) == before
    assert json.dumps(closed).count('"enum"') == before.count('"enum"')


def test_every_template_schema_is_closed():
    call = parsed("/docx đơn xin nghỉ phép")
    for template in library().values():
        nodes = list(strings(plan_schema(call, fields_schema(template))))
        closed = PATTERN.replace(EAST_ASIAN, EAST_ASIAN + OTHER_SCRIPTS)
        assert nodes and all(node["pattern"] == closed for node in nodes)


@pytest.mark.parametrize(
    "words",
    [
        "dịch sang tiếng Trung",
        "bảng 20 từ vựng Tiếng  Nhật",
        "hợp đồng Việt - Trung",
        "bang tu vung tieng han",
        "ý nghĩa chữ Hán trong tên",
        "a Japanese menu",
        "giải thích từ 弹性",
    ],
)
def test_a_request_for_the_script_lifts_the_rule(words):
    assert wants_east_asian([words])


@pytest.mark.parametrize(
    "words",
    [
        "lịch làm việc ngày chủ nhật",
        "kế hoạch bán hoa ngày Tết, tiêu đề chữ hoa",
        "báo cáo thị trường Trung Quốc và Nhật Bản",
        "hợp đồng có thời hạn, bản nhất",
        "phòng trung tâm - anh Nam",
        "viết bài về da, tuyệt đối không chèn chữ Hán",
        "",
    ],
)
def test_other_requests_keep_the_rule(words):
    assert not wants_east_asian([words])


def test_a_source_lifts_the_rule_only_when_largely_in_the_script():
    page = "Bài viết về da và nước. " * 40
    assert not wants_east_asian(["tóm tắt"], [page + "中文 日本語", ""])
    assert wants_east_asian(["tóm tắt"], ["皮肤弹性主要依赖于胶原蛋白" * 3 + " da"])


def test_an_attachment_or_an_earlier_turn_lifts_the_rule():
    schema = response_schema("docx")
    attached = parsed("/docx chép lại tệp này", evidence=("茶 là trà".encode(),))
    assert plan_schema(attached, schema) == schema
    earlier = parsed("/docx đưa bảng trên vào Word")
    earlier.messages = [
        {"role": "user", "content": "cho tôi 10 từ tiếng Trung về trà"},
        {"role": "assistant", "content": "茶"},
        *earlier.messages,
    ]
    assert plan_schema(earlier, schema) == schema
    # A stray word in an earlier reply is not a request for the script.
    stray = parsed("/docx đưa bài trên vào Word")
    stray.messages = [
        {"role": "assistant", "content": "độ 弹性 của da"},
        *stray.messages,
    ]
    assert plan_schema(stray, schema) != schema


@pytest.mark.asyncio
async def test_write_plan_sends_the_closed_schema():
    planner = Planner(DOCUMENT_PLAN)
    app = SimpleNamespace(
        state=SimpleNamespace(product_harness=SimpleNamespace(inference=planner))
    )
    tools = SimpleNamespace(app=app, clock=lambda: datetime(2026, 12, 26))
    for text, closed in (
        ("/docx lợi ích của nước", True),
        ("/docx từ vựng tiếng Trung", False),
    ):
        call = parsed(text)
        await write_plan(tools, uuid4(), call, call.name, [])
        nodes = list(strings(planner.calls[-1]["schema"]))
        assert all(("pattern" in node) is closed for node in nodes)


@pytest.mark.parametrize(
    "line",
    ["Một chiếc xe đạp màu 蓝色 dựng cạnh tường.", "Biển hiệu có vẻ là chữ Hán."],
)
@pytest.mark.parametrize(
    "label",
    [
        DESCRIPTION_LABEL,
        # The label of 2026-12-27, kept in conversations saved with it.
        "Mô tả hình ảnh (mô hình thị giác local tự viết, có thể sai; chi tiết không nêu ở đây "
        "thì chưa biết):",
    ],
)
def test_a_model_description_is_not_the_owners_words(line, label):
    """Only what the picture really holds, or the owner writes, lifts the rule."""
    head = "Attached file: a.png\n\n"
    described = f"\n\n{label}\n{line}"
    assert not wants_east_asian(["tả ảnh", f"{head}PHỞ BÒ{described}\n\nTrang 2"])
    assert wants_east_asian(["tả ảnh", f"{head}牛肉面{described}"])
    assert wants_east_asian(["tả ảnh", f"{head}PHỞ BÒ{described}\n\n牛肉面"])


@pytest.mark.parametrize(
    "words, lifted",
    [
        ("viết truyện ngắn về hai chị em", False),
        ("nội quy an toàn lao động", False),
        ("chế độ cho lao động nữ mang thai", False),
        ("chính sách với nước Nga", False),
        ("bảng 20 từ vựng tiếng Nga", True),
        ("bang tu vung tieng nga", True),
        ("thực đơn tiếng Thái", True),
        ("hợp đồng song ngữ", True),
        ("giải thích từ сутул", True),
    ],
)
def test_other_scripts_are_refused_unless_asked_for(words, lifted):
    """A story got "сутул" in a Vietnamese sentence (measured 2026-12-29)."""
    refused = stray_scripts([words])
    assert (refused == EAST_ASIAN) is lifted
    pattern = without_east_asian({"type": "string"}, refused)["pattern"]
    assert bool(re.search(pattern, '"lưng сутул"'[1:-1])) is lifted
    assert re.search(pattern, "lưng còng, góc α")
