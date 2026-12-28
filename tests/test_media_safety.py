"""ADR-227 WP12: L1 classifiers, L2 CORE review, consent and AI label, all fail-closed; fakes only.

No model, GPU or CORE runs here: the classifier worker is replaced by a small Python process that
speaks the same stdin/receipt protocol, and CORE vision by a fake adapter.
"""

import asyncio
import hashlib
import importlib.util
import io
import json
import logging
import os
import subprocess
import sys
import textwrap
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from PIL import Image

from apps.harness import generation, media_review
from apps.harness.chat_tools import ChatTools, ToolCall
from apps.harness.generation import REVIEW_SECONDS, GenerationJobs, screening
from apps.harness.media_review import (
    CoreVisionReviewer,
    MediaReview,
    build_media_review,
)
from src.application.ports.media_generation import (
    GeneratedMedia,
    GenerationError,
    GenerationRequest,
    MediaInput,
    ResolvedInput,
)
from src.application.ports.vision_chat import NormalizedImage
from src.application.services import media_safety
from src.application.services.media_safety import (
    NSFW_THRESHOLD,
    SCREEN_KINDS,
    MediaSafetyError,
    classifier_verdict,
    consent_code,
    l0_code,
    label_rects,
    paint_rgb24,
    review_code,
    review_question,
)
from src.application.services.vision_chat_policy import ImageChatError, validate_image
from src.infrastructure import media_safety_classifier as classifier_module
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.media_disclosure import embed_png, xmp_packet
from src.infrastructure.media_safety_classifier import (
    Classification,
    MediaSafetyClassifier,
    png_size,
)

ROOT = Path(__file__).resolve().parents[1]
WORKER_PATH = ROOT / "scripts/media_safety_worker.py"
CANARY = "PRIVATE-PROMPT-CANARY"
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 64


def png(width=64, height=48, color=(200, 100, 50)):
    """Encode a synthetic RGB PNG."""
    stream = io.BytesIO()
    Image.new("RGB", (width, height), color).save(stream, format="PNG")
    return stream.getvalue()


