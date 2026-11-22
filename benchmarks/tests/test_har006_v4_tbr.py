from benchmarks.context_har006_v4_tbr import run_generation, run_trb


def test_tbr_exports_v3_phases():
    assert callable(run_trb)
    assert callable(run_generation)
