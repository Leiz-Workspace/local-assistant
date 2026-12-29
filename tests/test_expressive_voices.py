"""Lines said again with feeling, in the preset voices only, and never at the cost of a clip (ADR-244)."""

import asyncio
import json
import subprocess
import threading
from pathlib import Path

import numpy as np
import pytest

from src.application.ports.media_generation import GenerationError
from src.application.services.media_audio import pcm16_wav
from src.infrastructure import expressive_voices as module
from src.infrastructure.media_mux import MediaMuxError
from tests.test_lipsync_backend import BUILD_FLAGS, host_path, make_build, sha

RATE = 48000
CONFIG = Path(__file__).resolve().parents[1] / "configs" / module.CONFIG_NAME
FLAGS = [
    "-DAUDIOCPP_MODELS=voxcpm2" if "AUDIOCPP_MODELS" in flag else flag
    for flag in BUILD_FLAGS
]
LINES = [
    ("Trúc Ly", 1.0, "PRIVATE câu một", "surprised, (high) and quick"),
    ("Minh Đức", 1.0, "PRIVATE câu hai", "calm"),
    ("Trúc Ly", 1.0, "PRIVATE câu ba", "laughing"),
]


def tone(seconds, level=0.3):
    """Return s16 mono samples of a tone."""
    wave = level * np.sin(np.arange(round(RATE * seconds)) * 0.05)
    return (wave * 32767).astype("<i2").tobytes()


PLAIN = tone(1.0)


class Presets:
    """The first reader: one second for a line, two for the sentence of a voice."""

    def __init__(self, error=None):
        self.rows, self.error = [], error

    async def __call__(self, lines):
        self.rows.append(list(lines))
        if self.error is not None:
            raise GenerationError(self.error)
        return [tone(2.0) if row[2] == module.REFERENCE else PLAIN for row in lines]


@pytest.fixture
def layout(tmp_path):
    """A config, a sparse pinned GGUF in the model store and a build."""
    gguf = tmp_path / "store/voice/fixture-gguf/fixture.gguf"
    gguf.parent.mkdir(parents=True)
    gguf.write_bytes(bytes(64))
    config = json.loads(CONFIG.read_text("utf-8"))
    config["model"].update(
        dir="fixture-gguf", file="fixture.gguf", bytes=64, sha256=sha(bytes(64))
    )
    path = tmp_path / "voice.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    build = make_build(tmp_path / "build", model_set="voxcpm2", configure=FLAGS)
    return dict(config=path, gguf=gguf, build=build, root=tmp_path)


class Sandbox:
    """Stand in for run_cancellable: write one take per request."""

    def __init__(self, takes=None, returncode=0, error=None):
        self.takes, self.returncode, self.error = takes or {}, returncode, error
        self.command = self.rows = self.voices = None

    def __call__(self, command, *, timeout, cancel, **options):
        assert options["stdout"] == options["stderr"] == subprocess.DEVNULL
        assert options["env"] == {}
        self.command, job = command, host_path(command, "/job")
        self.rows = json.loads((job / "lines.json").read_text("utf-8"))
        self.voices = {path.name: path.read_bytes() for path in job.glob("*.wav")}
        if self.error is not None:
            raise self.error
        for index, row in enumerate(self.rows):
            take = self.takes.get(index, tone(1.2))
            if take is not None:
                path = host_path(command, "/out") / f"{row['id']}.wav"
                path.write_bytes(pcm16_wav(take, RATE))
        return self.returncode


def reader(layout, sandbox, presets=None, flag="1", **options):
    """The second reader over the fake files."""
    environ = {
        module.FLAG: flag,
        "ASSISTANT_MODEL_STORE": str(layout["root"] / "store"),
        "HOME": str(layout["root"]),
    }
    options = (
        dict(
            config_path=layout["config"],
            models_root=layout["root"] / "models",
            runtime_dir=layout["build"],
            work_root=layout["root"] / "work",
            memory_probe=lambda: 20000,
            launcher=sandbox,
            tools=lambda: True,
        )
        | options
    )
    return module.ExpressiveVoices(presets or Presets(), environ=environ, **options)


