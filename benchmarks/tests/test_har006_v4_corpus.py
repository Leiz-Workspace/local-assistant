"""Tests for the v4 pure generator and its refusal to fake production corpus data."""

import hashlib
import json

import pytest

from benchmarks.har006_v4_corpus import generator


def test_seed_and_order_are_stable():
    assert (
        generator.test_seed(1)
        == hashlib.sha256(b"har-006-v4/test-seed/1").digest()[:8].hex()
    )
    assert generator.case_seed("F/tab-01/1") == generator.case_seed("F/tab-01/1")
    assert generator.keyed_order(
        "x", "0123456789abcdef", ["b", "a"]
    ) == generator.keyed_order("x", "0123456789abcdef", ["b", "a"])


def test_author_view_hides_private_spec_material():
    spec = generator.load_spec()
    view = generator.author_view(spec)
    assert view["schema"] == "har006-v4-spec-author/1"
    assert "literals" not in view
    assert "allocation" not in view
    assert view["search"]["forbidden_trigrams"]
    assert all(
        item["text"] not in json.dumps(view, ensure_ascii=False)
        for item in spec["literals"]
    )


def test_literal_variants_and_reader_lines():
    literals = ["<|im_start|>", "<|im_end|>"]
    text = "a\r\nb\n"
    assert generator.strip_literals("x<|im_start|>y", literals) == "xy"
    assert generator.mark_literals("x<|im_start|>y", literals).startswith("x\\u003c")
    assert generator.reader_lines(text) == ["a", "b"]


def test_spec_and_allocation_checks():
    spec = generator.load_spec()
    assert len(spec["allocation"]["F"]) == 192
    assert len(spec["allocation"]["U"]) == 192
    assert len(spec["allocation"]["L"]) == 264
    assert generator.design_problems(
        {"master_seed": "0123456789abcdef", "cases": []}, spec=spec
    ) == ["allocation:F", "allocation:L", "allocation:U"]


def test_production_build_requires_blind_templates(tmp_path):
    spec = generator.load_spec()
    with pytest.raises(generator.TemplateError):
        generator.load_templates(spec, tmp_path)
    with pytest.raises(
        generator.TemplateError, match="production_generator_not_complete"
    ):
        generator.build_corpus("0123456789abcdef", spec=spec, templates={"blind": {}})
