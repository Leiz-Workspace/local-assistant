"""Page reading in its own process: same answers, bounded time and memory, nothing left behind."""

import asyncio
import json
import logging
import time
from pathlib import Path

import pytest

from src.application.services.web_fetch_policy import WebFetchError
from src.infrastructure import static_page_worker as worker
from src.infrastructure.static_web_text import extract_static

URL = "https://example.org/article"
PAGE = (
    "<html><head><title>Tiêu đề</title><link rel=canonical href='/x'></head>"
    '<body>Nội dung \\ "riêng"</body></html>'
).encode()


@pytest.fixture
def started(monkeypatch):
    """Record the page processes started by one test; other tests leave children of their own."""
    processes, start = [], asyncio.create_subprocess_exec

    async def record(*args, **options):
        """Start the real process and keep its handle."""
        processes.append(await start(*args, **options))
        return processes[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    return processes


def gone(process):
    """True when the process has ended and was waited for."""
    return process.returncode is not None and not Path(f"/proc/{process.pid}").exists()


@pytest.mark.asyncio
async def test_the_answer_is_the_one_of_the_extractor(caplog):
    caplog.set_level(logging.DEBUG)
    result = await worker.read_page(PAGE, "text/html", "utf-8", URL)
    assert result == extract_static(PAGE, "text/html", "utf-8", URL)
    plain = await worker.read_page(b"line\nx", "text/plain", "ascii", URL)
    assert plain == (None, "line x", None)
    own = [r.getMessage() for r in caplog.records if r.name == worker.__name__]
    assert own == [f"web_page_worker_complete bytes={len(PAGE)}"] + [
        "web_page_worker_complete bytes=6"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw,code",
    [
        (b"<html><body></body></html>", "web_fetch_text_empty"),
        (b"<html><body>caf\xe9</body></html>", "web_fetch_html_invalid"),
        (b"", "web_fetch_body_limit"),
    ],
)
async def test_the_refusals_keep_their_codes(raw, code):
    with pytest.raises(WebFetchError, match=code):
        await worker.read_page(raw, "text/html", "utf-8", URL)


@pytest.mark.asyncio
async def test_a_page_that_never_ends_is_stopped_without_holding_the_loop(
    monkeypatch, started
):
    """One tag with many attribute names keeps libxml2 busy for 19 seconds per megabyte."""
    monkeypatch.setattr(worker, "PAGE_SECONDS", 0.5)
    names = b"".join(b"a%x " % number for number in range(150000))
    page = b"<html><body><p " + names + b">x</p></body></html>"
    longest, last, done = 0, time.perf_counter(), False

    async def ticker():
        """Measure the longest time the loop could not run."""
        nonlocal longest, last
        while not done:
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            longest, last = max(longest, now - last), now

    ticking = asyncio.create_task(ticker())
    start = time.perf_counter()
    with pytest.raises(WebFetchError, match="web_fetch_timeout"):
        await worker.read_page(page, "text/html", "utf-8", URL)
    assert time.perf_counter() - start < 3
    done = True
    await ticking
    assert longest < 0.4
    assert len(started) == 1 and gone(started[0])


@pytest.mark.asyncio
async def test_a_cancelled_read_leaves_no_process(started):
    names = b"".join(b"a%x " % number for number in range(100000))
    page = b"<html><body><p " + names + b">x</p></body></html>"
    task = asyncio.create_task(worker.read_page(page, "text/html", "utf-8", URL))
    await asyncio.sleep(0.3)
    assert len(started) == 1 and not gone(started[0])
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gone(started[0])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "script,code",
    [
        ("raise SystemExit(3)", "web_fetch_html_invalid"),
        (
            "import os, signal; os.kill(os.getpid(), signal.SIGXCPU)",
            "web_fetch_timeout",
        ),
        ("import os; os.kill(os.getpid(), 9)", "web_fetch_html_invalid"),
    ],
)
async def test_a_worker_that_dies_is_a_finite_error(
    tmp_path, monkeypatch, script, code
):
    """A memory or processor limit ends the process, never the reader."""
    broken = tmp_path / "worker.py"
    broken.write_text(script)
    monkeypatch.setattr(worker, "__file__", str(broken))
    with pytest.raises(WebFetchError, match=code):
        await worker.read_page(PAGE * 2000, "text/html", "utf-8", URL)


@pytest.mark.asyncio
async def test_the_worker_has_limits_and_no_environment(tmp_path, monkeypatch):
    """Secrets of the application's environment do not reach the page's process."""
    monkeypatch.setenv("ASSISTANT_PRIVATE_FIXTURE", "secret")
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import json, os, resource, runpy, sys\n"
        f"m = runpy.run_path({worker.__file__!r}, run_name='page_worker')\n"
        "m['main'].__globals__['extract_static'] = lambda *a: (None, json.dumps(\n"
        "    [sorted(os.environ), resource.getrlimit(resource.RLIMIT_AS),\n"
        "     resource.getrlimit(resource.RLIMIT_CPU)]), None)\n"
        "m['main']()\n"
    )
    code = f"import sys; sys.path.insert(0, {str(worker.ROOT)!r})\n" + probe.read_text()
    probe.write_text(code)
    monkeypatch.setattr(worker, "__file__", str(probe))
    text = (await worker.read_page(PAGE, "text/html", "utf-8", URL))[1]
    names, memory, cpu = json.loads(text)
    assert not [name for name in names if name.startswith(("ASSISTANT", "PATH"))]
    assert memory == [1 << 30, 1 << 30] and cpu == [5, 6]
