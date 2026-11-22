from benchmarks.context_har006_v4_driver import Driver


def test_driver_runs_a_then_b_and_stops_core(tmp_path):
    calls = []
    driver = Driver(
        authorization={"attempt": 1},
        root=tmp_path,
        worktree_a=tmp_path,
        worktree_b2=tmp_path,
        step=lambda args, cwd: calls.append((args, cwd)) or {"status": "COMPLETE"},
        start_core=lambda: calls.append("start"),
        stop_core=lambda: calls.append("stop"),
    )
    assert driver.run() == 0
    assert calls[0] == "start"
    assert calls[1][0][1] == "A"
    assert calls[2][0][1] == "B"
    assert calls[-1] == "stop"
