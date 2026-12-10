"""ADR-211 §6.1: withheld_create narrows only creation tools and changes nothing else."""

import pytest

from src.application.services.capability_router import Route
from src.application.services.tool_registry import (
    CREATE_TOOLS,
    CreationFlags,
    TRANSFORM_TOOLS,
)
from tests.test_agent_create_tools import ReadyTools, full_registry

READY = ReadyTools(set(CREATE_TOOLS.values()))


def names(registry):
    return [item["name"] for item in registry.catalog()]


def build(text, *, withheld=frozenset(), route=None, **kwargs):
    creation = CreationFlags(documents=True, image=True).for_request(text, None)
    return full_registry(
        READY, creation=creation, withheld_create=withheld, route=route, **kwargs
    )


TEXTS = [
    "Tạo file Word kế hoạch học tập",
    "Make an Excel sheet and a PDF of the budget",
    "Vẽ một con rồng",
    "Thời tiết hôm nay thế nào?",
]


@pytest.mark.parametrize("text", TEXTS)
def test_empty_withheld_is_the_identical_catalog(text):
    assert build(text).catalog() == build(text, withheld=frozenset()).catalog()


@pytest.mark.parametrize("text", TEXTS)
def test_withholding_every_create_tool_equals_no_create_request(text):
    withheld = frozenset(CREATE_TOOLS)
    narrowed = names(build(text, withheld=withheld))
    assert not set(narrowed) & set(CREATE_TOOLS)
    assert narrowed == [n for n in names(build(text)) if n not in CREATE_TOOLS]


def test_only_create_tool_names_are_withheld():
    text = "Tạo file Word kế hoạch học tập"
    base = names(build(text))
    withheld = frozenset(
        {
            "doc.create_docx",
            "web.search",
            "code.run",
            "memory.remember",
            "skill.load",
            *TRANSFORM_TOOLS,
        }
    )
    narrowed = names(build(text, withheld=withheld))
    assert "doc.create_docx" in base and "doc.create_docx" not in narrowed
    assert [n for n in base if n != "doc.create_docx"] == narrowed


def test_withheld_beats_a_route_that_would_add_it():
    text = "Viết giúp mình một bản kế hoạch"
    routed = names(build(text, route=Route("document:docx")))
    withheld = names(
        build(
            text, route=Route("document:docx"), withheld=frozenset({"doc.create_docx"})
        )
    )
    assert "doc.create_docx" in routed and "doc.create_docx" not in withheld


def test_withheld_attribute_is_filtered():
    registry = build("x", withheld={"web.search", "image.generate"})
    assert registry.withheld_create == frozenset({"image.generate"})
