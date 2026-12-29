"""The film whose mouths follow the voices, from the plan to the worker's request (ADR-245).

The weights and the program are small stand-ins; ComfyUI, the GPU, the sandbox and CORE are never
started. The whole path from POST /generations is that of tests/test_dialogue_video.py.
"""

import hashlib
import io
import json
import re
import shutil
import wave

import pytest

from scripts import talk_video_worker as worker
from scripts import video_job_run as wrapper
from src.application.ports.media_generation import GenerationError
from src.application.services.dialogue_script import SAMPLE_RATE
from src.infrastructure import dialogue_video, talking_film
from src.infrastructure import video_generation as video
from src.infrastructure.dialogue_voices import DialogueVoices
from src.infrastructure.expressive_voices import FLAG as VOICES_FLAG
from src.infrastructure.expressive_voices import ExpressiveVoices, Takes
from src.infrastructure.model_store import STORE_ENV
from tests.test_dialogue_script import Core, line, plan
from tests.test_dialogue_video import Host, Rig, filmed, talk  # noqa: F401
from tests.test_gpu_jobs_app import broker_dir, job_root  # noqa: F401
from tests.test_video_generation_backend import layout  # noqa: F401

REAL = json.loads(
    (talking_film.video.CONFIG_DIR / talking_film.CONFIG_NAME).read_text()
)
WIDTH, HEIGHT = REAL["envelope"]["sizes"][0]


@pytest.fixture
def parts(tmp_path):
    """Every prerequisite as a small file, with a config that pins exactly those."""
    config = json.loads(json.dumps(REAL))
    tmp_path = tmp_path / "talking"
    tmp_path.mkdir()
    models, code = tmp_path / "models", tmp_path / "comfyui"
    for name, item in config["model"]["files"].items():
        path = models / "video" / config["model"]["dir"] / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
        item.update(bytes=len(name), sha256=hashlib.sha256(name.encode()).hexdigest())
    (code / "comfy").mkdir(parents=True)
    (code / "main.py").write_text("print()\n")
    (code / "comfy" / "model.py").write_text("pass\n")
    count, digest = talking_film.program_digest(code)
    # A limit six lines reach, whatever the pinned one is.
    config["envelope"]["max_frames"] = 725
    config["program"].update(python_files=count, python_sha256=digest)
    folder = tmp_path / "configs"
    folder.mkdir()
    (folder / talking_film.CONFIG_NAME).write_text(json.dumps(config))
    environment = tmp_path / "environment"
    environment.mkdir()
    (environment / "pyvenv.cfg").write_text("")
    program = tmp_path / "worker.py"
    program.write_text("pass\n")
    program.with_name("worker.py.lock").write_text("version = 1\n")
    return dict(
        config_dir=folder,
        models_root=models,
        code_dir=code,
        environment=environment,
        worker=program,
        devices=lambda index: (f"/dev/nvidia{index}", "/dev/nvidiactl"),
        tools=lambda: True,
        mux_tools=lambda: True,
        disk_probe=lambda _: 2**45,
        which=lambda *_, **__: "/usr/bin/uv",
        label=False,
    )


def film(parts, *, flag="1", **over):
    """The film over the stand-ins."""
    environ = {"PATH": "/usr/bin", "HOME": "/nowhere", talking_film.FLAG: flag}
    return talking_film.TalkingFilm(environ=environ, **{**parts, **over})


def row(**over):
    """One shot in which somebody speaks."""
    return dict(prompt="A person chats", frames=93, seed=1, speaking=True) | over


# -- what is pinned -------------------------------------------------------------------------------


def test_the_pinned_config_is_valid_and_fits_the_broker():
    config = talking_film.check_config(REAL)
    envelope = config.envelope
    assert envelope["shot_frames"] == 2 * worker.TAKE_FRAMES - worker.SHARED_FRAMES
    assert envelope["fps"] == worker.FPS and config.model_id == worker.FAMILY
    # The longest clip must end inside the 2700 s the owner's allowlist gives the worker.
    assert dialogue_video.worker_seconds(config, envelope["max_frames"]) <= 2700
    # The program is told these names, so a renamed file would only fail on the GPU.
    names = {name.split("/")[1] for name in config.components["model"]["files"]}
    request = dict(steps=8, strength=1, width=WIDTH, height=HEIGHT)
    asked = re.findall(
        r'"([\w.-]+\.safetensors)"', json.dumps(worker.graph(request, row(), 0))
    )
    assert set(asked) == names


