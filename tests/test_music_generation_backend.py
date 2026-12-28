"""Verify the ACE Music backend (ADR-234) with fakes and one real sandbox run.

No weights, audio.cpp build, GPU, CORE or app are used: the GGUF is a small sparse stand-in, the
build a stand-in bin/ with a receipt and the sandboxes a scripted launcher. The last tests run
the real bubblewrap commands and the real FFmpeg MP3 step with a short Python script in place of
the CLI and no device nodes; they are skipped when bwrap, FFmpeg or prlimit is missing.
"""

import asyncio
import json
import logging
import shutil
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from src.application.ports.media_generation import GenerationError
from src.application.services.media_audio import pcm16_wav
from src.infrastructure import music_generation as module
from src.infrastructure.lipsync import ConfigError, runtime_bin
from src.infrastructure.media_mux import MediaMuxError
from src.infrastructure.music_generation import (
    AceMusicBackend,
    MusicReadiness,
    MusicRequest,
    create_music_backend,
    load_config,
)
from tests.test_lipsync_backend import (
    BUILD_FLAGS,
    COMMIT,
    FakeCoordinator,
    host_path,
    make_build,
    mutate,
    needs_real,
    option,
    sha,
    wait_for,
)

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "configs" / module.CONFIG_NAME
MODEL_BYTES = 8192
MUSIC_FLAGS = [
    "-DAUDIOCPP_MODELS=ace_music" if "AUDIOCPP_MODELS" in flag else flag
    for flag in BUILD_FLAGS
]
STYLE = "PRIVATE-STYLE warm acoustic ballad, 80 BPM"
LYRICS = "PRIVATE-LYRICS dòng một\n[Chorus]\ndòng hai = hết"
REQUEST = MusicRequest(STYLE, LYRICS, "vi", 15, 7)


def wav_of(seconds, rate=48000, channels=2):
    """Return a constant, audible s16 WAV of the given length."""
    return pcm16_wav(
        b"\x00\x10" * channels * round(rate * seconds), rate, channels=channels
    )


def mp3_of(seconds, head=b"\xff\xfb"):
    """Return bytes with an MP3 signature and the size of a 192 kbit/s song."""
    return head + bytes(int(module.MP3_SECOND_BYTES * seconds))


@pytest.fixture
def layout(tmp_path):
    """Lay out a config, a sparse pinned GGUF where the download tool left it, and a build."""
    gguf = tmp_path / "models/candidates/tts/fixture-gguf/fixture.gguf"
    gguf.parent.mkdir(parents=True)
    gguf.write_bytes(bytes(MODEL_BYTES))
    config = json.loads(CONFIG.read_text("utf-8"))
    config["model"].update(
        dir="fixture-gguf",
        file="fixture.gguf",
        bytes=MODEL_BYTES,
        sha256=sha(bytes(MODEL_BYTES)),
    )
    config["envelope"]["threads"] = 1
    path = tmp_path / "music.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    build = make_build(tmp_path / "build", model_set="ace_music", configure=MUSIC_FLAGS)
    return dict(
        config=path,
        models=tmp_path / "models",
        gguf=gguf,
        build=build,
        jobs=tmp_path / "jobs",
    )


class FakeLauncher:
    """Stand in for run_cancellable: the first run writes the WAV, the second the MP3."""

    def __init__(self, song=wav_of(12), mp3=mp3_of(12), *, at="song", error=None):
        self.outputs = dict(song=song, mp3=mp3)
        self.at, self.error = at, error
        self.commands, self.timeouts, self.steps = [], [], []
        self.started = threading.Event()
        self.on_step = lambda step: None

    def __call__(self, command, *, timeout, cancel, **options):
        assert options["stdout"] == options["stderr"] == subprocess.DEVNULL
        assert options["env"] == {}
        step = "mp3" if "/usr/bin/ffmpeg" in command else "song"
        self.commands.append(command)
        self.timeouts.append(timeout)
        self.steps.append(step)
        self.on_step(step)
        if step == self.at:
            self.started.set()
            if self.error == "hang":
                assert cancel.wait(20)
                raise MediaMuxError("media_mux_cancelled")
            if self.error == "timeout":
                raise subprocess.TimeoutExpired(command, timeout)
            if self.error == "exit":
                return 1
            if self.error is not None:
                raise self.error
        out, content = host_path(command, "/out"), self.outputs[step]
        name = "music.wav" if step == "song" else "music.mp3"
        if isinstance(content, Path):
            (out / name).symlink_to(content)
        elif content is not None:
            (out / name).write_bytes(content)
        return 0