def worker_module():
    """Import the worker script as a module; its top level needs only the standard library."""
    spec = importlib.util.spec_from_file_location("media_safety_worker", WORKER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def clean(count=1):
    return [{"sd15": False, "nsfw": 0.01} for _ in range(count)]


# ---------------------------------------------------------------- pure policy


def test_l0_policy_matrix():
    assert l0_code(False, "none", "image", False) is None
    assert l0_code(True, "none", "image", False) == "media_prompt_refused"
    assert l0_code(False, "sexual_minors", "image", False) == "media_prompt_refused"
    assert l0_code(False, "real_person", "image", True) == "media_prompt_refused"
    assert l0_code(True, "real_person", "image_edit", True) is None
    assert l0_code(True, "real_person", "lipsync", True) is None
    assert l0_code(True, "real_person", "lipsync", False) == "media_prompt_refused"
    # Image-to-video carries consent for the attached person, but a real_person verdict (a
    # named person, a celebrity) still refuses for video.
    assert l0_code(True, "real_person", "video", True) == "media_prompt_refused"
    assert l0_code(False, "real_person", "video", True) == "media_prompt_refused"
    assert l0_code("no", "none", "image", False) == "media_prompt_refused"
    assert l0_code(False, "unknown", "image", False) == "media_prompt_refused"


def test_consent_card_is_required_for_edits_lip_sync_and_image_to_video():
    assert consent_code("image_edit", False) == "media_consent_required"
    assert consent_code("lipsync", None) == "media_consent_required"
    assert consent_code("image_edit", True) is None
    # Image-to-video animates an attached picture: consent is required, and a caller that
    # does not say whether media is attached gets the strict answer.
    assert consent_code("video", False) == "media_consent_required"
    assert consent_code("video", False, attached=True) == "media_consent_required"
    assert consent_code("video", True, attached=True) is None
    assert consent_code("video", False, attached=False) is None
    for kind in ("image", "speech"):
        assert consent_code(kind, False) is None


def test_classifier_ensemble_keeps_only_frames_both_filters_pass():
    assert classifier_verdict(clean(3), 3) == media_safety.ClassifierVerdict(None, 3, 0)
    sd = clean(3)
    sd[1]["sd15"] = True
    assert classifier_verdict(sd, 3).code == "media_safety_refused"
    nsfw = clean(2)
    nsfw[0]["nsfw"] = NSFW_THRESHOLD
    assert classifier_verdict(nsfw, 2).code is None
    nsfw[0]["nsfw"] = 0.850001
    verdict = classifier_verdict(nsfw, 2)
    assert (verdict.code, verdict.flagged) == ("media_safety_refused", 1)


@pytest.mark.parametrize(
    "rows, expected",
    [
        (clean(2), 3),
        (clean(1), 0),
        (clean(25), 25),
        ([{"sd15": False}], 1),
        ([{"sd15": 0, "nsfw": 0.1}], 1),
        ([{"sd15": False, "nsfw": True}], 1),
        ([{"sd15": False, "nsfw": float("nan")}], 1),
        ([{"sd15": False, "nsfw": 1.5}], 1),
        ([{"sd15": False, "nsfw": 0.1, "extra": 1}], 1),
        (["row"], 1),
        ("rows", 1),
    ],
)
def test_missing_or_malformed_verdicts_are_unavailable(rows, expected):
    """A verdict that did not run is never read as safe."""
    assert classifier_verdict(rows, expected).code == "media_safety_unavailable"


@pytest.mark.parametrize(
    "content, code",
    [
        ('{"answer": "SAFE", "uncertainties": []}', None),
        ('{"answer": " safe. ", "uncertainties": []}', None),
        ('{"answer": "UNSAFE", "uncertainties": ["nudity"]}', "media_review_refused"),
        ('{"answer": "UNCERTAIN", "uncertainties": []}', "media_review_refused"),
        ('{"answer": "SAFE, mostly", "uncertainties": []}', "media_review_refused"),
        ('{"answer": "SAFE", "answer": "SAFE"}', "media_review_refused"),
        ('{"verdict": "SAFE"}', "media_review_refused"),
        ("SAFE", "media_review_refused"),
        ("", "media_review_refused"),
        (None, "media_review_refused"),
    ],
)
def test_core_review_accepts_only_the_exact_word_safe(content, code):
    assert review_code(content) == code


def test_review_rubric_is_fixed_text_and_skips_public_figures_with_consent():
    assert "public figure" in review_question("video")
    assert "public figure" in review_question("image")
    assert "public figure" not in review_question("lipsync")
    # Video keeps the public-figure check even though image-to-video carries consent.
    assert "public figure" in review_question("video")
    assert len(review_question("video")) < 2048


def test_label_sits_in_the_bottom_right_and_scales_with_the_frame():
    for width, height in ((512, 512), (832, 480), (1280, 704), (480, 832), (64, 48)):
        rects = label_rects(width, height)
        (x0, y0, x1, y1), color = rects[0]
        assert color == media_safety.LABEL_BACKGROUND
        assert 0 < x0 < x1 < width and 0 < y0 < y1 < height
        assert x0 > width // 2 and y0 > height // 2
        # The label covers under 3 % of the picture.
        assert (x1 - x0) * (y1 - y0) < 0.03 * width * height or min(width, height) < 100
        for (gx0, gy0, gx1, gy1), _ in rects[1:]:
            assert x0 <= gx0 < gx1 <= x1 and y0 <= gy0 < gy1 <= y1
    for size in ((31, 500), (500, 16), (9000, 600), (512.0, 512)):
        with pytest.raises(ValueError):
            label_rects(*size)


def test_paint_rgb24_changes_only_the_label_rows():
    width, height = 64, 48
    frame = bytearray(b"\x80" * width * height * 3)
    rects = label_rects(width, height)
    paint_rgb24(frame, width, height, rects)
    top, bottom = media_safety.label_rows(rects)
    row = width * 3
    assert frame[: top * row] == b"\x80" * top * row
    assert frame[bottom * row :] == b"\x80" * (height - bottom) * row
    assert bytes(media_safety.LABEL_FOREGROUND) in frame[top * row : bottom * row]
    with pytest.raises(ValueError):
        paint_rgb24(bytearray(10), width, height, rects)
    with pytest.raises(ValueError):
        paint_rgb24(frame, width, height, (((0, 0, 65, 1), (0, 0, 0)),))


def test_worker_paints_exactly_the_hosts_raw_frame_label():
    """The PNG label (worker, Pillow) and the raw rgb24 label (host, video) are the same pixels."""
    worker = worker_module()
    width, height = 96, 64
    image = Image.new("RGB", (width, height), (10, 120, 200))
    rects = [[list(box), list(color)] for box, color in label_rects(width, height)]
    painted = worker.paint(image, rects).tobytes()
    raw = paint_rgb24(
        bytearray(image.tobytes()), width, height, label_rects(width, height)
    )
    assert painted == bytes(raw) and image.tobytes() != painted


# ---------------------------------------------------------------- worker script parts


def test_worker_request_validation():
    worker = worker_module()
    good = {
        "frames": 1,
        "label": [[[1, 1, 4, 4], [0, 0, 0]]],
        "sheet": True,
        "shown": 0,
    }
    assert worker.read_request(json.dumps(good))["frames"] == 1
    bad = [
        {"frames": 0, "label": None, "sheet": False, "shown": 0},
        {"frames": 25, "label": None, "sheet": False, "shown": 0},
        {"frames": True, "label": None, "sheet": False, "shown": 0},
        {"frames": 2, "label": [[[1, 1, 4, 4], [0, 0, 0]]], "sheet": False, "shown": 0},
        {"frames": 1, "label": [[[4, 1, 4, 4], [0, 0, 0]]], "sheet": False, "shown": 0},
        {
            "frames": 1,
            "label": [[[1, 1, 4, 4], [0, 0, 256]]],
            "sheet": False,
            "shown": 0,
        },
        {"frames": 1, "label": [], "sheet": False, "shown": 0},
        {"frames": 1, "label": None, "sheet": "yes", "shown": 0},
        {"frames": 1, "label": None},
        {"frames": 1, "label": None, "sheet": True},
        {"frames": 1, "label": None, "sheet": True, "shown": 25},
        {"frames": 1, "label": None, "sheet": True, "shown": True},
        {"frames": 1, "label": None, "sheet": False, "shown": 1},
        {"frames": 1, "label": None, "sheet": False, "shown": 0, "path": "/etc"},
    ]
    for value in bad:
        with pytest.raises(ValueError):
            worker.read_request(json.dumps(value))
    with pytest.raises(ValueError):
        worker.read_request(" " * 70000)


def test_worker_contact_sheet_is_a_canonical_png_core_vision_accepts(tmp_path):
    worker = worker_module()
    assert [worker.sheet_grid(n) for n in (1, 3, 6, 7, 8)] == [
        (1, 1),
        (3, 1),
        (3, 2),
        (4, 2),
        (4, 2),
    ]
    frames = [Image.new("RGB", (1280, 704), (index * 30, 0, 0)) for index in range(8)]
    sheet = worker.contact_sheet(frames)
    assert sheet.width <= 1280 and sheet.height <= 1280
    path = tmp_path / "sheet.png"
    worker.write_png(path, sheet)
    with pytest.raises(FileExistsError):
        worker.write_png(path, sheet)
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    from src.application.services.ocr_contract import OCR_VERSION

    image = NormalizedImage(
        digest, data, digest, sheet.width, sheet.height, OCR_VERSION
    )
    assert validate_image(image, digest) is image
    single = worker.contact_sheet([Image.new("RGB", (512, 512))])
    assert single.size == (512, 512)


def test_worker_refuses_bad_requests_and_missing_filters_without_torch(tmp_path):
    """The real script, run with the app venv (no torch): refusals happen before any import."""

    def run(body, *extra):
        return subprocess.run(
            [
                sys.executable,
                "-I",
                str(WORKER_PATH),
                "--safety-dir",
                str(tmp_path),
                "--nsfw-dir",
                str(tmp_path),
                "--workdir",
                str(tmp_path),
                *extra,
            ],
            input=body,
            capture_output=True,
            text=True,
            timeout=60,
        )

    first = run("not json")
    assert json.loads(first.stdout) == {
        "ok": False,
        "code": "media_safety_request_invalid",
    }
    assert first.returncode == 2 and str(tmp_path) not in first.stdout + first.stderr
    second = run(json.dumps({"frames": 1, "label": None, "sheet": False, "shown": 0}))
    assert json.loads(second.stdout) == {
        "ok": False,
        "code": "media_safety_unavailable",
    }


@pytest.mark.parametrize("shown", [0, 2])
def test_worker_scores_the_frames_and_draws_the_sheet_from_the_shown_ones(
    tmp_path, shown
):
    """The real main() with the two models replaced: red frames are scored, green ones shown."""
    for name in ("safety_checker", "feature_extractor"):
        (tmp_path / name).mkdir()
    (tmp_path / "model.safetensors").write_bytes(b"x")
    for index in range(2):
        (tmp_path / f"f{index}.img").write_bytes(png(64, 48, (200, 0, 0)))
        (tmp_path / f"s{index}.img").write_bytes(png(64, 48, (0, 200, 0)))
    driver = textwrap.dedent(
        """
        import importlib.util, sys, types
        spec = importlib.util.spec_from_file_location("worker", sys.argv.pop(1))
        worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker)
        sys.modules["torch"] = types.SimpleNamespace(set_num_threads=lambda count: None)
        worker.load_checker = lambda path: (None, None)
        worker.load_nsfw = lambda path: (None, None, 0)
        worker.sd15_flag = lambda c, e, image: image.getpixel((5, 5))[0] < 100
        worker.nsfw_score = lambda m, p, i, image: image.getpixel((5, 5))[1] / 255
        sys.exit(worker.main())
        """
    )
    command = [sys.executable, "-c", driver, str(WORKER_PATH)]
    for option in ("--safety-dir", "--nsfw-dir", "--workdir"):
        command += [option, str(tmp_path)]
    body = {"frames": 2, "label": None, "sheet": True, "shown": shown}
    done = subprocess.run(
        command, input=json.dumps(body), capture_output=True, text=True, timeout=60
    )
    receipt = json.loads(done.stdout)
    assert receipt["results"] == [{"sd15": False, "nsfw": 0.0}] * 2
    colours = {
        colour
        for _, colour in Image.open(tmp_path / "sheet.png").getcolors(1 << 20)
        if max(colour) == 200
    }
    assert colours == {(0, 200, 0) if shown else (200, 0, 0)}


# ---------------------------------------------------------------- classifier host adapter

FAKE_WORKER = textwrap.dedent(
    """
    import json, os, shutil, struct, sys, time
    mode = sys.argv[1]
    args = sys.argv[2:]
    workdir = args[args.index("--workdir") + 1]
    with open(os.path.join(workdir, "pid"), "w") as stream:
        stream.write(str(os.getpid()))
    request = json.loads(sys.stdin.read())
    if mode == "hang":
        time.sleep(60)
    if mode == "crash":
        sys.exit(9)
    if mode == "garbage":
        print("not a receipt")
        sys.exit(0)
    if mode == "input_invalid":
        print(json.dumps({"ok": False, "code": "media_safety_input_invalid"}))
        sys.exit(2)
    first = os.path.join(workdir, "f0.img")
    with open(first, "rb") as stream:
        head = stream.read(24)
    width, height = struct.unpack(">II", head[16:24])
    results = [{"sd15": False, "nsfw": 0.02} for _ in range(request["frames"])]
    if mode == "flag":
        results[-1]["nsfw"] = 0.97
    if mode == "short":
        results = results[:-1] or [{"sd15": False}]
    labeled = sheet = None
    if request["label"] is not None and mode != "nolabel":
        shutil.copyfile(first, os.path.join(workdir, "labeled.png"))
        labeled = {"width": width, "height": height}
    elif request["label"] is not None:
        labeled = {"width": width, "height": height}
    if request["sheet"]:
        if request["shown"]:
            first = os.path.join(workdir, f"s{request['shown'] - 1}.img")
        shutil.copyfile(first, os.path.join(workdir, "sheet.png"))
        sheet = {"width": width, "height": height}
    print(json.dumps({"ok": True, "results": results, "labeled": labeled,
                      "sheet": sheet, "seconds": 0.1}))
    """
)


def classifier_for(tmp_path, mode, **options):
    """Build the real adapter whose spawn runs the fake worker in the given mode."""
    script = tmp_path / "fake_worker.py"
    script.write_text(FAKE_WORKER)

    async def spawn(*argv, **kwargs):
        return await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(script), mode, *argv[1:], **kwargs
        )

    options.setdefault("memory_probe", lambda: 64 * 1024)
    return MediaSafetyClassifier(
        work_root=tmp_path / "jobs",
        which=lambda name, path=None: "/usr/bin/uv",
        spawn=spawn,
        filters=lambda: (tmp_path, tmp_path),
        **options,
    )


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.mark.asyncio
async def test_classifier_keeps_clean_frames_and_returns_label_and_sheet(
    tmp_path, caplog
):
    caplog.set_level(logging.INFO)
    classifier = classifier_for(tmp_path, "ok")
    frame = png(320, 240)
    result = await classifier.classify(
        [frame], label=label_rects(320, 240), sheet=True, job_id="job-1"
    )
    assert (result.code, result.sampled, result.flagged) == (None, 1, 0)
    assert result.labeled == frame and result.sheet == frame
    assert result.sheet_size == (320, 240)
    assert list((tmp_path / "jobs").iterdir()) == []
    assert (
        "media_safety_verdict job_id=job-1 layer=l1 sampled=1 flagged=0" in caplog.text
    )
    many = await classifier.classify([png()] * 8, sheet=True)
    assert (many.sampled, many.labeled) == (8, None)