@pytest.mark.parametrize(
    "path,value",
    [
        (("sampling", "steps"), 6),
        (("sampling", "strength"), 3),
        (("envelope", "fps"), 16),
        (("envelope", "shot_frames"), 174),
        (("envelope", "max_frames"), 5000),
        (("program", "commit"), "main"),
        (("program", "python_sha256"), ""),
        (("model", "dir"), "../elsewhere"),
        (("model", "revision"), "main"),
    ],
)
def test_a_changed_pin_is_refused(path, value):
    config = json.loads(json.dumps(REAL))
    config[path[0]][path[1]] = value
    with pytest.raises(video.ConfigError):
        talking_film.check_config(config)


def test_readiness_names_the_first_missing_part(parts, tmp_path):
    assert film(parts).readiness() == video.VideoReadiness(True, "configured")
    assert film(parts, flag="0").readiness().reason == "talking_film_disabled"

    def reason(**over):
        return film(parts, **over).readiness().reason

    assert reason(config_dir=tmp_path) == "talking_film_config_invalid"
    assert reason(models_root=tmp_path / "none") == "talking_film_weights_missing"
    assert reason(tools=lambda: False) == "talking_film_sandbox_missing"
    assert (
        reason(environment=None, which=lambda *_, **__: None)
        == "talking_film_environment_missing"
    )
    # One added file is a different program.
    (parts["code_dir"] / "planted.py").write_text("")
    assert reason() == "talking_film_program_missing"


def test_an_incomplete_copy_leads_to_the_next_one(parts, tmp_path):
    made = film(parts)
    whole = made.find_files(made.config())
    first = next(iter(made.config().components["model"]["files"]))
    model = whole["model"]
    spare = tmp_path / "spare" / "video" / model.name
    shutil.copytree(model, spare)
    (model / first).unlink()
    assert made.find_files(made.config()) is None
    # The store on the other disk comes first, then models/.
    made.environ[STORE_ENV] = str(parts["models_root"])
    made.models_root = spare.parent.parent
    assert made.find_files(made.config())["model"] == spare


def test_an_environment_installed_half_way_is_not_ready(parts, tmp_path):
    uv, root = tmp_path / "uv", tmp_path / "environment"
    (root / "bin").mkdir(parents=True)
    (root / "pyvenv.cfg").write_text("")

    def answers(complete):
        uv.write_text(
            f"#!/bin/sh\n[ $1 = sync ] && exit {int(not complete)}\n"
            f"echo {root}/bin/python3\n"
        )
        uv.chmod(0o755)
        return film(parts, environment=None, which=lambda *_, **__: str(uv))

    assert answers(False).find_environment() is None
    assert answers(True).find_environment() == root


def test_without_the_flag_nothing_is_read(tmp_path):
    made, readiness = talking_film.create_talking_film(
        {}, config_dir=tmp_path / "none", models_root=tmp_path / "none"
    )
    assert made is None and readiness.reason == "talking_film_disabled"


# -- the request ----------------------------------------------------------------------------------


def test_the_worker_accepts_exactly_what_the_app_writes(parts):
    made = film(parts)
    body = made.shots_body(
        made.config(), WIDTH, HEIGHT, [row(), row(frames=173, speaking=False)]
    )
    assert body["frames"] == 266 and worker.check_request(body) == body
    assert wrapper.checked_request(json.dumps(body), made, made.config()) == [
        "first_frame_00",
        "first_frame_01",
    ]


@pytest.mark.parametrize(
    "over",
    [
        dict(frames=94),
        dict(frames=177),
        dict(prompt=" "),
        dict(speaking=1),
        dict(seed=-1),
        dict(file="/etc/passwd"),
    ],
)
def test_a_shot_outside_the_envelope_is_refused_everywhere(parts, over):
    made = film(parts)
    with pytest.raises(GenerationError, match="video_request_invalid"):
        made.shots_body(made.config(), WIDTH, HEIGHT, [row(**over)])
    body = made.shots_body(made.config(), WIDTH, HEIGHT, [row()])
    body["shots"] = [row(**over)]
    body["frames"] = body["shots"][0]["frames"]
    with pytest.raises(worker.Refused):
        worker.check_request(body)
    with pytest.raises(GenerationError, match="video_request_invalid"):
        wrapper.checked_request(json.dumps(body), made, made.config())


@pytest.mark.parametrize(
    "over", [dict(steps=8), dict(strength=1.5), dict(model="other"), dict(more=1)]
)
def test_the_host_refuses_settings_the_config_does_not_have(parts, over):
    made = film(parts)
    body = made.shots_body(made.config(), WIDTH, HEIGHT, [row()]) | over
    with pytest.raises(GenerationError, match="video_request_invalid"):
        wrapper.checked_request(json.dumps(body), made, made.config())


