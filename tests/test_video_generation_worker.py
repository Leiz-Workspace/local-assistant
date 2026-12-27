"""Verify the pure parts of the Wan2.2 video worker (ADR-227 WP15) without torch, diffusers or a GPU.

The worker module imports only the standard library at load time, so these tests run in the app
environment. The model stages themselves are exercised by scripts/video_worker_plumbing_check.py
(tiny random models on the CPU, an orchestrator command) and by the real smoke run.
"""

import importlib.util
import io
import json
import os
import sys
import types
from pathlib import Path

import pytest
from PIL import Image

from src.application.ports.media_generation import GenerationRequest
from src.infrastructure import video_generation as host

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "scripts/video_generation_worker.py"
CHECK = ROOT / "scripts/video_worker_plumbing_check.py"


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


worker = load(WORKER, "video_generation_worker_under_test")


def body(**over):
    """Return a valid worker request (the 832x480x81 preset with the lightx2v sampling)."""
    value = dict(
        prompt="a red kite over the rice fields",
        width=832,
        height=480,
        frames=81,
        fps=16,
        steps=4,
        guidance=1.0,
        shift=5.0,
        sigmas=[1.0, 0.75, 0.5, 0.25],
        boundary_ratio=0.9,
        seed=7,
        max_sequence_length=512,
    )
    value.update(over)
    return value


def read(value):
    text = value if isinstance(value, str) else json.dumps(value)
    return worker.read_request(io.StringIO(text))


# --- request validation ---------------------------------------------------------------------


def test_the_preset_request_is_accepted():
    assert read(body()) == body()
    for size in ((480, 832), (256, 256), (1280, 704), (704, 1280)):
        assert read(body(width=size[0], height=size[1]))["width"] == size[0]
    for frames in (5, 9, 121):
        assert read(body(frames=frames))["frames"] == frames
    assert read(body(steps=1, sigmas=[1.0]))["steps"] == 1
    assert read(body(seed=0))["seed"] == 0 and read(body(seed=4294967295))


@pytest.mark.parametrize(
    "over",
    [
        dict(width=840),
        dict(width=224),
        dict(width=1312),
        dict(width=736, height=736),
        dict(width=True),
        dict(width=832.0),
        dict(frames=4),
        dict(frames=80),
        dict(frames=125),
        dict(fps=0),
        dict(fps=25),
        dict(steps=0),
        dict(steps=51),
        dict(seed=-1),
        dict(seed=4294967296),
        dict(guidance=0.5),
        dict(guidance=True),
        dict(shift=25.0),
        dict(sigmas=[1.0, 0.75, 0.5]),
        dict(sigmas=[1.0, 0.5, 0.75, 0.25]),
        dict(sigmas=[1.0, 0.75, 0.75, 0.25]),
        dict(sigmas=[1.0, 0.75, 0.5, 0.0]),
        dict(sigmas=[1.5, 0.75, 0.5, 0.25]),
        dict(sigmas="1,0.75"),
        dict(boundary_ratio=0.0),
        dict(boundary_ratio=1.0),
        dict(max_sequence_length=63),
        dict(max_sequence_length=513),
        dict(prompt=""),
        dict(prompt="   "),
        dict(prompt="x" * (worker.MAX_PROMPT_CHARS + 1)),
        dict(prompt=["x"]),
    ],
)
def test_out_of_range_requests_are_refused(over):
    with pytest.raises((ValueError, TypeError)):
        read(body(**over))


def test_unknown_missing_or_oversized_requests_are_refused():
    with pytest.raises(ValueError):
        read({**body(), "negative_prompt": "x"})
    partial = body()
    del partial["shift"]
    with pytest.raises(ValueError):
        read(partial)
    with pytest.raises(ValueError):
        read("[]")
    with pytest.raises(ValueError):
        read(" " * (worker.REQUEST_BYTES + 1))
    with pytest.raises(json.JSONDecodeError):
        read("{not json")


def test_the_host_request_for_the_committed_config_passes_the_worker_check():
    config = host.load_config(
        ROOT / "configs/video-model-wan22-i2v-a14b.json", "wan22-i2v-a14b"
    )
    backend = host.WanVideoBackend.__new__(host.WanVideoBackend)
    for width, height in sorted(config.sizes()):
        request = GenerationRequest(
            kind="video", prompt="a kite", width=width, height=height, seconds=5, fps=16
        )
        frames = host.frame_count(request.seconds, request.fps)
        value = backend.request_body(request, config, frames, 2**32 - 1)
        assert read(value)["frames"] == 81


def shots_body(*frames, **over):
    """Return a valid request of several shots (ADR-235)."""
    value = body(frames=sum(frames))
    del value["prompt"], value["seed"]
    value["shots"] = [
        dict(prompt=f"shot {index}", frames=count, seed=index)
        for index, count in enumerate(frames)
    ]
    return {**value, **over}


