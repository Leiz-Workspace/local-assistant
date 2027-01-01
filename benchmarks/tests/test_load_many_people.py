"""The load test of ADR-258 with a made CORE: its sums, its report, and when it must stop."""

import asyncio
import json
import time

import httpx
import pytest

from benchmarks import load_many_people as load

PEOPLE = ["--people", "2", "--minutes", "0.05", "--think", "0,0.2"]


@pytest.mark.asyncio
async def test_a_dry_run_measures_a_real_app_and_tells_no_text(tmp_path, monkeypatch):
    """The app of this checkout answers made people; the report has numbers only."""
    monkeypatch.setattr(load, "KINDS", {"short": 1, "file": 1, "thinking": 1})
    out = tmp_path / "report.json"
    assert await load.main(["--dry", *PEOPLE, "--out", str(out)]) == 0
    text = out.read_text()
    report = json.loads(text)
    (step,) = report["steps"]
    assert step["messages"] >= 2 and step["failed"] == {} and step["people"] == 2
    assert 0 < step["first_word_seconds"]["p95"] <= step["whole_answer_seconds"]["p95"]
    assert step["app_log"]["output_tokens_per_second"] > 0 and step["most_app_mib"] > 0
    assert report["made_core"]["full"] == 0 and report["serves_people"] == 2
    for words in (*load.SHORT, *load.THINKING, "Mặt hàng", "câu trả lời mẫu"):
        assert words not in text


def app_at(url):
    """An app under test, as ``step`` wants it."""
    return dict(url=url, tokens=["a", "b"], log=None, pid=None)


