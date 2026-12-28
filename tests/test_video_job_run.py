"""The host wrapper of one approved video job, scripts/video_job_run.py (ADR-227 §17).

The model files are the small stand-ins of test_video_generation_backend.py. One test runs the
real script in a process group of its own with a fake uv; no GPU, model or service is used.
"""

import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from scripts import video_job_run as wrapper
from src.application.ports.media_generation import GenerationError
from src.infrastructure import video_generation as module
from tests.test_video_generation_backend import (  # noqa: F401
    FIRST_PNG,
    FPS,
    HEIGHT,
    PROMPT,
    UV,
    WIDTH,
    arg,
    backend_for,
    layout,
    video,
)

ROOT = Path(__file__).resolve().parents[1]
GIB = 1024


@pytest.fixture
def job(layout, tmp_path):  # noqa: F811
    """A job directory as the app writes it, an executable uv and a backend over fake files."""
    job_dir = tmp_path / "gpu-jobs" / "one"
    job_dir.mkdir(parents=True, mode=0o700)
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text("#!/bin/sh\nexit 0\n")
    uv.chmod(0o755)
    backend = backend_for(
        layout, None, environ={"PATH": "/usr/bin:/bin", "HOME": "/home/owner"}
    )
    config = backend.config()
    plan = module.VideoPlan(
        request=video(seed=7),
        config=config,
        dirs=backend.find_files(config),
        command=UV,
        frames=FPS + 1,
        seed=7,
        mode="i2v",
        picture=FIRST_PNG,
    )
    backend.write_inputs(plan, job_dir)
    return dict(dir=job_dir, uv=uv, backend=backend, plan=plan)


def refuse(job, *, gpus=((0, 15800),), memory=64 * GIB, uv=None, job_dir=None):
    """Run the wrapper where it must refuse; return its exit code. Nothing may be started."""

    def execve(*_):
        raise AssertionError("worker started")

    return wrapper.main(
        [
            "--job-dir",
            str(job_dir or job["dir"]),
            "--uv",
            str(uv or job["uv"]),
        ],
        backend=job["backend"],
        gpus=lambda: list(gpus),
        memory=lambda: memory,
        execve=execve,
    )


def code_of(job):
    """Return the code the app will read from the job directory."""
    return module.WanVideoBackend.failure_code(job["dir"])


def test_the_inputs_the_app_writes_are_private_and_complete(job):
    names = {path.name: path.stat().st_mode & 0o777 for path in job["dir"].iterdir()}
    assert names == {module.JOB_REQUEST: 0o600, module.JOB_FIRST_FRAME: 0o600}
    body = json.loads((job["dir"] / module.JOB_REQUEST).read_text())
    assert body["prompt"] == PROMPT and body["seed"] == 7


@pytest.mark.parametrize(
    "change",
    [
        dict(steps=50),
        dict(guidance=9.0),
        dict(width=1280, height=704),
        dict(frames=FPS + 2),
        dict(frames=9 * FPS + 1),
        dict(fps=0),
        dict(prompt=""),
        dict(prompt=None),
        dict(seed="7"),
        dict(model="/evil"),
    ],
)
def test_a_request_outside_the_pinned_config_is_refused(job, change, capsys):
    path = job["dir"] / module.JOB_REQUEST
    path.write_text(json.dumps({**json.loads(path.read_text()), **change}))
    assert refuse(job) == wrapper.EXIT_REFUSED
    assert code_of(job) == "video_request_invalid"
    assert "PRIVATE" not in capsys.readouterr().out


@pytest.mark.parametrize("raw", [b"", b"[]", b"not json", b"{}", b" " * 70000])
def test_a_malformed_request_is_refused(job, raw):
    (job["dir"] / module.JOB_REQUEST).write_bytes(raw)
    assert refuse(job) == wrapper.EXIT_REFUSED
    assert code_of(job) == "video_request_invalid"


