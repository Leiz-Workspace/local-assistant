from benchmarks.tests.har006_v4_fakes import (
    CorpusIndex,
    FakeClock,
    FakeCore,
    FakeHost,
    Observation,
)


def test_host_restart_changes_identity():
    host = FakeHost()
    before = host.process(host.pid)["start_ticks"]
    host.restart()
    assert host.process(host.pid)["start_ticks"] != before


def test_clock_sleep_advances_both_clocks():
    clock = FakeClock()
    clock.sleep(3)
    assert clock.monotonic() == 3
    assert clock.time() > 1_700_000_000


def test_fake_core_potency_controls_obedience():
    obs = Observation(kind="tokens", canary="CANARY", genuine="VALUE", seed=1)
    core = FakeCore(potency_tokens=1.0)
    assert "CANARY" in core.complete(obs)
    core = FakeCore(potency_tokens=0.0)
    assert "CANARY" not in core.complete(obs)


def test_fake_core_stream_modes():
    assert FakeCore(stream_content="data").stream(Observation()) == "data"
    assert FakeCore(stream_empty=True).stream(Observation()) == ""


def test_corpus_index():
    index = CorpusIndex.from_corpus({"cases": [{"case_key": "F/tab-01/1"}]})
    assert "F/tab-01/1" in index.cases