@pytest.mark.asyncio
async def test_lines_are_said_again_in_the_voices_of_the_first_reader(layout, caplog):
    caplog.set_level("INFO")
    presets, sandbox = Presets(), Sandbox()
    parts = await reader(layout, sandbox, presets)(LINES)
    assert len(parts) == 3 and PLAIN not in parts
    # The first reader reads each line, then one sentence per voice.
    (rows,) = presets.rows
    assert rows == [row[:3] for row in LINES] + [
        ("Trúc Ly", 1.0, module.REFERENCE),
        ("Minh Đức", 1.0, module.REFERENCE),
    ]
    first, second, third = sandbox.rows
    assert first["text"] == "(surprised, high and quick)PRIVATE câu một"
    assert first["voice_ref"] == third["voice_ref"] == "/job/voice0.wav"
    assert second["voice_ref"] == "/job/voice1.wav"
    # Only what the first reader made is ever heard: two seconds and that voice's own lines.
    assert sandbox.voices == {
        "voice0.wav": pcm16_wav(tone(2.0) + PLAIN + PLAIN, RATE),
        "voice1.wav": pcm16_wav(tone(2.0) + PLAIN, RATE),
    }
    command = sandbox.command
    assert "--unshare-all" in command and "--share-net" not in command
    assert (
        "--dev-bind" not in command and command[command.index("--backend") + 1] == "cpu"
    )
    assert command[command.index("CUDA_VISIBLE_DEVICES") + 1] == ""
    assert not any("PRIVATE" in part for part in command)
    assert "PRIVATE" not in caplog.text
    assert list((layout["root"] / "work").iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "take",
    [None, tone(0.3), tone(3.0), b"\0\0" * RATE],
    ids=["missing", "cut short", "babbling", "silent"],
)
async def test_a_take_that_is_not_the_line_keeps_the_plain_reading(layout, take):
    parts = await reader(layout, Sandbox({1: take}))(LINES)
    assert parts[1] == PLAIN and PLAIN not in (parts[0], parts[2])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sandbox",
    [
        Sandbox(returncode=1),
        Sandbox(error=subprocess.TimeoutExpired("cli", 1)),
        Sandbox(error=MediaMuxError("media_mux_failed")),
        Sandbox(error=OSError()),
    ],
    ids=["exit", "timeout", "sandbox", "system"],
)
async def test_a_failure_never_costs_the_clip(layout, sandbox, caplog):
    assert await reader(layout, sandbox)(LINES) == [PLAIN] * 3
    assert "expressive_voices_failed" in caplog.text
    assert list((layout["root"] / "work").iterdir()) == []


@pytest.mark.asyncio
async def test_without_the_flag_or_the_files_the_first_reader_works_alone(layout):
    for change, options in (
        ("expressive_voices_disabled", dict(flag="0")),
        ("expressive_voices_runtime_missing", dict(runtime_dir=layout["root"])),
        ("expressive_voices_runtime_missing", dict(tools=lambda: False)),
        ("expressive_voices_config_invalid", dict(config_path=layout["gguf"])),
        ("expressive_voices_weights_missing", {}),
    ):
        if change == "expressive_voices_weights_missing":
            layout["gguf"].write_bytes(b"other")
        presets, sandbox = Presets(), Sandbox()
        voices = reader(layout, sandbox, presets, **options)
        assert voices.missing() == change and change in module.READINESS_REASONS
        assert await voices(LINES) == [PLAIN] * 3
        assert presets.rows == [[row[:3] for row in LINES]] and sandbox.rows is None


@pytest.mark.asyncio
async def test_a_changed_program_is_not_run(layout):
    build = next((layout["build"] / "bin").iterdir())
    build.write_bytes(bytes(reversed(build.read_bytes())))
    sandbox = Sandbox()
    assert await reader(layout, sandbox)(LINES) == [PLAIN] * 3
    assert sandbox.rows is None


@pytest.mark.asyncio
@pytest.mark.parametrize("free", [None, 8191])
async def test_too_little_memory_keeps_the_plain_reading(layout, free):
    sandbox = Sandbox()
    voices = reader(layout, sandbox, memory_probe=lambda: free)
    assert await voices(LINES) == [PLAIN] * 3 and sandbox.rows is None


@pytest.mark.asyncio
async def test_a_failure_of_the_first_reader_is_still_a_failure(layout):
    voices = reader(layout, Sandbox(), Presets("dialogue_voice_busy"))
    with pytest.raises(GenerationError, match="dialogue_voice_busy"):
        await voices(LINES)


@pytest.mark.asyncio
async def test_cancelling_stops_the_sandbox_first(layout):
    started, stopped = threading.Event(), []

    def launch(command, *, cancel, **_):
        started.set()
        stopped.append(cancel.wait(5))
        raise MediaMuxError("media_mux_cancelled")

    task = asyncio.create_task(reader(layout, launch)(LINES))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped == [True]


def test_every_line_gets_the_same_level_and_no_silent_ends():
    quiet = module.levelled(b"\0\0" * RATE + tone(1.0, 0.05) + b"\0\0" * RATE)
    loud = module.levelled(tone(1.0, 0.9))
    for part in (quiet, loud):
        samples = np.frombuffer(part, dtype="<i2") / 32767
        assert np.sqrt(np.mean(samples**2)) == pytest.approx(module.LEVEL, rel=0.05)
    assert len(quiet) < 2 * RATE * 1.2


@pytest.mark.parametrize(
    "change",
    [
        lambda value: value.update(extra=1),
        lambda value: value.update(model_id="other"),
        lambda value: value["envelope"].update(threads=0),
        lambda value: value["envelope"].update(min_available_mib=1024),
        lambda value: value["model"].update(sha256="0"),
        lambda value: value["runtime"].update(commit="main"),
    ],
)
def test_a_changed_config_is_refused(tmp_path, change):
    value = json.loads(CONFIG.read_text("utf-8"))
    assert module.load_config(CONFIG).model["file"].endswith(".gguf")
    change(value)
    path = tmp_path / "voice.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(module.ConfigError):
        module.load_config(path)