def backend_for(layout, launcher=None, *, gpus=((0, 5000),), **over):
    """Build a ready backend over the stand-in layout with every seam injected."""

    async def probe():
        return list(gpus)

    options = dict(
        environ={module.MUSIC_FLAG: "1"},
        config_path=layout["config"],
        models_root=layout["models"],
        runtime_dir=layout["build"],
        gpu_probe=probe,
        memory_probe=lambda: 40000,
        disk_probe=lambda path: 100 * 1024**3,
        work_root=layout["jobs"],
        devices=lambda index: ("/dev/null",),
        launcher=FakeLauncher() if launcher is None else launcher,
        randbelow=lambda bound: 1234,
        tools=lambda: True,
    )
    return AceMusicBackend(**{**options, **over})


def leftovers(layout):
    """Return what is left in the job root."""
    return list(layout["jobs"].iterdir()) if layout["jobs"].exists() else []


async def refused(backend, request=REQUEST):
    """Run one job that must fail and return its finite code."""
    with pytest.raises(GenerationError) as error:
        await backend.generate(request)
    assert error.value.code in module.CODES
    assert not backend.admission.locked()
    return error.value.code


# ---------------------------------------------------------------- config, files, readiness


def test_the_committed_config_pins_the_tried_model_and_build():
    config = load_config(CONFIG)
    assert config.model["repository"] == "audio-cpp/ACE-Music-V1-Flash-GGUF"
    assert config.model["bytes"] == 6772988896
    assert config.runtime["commit"] == COMMIT
    assert config.revision == "61ee69f3f791+audiocpp-cc4fc23255d8"
    assert config.envelope == dict(
        measured=True,
        min_free_vram_mib=4608,
        min_available_mib=8192,
        min_seconds=15,
        max_seconds=300,
        worker_seconds=300,
        threads=6,
    )
    backend = AceMusicBackend(environ={})
    assert (backend.min_seconds, backend.max_seconds) == (15, 300)
    assert backend.model_id == "ace-music-v1-flash"
    assert backend.model_revision == config.revision
    assert backend.timeout_seconds == 370.0


@pytest.mark.parametrize(
    "path, new",
    [
        (("schema",), 2),
        (("model_id",), "other"),
        (("request",), {}),
        (("model", "file"), "../x.gguf"),
        (("runtime", "commit"), "main"),
        (("envelope", "measured"), 0),
        (("envelope", "min_available_mib"), 4096),
        (("envelope", "min_seconds"), 301),
        (("envelope", "min_seconds"), 4),
        (("envelope", "max_seconds"), 601),
        (("envelope", "worker_seconds"), KeyError),
        (("envelope", "threads"), True),
    ],
)
def test_config_refuses_every_malformed_field(layout, path, new):
    value = mutate(json.loads(CONFIG.read_text("utf-8")), path, new)
    layout["config"].write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(layout["config"])
    backend = backend_for(layout)
    assert backend.readiness() == MusicReadiness(False, "music_config_invalid")