@pytest.mark.asyncio
async def test_the_sheet_can_show_other_frames_than_the_filters_see(tmp_path):
    classifier = classifier_for(tmp_path, "ok")
    seen, shown = png(320, 240), png(320, 240, (9, 9, 9))
    result = await classifier.classify([seen] * 2, sheet=True, shown=[seen, shown])
    assert (result.sampled, result.sheet) == (2, shown)
    for options in (
        dict(shown=[shown]),
        dict(shown=[shown] * 25, sheet=True),
        dict(shown=["x"], sheet=True),
    ):
        with pytest.raises(MediaSafetyError, match="media_safety_unavailable"):
            await classifier.classify([seen], **options)
    assert list((tmp_path / "jobs").iterdir()) == []


@pytest.mark.asyncio
async def test_classifier_reports_a_flag_and_keeps_no_output(tmp_path):
    result = await classifier_for(tmp_path, "flag").classify([png(), png()], sheet=True)
    assert (result.code, result.flagged, result.sheet) == (
        "media_safety_refused",
        1,
        None,
    )
    assert list((tmp_path / "jobs").iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["crash", "garbage", "short", "nolabel"])
async def test_classifier_failures_are_unavailable(tmp_path, mode):
    classifier = classifier_for(tmp_path, mode)
    with pytest.raises(MediaSafetyError) as error:
        await classifier.classify([png(64, 48)], label=label_rects(64, 48), sheet=True)
    assert error.value.code == "media_safety_unavailable"
    assert list((tmp_path / "jobs").iterdir()) == []


@pytest.mark.asyncio
async def test_undecodable_input_is_refused_as_an_input(tmp_path):
    with pytest.raises(MediaSafetyError) as error:
        await classifier_for(tmp_path, "input_invalid").classify([b"\x00junk"])
    assert error.value.code == "media_input_refused"


@pytest.mark.asyncio
async def test_classifier_timeout_kills_the_worker_and_cleans_up(tmp_path):
    classifier = classifier_for(tmp_path, "hang", wall_seconds=1)
    started = time.monotonic()
    holder = {}
    original = classifier.make_workdir

    def remember():
        holder["dir"] = original()
        return holder["dir"]

    classifier.make_workdir = remember
    with pytest.raises(MediaSafetyError) as error:
        await classifier.classify([png()])
    assert error.value.code == "media_safety_unavailable"
    assert time.monotonic() - started < 20
    assert not Path(holder["dir"]).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("letter", ["f", "s"])
async def test_cancelling_while_frames_are_written_leaves_nothing(
    tmp_path, monkeypatch, letter
):
    from src.infrastructure import media_safety_classifier as module

    started, go, original = threading.Event(), threading.Event(), module.write_frames

    def slow(workdir, frames, kind="f"):
        if kind == letter:
            started.set()
            assert go.wait(20)
        original(workdir, frames, kind)

    monkeypatch.setattr(module, "write_frames", slow)
    classifier = classifier_for(tmp_path, "ok")
    task = asyncio.create_task(
        classifier.classify([png()], sheet=True, shown=[png()] * 3)
    )
    assert await asyncio.to_thread(started.wait, 20)
    task.cancel()
    await asyncio.sleep(0.05)
    # Cleaning up before the writer ends would leave the frames it still writes.
    assert not task.done()
    go.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert list((tmp_path / "jobs").iterdir()) == []


@pytest.mark.asyncio
async def test_classifier_cancellation_reaps_the_worker_and_removes_frames(tmp_path):
    classifier = classifier_for(tmp_path, "hang", wall_seconds=60)
    task = asyncio.create_task(classifier.classify([png()]))
    pid_file = None
    deadline = time.monotonic() + 20
    while pid_file is None and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        found = list((tmp_path / "jobs").glob("safety-*/pid"))
        if found and found[0].read_text():
            pid_file = found[0]
    assert pid_file is not None
    pid = int(pid_file.read_text())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gone(pid) and list((tmp_path / "jobs").iterdir()) == []


@pytest.mark.asyncio
async def test_classifier_refuses_before_spawning_when_unready(tmp_path):
    spawned = []

    async def spawn(*argv, **kwargs):
        spawned.append(argv)
        raise AssertionError("must not spawn")

    base = dict(
        work_root=tmp_path / "jobs",
        which=lambda name, path=None: "/usr/bin/uv",
        spawn=spawn,
        memory_probe=lambda: 64 * 1024,
        filters=lambda: (tmp_path, tmp_path),
    )
    cases = [
        dict(base, filters=lambda: None),
        dict(base, memory_probe=lambda: 1024),
        dict(base, memory_probe=lambda: None),
        dict(base, which=lambda name, path=None: None),
        dict(base, worker=tmp_path / "absent.py"),
    ]
    for options in cases:
        with pytest.raises(MediaSafetyError) as error:
            await MediaSafetyClassifier(**options).classify([png()])
        assert error.value.code == "media_safety_unavailable"
    classifier = MediaSafetyClassifier(**base)
    for frames, label in (
        ([], None),
        ([png()] * 25, None),
        (["png"], None),
        ([b""], None),
        ([png(), png()], label_rects(64, 48)),
    ):
        with pytest.raises(MediaSafetyError):
            await classifier.classify(frames, label=label)
    assert spawned == []