def test_several_shots_share_one_request():
    value = read(shots_body(33, 81))
    assert [row["frames"] for row in worker.shot_list(value)] == [33, 81]
    assert worker.shot_list(read(body())) == [
        dict(prompt=body()["prompt"], frames=81, seed=7)
    ]
    # The clip may be longer than one shot ever is.
    assert read(shots_body(*[49] * worker.MAX_SHOTS))["frames"] == 49 * 24


@pytest.mark.parametrize(
    "value",
    [
        shots_body(33, 81, frames=113),
        shots_body(33, 81, prompt="x"),
        shots_body(33, 81, seed=1),
        shots_body(33, 81, frames=True),
        shots_body(33, 82),
        shots_body(125),
        shots_body(*[33] * (worker.MAX_SHOTS + 1)),
        shots_body(33, shots=[]),
        shots_body(33, shots={}),
        shots_body(33, shots=["x"]),
        shots_body(33, shots=[dict(prompt=" ", frames=33, seed=1)]),
        shots_body(33, shots=[dict(prompt="x", frames=33, seed=-1)]),
        shots_body(33, shots=[dict(prompt="x", frames=33)]),
        shots_body(33, shots=[dict(prompt="x", frames=33, seed=1, steps=9)]),
    ],
)
def test_unusable_shots_are_refused(value):
    with pytest.raises(ValueError):
        read(value)


# --- step split -----------------------------------------------------------------------------


def test_the_lightx2v_schedule_splits_two_and_two_at_the_boundary():
    # FlowMatch shift 5 on sigmas 1, .75, .5, .25: t = 1000 * 5s / (1 + 4s).
    timesteps = [1000 * 5 * s / (1 + 4 * s) for s in (1.0, 0.75, 0.5, 0.25)]
    assert [round(t, 2) for t in timesteps] == [1000.0, 937.5, 833.33, 625.0]
    assert worker.split_steps(timesteps, 900.0) == ([0, 1], [2, 3])
    assert worker.split_steps(timesteps, 1000.0) == ([0], [1, 2, 3])
    assert worker.split_steps(timesteps, 1000.1) == ([], [0, 1, 2, 3])
    assert worker.split_steps(timesteps, 600.0) == ([0, 1, 2, 3], [])
    for bad in ([], [900, 900], [800, 900]):
        with pytest.raises(ValueError):
            worker.split_steps(bad, 900.0)


# --- first frame ----------------------------------------------------------------------------


def test_cover_box_scales_to_cover_and_centres_the_crop():
    assert worker.cover_box(832, 512, 832, 480) == (832, 512, 0, 16)
    assert worker.cover_box(512, 832, 480, 832) == (512, 832, 16, 0)
    assert worker.cover_box(1000, 1000, 832, 480) == (832, 832, 0, 176)
    assert worker.cover_box(100, 50, 832, 480) == (960, 480, 64, 0)
    with pytest.raises(ValueError):
        worker.cover_box(0, 10, 832, 480)


def save(path, size, fmt="PNG", color=(10, 200, 30)):
    Image.new("RGB", size, color).save(path, format=fmt)
    return path


def test_the_first_frame_is_cropped_to_the_video_size(tmp_path):
    picture = worker.load_first_frame(save(tmp_path / "a.png", (832, 512)), 832, 480)
    assert picture.size == (832, 480) and picture.mode == "RGB"
    jpeg = worker.load_first_frame(
        save(tmp_path / "b.jpg", (300, 500), "JPEG"), 480, 832
    )
    assert jpeg.size == (480, 832)


def test_links_foreign_formats_and_huge_pictures_are_refused(tmp_path, monkeypatch):
    real = save(tmp_path / "a.png", (64, 64))
    link = tmp_path / "link.png"
    link.symlink_to(real)
    with pytest.raises(OSError):
        worker.load_first_frame(link, 256, 256)
    gif = save(tmp_path / "a.gif", (64, 64), "GIF")
    with pytest.raises(Exception):
        worker.load_first_frame(gif, 256, 256)
    monkeypatch.setattr(worker, "MAX_INPUT_PIXELS", 64 * 64 - 1)
    with pytest.raises(ValueError):
        worker.load_first_frame(real, 256, 256)


# --- frame file -----------------------------------------------------------------------------


def test_write_frames_writes_exactly_the_planned_bytes(tmp_path):
    path = tmp_path / "frames.rgb"
    frames = [bytes([index]) * 12 for index in range(5)]
    assert worker.write_frames(path, frames, 5, 12) == 60
    assert path.read_bytes() == b"".join(frames)
    assert os.stat(path).st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        worker.write_frames(path, frames, 5, 12)


