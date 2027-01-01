"""Test how the host starts the speech worker and reads its answers; the models are never loaded."""

import asyncio
import contextlib
import json
import threading
from pathlib import Path

import numpy as np
import pytest

from src.infrastructure import speech_text
from src.infrastructure.speech_text import SpeechError, command, write_down
from src.infrastructure.speech_text_worker import RATE, louder, repeated

PATHS = {name: Path("/models") / name for name in speech_text.PLACES}
ITEMS = [dict(n=1, pieces=[[0, 9]]), dict(n=2, pieces=[[180, 190]])]


def worker(monkeypatch, *answers, status=0, waits=False):
    """Replace the sandbox by one that gives these answers and then ends or waits to be stopped."""
    stopped = threading.Event()

    def run(paths, spec, sound, gpu, output, seconds, cancel):
        """Write the answers as the worker does, straight to the file."""
        for answer in answers:
            output.write((json.dumps(answer) + "\n").encode())
        output.flush()
        if waits:
            assert cancel.wait(10)
            stopped.set()
        return status

    monkeypatch.setattr(speech_text, "run", run)
    monkeypatch.setattr(speech_text, "POLL_SECONDS", 0.01)
    return stopped


async def heard(tmp_path):
    """Every answer, and the error that ended them."""
    found = []
    try:
        async for answer in write_down(PATHS, tmp_path / "audio.pcm", ITEMS):
            found.append(answer)
    except SpeechError as error:
        return found, error
    return found, None


@pytest.mark.asyncio
async def test_a_crash_keeps_the_answers_before_it(tmp_path, monkeypatch):
    """The error says whether the model ever ran: only then is the item to blame."""
    answers = [dict(language="Vietnamese"), dict(n=1, lines=[[0, "chào"]])]
    worker(monkeypatch, *answers, status=1)
    found, error = await heard(tmp_path)
    assert found == answers and error.code == "speech_failed" and error.started
    worker(monkeypatch, status=1)
    found, error = await heard(tmp_path)
    assert found == [] and not error.started
    worker(monkeypatch, *answers)
    assert await heard(tmp_path) == (answers, None)


@pytest.mark.asyncio
async def test_closing_the_answers_ends_the_worker_first(tmp_path, monkeypatch):
    """Whoever takes the GPU next must not meet a worker that is still there."""
    stopped = worker(monkeypatch, dict(language="English"), waits=True)
    answers = write_down(PATHS, tmp_path / "audio.pcm", ITEMS)
    async with asyncio.timeout(10), contextlib.aclosing(answers):
        assert await anext(answers) == dict(language="English")
        assert not stopped.is_set()
    assert stopped.is_set()


def test_the_sandbox_can_write_nowhere_and_has_no_network():
    """The model folders are pinned by the voice manifest: one stray file there stops all voice."""
    nodes = ("/dev/nvidia0", "/dev/nvidiactl")
    for spec, gpu in (
        (dict(mode="find"), None),
        (dict(mode="write"), None),
        (dict(mode="write"), (0, nodes)),
    ):
        args = command(PATHS, spec, 7, gpu)
        assert "--unshare-all" in args and "--share-net" not in args
        assert not {"--bind", "--bind-try", "--bind-fd"} & set(args)
        at = [place for place, arg in enumerate(args) if arg == "--dev-bind"]
        assert [args[place + 1] for place in at] == list(nodes if gpu else ())
        assert args[args.index("PYTHONDONTWRITEBYTECODE") + 1] == "1"
        assert "-B" in args and args[-1] == json.dumps(spec, separators=(",", ":"))


def test_a_stuck_model_is_noticed_and_real_speech_is_not():
    """The same few words over and over are no transcript; an emphatic speaker is one."""
    assert repeated("cảm ơn " * 12)
    assert repeated("Rồi. " * 30)
    assert repeated("bắt đầu " + "xin mời các bạn đón xem " * 7)
    assert not repeated("không không không không, tôi không đồng ý với cách làm này")
    assert not repeated("một hai ba bốn năm sáu bảy tám chín mười mười một mười hai")
    assert not repeated("")


def test_a_quiet_speaker_is_as_loud_as_the_others_for_the_detector():
    """Each stretch counts alone, and silence stays silence."""
    window = np.zeros(15 * RATE, "float32")
    window[: 5 * RATE] = 0.4
    window[5 * RATE : 10 * RATE] = -0.01
    made = louder(window)
    assert made[0] == pytest.approx(0.5) and made[6 * RATE] == pytest.approx(-0.5)
    assert not made[10 * RATE :].any()
