from benchmarks.context_har006_v4_records import (
    RunLock,
    master_seed,
    next_record_number,
    protocol_closed,
    write_closure,
)


def test_master_seed_and_record_number(tmp_path):
    assert len(master_seed("reply", "a" * 40, "b" * 40)) == 16
    assert next_record_number(tmp_path) == 1


def test_closure_and_protocol_closed(tmp_path):
    (tmp_path / "attempt-1").mkdir()
    write_closure(
        tmp_path,
        1,
        "final",
        reason="HOLD",
        consequence="terminal_hold",
        written_by="test",
        clock=type("C", (), {"time": lambda _: 1})(),
    )
    assert protocol_closed(tmp_path)


def test_run_lock(tmp_path):
    with RunLock(tmp_path, 1):
        assert (tmp_path / "attempt-1" / "run.lock").exists()


def test_refusal_and_pending_state(tmp_path):
    from benchmarks.context_har006_v4_records import pending, record_refusal

    (tmp_path / "attempt-1").mkdir()
    record_refusal(
        tmp_path,
        1,
        window="A",
        code="plan_mismatch",
        consequence="retry",
        command="plan",
    )
    assert pending(tmp_path, 1)["consequence"] == "retry"