@pytest.mark.parametrize(
    "frames,count",
    [
        ([b"x" * 12] * 4, 5),
        ([b"x" * 12] * 6, 5),
        ([b"x" * 12, b"x" * 11], 2),
    ],
)
def test_write_frames_refuses_a_wrong_count_or_size(tmp_path, frames, count):
    with pytest.raises(ValueError):
        worker.write_frames(tmp_path / "frames.rgb", frames, count, 12)


def test_write_frames_never_follows_a_link(tmp_path):
    target = tmp_path / "target"
    target.write_bytes(b"keep")
    link = tmp_path / "frames.rgb"
    link.symlink_to(target)
    with pytest.raises(OSError):
        worker.write_frames(link, [b"x" * 3], 1, 3)
    assert target.read_bytes() == b"keep"


# --- LoRA filter ----------------------------------------------------------------------------


def test_filter_lora_drops_absent_targets_by_name():
    modules = {"blocks.0.attn2.to_k", "blocks.0.ffn.net.0.proj"}
    state = {
        "transformer.blocks.0.attn2.to_k.lora_A.weight": 1,
        "transformer.blocks.0.attn2.to_k.lora_B.weight": 2,
        "transformer.blocks.0.ffn.net.0.proj.lora_A.weight": 3,
        "transformer.blocks.0.ffn.net.0.proj.lora_B.weight": 4,
        "transformer.blocks.0.attn2.add_k_proj.lora_A.weight": 5,
        "transformer.blocks.0.attn2.add_k_proj.lora_B.weight": 6,
        "transformer.condition_embedder.image_embedder.ff.net.0.proj.lora_A.weight": 7,
    }
    kept, dropped = worker.filter_lora(state, modules)
    assert sorted(kept.values()) == [1, 2, 3, 4] and dropped == 2


def test_filter_lora_refuses_foreign_keys_and_empty_matches():
    with pytest.raises(ValueError):
        worker.filter_lora({"transformer.blocks.0.attn2.to_k.weight": 1}, {"x"})
    with pytest.raises(ValueError):
        worker.filter_lora({"transformer.other.lora_A.weight": 1}, {"blocks.0"})
    with pytest.raises(ValueError):
        worker.filter_lora({}, {"blocks.0"})


# --- main: refusals and the receipt -------------------------------------------------------


@pytest.fixture
def isolated(monkeypatch):
    """Keep main's environment and rlimit changes out of the test process."""
    monkeypatch.setattr(worker.os, "environ", dict(os.environ))
    monkeypatch.setattr(worker.resource, "setrlimit", lambda *args: None)


