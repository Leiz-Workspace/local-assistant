"""ADR-210 §9.2: the host's convert/edit intent over the turn's kept source files."""

import pytest

from src.application.services.transform_intent import (
    CONVERT_TARGETS,
    MAX_SOURCES,
    TRANSFORM_SOURCE_SUFFIXES,
    TransformIntent,
    TransformTools,
    any_intent,
    convert_targets,
    fold,
    transform_intent,
    valid_sources,
)

DOCX = {
    "id": "11111111-1111-4111-8111-111111111111",
    "name": "bao cao.docx",
    "suffix": "docx",
}
XLSX = {
    "id": "22222222-2222-4222-8222-222222222222",
    "name": "so-lieu.xlsx",
    "suffix": "xlsx",
}
MD = {
    "id": "33333333-3333-4333-8333-333333333333",
    "name": "ghi-chu.md",
    "suffix": "md",
}


@pytest.mark.parametrize(
    "text,targets",
    [
        ("chuyển file này sang pdf", {"pdf"}),
        ("Chuyển tệp đính kèm sang định dạng PDF giúp mình", {"pdf"}),
        ("chuyen file nay sang pdf", {"pdf"}),
        ("Convert the attached file to PDF", {"pdf"}),
        ("đổi file Word này sang markdown", {"md"}),
        ("xuất bao cao.docx ra pdf", {"pdf"}),
        ("chuyển file excel này sang csv, rồi chuyển sang pdf", {"csv", "pdf"}),
        ("save this document as .pdf", {"pdf"}),
    ],
)
def test_convert_requests_with_a_reference(text, targets):
    found = transform_intent(text, [DOCX, XLSX])
    assert found == TransformIntent("convert", frozenset(targets), frozenset(targets))


@pytest.mark.parametrize(
    "text",
    [
        "sửa file docx đính kèm cho trang trọng hơn",
        "sửa lỗi chính tả trong bao cao.docx",
        "đổi tên công ty thành ABC trong file này",
        "Please proofread the attached document",
        "chinh sua tai lieu nay",
    ],
)
def test_edit_requests_need_a_docx_source(text):
    assert transform_intent(text, [DOCX]) == TransformIntent(
        "edit", frozenset({"docx"}), frozenset({"docx"})
    )
    assert transform_intent(text, [XLSX, MD]) is None


@pytest.mark.parametrize(
    "text",
    [
        "pdf là gì",
        "làm sao để chuyển file này sang pdf",
        "how to convert this file to pdf",
        "đổi 5 km sang dặm",
        "convert USD to VND",
        "đổi 100 usd sang vnd",
        "viết email xin nghỉ",
        "chuyển sang pdf",  # no reference to a file the turn carries
        "tóm tắt file này",
        "tạo file Word báo cáo tuần",
        "",
        "   ",
    ],
)
def test_ambiguous_or_unrelated_text_asks_for_nothing(text):
    assert transform_intent(text, [DOCX, XLSX]) is None


def test_no_sources_is_always_none():
    for text in ("chuyển file này sang pdf", "sửa file docx đính kèm"):
        assert transform_intent(text, ()) is None
        assert transform_intent(text, None) is None
        assert (
            transform_intent(text, [{"id": 1, "name": "x.docx", "suffix": "docx"}])
            is None
        )
    assert transform_intent(None, [DOCX]) is None


def test_sources_are_validated_and_capped():
    bad = [
        {"id": "", "name": "a.docx", "suffix": "docx"},
        {"id": "x", "name": None, "suffix": "docx"},
        {"id": "x", "name": "a.exe", "suffix": "exe"},
        {"id": "x", "name": "a.pptx", "suffix": "png"},
        "not a dict",
    ]
    assert valid_sources(bad) == ()
    many = [dict(DOCX, id=str(index)) for index in range(MAX_SOURCES + 3)]
    assert len(valid_sources(many)) == MAX_SOURCES
    assert valid_sources(None) == ()


def test_allowlist_matches_the_convert_pairs():
    assert "md" not in CONVERT_TARGETS
    assert convert_targets("docx") == {"pdf"}
    assert convert_targets("md") == {"pdf", "docx"}
    assert convert_targets("csv") == {"pdf", "xlsx"}
    assert convert_targets("xlsx") == {"pdf", "csv"}
    assert convert_targets("png") == frozenset()
    assert (
        "docx" in TRANSFORM_SOURCE_SUFFIXES and "exe" not in TRANSFORM_SOURCE_SUFFIXES
    )


def test_router_form_and_readiness():
    # The router names a kind only: every target the sources allow, no claimed kinds.
    assert any_intent("convert", [DOCX]) == TransformIntent(
        "convert", frozenset({"pdf"}), frozenset()
    )
    assert any_intent("convert", [DOCX, XLSX, MD]).targets == {"pdf", "csv", "docx"}
    assert (
        any_intent("convert", [MD, {**XLSX, "suffix": "csv"}]).targets
        <= CONVERT_TARGETS
    )
    assert any_intent("edit", [DOCX]).kind == "edit"
    assert any_intent("convert", ()) is None
    assert any_intent("other", [DOCX]) is None
    assert TransformTools().any is False
    assert TransformTools(convert=True).any and TransformTools(edit=True).any


def test_fold_removes_marks_and_folds_d():
    assert fold("  Đổi   TỆP  ") == "doi tep"