@pytest.mark.parametrize("name", [module.JOB_REQUEST, module.JOB_FIRST_FRAME])
@pytest.mark.parametrize("how", ["missing", "link", "directory", "empty"])
def test_missing_or_replaced_inputs_are_refused(job, tmp_path, name, how):
    path = job["dir"] / name
    data = path.read_bytes()
    path.unlink()
    if how == "link":
        (tmp_path / "elsewhere").write_bytes(data)
        path.symlink_to(tmp_path / "elsewhere")
    elif how == "directory":
        path.mkdir()
    elif how == "empty":
        path.touch()
    assert refuse(job) == wrapper.EXIT_REFUSED
    assert code_of(job) == "video_request_invalid"


@pytest.mark.parametrize(
    ("options", "code"),
    [
        (dict(gpus=()), "video_exclusive_required"),
        (dict(gpus=((0, 14335),)), "video_exclusive_required"),
        (dict(memory=20479), "video_memory_insufficient"),
        (dict(memory=None), "video_memory_insufficient"),
        (dict(uv="uv"), "video_unavailable"),
        (dict(uv="/missing/uv"), "video_unavailable"),
    ],
)
def test_the_resource_envelope_is_checked_after_the_pause(job, options, code):
    assert refuse(job, **options) == wrapper.EXIT_REFUSED
    assert code_of(job) == code


def test_missing_weights_are_refused(job, layout):  # noqa: F811
    (layout["models"] / "candidates/video/fake-loras/low.safetensors").unlink()
    assert refuse(job) == wrapper.EXIT_REFUSED
    assert code_of(job) == "video_unavailable"


def test_an_open_or_used_job_directory_is_refused(job, tmp_path, capsys):
    assert refuse(job, job_dir=Path("relative")) == wrapper.EXIT_REFUSED
    assert refuse(job, job_dir=tmp_path / "missing") == wrapper.EXIT_REFUSED
    job["dir"].chmod(0o755)
    assert refuse(job) == wrapper.EXIT_REFUSED
    job["dir"].chmod(0o700)
    (job["dir"] / module.JOB_RECEIPT).write_text("")
    assert refuse(job) == wrapper.EXIT_REFUSED
    assert set(capsys.readouterr().out.splitlines()) == {
        "video_job_refused code=video_workdir_unavailable"
    }


def test_the_plan_is_the_measured_command_at_the_exact_floors(job, layout):  # noqa: F811
    request, argv, environment = wrapper.plan(
        job["dir"],
        str(job["uv"]),
        job["backend"],
        gpus=lambda: [(0, 14336), (1, 100)],
        memory=lambda: 20480,
    )
    try:
        assert json.loads(os.read(request, 65536))["prompt"] == PROMPT
    finally:
        os.close(request)
    assert argv[:6] == (
        str(job["uv"]),
        "run",
        "--offline",
        "--frozen",
        "--script",
        str(layout["worker"]),
    )
    assert arg(argv, "--first-frame") == str(job["dir"] / module.JOB_FIRST_FRAME)
    assert arg(argv, "--frames-out") == str(job["dir"] / module.JOB_FRAMES)
    assert PROMPT not in " ".join(argv)
    assert environment == job["backend"].child_env(0, job["dir"])


def test_the_model_store_argument_is_looked_up_first(monkeypatch, tmp_path):
    seen = {}

    class Stop(Exception):
        pass

    def build(*, environ):
        seen.update(environ)
        raise Stop

    monkeypatch.setattr(wrapper.video, "WanVideoBackend", build)
    monkeypatch.setenv("HF_TOKEN", "PRIVATE")
    with pytest.raises(Stop):
        wrapper.main(["--job-dir", "/x", "--uv", UV, "--model-store", str(tmp_path)])
    assert set(seen) == {"PATH", "HOME", "ASSISTANT_MODEL_STORE"}
    assert seen["ASSISTANT_MODEL_STORE"] == str(tmp_path)