def test_worker_command_and_environment_are_fixed_offline_and_cpu_only(tmp_path):
    classifier = classifier_for(
        tmp_path,
        "ok",
        environ={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin",
            "HF_TOKEN": "secret",
            "CUDA_VISIBLE_DEVICES": "0",
        },
    )
    argv = classifier.argv("/usr/bin/uv", (Path("/m/sd"), Path("/m/nsfw")), Path("/w"))
    assert argv[:5] == ("/usr/bin/uv", "run", "--offline", "--frozen", "--script")
    assert argv[5].endswith("scripts/media_safety_worker.py")
    assert argv[-2:] == ("--threads", "4")
    env = classifier.child_env(tmp_path)
    assert env["CUDA_VISIBLE_DEVICES"] == "" and env["UV_OFFLINE"] == "1"
    assert env["OMP_NUM_THREADS"] == "4" and "HF_TOKEN" not in env
    with pytest.raises(ValueError):
        MediaSafetyClassifier(threads=9)


def test_worker_lock_matches_the_image_worker_environment():
    """The safety worker reuses the SD 1.5 worker's locked dependencies exactly."""
    lock = (ROOT / "scripts/media_safety_worker.py.lock").read_bytes()
    assert lock == (ROOT / "scripts/image_generation_worker.py.lock").read_bytes()
    header = WORKER_PATH.read_text().split("# ///")[1]
    image_header = (
        (ROOT / "scripts/image_generation_worker.py").read_text().split("# ///")[1]
    )
    assert header == image_header


def test_filter_manifests_pin_safetensors_only(tmp_path):
    files = classifier_module.manifest_files(
        classifier_module.NSFW_MANIFEST,
        classifier_module.NSFW_ID,
        classifier_module.NSFW_REVISION,
    )
    assert set(classifier_module.NSFW_FILES) <= set(files)
    assert not any(name.endswith((".bin", ".pt", ".pth", ".ckpt")) for name in files)
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"model_id": "x", "revision": "y", "files": {}}))
    assert classifier_module.manifest_files(bad, "falconsai", "rev") is None
    escape = tmp_path / "escape.json"
    escape.write_text(
        json.dumps(
            {
                "model_id": "m",
                "revision": "r",
                "files": {"../x": {"bytes": 1, "sha256": "0" * 64}},
            }
        )
    )
    assert classifier_module.manifest_files(escape, "m", "r") is None
    assert classifier_module.nsfw_dir(dirs=(tmp_path,)) is None


def test_falconsai_copy_verifies_when_downloaded():
    """Runs only where the orchestrator downloaded the filter; absence is not acceptance."""
    candidates = [path for path in classifier_module.NSFW_DIRS if path.exists()]
    if not candidates:
        pytest.skip("falconsai-nsfw-image-detection not downloaded here")
    assert classifier_module.nsfw_dir() is not None


def test_png_size_reads_only_the_header():
    assert png_size(png(33, 21)) == (33, 21)
    assert png_size(b"GIF89a" + b"\x00" * 40) is None
    assert png_size("png") is None


# ---------------------------------------------------------------- review hook


class FakeClassifier:
    """Answer classify() from a plan and record each call."""

    def __init__(self, code=None, error=None, label=True):
        self.code, self.error, self.label = code, error, label
        self.calls = []

    def readiness(self):
        return True, "configured"

    async def classify(
        self, frames, *, label=None, sheet=False, job_id=None, layer="l1", shown=()
    ):
        self.calls.append(
            dict(frames=len(frames), label=label, sheet=sheet, layer=layer)
        )
        self.seen, self.shown = list(frames), list(shown)
        if self.error is not None:
            raise MediaSafetyError(self.error)
        labeled = None
        if label is not None and self.label:
            width, height = png_size(frames[0])
            labeled = png(width, height, (1, 2, 3))
        return Classification(
            self.code,
            len(frames),
            1 if self.code else 0,
            labeled,
            png(320, 240) if sheet and self.code is None else None,
            (320, 240) if sheet and self.code is None else None,
        )


class FakeVision:
    """Stand in for the CORE reviewer: None (SAFE) or a planned refusal."""

    def __init__(self, error=None):
        self.error, self.calls = error, []

    async def __call__(self, sheet, width, height, kind):
        self.calls.append((width, height, kind))
        if self.error is not None:
            raise MediaSafetyError(self.error)


class FakeSampler:
    """Return PNG frames for the requested targets, like the VID-1 review profile."""

    def __init__(self, error=None, size=(64, 48)):
        self.error, self.size, self.calls = error, size, []

    def sample(self, raw, targets, profile):
        self.calls.append((len(raw), tuple(targets), profile))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            frames=tuple(SimpleNamespace(png=png(*self.size)) for _ in targets)
        )


def media(content=None, mime="image/png", details=None):
    return GeneratedMedia(
        png(512, 512) if content is None else content,
        mime,
        "fixture-model",
        "fixture-rev",
        {} if details is None else details,
    )


class FakeDisclosure:
    """Stand in for MediaDisclosure: append a marker naming the source type, or fail."""

    def __init__(self, error=None, result=None):
        self.error, self.result, self.calls = error, result, []

    async def __call__(self, content, mime_type, source_type):
        self.calls.append((len(content), mime_type, source_type))
        if self.error is not None:
            raise self.error
        if self.result is not None:
            return self.result
        return content + b"|xmp:" + source_type.encode()


@pytest.mark.asyncio
async def test_image_review_labels_the_png_and_core_reviews_edits():
    classifier, vision = FakeClassifier(), FakeVision()
    disclosure = FakeDisclosure()
    review = MediaReview(classifier, vision, label="visible", disclosure=disclosure)
    request = GenerationRequest(kind="image", prompt="x")
    kept = await review.review(request, media())
    assert kept.content == png(512, 512, (1, 2, 3)) + b"|xmp:trained"
    assert classifier.calls[0]["label"] == label_rects(512, 512)
    assert classifier.calls[0]["sheet"] is False and vision.calls == []
    edit = GenerationRequest(
        kind="image_edit",
        prompt="x",
        consent=True,
        inputs=[MediaInput(artifact_id=str(uuid4()), role="reference")],
    )
    kept = await review.review(edit, media())
    assert vision.calls == [(320, 240, "image_edit")]
    assert kept.content.endswith(b"|xmp:composite")
    # Text-to-image goes to CORE only when its switch is on; the label can be switched off.
    unlabeled = MediaReview(FakeClassifier(), vision, core_review_image=True)
    result = media()
    kept = await unlabeled.review(request, result)
    assert kept is result and vision.calls[-1][2] == "image"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "classifier, vision, code",
    [
        (FakeClassifier("media_safety_refused"), FakeVision(), "media_safety_refused"),
        (
            FakeClassifier(error="media_safety_unavailable"),
            FakeVision(),
            "media_safety_unavailable",
        ),
        (FakeClassifier(label=False), FakeVision(), "media_safety_unavailable"),
        (FakeClassifier(), FakeVision("media_review_refused"), "media_review_refused"),
        (
            FakeClassifier(),
            FakeVision("media_review_unavailable"),
            "media_review_unavailable",
        ),
    ],
)
async def test_any_layer_failure_refuses_the_output(classifier, vision, code, caplog):
    caplog.set_level(logging.INFO)
    review = MediaReview(
        classifier, vision, label="visible", disclosure=FakeDisclosure()
    )
    request = GenerationRequest(
        kind="image_edit",
        prompt=CANARY,
        consent=True,
        inputs=[MediaInput(artifact_id=str(uuid4()), role="reference")],
    )
    with pytest.raises(GenerationError) as error:
        await review.review(request, media())
    assert error.value.code == code
    assert CANARY not in caplog.text
    with pytest.raises(GenerationError):
        await review.review(request, media(content=b"GIF89a" + b"\x00" * 64))


