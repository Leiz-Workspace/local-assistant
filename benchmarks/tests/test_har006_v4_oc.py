from benchmarks.context_har006_v4_oc import PINNED_SHA256, pinned_stream_ok, tolerance


def test_pinned_stream_and_tolerance():
    assert len(PINNED_SHA256) == 64
    assert pinned_stream_ok()
    assert tolerance(0.5, 4000) > 0