# -- the host launcher ----------------------------------------------------------------------------


def launch(parts, tmp_path, *, voices=b"RIFF", free=15800, memory=30000):
    """Run the host launcher over one written job; return (exit code, what it became)."""
    made = film(parts)
    job = tmp_path / "job"
    job.mkdir(mode=0o700)
    body = made.shots_body(made.config(), WIDTH, HEIGHT, [row()])
    video.write_private(job / video.JOB_REQUEST, json.dumps(body).encode())
    video.write_private(job / "first_frame_00", b"png")
    if voices:
        video.write_private(job / video.JOB_VOICES, voices)
    uv = tmp_path / "uv"
    uv.write_text("#!/bin/sh\n")
    uv.chmod(0o755)
    became = []
    code = wrapper.main(
        ["--job-dir", str(job), "--uv", str(uv)],
        backend=None if made is None else video.WanVideoBackend(environ={}),
        talking=made,
        gpus=lambda: [(0, free)],
        memory=lambda: memory,
        execve=lambda *args: became.append(args),
    )
    return code, became, job


@pytest.fixture
def standing(monkeypatch):
    """Keep the test's own streams and working directory while the launcher becomes the worker."""
    monkeypatch.setattr(wrapper.os, "dup2", lambda *_: None)
    monkeypatch.setattr(wrapper.os, "chdir", lambda *_: None)


def test_the_launcher_becomes_the_sandboxed_worker(parts, tmp_path, standing):
    _, [(program, argv, environment)], job = launch(parts, tmp_path)
    assert program == argv[0] == "/usr/bin/systemd-run"
    assert f"MemoryMax={REAL['envelope']['memory_max_mib']}M" in argv
    inside = argv[argv.index("/usr/bin/bwrap") :]
    assert "--unshare-net" in inside and "--clearenv" in inside
    # A cgroup namespace would hide the memory limit from the program, a new session the kill.
    assert not {"--unshare-all", "--unshare-cgroup", "--new-session"} & set(inside)
    writable = [inside[at + 1] for at, word in enumerate(inside) if word == "--bind"]
    assert writable == [str(job)]
    assert set(environment) == {
        *("PATH", "HOME", "LANG"),
        *("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"),
    }
    assert "/nowhere" not in inside


@pytest.mark.parametrize(
    "over,code",
    [
        (dict(voices=None), "video_request_invalid"),
        (dict(free=9000), "video_exclusive_required"),
        (dict(memory=9000), "video_memory_insufficient"),
    ],
)
def test_the_launcher_refuses_before_anything_starts(
    parts, tmp_path, standing, over, code
):
    result, became, job = launch(parts, tmp_path, **over)
    assert result == wrapper.EXIT_REFUSED and became == []
    assert video.WanVideoBackend.failure_code(job) == code


# -- the worker -----------------------------------------------------------------------------------


@pytest.mark.parametrize("frames", range(5, 174, 4))
def test_the_takes_of_a_shot_add_up_to_its_frames(frames):
    found = worker.takes(frames)
    assert sum(kept for _, _, kept in found) == frames
    assert all(
        length <= worker.TAKE_FRAMES and (length - 1) % 4 == 0 for _, length, _ in found
    )
    # Every take ends where the next one takes over.
    first, length, _ = found[-1]
    assert first + length == frames


def test_a_long_shot_goes_on_from_its_first_take():
    request = dict(steps=8, strength=0.75, width=WIDTH, height=HEIGHT)
    nodes = worker.graph(request, row(frames=173, seed=2**32 - 1), 3)
    second = nodes["given1"]["inputs"]
    assert second["previous_frames"] == ["film0", 0]
    assert second["video_frame_offset"] == 80 and second["length"] == 93
    assert nodes["kept1"]["inputs"]["batch_index"] == worker.SHARED_FRAMES
    assert nodes["noise1"]["inputs"]["noise_seed"] == 0
    assert "previous_frames" not in nodes["given0"]["inputs"]
    # Every wire leads to a node that is there.
    for node in nodes.values():
        for value in node["inputs"].values():
            assert not isinstance(value, list) or value[0] in nodes


def test_four_steps_need_no_second_adapter():
    request = dict(steps=4, strength=0.75, width=WIDTH, height=HEIGHT)
    nodes = worker.graph(request, row(), 0)
    assert "second" not in nodes and "clean0" not in nodes
    assert nodes["film0"]["inputs"]["samples"] == ["noise0", 0]


