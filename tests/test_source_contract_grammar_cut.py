"""Verify that a source-contract value cut by grammar bounds is refused, never returned VALID."""

import hashlib
import json
from uuid import uuid4

import pytest

from src.application.services.source_output_contract import (
    GRAMMAR_MAX_UNITS,
    VALUE_MAX_ABS,
    VALUE_MAX_UNITS,
    SourceContractError,
    quote_catalog,
    response_schema,
    validate_completion,
)

QUOTE = "Tong thanh toan: 14.101.250.000 VND"


def catalog():
    """Build one admitted source line through the real catalog path."""
    raw = json.dumps(
        {
            "run_id": str(uuid4()),
            "call_id": str(uuid4()),
            "name": "workspace.read",
            "data": {
                "workspace_id": str(uuid4()),
                "content_trust": "untrusted",
                "omitted": dict(hidden=0, unsafe=0, non_text=0, non_python=0),
                "lines": [
                    {
                        "path": "src/invoice.py",
                        "source_sha256": "a" * 64,
                        "line_number": 7,
                        "line_text": QUOTE,
                        "content_trust": "untrusted",
                    }
                ],
            },
        }
    ).encode()
    return quote_catalog(
        [raw], [{"index": 0, "sha256": hashlib.sha256(raw).hexdigest()}]
    )


def wire(value):
    """Wrap one value literal (already JSON text) in a native completion."""
    content = '{"value":' + value + ',"quote":' + json.dumps(QUOTE) + "}"
    return {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ]
    }


def refused(value):
    """Return whether the host refuses the value with the existing invalid code."""
    try:
        validate_completion(wire(value), catalog())
    except SourceContractError as error:
        assert error.code == "source_contract_invalid"
        return True
    return False


def test_schema_keeps_shape_and_moves_bounds_to_host():
    """The integer branch has no grammar bounds and the string grammar bound is one past the host bound."""
    schema = response_schema(catalog())
    assert GRAMMAR_MAX_UNITS == VALUE_MAX_UNITS + 1 == 257
    assert schema["anyOf"][1]["properties"]["value"] == {
        "anyOf": [
            {"type": "string", "minLength": 1, "maxLength": 257},
            {"type": "number"},
        ]
    }
    assert schema["anyOf"][1]["properties"]["quote"] == {
        "type": "string",
        "enum": [QUOTE],
    }
    assert schema["anyOf"][0]["properties"] == {
        "value": {"type": "null"},
        "quote": {"type": "null"},
    }


def test_live_vnd_amount_is_returned_whole_and_accepted():
    """14101250000 exceeds int32 but is no longer cut to 1410125000 by an int32 grammar."""
    result = validate_completion(wire("14101250000"), catalog())
    assert result["status"] == "VALID"
    assert not refused("-14101250000")


def test_integer_digit_cap_is_refused():
    """llama.cpp closes an unbounded integer at 16 digits, so 16 or more digits are refused."""
    assert VALUE_MAX_ABS == 999_999_999_999_999
    assert not refused(str(VALUE_MAX_ABS))
    assert not refused(str(-VALUE_MAX_ABS))
    assert refused(str(VALUE_MAX_ABS + 1))
    assert refused(str(-VALUE_MAX_ABS - 1))
    assert refused("1234567890123456")
    assert refused("12345678901234567")


def test_cut_string_is_refused_and_longest_host_value_is_accepted():
    """A 300-character value closed by the grammar at 257 is refused; 256 is still valid."""
    longest = "x" * VALUE_MAX_UNITS
    assert not refused(json.dumps(longest))
    original = "y" * 300
    cut = original[:GRAMMAR_MAX_UNITS]
    assert refused(json.dumps(cut))
    assert refused(json.dumps(original))
    assert refused('""')


def test_escape_units_are_counted_like_the_grammar():
    """Each JSON escape is one grammar unit, so a cut escaped surrogate-pair string is refused."""
    pair = "\\ud83d\\ude00"
    # 1 + 128 * 2 = 257 grammar units, but only 129 decoded characters.
    assert refused('"a' + pair * 128 + '"')
    # 256 grammar units: 128 escaped pairs decode to 128 characters and are accepted.
    assert not refused('"' + pair * 128 + '"')
    # Raw astral characters are one grammar unit each.
    assert not refused(json.dumps("\U0001f600" * VALUE_MAX_UNITS, ensure_ascii=False))
    assert refused(json.dumps("\U0001f600" * GRAMMAR_MAX_UNITS, ensure_ascii=False))
    # Escaped backslashes and quotes are single units as well.
    assert not refused('"' + "\\\\" * VALUE_MAX_UNITS + '"')
    assert refused('"' + '\\"' * GRAMMAR_MAX_UNITS + '"')


@pytest.mark.parametrize("value", ['"\\ud83d"', "true", "1.5", "[1]"])
def test_other_invalid_values_keep_the_existing_failure(value):
    """Lone surrogates and non string/integer values still fail with source_contract_invalid."""
    assert refused(value)


def test_a_decimal_is_refused_instead_of_cut_at_the_point():
    """The number branch lets "12.5" decode whole, and the host refuses every non-integer."""
    for value in ("12.5", "1e5", "12.0", "-0.5"):
        assert refused(value)
    assert not refused("12")


def test_non_ascii_digits_are_refused_like_the_standard_parser():
    """The unit-counting scanner never decides validity: 1٢٣ is not JSON."""
    assert refused("1\u0662\u0663".encode().decode("unicode_escape"))