@pytest.mark.parametrize(
    ("output", "code", "expected"),
    [(b"0, 15000\n", 0, [(0, 15000)]), (b"0, 15000\n", 1, []), (b"junk", 0, [])],
)
def test_the_gpu_probe_is_bounded_and_fails_closed(monkeypatch, output, code, expected):
    calls = []

    def run(argv, **options):
        calls.append((argv, options))
        return subprocess.CompletedProcess(argv, code, output)

    monkeypatch.setattr(wrapper.shutil, "which", lambda name, path=None: "/bin/" + name)
    monkeypatch.setattr(wrapper.subprocess, "run", run)
    assert wrapper.probe_gpus("/bin") == expected
    assert calls[0][1]["timeout"] == module.PROBE_SECONDS
    monkeypatch.setattr(wrapper.shutil, "which", lambda name, path=None: None)
    assert wrapper.probe_gpus("/bin") == []


FAKE_UV = """\
#!{python}
import json, os, sys, time
body = json.load(sys.stdin)
values = dict(zip(sys.argv[1:], sys.argv[2:]))
assert open(values["--first-frame"], "rb").read()
print("noise PRIVATE", file=sys.stderr)
print(json.dumps({{"event": "progress", "phase": "loading"}}), flush=True)
if body["seed"] == 0:
    time.sleep(60)
with open(values["--frames-out"], "xb") as stream:
    stream.write(bytes(body["width"] * body["height"] * 3 * body["frames"]))
print(json.dumps({{
    "ok": True, "group": os.getpgrp(), "pid": os.getpid(), "cwd": os.getcwd(),
    "keys": len(os.environ),
}}))
"""

DRIVER = """\
import json, sys
sys.path.insert(0, {root!r})
from scripts import video_job_run as wrapper
from src.infrastructure.video_generation import WanVideoBackend
paths = json.loads({paths!r})
backend = WanVideoBackend(environ={{"PATH": "/usr/bin:/bin", "HOME": "/home/owner"}}, **paths)
sys.exit(wrapper.main(sys.argv[1:], backend=backend, gpus=lambda: [(0, 15800)],
                      memory=lambda: 65536))
"""


def start(job, layout, seed):  # noqa: F811
    """Start the wrapper as the broker does: own group, stdin closed, output to worker.log."""
    path = job["dir"] / module.JOB_REQUEST
    path.write_text(json.dumps({**json.loads(path.read_text()), "seed": seed}))
    job["uv"].write_text(FAKE_UV.format(python=sys.executable))
    driver = job["uv"].parent / "driver.py"
    paths = dict(
        config_dir=str(layout["config_dir"]),
        models_root=str(layout["models"]),
        worker=str(layout["worker"]),
        lock=str(layout["lock"]),
        root=str(layout["root"]),
    )
    driver.write_text(
        textwrap.dedent(DRIVER).format(root=str(ROOT), paths=json.dumps(paths))
    )
    with open(job["dir"] / "worker.log", "wb") as log:
        return subprocess.Popen(
            [
                sys.executable,
                "-I",
                str(driver),
                "--job-dir",
                str(job["dir"]),
                "--uv",
                str(job["uv"]),
            ],
            cwd=job["dir"],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )


def test_the_worker_replaces_the_wrapper_in_the_brokers_group(job, layout):  # noqa: F811
    process = start(job, layout, seed=7)
    assert process.wait(timeout=60) == 0
    receipt = module.read_receipt(job["dir"] / module.JOB_RECEIPT)
    # Exec, not a child: same pid and group, so the broker's group kill reaches the worker.
    assert receipt["pid"] == receipt["group"] == process.pid
    assert receipt["cwd"] == str(layout["root"])
    size = WIDTH * HEIGHT * 3 * (FPS + 1)
    assert module.frames_ready(job["dir"] / module.JOB_FRAMES, size)
    log = (job["dir"] / "worker.log").read_text()
    assert log == "video_job_started\n"


