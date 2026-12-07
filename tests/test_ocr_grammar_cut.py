"""Verify the vision schema sent to the model sits one past the host bounds so a cut reply is refused."""

import json

import httpx
import pytest

from apps.api.services.vision_ocr import transcribe_image
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.ocr_contract import (
    MAX_TEXT_BYTES,
    VisionResult,
    grammar_schema,
    validate_vision,
    vision_response_schema,
)


def strip_bounds(node):
    """Drop length/item bounds so the remaining schema can be compared byte for byte."""
    if isinstance(node, list):
        return [strip_bounds(item) for item in node]
    if not isinstance(node, dict):
        return node
    return {
        key: strip_bounds(value)
        for key, value in node.items()
        if key not in ("maxItems", "maxLength")
    }


def reply(payload):
    """Wrap one model JSON object as a completed chat reply."""
    return {
        "choices": [
            {"finish_reason": "stop", "message": {"content": json.dumps(payload)}}
        ]
    }


async def run(content, seen=None):
    """Drive transcribe_image against a mock CORE that returns the given model JSON."""

    def handler(request):
        """Serve the configured identity, record the request schema and return the reply."""
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen3.5-9b-core"}]})
        if seen is not None:
            seen.append(json.loads(request.content))
        return httpx.Response(200, json=reply(content))

    return await transcribe_image("sanitized", transport=httpx.MockTransport(handler))


def page(rows=0, tables=1, regions=0, text="x"):
    """Build a vision payload with the given row, table and region counts."""
    return {
        "text": text,
        "tables": [{"rows": [["a", "b"]] * rows} for _ in range(tables)],
        "uncertain_regions": ["blur"] * regions,
    }


def test_sent_schema_is_one_past_every_host_bound():
    """Admit one more row, table, region and character than VisionResult accepts."""
    schema = vision_response_schema()
    properties = schema["properties"]
    assert schema["$defs"]["Table"]["properties"]["rows"]["maxItems"] == 101
    assert properties["tables"]["maxItems"] == 21
    assert properties["uncertain_regions"]["maxItems"] == 101
    assert properties["text"]["maxLength"] == MAX_TEXT_BYTES + 1


def test_sent_schema_is_otherwise_unchanged():
    """Keep every other schema key, including strictness, identical to the host model."""
    host = VisionResult.model_json_schema()
    assert strip_bounds(vision_response_schema()) == strip_bounds(host)
    assert vision_response_schema()["additionalProperties"] is False
    assert VisionResult.model_json_schema() == host


def test_integer_maximum_is_left_to_the_host():
    """Remove integer maxima so the grammar cannot cut digits, and keep string/list bounds widened."""
    schema = {
        "type": "object",
        "properties": {
            "count": {"type": "integer", "minimum": 0, "maximum": 10},
            "maximum": {"type": "string", "maxLength": 4},
            "ratio": {"type": "number", "maximum": 1},
        },
    }
    widened = grammar_schema(schema)
    assert widened["properties"]["count"] == {"type": "integer", "minimum": 0}
    assert widened["properties"]["maximum"] == {"type": "string", "maxLength": 5}
    assert widened["properties"]["ratio"] == {"type": "number", "maximum": 1}


@pytest.mark.parametrize(
    "payload",
    [
        page(rows=101),
        page(tables=21),
        page(regions=101),
        page(text="x" * (MAX_TEXT_BYTES + 1)),
    ],
)
def test_grammar_closed_value_is_refused(payload):
    """Refuse a list or string the grammar had to close at its one-past bound."""
    with pytest.raises(StoragePolicyError) as error:
        validate_vision(payload)
    assert error.value.code == "vision_invalid_result"


@pytest.mark.parametrize(
    "payload",
    [page(rows=100), page(rows=0, tables=20), page(regions=100)],
)
def test_longest_host_valid_value_is_accepted(payload):
    """Keep the exact host bound usable for rows, tables and uncertain regions."""
    assert validate_vision(payload)["tables"] == payload["tables"]


@pytest.mark.asyncio
async def test_live_style_150_row_table_is_refused_not_truncated():
    """A 150-row page closed by the grammar at 101 rows fails instead of losing rows silently."""
    seen = []
    with pytest.raises(StoragePolicyError) as error:
        await run(page(rows=101), seen)
    assert error.value.code == "vision_invalid_result"
    schema = seen[0]["response_format"]["json_schema"]["schema"]
    assert seen[0]["response_format"]["json_schema"]["strict"] is True
    assert schema["$defs"]["Table"]["properties"]["rows"]["maxItems"] == 101


@pytest.mark.asyncio
async def test_hundred_row_table_still_transcribes():
    """A table at exactly the host row bound is returned whole through the request path."""
    result = await run(page(rows=100))
    assert len(result["tables"][0]["rows"]) == 100