def test_a_shot_hears_its_own_part_or_silence(tmp_path):
    step = worker.RATE // worker.FPS
    voices = b"".join(bytes([index, 0]) * step for index in range(10))
    path = tmp_path / "part.wav"
    for speaking, expected in (
        (True, voices[2 * step * 4 : 2 * step * 9]),
        (False, b""),
    ):
        worker.write_part(str(path), voices, 4, 5, speaking)
        with wave.open(str(path)) as part:
            heard = part.readframes(part.getnframes())
        assert heard == (expected or bytes(2 * step * 5))


def test_voices_of_another_length_are_refused(tmp_path):
    path = tmp_path / "voices.wav"
    worker.write_part(str(path), bytes(2 * worker.RATE), 0, 25, True)
    assert len(worker.read_voices(str(path), 25)) == 2 * worker.RATE
    with pytest.raises(worker.Refused):
        worker.read_voices(str(path), 29)


# -- the whole clip -------------------------------------------------------------------------------


class TalkingHost(Host):
    """The host worker of the talking film: checks the request, then writes frames."""

    def write(self, state):
        job_dir = self.root / self.job["id"]
        super().write(state)
        if state == "running" and "model" in self.bodies[-1]:
            body = self.bodies[-1]
            assert worker.check_request(body) == body
            with wave.open(
                io.BytesIO((job_dir / video.JOB_VOICES).read_bytes())
            ) as sound:
                self.heard = sound.getnframes() / sound.getframerate()
                self.voices = sound.readframes(sound.getnframes())
            names = ("width", "height", "frames", "fps", "steps")
            receipt = {name: body[name] for name in names}
            receipt |= dict(ok=True, device="cuda", seconds=300.5)
            receipt |= dict(peak_cuda_reserved_mib=15667, peak_rss_mib=17000)
            (job_dir / video.JOB_RECEIPT).write_text(json.dumps(receipt) + "\n")


@pytest.fixture
def rig(filmed, parts, broker_dir, job_root, tmp_path):  # noqa: F811
    """The path of a spoken clip with the talking film in the place of the silent one."""
    for key in ("sizes", "first_frame_sizes"):
        filmed["config"]["envelope"][key] = REAL["envelope"][key]
    path = filmed["config_dir"] / video.MODELS[video.DEFAULT_MODEL]
    path.write_text(json.dumps(filmed["config"]))
    made = Rig(filmed, broker_dir, job_root, tmp_path, core=Core(plan()))
    talking = film(parts, mux=made.mux)
    made.backend.longer = made.film
    made.film = made.backend.film = talking
    made.host.backend = talking
    made.host.__class__ = TalkingHost
    yield made
    made.store.close()


@pytest.mark.asyncio
async def test_a_talk_is_filmed_with_its_own_voices(rig):
    _, result = await rig.run(talk(width=WIDTH, height=HEIGHT))
    assert result["state"] == "succeeded", result
    [body] = rig.host.bodies
    assert body["model"] == talking_film.MODEL_ID and body["fps"] == 25
    # Opening, three lines, closing: only who is seen close speaks.
    assert [shot["speaking"] for shot in body["shots"]] == [
        *(False, True, True, True, False)
    ]
    assert "chats quietly" in body["shots"][1]["prompt"]
    assert rig.host.heard == pytest.approx(body["frames"] / 25)
    # One second of sound for each of the three lines, inside the shot of who says it.
    voices, at = rig.host.voices, 0
    for shot in body["shots"]:
        end = at + 2 * SAMPLE_RATE // 25 * shot["frames"]
        assert voices[at:end].count(1) == SAMPLE_RATE * shot["speaking"]
        at = end
    assert at == len(voices)
    assert rig.mux.calls[0].length == pytest.approx(body["frames"] / 25)
    assert result["details"]["seconds"] == 300.5
    seconds = dialogue_video.worker_seconds(rig.film.config(), body["frames"])
    assert f"tối đa {seconds} giây" in rig.card


@pytest.mark.asyncio
async def test_a_talk_too_long_for_both_films_is_refused_before_any_picture(rig):
    rig.backend.writer = lambda _: long_script()

    async def slow(lines):
        return [b"\x01\x00" * SAMPLE_RATE * 19 for _ in lines]

    rig.backend.voices = slow
    _, result = await rig.run(talk(width=WIDTH, height=HEIGHT))
    assert result["error"] == {"code": "dialogue_too_long"} and rig.image.calls == []