def test_off_by_default_reads_nothing_but_the_flag(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    for environ in ({}, {module.MUSIC_FLAG: ""}, {module.MUSIC_FLAG: "true"}):
        backend, state = create_music_backend(
            environ=environ, config_path=tmp_path / "absent.json", tools=None
        )
        assert backend is None and state == MusicReadiness(False, "music_disabled")
    assert "music_generation_readiness ready=False reason=music_disabled" in caplog.text


def test_readiness_names_the_first_missing_prerequisite_in_order(layout):
    backend = backend_for(layout, tools=lambda: False)
    seen = [backend_for(layout, environ={}).readiness().reason]
    seen.append(backend_for(layout, config_path=layout["jobs"]).readiness().reason)
    hidden = layout["gguf"].rename(layout["gguf"].with_suffix(".away"))
    (layout["build"] / "BUILD.json").rename(layout["build"] / "away")
    seen.append(backend.readiness().reason)
    hidden.rename(layout["gguf"])
    seen.append(backend.readiness().reason)
    (layout["build"] / "away").rename(layout["build"] / "BUILD.json")
    seen.append(backend.readiness().reason)
    assert tuple(seen) == module.READINESS_REASONS
    assert backend_for(layout).readiness() == MusicReadiness(True, None)


def test_the_default_build_directory_is_the_music_one(layout, tmp_path):
    root = tmp_path / ".cache/aevra/audio-cpp-music" / COMMIT
    root.parent.mkdir(parents=True)
    shutil.copytree(layout["build"], root)
    environ = {module.MUSIC_FLAG: "1", "HOME": str(tmp_path)}
    backend = backend_for(layout, environ=environ, runtime_dir=None)
    assert backend.find_runtime(full=True) == root / "bin"


def test_a_lip_sync_build_is_not_a_music_build(layout, tmp_path):
    lipsync = make_build(tmp_path / "lipsync")
    backend = backend_for(layout, runtime_dir=lipsync)
    assert backend.readiness().reason == "music_runtime_missing"
    assert runtime_bin(backend.config, lipsync) == lipsync / "bin"
    assert runtime_bin(backend.config, layout["build"]) is None


# ---------------------------------------------------------------- request and commands


@pytest.mark.parametrize(
    "change",
    [
        dict(style=""),
        dict(style=" - "),
        dict(style="x" * 601),
        dict(style="a\tb"),
        dict(style=None),
        dict(lyrics="x" * 3476),
        dict(lyrics="a\x00b"),
        dict(lyrics="a\rb"),
        dict(lyrics="\ud800"),
        dict(lyrics=None),
        dict(language="Vietnamese"),
        dict(language=""),
        dict(seconds=14),
        dict(seconds=301),
        dict(seconds=30.0),
        dict(seconds=True),
        dict(seed=-1),
        dict(seed=2**32),
    ],
)
@pytest.mark.asyncio
async def test_a_request_outside_the_bounds_never_starts(layout, change):
    launcher, coordinator = FakeLauncher(), FakeCoordinator()
    backend = backend_for(layout, launcher, gpu_coordinator=coordinator)
    code = await refused(backend, replace(REQUEST, **change))
    assert code == "music_request_invalid"
    assert launcher.commands == [] and coordinator.events == []
    assert await refused(backend, {"style": "x"}) == "music_request_invalid"


@pytest.mark.asyncio
async def test_the_longest_allowed_request_passes(layout):
    launcher = FakeLauncher(wav_of(301), mp3_of(301))
    request = MusicRequest("s" * 600, "l" * 3475, "auto", 300, 0)
    result = await backend_for(layout, launcher).generate(request)
    assert result.details["duration_seconds"] == 301


@pytest.mark.asyncio
async def test_the_song_command_is_fixed_and_isolated(layout):
    launcher = FakeLauncher()
    await backend_for(layout, launcher).generate(
        replace(REQUEST, style=f"  -{STYLE}\n")
    )
    command = launcher.commands[0]
    assert command[:3] == ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent"]
    assert "--share-net" not in command and "--clearenv" in command
    assert host_path(command, "/model/music.gguf") == layout["gguf"]
    assert command[command.index("/model/music.gguf") - 2] == "--ro-bind"
    assert command[command.index("/opt/audiocpp") - 2] == "--ro-bind"
    # The tokenizers the CLI unpacks are larger than a short song's WAV.
    assert "--fsize=67108864" in command and "--cpu=300" in command
    tail = command[command.index("/opt/audiocpp/audiocpp_cli") + 1 :]
    assert tail == [
        *("--task", "gen", "--family", "ace_music", "--model", "/model/music.gguf"),
        *("--backend", "cuda", "--threads", "1", "--text", STYLE),
        *("--request-option", "duration_sec=15"),
        *("--request-option", f"lyrics={LYRICS}", "--request-option", "language=vi"),
        *("--session-option", "ace_music.mem_saver=aggressive"),
        *("--seed", "7", "--out", "/out/music.wav"),
    ]
    assert launcher.timeouts == [300, module.MP3_SECONDS]


@pytest.mark.asyncio
async def test_an_instrumental_names_neither_lyrics_nor_language(layout):
    launcher = FakeLauncher()
    result = await backend_for(layout, launcher).generate(
        MusicRequest(STYLE, " \n", "auto", 15)
    )
    command = launcher.commands[0]
    for name in ("lyrics", "language"):
        with pytest.raises(KeyError):
            option(command, name)
    assert result.details["seed"] == 1234
    assert command[command.index("--seed") + 1] == "1234"


def test_the_mp3_sandbox_has_no_network_and_no_gpu(tmp_path):
    command = module.mp3_command(tmp_path / "a.wav", tmp_path / "out", 1000, "", 7.25)
    assert "--unshare-all" in command and "--share-net" not in command
    assert "--dev-bind" not in command and "/sys" not in command
    assert command[command.index("/in/music.wav") - 2] == "--ro-bind"
    assert command[command.index("-b:a") + 1] == "192k" and "--fsize=1000" in command
    assert command[command.index("-id3v2_version") + 1] == "0"
    assert "-metadata" not in command
    labelled = module.mp3_command(
        tmp_path / "a.wav", tmp_path / "out", 1000, "AI", 7.25
    )
    assert "comment=AI" in labelled


# ---------------------------------------------------------------- one job


@pytest.mark.asyncio
async def test_a_song_becomes_an_mp3_and_the_gpu_goes_back_before_that_step(
    layout, caplog
):
    caplog.set_level(logging.DEBUG)
    launcher, coordinator, held, phases = FakeLauncher(), FakeCoordinator(), [], []
    launcher.on_step = lambda step: held.append((step, coordinator.held is not None))
    backend = backend_for(layout, launcher, gpu_coordinator=coordinator)
    result = await backend.generate(
        REQUEST, progress=lambda *event: phases.append(event)
    )
    assert held == [("song", True), ("mp3", False)]
    assert coordinator.events == ["try", "release"]
    assert result.mime_type == "audio/mpeg" and result.content == mp3_of(12)
    assert result.model_id == "ace-music-v1-flash"
    assert result.model_revision == backend.model_revision
    # The model ended early: the length is the WAV's, not the 15 s that were asked for.
    assert result.details.pop("seconds") >= 0
    assert result.details == dict(duration_seconds=12.0, seed=7, device="cuda")
    assert phases == [("synthesizing", None, None), ("muxing", None, None)]
    assert leftovers(layout) == []
    assert "music_finished code=ok" in caplog.text
    assert "PRIVATE" not in caplog.text and str(layout["jobs"]) not in caplog.text


@pytest.mark.asyncio
async def test_a_failing_progress_sink_never_fails_the_song(layout):
    def broken(*event):
        raise RuntimeError("sink")

    assert (await backend_for(layout).generate(REQUEST, progress=broken)).content


@pytest.mark.asyncio
async def test_the_job_checks_the_files_again_and_hashes_the_build(layout):
    launcher = FakeLauncher()
    backend = backend_for(layout, launcher)
    cli = layout["build"] / "bin/audiocpp_cli"
    cli.write_bytes(cli.read_bytes()[:-2] + b"1\n")
    assert backend.readiness().ready
    assert await refused(backend) == "music_unavailable"
    layout["gguf"].unlink()
    assert await refused(backend) == "music_unavailable"
    assert launcher.commands == [] and leftovers(layout) == []


@pytest.mark.parametrize(
    "over, code",
    [
        (dict(gpus=()), "music_gpu_unavailable"),
        (dict(devices=lambda index: None), "music_gpu_unavailable"),
        (dict(gpus=((0, 4607),)), "music_vram_insufficient"),
        (dict(memory_probe=lambda: 8191), "music_memory_insufficient"),
        (dict(memory_probe=lambda: None), "music_memory_insufficient"),
    ],
)
@pytest.mark.asyncio
async def test_too_little_of_the_host_refuses_and_returns_the_lease(layout, over, code):
    launcher, coordinator = FakeLauncher(), FakeCoordinator()
    backend = backend_for(layout, launcher, gpu_coordinator=coordinator, **over)
    assert await refused(backend) == code
    assert coordinator.events == ["try", "release"] and coordinator.held is None
    assert launcher.commands == [] and leftovers(layout) == []


@pytest.mark.asyncio
async def test_exactly_the_floors_are_enough(layout):
    backend = backend_for(layout, gpus=((0, 4608),), memory_probe=lambda: 8192)
    assert (await backend.generate(REQUEST)).content


@pytest.mark.asyncio
async def test_disk_and_work_directory_are_checked_before_the_gpu(layout, tmp_path):
    coordinator = FakeCoordinator()
    backend = backend_for(
        layout, gpu_coordinator=coordinator, disk_probe=lambda path: 42 * 1024**3
    )
    assert await refused(backend) == "music_disk_insufficient"
    blocked = tmp_path / "file"
    blocked.write_text("")
    backend = backend_for(layout, gpu_coordinator=coordinator, work_root=blocked)
    assert await refused(backend) == "music_workdir_unavailable"
    assert coordinator.events == [] and leftovers(layout) == []


@pytest.mark.asyncio
async def test_a_held_gpu_is_busy_without_probing(layout):
    async def probe():
        raise AssertionError("probed without the lease")

    coordinator = FakeCoordinator(grant=False)
    backend = backend_for(layout, gpu_coordinator=coordinator, gpu_probe=probe)
    assert await refused(backend) == "music_busy"
    assert coordinator.events == ["try"] and leftovers(layout) == []


@pytest.mark.parametrize("step", ["song", "mp3"])
@pytest.mark.parametrize(
    "error, code",
    [
        ("exit", "music_worker_failed"),
        ("timeout", "music_timeout"),
        (OSError("bwrap"), "music_worker_failed"),
    ],
)
@pytest.mark.asyncio
async def test_a_failed_sandbox_cleans_up(layout, step, error, code):
    coordinator = FakeCoordinator()
    launcher = FakeLauncher(at=step, error=error)
    backend = backend_for(layout, launcher, gpu_coordinator=coordinator)
    assert await refused(backend) == code
    assert coordinator.events == ["try", "release"] and leftovers(layout) == []


@pytest.mark.parametrize(
    "outputs",
    [
        dict(song=None),
        dict(song=b"not a wav" * 10),
        dict(song=wav_of(4.9)),
        dict(song=wav_of(12, rate=44100)),
        dict(song=wav_of(12, channels=1)),
        dict(song=wav_of(17)),
        dict(song=CONFIG),
        dict(mp3=None),
        dict(mp3=b""),
        dict(mp3=b"RIFF" + mp3_of(12)),
        dict(mp3=mp3_of(10)),
        dict(mp3=mp3_of(20)),
        dict(mp3=CONFIG),
    ],
)
@pytest.mark.asyncio
async def test_a_wrong_output_is_never_returned(layout, outputs):
    assert await refused(backend_for(layout, FakeLauncher(**outputs))) == (
        "music_output_invalid"
    )
    assert leftovers(layout) == []


@pytest.mark.parametrize("step", ["song", "mp3"])
@pytest.mark.asyncio
async def test_cancellation_returns_the_gpu_after_the_sandbox_and_cleans_up(
    layout, caplog, step
):
    caplog.set_level(logging.INFO)
    launcher, coordinator = FakeLauncher(at=step, error="hang"), FakeCoordinator()
    backend = backend_for(layout, launcher, gpu_coordinator=coordinator)
    task = asyncio.create_task(backend.generate(REQUEST))
    await wait_for(launcher.started.is_set, task)
    assert (coordinator.held is not None) == (step == "song")
    assert await refused_while_running(backend) == "music_busy"
    task.cancel()
    results = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert coordinator.events == ["try", "release"] and coordinator.held is None
    assert leftovers(layout) == [] and not backend.admission.locked()
    assert "music_finished code=cancelled" in caplog.text


async def refused_while_running(backend):
    """Ask for a second song while one runs and return the code."""
    with pytest.raises(GenerationError) as error:
        await backend.generate(REQUEST)
    return error.value.code


@pytest.mark.asyncio
async def test_cancellation_during_the_gpu_probe_returns_the_lease(layout):
    probing = asyncio.Event()

    async def probe():
        probing.set()
        await asyncio.Event().wait()

    launcher, coordinator = FakeLauncher(), FakeCoordinator()
    backend = backend_for(
        layout, launcher, gpu_coordinator=coordinator, gpu_probe=probe
    )
    task = asyncio.create_task(backend.generate(REQUEST))
    await wait_for(probing.is_set, task)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert coordinator.events == ["try", "release"]
    assert launcher.commands == [] and leftovers(layout) == []


# ---------------------------------------------------------------- real sandboxes


FAKE_CLI = """#!/usr/bin/python3 -IS
import os, struct, sys, time
assert not [name for name in os.listdir("/dev") if name.startswith("nvidia")]
assert not os.path.exists("/home") and os.listdir("/out") == []
args = sys.argv[1:]
assert "language=vi" in args and any(item.startswith("lyrics=") for item in args)
SLEEP
with open("/tmp/sidecar", "wb") as stream:
    stream.truncate(48 * 1024 * 1024)
pcm = b"\\x00\\x10\\x00\\xf0" * (48000 * 6)
head = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(pcm), b"WAVE", b"fmt ", 16,
    1, 2, 48000, 192000, 4, 16, b"data", len(pcm))
with open(args[args.index("--out") + 1], "wb") as stream:
    stream.write(head + pcm)
"""


def real_backend(layout, sleep="", **over):
    """Return a backend whose sandboxes are real and whose CLI is the stand-in script."""
    shutil.rmtree(layout["build"])
    make_build(
        layout["build"],
        files={"audiocpp_cli": FAKE_CLI.replace("SLEEP", sleep).encode()},
        model_set="ace_music",
        configure=MUSIC_FLAGS,
    )
    return backend_for(layout, module.run_cancellable, devices=lambda index: (), **over)


@needs_real
@pytest.mark.parametrize("label", [False, True])
@pytest.mark.asyncio
async def test_real_sandboxes_make_a_playable_mp3(layout, tmp_path, label):
    result = await real_backend(layout, label=label).generate(REQUEST)
    assert result.details["duration_seconds"] == 6.0 and leftovers(layout) == []
    path = tmp_path / "song.mp3"
    path.write_bytes(result.content)
    fields = (
        "stream=codec_name,sample_rate,channels:format=duration,bit_rate:format_tags"
    )
    probe = subprocess.run(
        ["/usr/bin/ffprobe", "-v", "error", "-show_entries", fields]
        + ["-of", "json", str(path)],
        capture_output=True,
        check=True,
        timeout=30,
    )
    found = json.loads(probe.stdout)
    stream = found["streams"][0]
    assert (stream["codec_name"], stream["sample_rate"]) == ("mp3", "48000")
    assert stream["channels"] == 2
    assert abs(float(found["format"]["duration"]) - 6) < 0.1
    tags = found["format"].get("tags", {})
    if label:
        assert result.content[:3] == b"ID3"
        assert tags["comment"].startswith("AI-generated by Aevra")
    else:
        assert result.content[:1] == b"\xff" and tags == {}


@needs_real
@pytest.mark.asyncio
async def test_real_cancellation_retires_the_namespace(layout):
    marker = "audiocpp_cli .*--seed 98765432 --out /out/music.wav"

    def running():
        found = subprocess.run(["pgrep", "-f", "--", marker], capture_output=True)
        return found.returncode == 0

    backend = real_backend(layout, sleep="time.sleep(60)")
    task = asyncio.create_task(backend.generate(replace(REQUEST, seed=98765432)))
    await wait_for(running, task, seconds=30)
    started = time.monotonic()
    task.cancel()
    results = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert time.monotonic() - started < 15
    assert not running() and leftovers(layout) == []


# ---------------------------------------------------------------- host wiring


@pytest.mark.parametrize("voice", [False, True])
@pytest.mark.asyncio
async def test_the_app_hands_the_backend_the_image_lease_and_drops_it_at_shutdown(
    tmp_path, monkeypatch, auth_settings, voice
):
    from tests.test_harness_voice_composition import build

    received, backend = [], object()

    def factory(**options):
        received.append(options)
        return backend, MusicReadiness(True, None)

    monkeypatch.setattr("apps.harness.main.create_music_backend", factory)
    monkeypatch.delenv("ASSISTANT_MEDIA_AI_LABEL", raising=False)
    if not voice:
        monkeypatch.delenv("ASSISTANT_VOICE_ENABLED", raising=False)
    app, _, _ = build(tmp_path, monkeypatch, voice=voice)
    async with app.router.lifespan_context(app):
        assert app.state.music_backend is backend and app.state.music_readiness.ready
        admission = app.state.harness_voice.admission if voice else None
        assert received == [dict(gpu_coordinator=admission, label=False)]
    assert app.state.music_backend is None


# -------------------------------------------------- the silent end and a clip's background music


def take(before, sound, after):
    """Return a WAV with silence, sound and silence of these lengths."""
    parts = [bytes(192000 * before), b"\x00\x10" * 96000 * sound, bytes(192000 * after)]
    return pcm16_wav(b"".join(parts), 48000, channels=2)


@pytest.mark.asyncio
async def test_the_silent_end_of_a_long_song_is_cut(layout):
    launcher = FakeLauncher(take(1, 7, 7), mp3_of(9))
    result = await backend_for(layout, launcher).generate(REQUEST)
    # The second before it starts stays, and one second after the last sound.
    assert result.details["duration_seconds"] == 9
    command = launcher.commands[1]
    assert command[command.index("-t") + 1] == "9.000"


@pytest.mark.parametrize("sound", [0, 3])
@pytest.mark.asyncio
async def test_a_take_that_is_nearly_all_silence_is_no_song(layout, sound):
    launcher = FakeLauncher(take(0, sound, 15 - sound), mp3_of(15))
    assert await refused(backend_for(layout, launcher)) == "music_output_invalid"
    assert leftovers(layout) == []


@pytest.mark.asyncio
async def test_a_clip_gets_the_wav_from_its_first_sound(layout):
    launcher = FakeLauncher(take(2, 6, 4))
    result = await backend_for(layout, launcher).generate(REQUEST, wav_only=True)
    assert result.mime_type == "audio/wav" and len(launcher.commands) == 1
    info = module.wav_info(result.content)
    assert (info.duration, info.channels) == (7, 2)
    assert result.content[info.start : info.start + 4] == b"\x00\x10\x00\x10"
    assert leftovers(layout) == []