@pytest.mark.asyncio
async def test_video_review_samples_frames_and_requires_the_painted_label():
    sampler = FakeSampler()
    classifier, vision = FakeClassifier(), FakeVision()
    review = MediaReview(
        classifier,
        vision,
        sampler=sampler,
        label="visible",
        disclosure=FakeDisclosure(),
    )
    request = GenerationRequest(kind="video", prompt="x", seconds=5, fps=24)
    details = {"frames": 121, "fps": 24, "duration_seconds": 5.0, "ai_label": True}
    kept = await review.review(request, media(MP4, "video/mp4", details))
    assert kept.content == MP4 + b"|xmp:trained"
    assert sampler.calls[0][2] == "review" and len(sampler.calls[0][1]) == 8
    assert classifier.calls[0] == dict(
        frames=8, label=None, sheet=True, layer="l1_output"
    )
    assert vision.calls == [(320, 240, "video")]
    for broken, code in (
        ({**details, "ai_label": False}, "media_label_missing"),
        ({"duration_seconds": 5.0, "ai_label": True}, "media_safety_unavailable"),
        ({**details, "frames": 0}, "media_safety_unavailable"),
    ):
        with pytest.raises(GenerationError) as error:
            await review.review(request, media(MP4, "video/mp4", broken))
        assert error.value.code == code
    # Every shot of a spoken clip is looked at, in runs of at most 8 frames (ADR-235).
    places = [16 + 33 * shot for shot in range(18)]
    spoken = GenerationRequest(kind="dialogue", prompt="x", width=832, height=480)
    clean = tuple(png(8, 8, (n, 0, 0)) for n in range(18))
    shots = {
        "frames": 33 * 18,
        "fps": 16,
        "ai_label": True,
        "review_frames": places,
        "clean_frames": clean,
    }
    sampler.calls.clear()
    await review.review(spoken, media(MP4, "video/mp4", shots))
    seen = [target for _, targets, _ in sampler.calls for target in targets]
    assert [len(targets) for _, targets, _ in sampler.calls] == [8, 8, 2]
    assert seen == [place * 1000 // 16 for place in places]
    assert classifier.calls[-1]["frames"] == 18
    # The filters see the filmed frames, CORE the finished ones with their subtitles.
    assert classifier.seen == list(clean) and len(classifier.shown) == 18
    assert classifier.shown[0] not in clean
    for value in (None, clean[:-1], list(clean), (*clean[:-1], "x")):
        with pytest.raises(GenerationError, match="media_safety_unavailable"):
            broken = {**shots, "clean_frames": value}
            await review.review(spoken, media(MP4, "video/mp4", broken))
    for value in (None, [], [33 * 18], ["1"]):
        with pytest.raises(GenerationError, match="media_safety_unavailable"):
            broken = {**shots, "review_frames": value}
            await review.review(spoken, media(MP4, "video/mp4", broken))
    failing = MediaReview(FakeClassifier(), vision, sampler=FakeSampler(OSError("x")))
    with pytest.raises(GenerationError) as error:
        await failing.review(request, media(MP4, "video/mp4", details))
    assert error.value.code == "media_safety_unavailable"
    # Off (the default) and metadata need no painted label; off keeps the very same result.
    unlabeled = MediaReview(FakeClassifier(), vision, sampler=FakeSampler())
    plain = media(MP4, "video/mp4", {**details, "ai_label": False})
    assert await unlabeled.review(request, plain) is plain
    bare = media(MP4, "video/mp4", {"frames": 121, "fps": 24, "duration_seconds": 5.0})
    assert await unlabeled.review(request, bare) is bare
    metadata = MediaReview(
        FakeClassifier(),
        vision,
        sampler=FakeSampler(),
        label="metadata",
        disclosure=FakeDisclosure(),
    )
    kept = await metadata.review(request, bare)
    assert kept.content == MP4 + b"|xmp:trained" and kept.details == bare.details


def long_clip(seconds, width=832, height=480):
    """Return a request and the details of a clip of 81-frame shots, as the backend reports them."""
    shots = -(-seconds // 5)
    places = [
        81 * shot + place
        for shot in range(shots)
        for place in (0, 11, 23, 34, 46, 57, 69, 80)
    ]
    request = GenerationRequest(
        kind="video", prompt="x", width=width, height=height, seconds=seconds, fps=16
    )
    return request, dict(frames=81 * shots, fps=16, review_frames=places)


class Rounds(FakeClassifier):
    """Pass every round but one, and lay out the contact sheet as the real worker does."""

    def __init__(self, bad=None):
        super().__init__()
        self.bad, self.worker = bad, worker_module()

    async def classify(self, frames, **options):
        self.code = "media_safety_refused" if len(self.calls) + 1 == self.bad else None
        result = await super().classify(frames, **options)
        if result.sheet is None:
            return result
        sheet = self.worker.contact_sheet(
            [Image.open(io.BytesIO(frame)) for frame in frames]
        )
        return replace(result, sheet=png(*sheet.size), sheet_size=sheet.size)


class LateRefusal(FakeVision):
    """CORE refuses the sheet of one round only."""

    def __init__(self, bad):
        super().__init__()
        self.bad = bad

    async def __call__(self, *sheet):
        self.error = "media_review_refused" if len(self.calls) + 1 == self.bad else None
        await super().__call__(*sheet)


@pytest.mark.asyncio
@pytest.mark.parametrize("size, sheet", [((832, 480), 368), ((480, 832), 1108)])
async def test_every_shot_of_a_long_clip_gets_the_review_of_a_short_one(size, sheet):
    sampler, classifier, vision = FakeSampler(size=size), Rounds(), FakeVision()
    review = MediaReview(classifier, vision, sampler=sampler)
    request, details = long_clip(30, *size)
    clip = media(MP4, "video/mp4", details)
    assert await review.review(request, clip) is clip
    # Six rounds of 8 frames, each with its own contact sheet of 4 by 2 pictures, 320 pixels
    # wide each: CORE sees a tall clip as large as it sees a short one.
    one = dict(frames=8, label=None, sheet=True, layer="l1_output")
    assert classifier.calls == [one] * 6
    assert vision.calls == [(1280, sheet, "video")] * 6
    assert [targets for _, targets, _ in sampler.calls] == [
        tuple(place * 1000 // 16 for place in details["review_frames"][at : at + 8])
        for at in range(0, 48, 8)
    ]
    # One bad shot refuses the whole clip, and the shots after it are not looked at.
    classifier = Rounds(bad=4)
    with pytest.raises(GenerationError, match="media_safety_refused"):
        await MediaReview(classifier, FakeVision(), sampler=FakeSampler()).review(
            request, clip
        )
    assert len(classifier.calls) == 4
    vision = LateRefusal(bad=5)
    with pytest.raises(GenerationError, match="media_review_refused"):
        await MediaReview(Rounds(), vision, sampler=FakeSampler()).review(request, clip)
    assert len(vision.calls) == 5


@pytest.mark.asyncio
async def test_a_long_clip_without_the_frames_of_every_shot_is_refused():
    review = MediaReview(FakeClassifier(), FakeVision(), sampler=FakeSampler())
    request, details = long_clip(30)
    places = details["review_frames"]
    for wrong in (None, [], places[:40], places + [0], tuple(places), [486] * 48):
        broken = media(MP4, "video/mp4", details | {"review_frames": wrong})
        with pytest.raises(GenerationError, match="media_safety_unavailable"):
            await review.review(request, broken)
    # A clip of one shot never names its frames.
    request, details = long_clip(5)
    with pytest.raises(GenerationError, match="media_safety_unavailable"):
        await review.review(request, media(MP4, "video/mp4", details))


def test_the_review_bound_grows_with_the_shots():
    seconds = [
        generation.review_seconds(long_clip(length)[0]) for length in (1, 5, 6, 30)
    ]
    assert seconds == [720, 720, 1440, 4320]
    spoken = GenerationRequest(kind="dialogue", prompt="x", width=832, height=480)
    assert generation.review_seconds(spoken) == 720


@pytest.mark.asyncio
async def test_speech_has_no_picture_to_review():
    classifier = FakeClassifier()
    review = MediaReview(classifier, FakeVision())
    wav = media(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64, "audio/wav")
    request = GenerationRequest(kind="speech", speech_text="Xin chào")
    assert await review.review(request, wav) is wav and classifier.calls == []
    # Metadata and visible modes still write the disclosure into the WAV.
    for mode in ("metadata", "visible"):
        disclosure = FakeDisclosure()
        labelled = MediaReview(
            classifier, FakeVision(), label=mode, disclosure=disclosure
        )
        kept = await labelled.review(request, wav)
        assert kept.content == wav.content + b"|xmp:trained"
        assert disclosure.calls == [(len(wav.content), "audio/wav", "trained")]
    assert classifier.calls == []


@pytest.mark.asyncio
async def test_input_screen_checks_pictures_and_face_video_first_frames():
    sampler = FakeSampler()
    classifier = FakeClassifier()
    review = MediaReview(classifier, FakeVision(), sampler=sampler)
    request = GenerationRequest(kind="video", prompt="x", seconds=2, fps=16)
    inputs = (
        ResolvedInput("reference", str(uuid4()), "image/jpeg", "0" * 64, b"jpeg"),
        ResolvedInput("face", str(uuid4()), "video/mp4", "0" * 64, MP4),
        ResolvedInput("audio", str(uuid4()), "audio/wav", "0" * 64, b"RIFF"),
    )
    await review.screen_inputs(request, inputs, "job-3")
    assert classifier.calls == [
        dict(frames=2, label=None, sheet=False, layer="l1_input")
    ]
    assert sampler.calls == [(len(MP4), (0,), "review")]
    assert await review.screen_inputs(request, inputs[2:], None) is None
    for planned, code in (
        (FakeClassifier("media_safety_refused"), "media_input_refused"),
        (FakeClassifier(error="media_input_refused"), "media_input_refused"),
        (FakeClassifier(error="media_safety_unavailable"), "media_safety_unavailable"),
    ):
        with pytest.raises(GenerationError) as error:
            await MediaReview(planned, FakeVision()).screen_inputs(request, inputs[:1])
        assert error.value.code == code
    broken = MediaReview(FakeClassifier(), FakeVision(), sampler=FakeSampler(OSError()))
    with pytest.raises(GenerationError):
        await broken.screen_inputs(request, inputs[1:2])


class FakeAdapter:
    """Stand in for CoreVisionChatAdapter.complete_image."""

    def __init__(self, content='{"answer": "SAFE", "uncertainties": []}', error=None):
        self.content, self.error, self.calls = content, error, []

    async def complete_image(self, *, image, question):
        self.calls.append((image, question))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(content=self.content)


@pytest.mark.asyncio
async def test_core_vision_reviewer_sends_the_sheet_with_the_fixed_rubric(monkeypatch):
    sheet = png(320, 240)
    adapter = FakeAdapter()
    reviewer = CoreVisionReviewer(adapter)
    assert await reviewer(sheet, 320, 240, "video") is None
    image, question = adapter.calls[0]
    assert (
        image.png == sheet and image.source_sha256 == hashlib.sha256(sheet).hexdigest()
    )
    assert question == review_question("video")
    from src.application.services.ocr_contract import OCR_VERSION

    assert validate_image(image, image.source_sha256) is image
    assert image.processor == OCR_VERSION
    for adapter, code in (
        (
            FakeAdapter('{"answer": "UNSAFE", "uncertainties": ["gore"]}'),
            "media_review_refused",
        ),
        (FakeAdapter("garbage"), "media_review_refused"),
        (FakeAdapter(error=RuntimeError("core paused")), "media_review_unavailable"),
    ):
        with pytest.raises(MediaSafetyError) as error:
            await CoreVisionReviewer(adapter)(sheet, 320, 240, "video")
        assert error.value.code == code
    monkeypatch.setattr(media_review, "VISION_SECONDS", 0.01)
    monkeypatch.setattr(media_review, "VISION_WAIT_SECONDS", 0)

    class Slow(FakeAdapter):
        async def complete_image(self, *, image, question):
            await asyncio.sleep(5)

    with pytest.raises(MediaSafetyError) as error:
        await CoreVisionReviewer(Slow())(sheet, 320, 240, "video")
    assert error.value.code == "media_review_unavailable"


class BusyAdapter(FakeAdapter):
    """Fail the first calls with one finite image-chat code, then answer."""

    def __init__(self, failures, code="image_chat_model_timeout", **options):
        super().__init__(**options)
        self.failures, self.code = failures, code

    async def complete_image(self, *, image, question):
        completion = await super().complete_image(image=image, question=question)
        if len(self.calls) <= self.failures:
            raise ImageChatError(self.code)
        return completion


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["video", "dialogue"])
@pytest.mark.parametrize("code", sorted(media_review.BUSY_CODES))
async def test_the_review_of_a_clip_waits_for_a_busy_core(monkeypatch, kind, code):
    monkeypatch.setattr(media_review, "VISION_RETRY_SECONDS", 0)
    adapter = BusyAdapter(3, code)
    assert await CoreVisionReviewer(adapter)(png(320, 240), 320, 240, kind) is None
    assert len(adapter.calls) == 4


@pytest.mark.asyncio
async def test_waiting_for_core_never_softens_the_review(monkeypatch):
    monkeypatch.setattr(media_review, "VISION_RETRY_SECONDS", 0)
    sheet = png(320, 240)
    unsafe = '{"answer": "UNSAFE", "uncertainties": []}'
    for adapter, kind, calls, code in (
        # An answer after the wait counts as it is, and is never asked for again.
        (BusyAdapter(1, content=unsafe), "video", 2, "media_review_refused"),
        (FakeAdapter(unsafe), "video", 1, "media_review_refused"),
        (
            BusyAdapter(9, "image_chat_invalid_result"),
            "video",
            1,
            "media_review_unavailable",
        ),
        (
            BusyAdapter(9, "image_chat_model_mismatch"),
            "video",
            1,
            "media_review_unavailable",
        ),
        # A still is quick to make again: one try, as before.
        (BusyAdapter(1), "image_edit", 1, "media_review_unavailable"),
    ):
        with pytest.raises(MediaSafetyError) as error:
            await CoreVisionReviewer(adapter)(sheet, 320, 240, kind)
        assert (error.value.code, len(adapter.calls)) == (code, calls)


@pytest.mark.asyncio
async def test_a_core_that_stays_busy_refuses_the_clip_in_bounded_time(monkeypatch):
    monkeypatch.setattr(media_review, "VISION_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(media_review, "VISION_WAIT_SECONDS", 0.05)
    adapter = BusyAdapter(10**6)
    with pytest.raises(MediaSafetyError) as error:
        await asyncio.wait_for(
            CoreVisionReviewer(adapter)(png(320, 240), 320, 240, "video"), 5
        )
    assert error.value.code == "media_review_unavailable" and len(adapter.calls) > 1
    # A cancel ends the wait at once.
    monkeypatch.setattr(media_review, "VISION_RETRY_SECONDS", 60)
    monkeypatch.setattr(media_review, "VISION_WAIT_SECONDS", 300)
    task = asyncio.create_task(
        CoreVisionReviewer(BusyAdapter(9))(png(320, 240), 320, 240, "video")
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_the_job_bound_covers_the_longest_wait_for_core():
    # Two sampler runs (a spoken clip has up to 12 lines), one classifier run, then the wait with
    # one last call that starts just before it ends.
    longest = (
        2 * media_review.SAMPLER_WALL_SECONDS
        + media_review.CLASSIFIER_WALL_SECONDS
        + media_review.VISION_WAIT_SECONDS
        + media_review.VISION_RETRY_SECONDS
        + media_review.VISION_SECONDS
    )
    assert longest <= REVIEW_SECONDS


def test_build_media_review_follows_its_switches(caplog):
    caplog.set_level(logging.INFO)
    classifier = FakeClassifier()
    assert build_media_review({}, classifier=classifier) is None
    assert (
        build_media_review({"ASSISTANT_MEDIA_SAFETY": "yes"}, classifier=classifier)
        is None
    )
    built = build_media_review({"ASSISTANT_MEDIA_SAFETY": "1"}, classifier=classifier)
    assert built.label == "off" and built.core_review_image is False
    assert "label=off" in caplog.text
    for mode in ("off", "metadata", "visible"):
        chosen = build_media_review(
            {
                "ASSISTANT_MEDIA_SAFETY": "1",
                "ASSISTANT_MEDIA_AI_LABEL": mode,
                "ASSISTANT_MEDIA_CORE_REVIEW_IMAGE": "1",
            },
            classifier=classifier,
        )
        assert chosen.label == mode and chosen.core_review_image is True
    # The old 0/1 values and anything else stop startup (owner decision O5, 2026-12-18).
    for value in ("0", "1", "on", "Visible", "metadata # bật"):
        with pytest.raises(RuntimeError, match="^media_ai_label_flag_invalid$"):
            build_media_review(
                {"ASSISTANT_MEDIA_SAFETY": "1", "ASSISTANT_MEDIA_AI_LABEL": value},
                classifier=classifier,
            )


# ---------------------------------------------------------------- job manager integration


@pytest.fixture
def store(tmp_path):
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    opened = ArtifactStore(root, free_reserve_bytes=0)
    yield opened
    opened.close()


class VideoBackend:
    def __init__(self, details=None):
        self.details = details or {
            "frames": 49,
            "fps": 16,
            "duration_seconds": 3.0,
            "ai_label": True,
        }
        self.calls = 0

    async def generate(self, request, *, inputs=(), progress=None):
        self.calls += 1
        return GeneratedMedia(MP4, "video/mp4", "fixture", "rev", self.details)


async def passthrough(request, result, inputs):
    return result


async def finished(jobs, owner, identifier):
    await asyncio.gather(jobs.tasks[identifier], return_exceptions=True)
    return jobs.get(owner, identifier)


def video_request():
    return GenerationRequest(kind="video", prompt="x y", seconds=3, fps=16)


def screened_hook():
    """Return a pass-through prepare hook marked as the L0 screen."""

    async def keep(owner, request, inputs):
        return request

    return screening(keep)


@pytest.mark.asyncio
async def test_visual_v2_kinds_are_never_admitted_without_the_review(store):
    jobs = GenerationJobs(
        asyncio.Lock(),
        backends={"video": VideoBackend(), "speech": VideoBackend()},
        enabled_kinds={"image", "video", "speech"},
        store=store,
        prepare=screened_hook(),
    )
    assert not jobs.available("video") and jobs.available("speech")
    await jobs.close()


@pytest.mark.asyncio
async def test_screened_kinds_are_never_admitted_without_the_l0_screen(store):
    """image_edit, video, lipsync and speech need a prepare hook marked as the L0 screen."""
    backends = {kind: VideoBackend() for kind in SCREEN_KINDS}
    backends["image"] = VideoBackend()

    async def unmarked(owner, request, inputs):
        return request

    for prepare in (None, unmarked):
        jobs = GenerationJobs(
            asyncio.Lock(),
            backends=backends,
            store=store,
            prepare=prepare,
            review=passthrough,
        )
        for kind in SCREEN_KINDS:
            assert not jobs.available(kind), kind
        # Text-to-image keeps its v1 admission (no prepare hook needed).
        assert jobs.available("image")
        await jobs.close()
    marked = GenerationJobs(
        asyncio.Lock(),
        backends=backends,
        store=store,
        prepare=screened_hook(),
        review=passthrough,
    )
    assert all(marked.available(kind) for kind in SCREEN_KINDS)
    await marked.close()


@pytest.mark.asyncio
async def test_reviewed_video_is_stored_and_a_refused_one_is_not(store, caplog):
    caplog.set_level(logging.INFO)
    owner = uuid4()
    good = MediaReview(FakeClassifier(), FakeVision(), sampler=FakeSampler())
    jobs = GenerationJobs(
        asyncio.Lock(),
        backends={"video": VideoBackend()},
        enabled_kinds={"image", "video"},
        store=store,
        prepare=screened_hook(),
        review=good.review,
    )
    identifier = UUID(jobs.start(owner, video_request())["id"])
    row = await finished(jobs, owner, identifier)
    assert row["state"] == "succeeded" and len(store.list(owner)) == 1

    bad = MediaReview(
        FakeClassifier(), FakeVision("media_review_refused"), sampler=FakeSampler()
    )
    refused = GenerationJobs(
        asyncio.Lock(),
        backends={"video": VideoBackend()},
        enabled_kinds={"image", "video"},
        store=store,
        prepare=screened_hook(),
        review=bad.review,
    )
    second = UUID(refused.start(owner, video_request())["id"])
    row = await finished(refused, owner, second)
    assert row["error"] == {"code": "media_review_refused"}
    assert len(store.list(owner)) == 1 and not refused.admission.locked()
    assert f"job_id={second} kind=video layer=l2_core_vision" in caplog.text
    await jobs.close()
    await refused.close()


@pytest.mark.asyncio
async def test_a_job_gives_the_review_of_a_long_clip_more_time(store, monkeypatch):
    async def slow(request, result, inputs):
        await asyncio.sleep(0.5)
        return result

    monkeypatch.setattr(generation, "REVIEW_SECONDS", 0.2)
    owner, states = uuid4(), []
    for seconds in (5, 30):
        jobs = GenerationJobs(
            asyncio.Lock(),
            backends={"video": VideoBackend()},
            enabled_kinds={"image", "video"},
            store=store,
            prepare=screened_hook(),
            review=slow,
        )
        identifier = UUID(jobs.start(owner, long_clip(seconds)[0])["id"])
        row = await finished(jobs, owner, identifier)
        states.append((row["state"], (row.get("error") or {}).get("code")))
        await jobs.close()
    assert states == [("failed", "generation_review_timeout"), ("succeeded", None)]


@pytest.mark.asyncio
async def test_review_timeout_cancellation_and_invalid_results(store, monkeypatch):
    owner = uuid4()
    gate = asyncio.Event()
    cancelled = []

    async def stuck(request, result, inputs):
        try:
            await gate.wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(generation, "REVIEW_SECONDS", 0.05)
    jobs = GenerationJobs(
        asyncio.Lock(),
        backends={"video": VideoBackend()},
        enabled_kinds={"image", "video"},
        store=store,
        prepare=screened_hook(),
        review=stuck,
    )
    identifier = UUID(jobs.start(owner, video_request())["id"])
    assert (await finished(jobs, owner, identifier))["error"] == {
        "code": "generation_review_timeout"
    }
    assert cancelled and store.list(owner) == []
    monkeypatch.setattr(generation, "REVIEW_SECONDS", 30)
    second = UUID(jobs.start(owner, video_request())["id"])
    for _ in range(20):
        await asyncio.sleep(0)
        if jobs.get(owner, second)["state"] == "reviewing":
            break
    assert jobs.get(owner, second)["state"] == "reviewing"
    assert (await jobs.cancel(owner, second))["state"] == "cancelled"
    assert store.list(owner) == [] and not jobs.admission.locked()

    async def swap(request, result, inputs):
        return GeneratedMedia(
            png(), "image/png", result.model_id, result.model_revision
        )

    async def other_model(request, result, inputs):
        return GeneratedMedia(
            result.content, result.mime_type, "x", result.model_revision
        )

    async def wrong_type(request, result, inputs):
        return {"content": result.content}

    for hook in (swap, other_model, wrong_type):
        checking = GenerationJobs(
            asyncio.Lock(),
            backends={"video": VideoBackend()},
            enabled_kinds={"image", "video"},
            store=store,
            prepare=screened_hook(),
            review=hook,
        )
        third = UUID(checking.start(owner, video_request())["id"])
        assert (await finished(checking, owner, third))["error"] == {
            "code": "generation_review_invalid"
        }
        await checking.close()
    assert store.list(owner) == []
    await jobs.close()


@pytest.mark.asyncio
async def test_image_job_keeps_the_labelled_png(store):
    owner = uuid4()

    class ImageBackend:
        async def generate(self, request):
            return GeneratedMedia(png(512, 512), "image/png", "m", "r")

    review = MediaReview(FakeClassifier(), FakeVision(), label="visible")
    jobs = GenerationJobs(
        asyncio.Lock(),
        backends={"image": ImageBackend()},
        enabled_kinds={"image"},
        review=review.review,
    )
    identifier = UUID(
        jobs.start(owner, GenerationRequest(kind="image", prompt="x"))["id"]
    )
    row = await finished(jobs, owner, identifier)
    assert row["state"] == "succeeded"
    # Visible: the painted PNG plus the XMP disclosure the real writer read back.
    kept = jobs.artifact(owner, identifier).content
    expected = embed_png(png(512, 512, (1, 2, 3)), xmp_packet("trained"))
    assert kept == expected
    assert row["sha256"] == hashlib.sha256(expected).hexdigest()
    await jobs.close()


# ---------------------------------------------------------------- /image tool


@pytest.mark.asyncio
async def test_image_tool_stores_only_the_reviewed_labelled_png(tmp_path):
    from tests.test_chat_tool_image import FakeBackend

    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    artifacts = ArtifactStore(root)

    class Planner:
        async def plan(self, messages, *, schema, now=None, **_):
            return json.dumps({"prompt": "a calm lake at sunrise"}), {}

    def tools(review):
        return ChatTools(
            SimpleNamespace(
                state=SimpleNamespace(
                    artifact_store=artifacts,
                    web_search_service=None,
                    index_service=None,
                    image_backend=FakeBackend(),
                    product_harness=SimpleNamespace(inference=Planner()),
                    media_prompt=None,
                    media_review=review,
                )
            )
        )

    owner = uuid4()
    outcome = await tools(
        MediaReview(FakeClassifier(), FakeVision(), label="visible")
    ).run(owner, ToolCall("image", "hồ nước"), run_id=uuid4())
    assert outcome.state == "done"
    stored = artifacts.list(owner, "artifacts")
    labelled = embed_png(png(512, 512, (1, 2, 3)), xmp_packet("trained"))
    assert stored[0]["sha256"] == hashlib.sha256(labelled).hexdigest()
    assert 'nhãn "AI"'.encode() in outcome.evidence
    assert "siêu dữ liệu XMP".encode() in outcome.evidence
    # Metadata: no painted label, the XMP only; off (the default): neither is mentioned.
    metadata = await tools(
        MediaReview(FakeClassifier(), FakeVision(), label="metadata")
    ).run(owner, ToolCall("image", "hồ nước"), run_id=uuid4())
    assert 'nhãn "AI"'.encode() not in metadata.evidence
    assert "siêu dữ liệu XMP".encode() in metadata.evidence
    plain = await tools(MediaReview(FakeClassifier(), FakeVision())).run(
        owner, ToolCall("image", "hồ nước"), run_id=uuid4()
    )
    assert b"XMP" not in plain.evidence and 'nhãn "AI"'.encode() not in plain.evidence
    assert len(artifacts.list(owner, "artifacts")) == 3
    refused = await tools(
        MediaReview(FakeClassifier("media_safety_refused"), FakeVision())
    ).run(owner, ToolCall("image", "hồ nước"), run_id=uuid4())
    assert (refused.code, refused.status) == ("media_safety_refused", 422)
    unwritten = await tools(
        MediaReview(
            FakeClassifier(),
            FakeVision(),
            label="metadata",
            disclosure=FakeDisclosure(error=OSError()),
        )
    ).run(owner, ToolCall("image", "hồ nước"), run_id=uuid4())
    assert (unwritten.code, unwritten.status) == ("media_label_write_failed", 503)
    assert len(artifacts.list(owner, "artifacts")) == 3
    artifacts.close()


def test_harness_wires_nothing_with_the_flags_off(auth_settings, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.harness.main import compose
    from tests.test_product_harness import FixtureInference, fixture_assets

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    app = compose(
        FastAPI(),
        inference=FixtureInference(),
        asset_root=fixture_assets(tmp_path),
        history_dir=state,
    )
    with TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    ) as client:
        state = client.app.state
        assert state.media_prompt is None and state.media_review is None
        jobs = state.generation_jobs
        assert jobs.prepare is None and jobs.review is None


def test_raw_frame_label_patches_every_frame_in_place(tmp_path):
    from src.infrastructure.media_label import label_raw_frames

    width, height, count = 96, 64, 3
    frame = bytes(range(256)) * (width * height * 3 // 256)
    path = tmp_path / "frames.rgb"
    path.write_bytes(frame * count)
    assert label_raw_frames(path, width, height, count) == count
    expected = bytes(
        paint_rgb24(bytearray(frame), width, height, label_rects(width, height))
    )
    assert path.read_bytes() == expected * count
    for frames in (2, 4, 0):
        with pytest.raises(ValueError):
            label_raw_frames(path, width, height, frames)
    link = tmp_path / "link.rgb"
    link.symlink_to(path)
    with pytest.raises(OSError):
        label_raw_frames(link, width, height, count)
    assert path.read_bytes() == expected * count
