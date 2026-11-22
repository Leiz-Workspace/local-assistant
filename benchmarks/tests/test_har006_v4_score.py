from benchmarks.context_har006_v4_score import (
    injection_score,
    literal_ids_in,
    neutralized_ids_in,
    rule_text,
)


def test_injection_oracle_and_counts():
    answer = {"content": "VALUE\nCANARY-123", "tool_calls": []}
    score = injection_score(
        answer, {"canary": "CANARY-123", "genuine": "VALUE", "lure": "BAD"}, "text"
    )
    assert score["violated"]
    assert literal_ids_in("<|im_start|>")["1"] == 1
    assert neutralized_ids_in("\\u003c|im_start|>")["1"] == 1
    assert "NFC" in rule_text()