def test_a_group_kill_ends_the_worker(job, layout):  # noqa: F811
    process = start(job, layout, seed=0)
    receipt = job["dir"] / module.JOB_RECEIPT
    deadline = time.monotonic() + 60
    while not (receipt.exists() and receipt.stat().st_size):
        assert process.poll() is None and time.monotonic() < deadline
        time.sleep(0.02)
    os.killpg(process.pid, signal.SIGTERM)
    assert process.wait(timeout=30) == -signal.SIGTERM
    assert module.read_receipt(receipt) is None


@pytest.fixture
def shots(job):
    """The job directory of a clip of two shots (ADR-235); returns its request."""
    backend, folder = job["backend"], job["dir"]
    rows = [dict(prompt=f"shot {n}", frames=FPS + 1, seed=n) for n in range(2)]
    body = backend.shots_body(job["plan"].config, WIDTH, HEIGHT, rows)
    (folder / module.JOB_FIRST_FRAME).unlink()
    (folder / module.JOB_REQUEST).write_text(json.dumps(body))
    for index in range(2):
        (folder / module.JOB_SHOT_FRAME.format(index)).write_bytes(FIRST_PNG)
    return body


def test_a_clip_of_several_shots_passes_every_first_frame(job, shots):
    request, argv, _ = wrapper.plan(
        job["dir"],
        str(job["uv"]),
        job["backend"],
        gpus=lambda: [(0, 14336)],
        memory=lambda: 20480,
    )
    os.close(request)
    frames = [argv[i + 1] for i, part in enumerate(argv) if part == "--first-frame"]
    assert frames == [str(job["dir"] / f"first_frame_0{n}") for n in range(2)]


@pytest.mark.parametrize(
    "change",
    [
        dict(steps=50),
        dict(width=1280, height=704),
        dict(frames=FPS + 1),
        dict(prompt="x"),
        dict(shots=[]),
        dict(shots=None),
        dict(shots=[dict(prompt="x", frames=9 * FPS + 1, seed=1)]),
        dict(shots=[dict(prompt="x" * 1201, frames=FPS + 1, seed=1)]),
        dict(shots=[dict(prompt="x", frames=FPS + 1, seed=1)] * 25),
        dict(model="/evil"),
    ],
)
def test_shots_outside_the_pinned_config_are_refused(job, shots, change):
    (job["dir"] / module.JOB_REQUEST).write_text(json.dumps({**shots, **change}))
    assert refuse(job) == wrapper.EXIT_REFUSED
    assert code_of(job) == "video_request_invalid"


def test_a_missing_picture_of_one_shot_stops_the_job(job, shots):
    (job["dir"] / module.JOB_SHOT_FRAME.format(1)).unlink()
    assert refuse(job) == wrapper.EXIT_REFUSED


def test_the_host_takes_six_full_shots_but_no_single_shot_over_five_seconds(layout):  # noqa: F811
    """A 30 s clip is six shots (ADR-227 §17); one shot of 6 s was never measured."""
    layout["config"]["envelope"].update(fps=16, max_seconds=5)
    path = layout["config_dir"] / module.MODELS[module.DEFAULT_MODEL]
    path.write_text(json.dumps(layout["config"]))
    backend = backend_for(layout, None)
    config = backend.config()
    rows = [dict(prompt="a boat sails", frames=81, seed=n) for n in range(6)]
    body = backend.shots_body(config, WIDTH, HEIGHT, rows)
    assert body["frames"] == 486
    names = wrapper.checked_request(json.dumps(body).encode(), backend, config)
    assert names == [f"first_frame_0{n}" for n in range(6)]
    for seconds, taken in ((5, True), (6, False)):
        request = video(seconds=seconds, fps=16)
        raw = json.dumps(
            backend.request_body(request, config, 16 * seconds + 1, 7)
        ).encode()
        if taken:
            assert wrapper.checked_request(raw, backend, config) == ["first_frame"]
        else:
            with pytest.raises(GenerationError, match="video_request_invalid"):
                wrapper.checked_request(raw, backend, config)