@pytest.fixture
def paths(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    files = {}
    for name in ("high-noise", "low-noise", "high-lora", "low-lora", "first-frame"):
        files[name] = tmp_path / name
        files[name].write_bytes(b"x")
    files["base-dir"] = base
    files["frames-out"] = tmp_path / "frames.rgb"
    return files


def argv_for(paths, **over):
    values = {**paths, **over}
    argv = []
    for name, value in values.items():
        argv += [f"--{name}", str(value)]
    return argv + ["--device", "cuda"]


def run(argv, request):
    out = io.StringIO()
    text = request if isinstance(request, str) else json.dumps(request)
    code = worker.main(argv, io.StringIO(text), out)
    return code, [json.loads(line) for line in out.getvalue().splitlines()]


def test_a_bad_request_is_refused_before_any_import(isolated, paths, monkeypatch):
    monkeypatch.setitem(sys.modules, "torch", None)
    assert run(argv_for(paths), {"prompt": "x"}) == (
        2,
        [{"ok": False, "code": "video_request_invalid"}],
    )


@pytest.mark.parametrize(
    "change",
    ["exists", "base-file", "base-link", "lora-missing", "lora-link", "frame-link"],
)
def test_bad_paths_are_refused(isolated, paths, tmp_path, change):
    if change == "exists":
        paths["frames-out"].write_bytes(b"")
    elif change == "base-file":
        paths["base-dir"] = paths["high-noise"]
    elif change == "base-link":
        link = tmp_path / "base-link"
        link.symlink_to(paths["base-dir"], target_is_directory=True)
        paths["base-dir"] = link
    elif change == "lora-missing":
        paths["low-lora"] = tmp_path / "absent"
    elif change == "lora-link":
        link = tmp_path / "lora-link"
        link.symlink_to(paths["high-lora"])
        paths["high-lora"] = link
    else:
        link = tmp_path / "frame-link"
        link.symlink_to(paths["first-frame"])
        paths["first-frame"] = link
    code, lines = run(argv_for(paths), body())
    assert lines == [{"ok": False, "code": "video_worker_paths_invalid"}]


def test_a_missing_torch_is_a_worker_failure(isolated, paths, monkeypatch):
    monkeypatch.setitem(sys.modules, "torch", None)
    assert run(argv_for(paths), body())[1] == [
        {"ok": False, "code": "video_worker_failed"}
    ]


def test_every_shot_needs_a_first_frame_of_its_own(
    isolated, paths, tmp_path, monkeypatch
):
    monkeypatch.setitem(sys.modules, "torch", None)
    second = tmp_path / "second-frame"
    argv = argv_for(paths)
    both = [*argv, "--first-frame", str(second)]
    for command, request, code in (
        (argv, shots_body(33, 33), "video_request_invalid"),
        (both, body(), "video_request_invalid"),
        # The second picture is absent, then present: only then does the work start.
        (both, shots_body(33, 33), "video_worker_paths_invalid"),
    ):
        assert run(command, request) == (2, [{"ok": False, "code": code}])
    second.write_bytes(b"x")
    assert run(both, shots_body(33, 33))[1][-1]["code"] == "video_worker_failed"


@pytest.fixture
def fake_torch(monkeypatch):
    class OutOfMemoryError(RuntimeError):
        pass

    module = types.ModuleType("torch")
    module.cuda = types.SimpleNamespace(OutOfMemoryError=OutOfMemoryError)
    monkeypatch.setitem(sys.modules, "torch", module)
    return module


@pytest.mark.parametrize(
    "error,code",
    [
        ("first", "video_first_frame_invalid"),
        ("request", "video_request_invalid"),
        ("oom", "video_vram_insufficient"),
        ("other", "video_worker_failed"),
        ("cancel", None),
    ],
)
def test_stage_failures_map_to_finite_codes_without_detail(
    isolated, paths, fake_torch, monkeypatch, error, code
):
    def generate(args, request, stream=None):
        if error == "first":
            raise worker.FirstFrameInvalid()
        if error == "request":
            raise worker.RequestInvalid()
        if error == "oom":
            raise fake_torch.cuda.OutOfMemoryError("PRIVATE /path detail")
        if error == "cancel":
            raise KeyboardInterrupt
        raise RuntimeError("PRIVATE /path detail")

    monkeypatch.setattr(worker, "generate", generate)
    if code is None:
        # SIGINT from the host's group kill is not swallowed into a receipt.
        with pytest.raises(KeyboardInterrupt):
            run(argv_for(paths), body())
        return
    returncode, lines = run(argv_for(paths), body())
    assert returncode == 2 and lines == [{"ok": False, "code": code}]
    assert code in worker.CODES and code in host.WORKER_CODES


def test_a_success_receipt_has_exactly_the_keys_the_host_accepts(
    isolated, paths, fake_torch, monkeypatch
):
    stats = dict(
        text_seconds=1.0,
        condition_seconds=1.0,
        high_seconds=2.0,
        low_seconds=2.0,
        decode_seconds=1.0,
        high_steps=2,
        low_steps=2,
        high_lora_dropped=0,
        low_lora_dropped=82,
        peak_cuda_reserved_mib=12000,
    )

    def generate(args, request, stream=None):
        worker.progress("denoising", 1, 4, stream=stream)
        return dict(stats)

    monkeypatch.setattr(worker, "generate", generate)
    returncode, lines = run(argv_for(paths), body())
    assert returncode == 0
    assert lines[0] == {
        "event": "progress",
        "phase": "denoising",
        "step": 1,
        "total": 4,
    }
    receipt = lines[1]
    assert set(receipt) == host.RECEIPT_KEYS
    assert "prompt" not in json.dumps(lines)
    parsed = host.parse_receipt(receipt, 0, body(), "cuda")
    assert parsed["low_lora_dropped"] == 82


def test_worker_and_host_code_sets_agree():
    assert worker.CODES == host.WORKER_CODES


# --- locks ----------------------------------------------------------------------------------


def header(path):
    return path.read_text().split("# /// script", 1)[1].split("# ///", 1)[0]


def test_the_plumbing_check_uses_the_same_pinned_environment():
    assert header(CHECK) == header(WORKER)
    worker_lock = (ROOT / "scripts/video_generation_worker.py.lock").read_bytes()
    assert (
        worker_lock
        == (ROOT / "scripts/video_worker_plumbing_check.py.lock").read_bytes()
    )
    text = worker_lock.decode()
    for pin in (
        'name = "torch"\nversion = "2.10.0+cu128"',
        'name = "diffusers"\nversion = "0.43.0"',
        'name = "gguf"\nversion = "0.19.0"',
        'name = "peft"\nversion = "0.22.0"',
    ):
        assert pin in text, pin
    # Safetensors and GGUF only: the worker never enables remote code.
    source = WORKER.read_text()
    assert "trust_remote_code" not in source
    assert "local_files_only=True" in source
