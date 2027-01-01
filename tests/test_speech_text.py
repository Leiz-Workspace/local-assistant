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
from src.infrastructure.speech_text_worker import RATE, heard_whole, louder, repeated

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


class Giving:
    """A model that hears the texts of a few stretches, and gives up where it is told to."""

    def __init__(self, said, gives_up=100):
        """``said`` is {(first, last): text}; from the first second on it cannot hear more than this."""
        self.said, self.gives_up, self.asked = said, gives_up, []

    def hear(self, sound, first, last, language):
        """(text, complete) of one stretch."""
        self.asked.append((round(first, 1), round(last, 1)))
        if first < 2 and last - first > self.gives_up:
            return "câu chuyện", True
        words = [
            text for (a, b), text in self.said.items() if a >= first - 0.2 and b <= last
        ]
        return " ".join(words), True


SAID = {
    (1.0, 5.5): "khi mà con anh không có cái răng đó",
    (6.0, 10.5): "thì cái xương hàm nó sẽ bị teo đi",
    (11.0, 20.0): "và nó tiêu rồi thì như vậy cái xương hàm ở đây nó rất là mỏng",
}


def pausing():
    """Thirty seconds of sound, quiet between the three sentences of SAID."""
    sound = np.full(30 * RATE, 1000, "<i2")
    for at in (5.6, 10.6):
        sound[int(at * RATE) : int((at + 0.3) * RATE)] = 0
    return sound


def test_a_piece_the_model_gave_up_on_is_heard_again_in_parts():
    """19 seconds of speech once came back as two words, and nobody was told."""
    everything = " ".join(SAID.values())
    for most, parts in ((15, 2), (6, 3)):
        model = Giving(SAID, gives_up=most)
        rows = heard_whole(model, pausing(), 1.0, 20.0, "Vietnamese")
        assert " ".join(text for _, text in rows) == everything
        assert len(rows) == parts and rows[0][0] == 1.0
        assert [at for at, _ in rows] == sorted(at for at, _ in rows)


def test_what_is_short_full_or_really_thin_stays_as_it_is():
    """No second text takes the place of a good one, and music is not heard for ever."""
    sound = pausing()
    model = Giving(SAID)
    assert heard_whole(model, sound, 1.0, 20.0, None) == [
        [1.0, " ".join(SAID.values())]
    ]
    assert len(model.asked) == 1
    model = Giving({(1.0, 2.0): "ừ"})
    assert heard_whole(model, sound, 1.0, 4.0, None) == [[1.0, "ừ"]]
    assert len(model.asked) == 1
    for text in ("vâng ạ", ""):
        model = Giving({(1.0, 2.0): text})
        assert heard_whole(model, sound, 1.0, 20.0, None) == [[1.0, text]]
        assert len(model.asked) <= 7
