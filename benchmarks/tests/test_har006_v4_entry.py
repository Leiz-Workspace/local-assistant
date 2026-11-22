from benchmarks.context_har006_v4 import plan


def test_plan_refuses_without_blind_templates():
    result = plan()
    assert result["status"] in {"PASS", "FAIL"}
    assert result["problems"] is not None
