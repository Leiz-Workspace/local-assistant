from benchmarks.context_har006_v4_oc import PINNED_SHA256, pinned_stream_ok, tolerance


def test_pinned_stream_and_tolerance():
    assert len(PINNED_SHA256) == 64
    assert pinned_stream_ok()
    assert tolerance(0.5, 4000) > 0


def test_oc_fails_closed_until_table_exists():
    from benchmarks.context_har006_v4_oc import run

    assert run(protocol_text="protocol")["status"] == "FAIL"
    assert "oc_simulation_mismatch" in run(protocol_text="protocol")["protocol_problems"]