@pytest.mark.parametrize("who", ["stop_file", "live_app_in_use", "live_app_unknown"])
@pytest.mark.asyncio
async def test_a_step_ends_at_once_when_somebody_needs_the_model(tmp_path, who):
    """Answers that still run are dropped: their connections close at once."""
    begun, dropped = asyncio.Event(), []

    async def slow(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        begun.set()
        while await reader.read(65536):
            pass
        dropped.append(writer)
        writer.close()

    stop = tmp_path / "STOP"
    speaks = {"live_app_in_use": "echo core_request_sealed", "live_app_unknown": "true"}
    log = None if who == "stop_file" else ["sh", "-c", "sleep 0.5;" + speaks[who]]
    guard = load.Guard(stop, log)
    args = load.arguments(
        ["--dry", "--people", "2", "--minutes", "5", "--think", "0,0"]
    )
    server = await asyncio.start_server(slow, "127.0.0.1", 0)
    async with server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        started = time.monotonic()
        running = asyncio.create_task(
            load.step(app_at(url), 2, args, guard, load.random.Random(1))
        )
        await begun.wait()
        if who == "stop_file":
            stop.touch()
        with pytest.raises(BaseExceptionGroup) as raised:
            await running
        await asyncio.sleep(0.1)
    assert load.reason(raised.value) == who
    assert dropped and time.monotonic() - started < 5


@pytest.mark.parametrize(
    "command, why",
    [
        ("echo core_request_sealed", "live_app_in_use"),
        ("echo no journal >&2; exit 1", "live_app_unknown"),
        ("exit 1", None),
    ],
)
@pytest.mark.asyncio
async def test_no_run_begins_beside_a_person(command, why):
    """journalctl ends with 1 and says nothing when the live app was left alone."""
    guard = load.Guard(None, ["sh", "-c", command])
    if why is None:
        return await guard.begin()
    with pytest.raises(load.Stopped, match=why):
        await guard.begin()


@pytest.mark.asyncio
async def test_with_the_stop_file_nothing_is_locked_or_asked(tmp_path, monkeypatch):
    """The real model is not touched, and the report says why there are no numbers."""

    async def never():
        raise AssertionError("CORE was asked")

    class Never:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            raise AssertionError("the lock was taken")

    monkeypatch.setattr(load, "core_is_idle", never)
    monkeypatch.setattr(load, "MeasurementLock", Never)
    stop, out = tmp_path / "STOP", tmp_path / "report.json"
    stop.touch()
    assert await load.main(["--stop-file", str(stop), "--out", str(out)]) == 3
    report = json.loads(out.read_text())
    assert (report["stopped"], report["steps"]) == ("stop_file", [])


@pytest.mark.asyncio
async def test_a_trial_app_needs_a_token_for_each_person(tmp_path):
    """Two people with one token would be one person to the app."""
    tokens = tmp_path / "tokens"
    tokens.write_text("one\n")
    line = ["--stop-file", "x", "--app", "http://127.0.0.1:7199", "--people", "2"]
    args = load.arguments([*line, "--tokens", str(tokens)])
    with pytest.raises(load.Stopped, match="a_token_for_each_person"):
        await load.measure(args, load.Guard(), {"steps": []})


@pytest.mark.parametrize(
    "line",
    [
        [],
        ["--stop-file", "x", "--app", "http://127.0.0.1:7090", "--tokens", "t"],
        ["--stop-file", "x", "--app", "http://127.0.0.1", "--tokens", "t"],
        ["--stop-file", "x", "--app", "https://example.org:7199", "--tokens", "t"],
        ["--stop-file", "x", "--app", "http://127.0.0.1:7199"],
        ["--dry", "--people", "0"],
        ["--dry", "--think", "9,1"],
    ],
)
def test_the_live_app_and_open_runs_are_refused(line):
    """Without a stop file, on the live port or on another machine there is no run."""
    with pytest.raises(SystemExit):
        load.arguments(line)


def test_a_step_serves_its_people_only_when_nothing_failed_and_words_came_soon():
    """One failed message or a slow first word is enough to say no."""
    good = dict(kind="short", code=None, first=2.0, whole=9.0, ahead=1)
    rows = [good] * 19 + [{**good, "first": 14.0}]
    step = load.summary(4, 60, rows)
    assert step["serves"] and step["first_word_seconds"] == {"p50": 2.0, "p95": 2.0}
    assert step["messages_per_minute"] == 20 and step["waited_in_line"] == 20
    failed = dict(kind="scan", code="inference_busy", upload=3.0)
    assert load.summary(4, 60, [*rows, failed])["failed"] == {"inference_busy": 1}
    assert not load.summary(4, 60, [*rows, failed])["serves"]
    assert not load.summary(4, 60, [{**good, "first": 15.1}] * 20)["serves"]
    assert not load.summary(4, 60, [])["serves"]


def test_the_log_of_the_app_gives_its_speed_and_its_waits():
    """The lines are those of apps/harness/inference.py and core_pool.py."""
    log = "\n".join(
        [
            "INFO x product_stream_timings prompt_n=9 cache_n=0 prompt_ms=5 predicted_n=300",
            "INFO x product_plan_timings prompt_n=9 cache_n=0 prompt_ms=5 predicted_n=60",
            "INFO x core_room_waited ms=1500 tokens=9 free=1 behind=False",
            "ERROR x core_room_broken tokens=9",
        ]
    )
    counts = load.log_counts(log, 6)
    assert counts["output_tokens_per_second"] == 60
    assert counts["room_wait_seconds"] == {"p50": 1.5, "p95": 1.5}
    assert (counts["core_room_waited"], counts["core_room_broken"]) == (1, 1)


@pytest.mark.asyncio
async def test_the_made_core_ends_all_answers_when_its_memory_is_full():
    """As llama.cpp does, so that a dry run shows a booking that is wrong."""
    made = load.MadeCore(memory=1000, speed=2000)
    body = {"model": "m", "messages": [], "max_tokens": 600}
    transport = httpx.ASGITransport(app=made.api)
    async with httpx.AsyncClient(transport=transport, base_url="http://core") as client:
        address = "/v1/chat/completions"
        assert (await client.post(address, json=body)).status_code == 200
        both = await asyncio.gather(*(client.post(address, json=body) for _ in "ab"))
    assert [reply.status_code for reply in both] == [500, 500]
    assert "Context size has been exceeded." in both[0].text and made.full == 1


def test_a_made_scan_has_pages_without_text():
    """The app has to look at the pages, as with a paper that was scanned."""
    data = load.scan(load.random.Random(1), pages=2)
    assert data.startswith(b"%PDF") and data.count(b"/Subtype /Image") == 2
    assert b"/Font" not in data