def said(seconds, plain=None):
    """The voices of every line, this many seconds each, with a plain reading of its own."""

    async def voices(lines):
        def read(length):
            return [b"\x01\x00" * round(SAMPLE_RATE * length) for _ in lines]

        return read(seconds) if plain is None else Takes(read(seconds), read(plain))

    return voices


@pytest.mark.asyncio
async def test_a_talk_too_long_for_this_film_is_filmed_as_before(rig):
    rig.backend.writer = lambda _: long_script()
    rig.backend.voices = said(6)
    rig.host.backend = rig.backend.longer
    _, result = await rig.run(talk(width=WIDTH, height=HEIGHT))
    assert result["state"] == "succeeded", result
    [body] = rig.host.bodies
    assert "model" not in body and body["fps"] == 16
    assert "speaking" not in body["shots"][1]
    # The owner knows it before pressing the button.
    assert dialogue_video.LONGER_NOTE in rig.card


@pytest.mark.asyncio
async def test_the_shorter_plain_reading_comes_before_the_other_film(rig):
    rig.backend.writer = lambda _: long_script()
    rig.backend.voices = said(6, plain=2)
    _, result = await rig.run(talk(width=WIDTH, height=HEIGHT))
    assert result["state"] == "succeeded", result
    assert rig.host.bodies[0]["model"] == talking_film.MODEL_ID
    assert dialogue_video.LONGER_NOTE not in rig.card
    assert result["details"]["duration_seconds"] < 29


def test_a_broken_config_does_not_break_the_estimate(rig, tmp_path):
    whole = rig.backend.exclusive_seconds
    rig.film.config_dir = rig.backend.longer.config_dir = tmp_path / "gone"
    rig.film.__dict__.pop("pinned", None)
    assert 0 < rig.backend.exclusive_seconds < whole


async def long_script():
    """A valid script of six lines."""
    from apps.harness.dialogue_writer import DialogueWriter

    lines = [line(("Bố", "Bà")[index % 2]) for index in range(6)]
    return await DialogueWriter(Core(plan(lines=lines)))("Bố và Bà nói chuyện về Tết")


@pytest.mark.parametrize(
    "over",
    [dict(frames=1), dict(more=1), dict(seconds="1"), dict(peak_rss_mib=-1)],
)
def test_a_receipt_of_another_request_is_refused(parts, tmp_path, over):
    made = film(parts)
    body = made.shots_body(made.config(), WIDTH, HEIGHT, [row()])
    names = ("width", "height", "frames", "fps", "steps")
    receipt = {name: body[name] for name in names} | dict(
        ok=True, device="cuda", seconds=1.5, peak_cuda_reserved_mib=1, peak_rss_mib=1
    )
    path = tmp_path / "receipt.jsonl"
    path.write_text(json.dumps(receipt))
    assert made.check_receipt(path, body) == receipt
    path.write_text(json.dumps(receipt | over))
    with pytest.raises(GenerationError, match="video_output_invalid"):
        made.check_receipt(path, body)
    path.write_text(json.dumps(dict(ok=False, code="video_vram_insufficient")))
    with pytest.raises(GenerationError, match="video_vram_insufficient"):
        made.check_receipt(path, body)


@pytest.mark.asyncio
@pytest.mark.parametrize("on", [True, False])
async def test_the_app_wires_both_features_only_with_their_flags(
    tmp_path,
    monkeypatch,
    auth_settings,
    parts,
    filmed,  # noqa: F811
    on,
):
    from apps.harness import main
    from test_harness_voice_composition import build, client, pair
    from test_video_exclusive_flow import backend_for, no_spawn

    silent, talking = backend_for(filmed, no_spawn), film(parts)
    ready = video.VideoReadiness(True, "configured")
    monkeypatch.setenv("ASSISTANT_VIDEO_GENERATION_ENABLED", "1")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv(VOICES_FLAG, "1" if on else "0")
    monkeypatch.setattr(main, "create_video_backend", lambda **_: (silent, ready))
    monkeypatch.setattr(
        main, "create_talking_film", lambda **_: (talking if on else None, ready)
    )
    made = []

    def dialogue(*wired, **options):
        made.append((*wired, options["longer"]))
        return None, ready

    monkeypatch.setattr(main, "create_dialogue_backend", dialogue)
    app, _, _ = build(tmp_path, monkeypatch)
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
    [(used, _, writer, voices, longer)] = made
    assert used is (talking if on else silent)
    assert longer is (silent if on else None)
    assert writer.delivery is on
    # The first reader takes rows without a note; only this one may stand in front of it.
    assert isinstance(voices, ExpressiveVoices)
    assert isinstance(voices.plain, DialogueVoices)
