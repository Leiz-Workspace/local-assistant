"""One video from POST /generations to the store, through the approval card (ADR-227 §17).

The job manager, the exclusive job service, the CORE slot, the video backend and the artifact
store are real; the host broker, its worker, the image model, the FFmpeg mux and the safety hooks
are fakes. No GPU, model, systemd, CORE or network is used.
"""

import asyncio
import gc
import json
import logging
import os
import time
from dataclasses import replace
from functools import partial
from types import SimpleNamespace
from uuid import UUID

import pytest

from apps.harness import generation as generation_module
from apps.harness import gpu_broker, media_prompt
from apps.harness.generation import GenerationJobs, screening
from apps.harness.service import HarnessError
from src.application.ports.media_generation import (
    GeneratedMedia,
    GenerationError,
    MediaInput,
)
from src.application.services.approvals import INTERACTIVE_TTL_SECONDS
from src.infrastructure import video_generation as module
from src.infrastructure.artifact_store import ArtifactStore
from tests.test_gpu_jobs_app import (  # noqa: F401
    OWNER,
    FakeHost,
    broker_dir,
    job_root,
    make_jobs,
    state_root_for,
    write_lock,
)
from tests.test_video_generation_backend import (  # noqa: F401
    FIRST_PNG,
    FPS,
    HEIGHT,
    MP4,
    PROMPT,
    WIDTH,
    FakeImage,
    FakeMux,
    backend_for,
    layout,
    receipt_for,
    video,
)

ENGLISH = "PRIVATE-ENGLISH a red kite"
FINAL = ("succeeded", "failed", "cancelled")


async def no_spawn(*argv, **kwargs):
    """The app never starts a video worker itself."""
    raise AssertionError("worker started by the app")


class Host(FakeHost):
    """The host broker plus its worker: at "running" it answers the request in the job dir."""

    def __init__(self, directory, root, *, receipt=None, short=0, **options):
        super().__init__(directory, **options)
        self.root, self.receipt, self.short = root, receipt, short
        self.requests, self.paused = [], []

    def write(self, state):
        if state == "running":
            job_dir = self.root / self.job["id"]
            body = json.loads((job_dir / module.JOB_REQUEST).read_text())
            self.requests.append(
                (self.job, body, (job_dir / module.JOB_FIRST_FRAME).read_bytes())
            )
            size = body["width"] * body["height"] * 3 * body["frames"] - self.short
            (job_dir / module.JOB_FRAMES).write_bytes(bytes(size))
            answer = self.receipt if self.receipt is not None else receipt_for(body)
            lines = [{"event": "progress", "phase": "decoding"}, answer]
            (job_dir / module.JOB_RECEIPT).write_text(
                "".join(json.dumps(line) + "\n" for line in lines)
            )
        super().write(state)


class Rig:
    """Everything one test needs, wired like apps/harness/main.py wires it."""

    def __init__(self, layout, broker_dir, job_root, tmp_path, **options):  # noqa: F811
        self.host = options.pop("host", None) or Host(broker_dir, job_root)
        self.gpu_jobs, self.admission, self.gpu, _, self.clock = make_jobs(
            broker_dir, job_root, host=self.host
        )
        # Card polls use the fake clock; keep each one far below a second of it.
        self.gpu_jobs.poll_seconds = 0.001
        self.job_root = job_root
        self.image = options.pop("image", FakeImage())
        self.mux = options.pop("mux", FakeMux())
        self.screened, self.reviews = [], []
        self.screen_code = self.review_code = None
        self.review_gate = None
        state = tmp_path / "store"
        state.mkdir(mode=0o700)
        self.store = ArtifactStore(state, free_reserve_bytes=0)
        prepare = options.pop("prepare", self.prepare)
        music = options.pop("music", None)
        effects = options.pop("effects", None)
        self.backend = backend_for(
            layout,
            no_spawn,
            image_backend=self.image,
            mux=self.mux,
            **options,
        )
        self.jobs = GenerationJobs(
            self.admission,
            backends={"video": self.backend},
            enabled_kinds={"image", "video"},
            store=self.store,
            prepare=screening(partial(prepare)),
            review=self.review,
            exclusive_jobs=self.gpu_jobs,
            screen=self.screen,
            music=music,
            effects=effects,
        )

    async def prepare(self, owner, request, inputs):
        """Translate like the L0 step; CORE must be up and the slot held."""
        assert self.admission.locked() and self.admission.paused() is None
        return request.model_copy(update={"prompt": ENGLISH})

    async def screen(self, request, inputs, job_id):
        assert self.admission.locked() and self.admission.paused() is None
        self.screened.append((inputs[0].content, inputs[0].media_type, job_id))
        if self.screen_code is not None:
            raise GenerationError(self.screen_code)

    async def review(self, request, result, inputs):
        # CORE answers this review, so it must be back and this job must hold the slot.
        assert self.admission.locked() and self.admission.paused() is None
        self.reviews.append((request.prompt, result.content))
        if self.review_gate is not None:
            await self.review_gate.wait()
        if self.review_code is not None:
            raise GenerationError(self.review_code)
        return result

    def start(self, request=None):
        """Start a job; return its id."""
        return UUID(self.jobs.start(OWNER, request or video())["id"])

    async def until(self, identifier, *states, seconds=20):
        """Run the loop until the job row reaches one of the states."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            row = self.jobs.get(OWNER, identifier)
            if row["state"] in states:
                return row
            await asyncio.sleep(0)
        raise AssertionError(row)

    def decide(self, row, decision="approve"):
        """Answer the card exactly as the web page does."""
        review = self.gpu_jobs.review(OWNER, row["gpu_job_id"])
        self.gpu_jobs.decide(
            OWNER,
            row["gpu_job_id"],
            decision,
            review["scope_digest"],
            review["review_nonce"],
        )

    async def run(self, request=None, *final):
        """Start, approve and finish one job."""
        identifier = self.start(request)
        self.decide(await self.until(identifier, "awaiting_approval"))
        return identifier, await self.until(identifier, *(final or FINAL))

    def stored(self):
        """Every kept video of the owner."""
        return [
            item for item in self.store.list(OWNER) if item["media_type"] == "video/mp4"
        ]

    def assert_clean(self):
        """Nothing is held, running or left on disk."""
        assert not self.admission.locked() and self.gpu.exclusive is None
        assert self.admission.paused() is None
        assert all(task.done() for task in self.gpu_jobs.tasks.values())
        assert not self.job_root.exists() or os.listdir(self.job_root) == []


@pytest.fixture
def rig(layout, broker_dir, job_root, tmp_path):  # noqa: F811
    """Build rigs and close their stores."""
    made = []

    def build(**options):
        value = Rig(layout, broker_dir, job_root, tmp_path, **options)
        made.append(value)
        return value

    yield build
    for value in made:
        value.store.close()


# -- the whole path -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_text_to_video_draws_asks_runs_reviews_and_keeps_one_clip(rig, caplog):
    caplog.set_level(logging.INFO)
    r = rig()
    r.host.stall_at = "running"
    identifier = r.start(video(seed=7))
    row = await r.until(identifier, "awaiting_approval")
    # The first frame is drawn and screened before the card, and nothing holds the slot now.
    assert [call.prompt for call in r.image.calls] == [ENGLISH]
    assert r.screened == [(r.image.content, "image/png", str(identifier))]
    assert not r.admission.locked() and r.gpu.exclusive is None
    assert "progress" not in row
    card = r.gpu_jobs.review(OWNER, row["gpu_job_id"])
    assert "tạo video" in card["artifact"] and "khoảng 13 phút" in card["artifact"]
    assert f"tối đa {module.EXCLUSIVE_SECONDS} giây" in card["artifact"]
    assert not (r.host.directory / gpu_broker.REQUEST).exists()
    r.decide(row)
    await r.until(identifier, "waiting_gpu")
    await r.until(identifier, "running")
    r.host.stall_at = None
    row = await r.until(identifier, *FINAL)
    assert row["state"] == "succeeded", row
    job, body, first_frame = r.host.requests[0]
    assert job["job_kind"] == "video"
    assert job["eta_seconds"] == module.EXCLUSIVE_SECONDS == 600
    assert (body["prompt"], body["seed"], body["frames"]) == (ENGLISH, 7, FPS + 1)
    assert first_frame == r.image.content
    assert r.reviews == [(PROMPT, MP4)]
    assert row["details"]["mode"] == "t2v" and "ai_label" not in row["details"]
    assert row["details"]["first_frame_model"] == "fixture-image"
    assert row["prompt_en"] == ENGLISH and row["mime_type"] == "video/mp4"
    _, stream = r.store.open(OWNER, UUID(row["artifact_id"]), "artifacts")
    with stream:
        assert stream.read() == MP4
    r.assert_clean()
    assert "PRIVATE" not in caplog.text


@pytest.mark.asyncio
async def test_image_to_video_uses_the_owners_picture_and_draws_nothing(rig):
    r = rig()
    upload = r.store.put(
        OWNER, FIRST_PNG, name="khung.png", kind="files", source="upload"
    )
    request = video(
        inputs=[MediaInput(artifact_id=upload["id"], role="first_frame")], consent=True
    )
    _, row = await r.run(request)
    assert row["state"] == "succeeded" and row["details"]["mode"] == "i2v"
    # The attached picture is screened by the prepare hook, not a second time.
    assert r.image.calls == [] and r.screened == []
    assert r.host.requests[0][2] == FIRST_PNG
    r.assert_clean()


@pytest.mark.asyncio
async def test_two_approved_clips_are_both_kept(rig, monkeypatch):
    """The second host job pauses CORE before the first clip is reviewed; the clip waits."""
    monkeypatch.setattr(generation_module, "RETURN_POLL_SECONDS", 0)
    r = rig()
    first, second = r.start(), r.start()
    rows = [await r.until(item, "awaiting_approval") for item in (first, second)]
    assert rows[0]["gpu_job_id"] != rows[1]["gpu_job_id"]
    for row in rows:
        r.decide(row)
    for item in (first, second):
        assert (await r.until(item, *FINAL))["state"] == "succeeded"
    assert len(r.host.requests) == 2 and len(r.stored()) == 2
    r.assert_clean()


# -- the card -----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_rejected_card_runs_and_keeps_nothing(rig):
    r = rig()
    identifier = r.start()
    r.decide(await r.until(identifier, "awaiting_approval"), "reject")
    row = await r.until(identifier, *FINAL)
    assert (row["state"], row["error"]) == ("cancelled", {"code": "approval_rejected"})
    assert r.host.requests == [] and r.stored() == []
    r.assert_clean()


@pytest.mark.asyncio
async def test_an_unanswered_card_expires(rig):
    r = rig()
    identifier = r.start()
    await r.until(identifier, "awaiting_approval")
    r.clock.now += INTERACTIVE_TTL_SECONDS + 1
    row = await r.until(identifier, *FINAL)
    assert (row["state"], row["error"]) == ("failed", {"code": "approval_expired"})
    assert r.host.requests == []
    r.assert_clean()


@pytest.mark.asyncio
async def test_chat_can_use_core_while_the_card_waits(rig):
    r = rig()
    await r.until(r.start(), "awaiting_approval")
    async with asyncio.timeout(1):
        async with r.admission:
            pass
    await r.jobs.close()


# -- cancellation at every phase ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_while_the_first_frame_is_drawn_shows_no_card(rig):
    r = rig()
    drawing = asyncio.Event()

    async def generate(request):
        drawing.set()
        await asyncio.Event().wait()

    r.image.generate = generate
    identifier = r.start()
    await drawing.wait()
    row = r.jobs.get(OWNER, identifier)
    assert row["state"] == "preparing"
    assert row["progress"] == dict(phase="first_frame", step=None, total=None)
    row = await r.jobs.cancel(OWNER, identifier)
    assert row["state"] == "cancelled" and "gpu_job_id" not in row
    assert "cancel_requested" not in row and r.gpu_jobs.rows == {}
    r.assert_clean()


@pytest.mark.asyncio
async def test_cancel_withdraws_a_waiting_card(rig):
    r = rig()
    identifier = r.start()
    row = await r.until(identifier, "awaiting_approval")
    assert (await r.jobs.cancel(OWNER, identifier))["state"] == "cancelled"
    assert r.gpu_jobs.get(OWNER, row["gpu_job_id"])["state"] == "cancelled"
    with pytest.raises(HarnessError):
        r.decide(row)
    r.assert_clean()


@pytest.mark.asyncio
async def test_cancel_drops_an_approved_job_that_waits_for_chat(rig):
    r = rig()
    identifier = r.start()
    row = await r.until(identifier, "awaiting_approval")
    await r.admission.acquire()
    r.decide(row)
    await r.until(identifier, "waiting_gpu")
    assert (await r.jobs.cancel(OWNER, identifier))["state"] == "cancelled"
    assert r.gpu_jobs.get(OWNER, row["gpu_job_id"])["state"] == "cancelled"
    r.admission.release()
    assert r.host.requests == []
    r.assert_clean()


@pytest.mark.asyncio
async def test_cancel_of_a_running_job_returns_once_core_is_back(
    rig,
    broker_dir,  # noqa: F811
    job_root,  # noqa: F811
):
    r = rig(host=Host(broker_dir, job_root, stall_at="running"))
    identifier, _ = await r.run(None, "running")
    cancel = asyncio.create_task(r.jobs.cancel(OWNER, identifier))
    await asyncio.sleep(0)
    assert r.jobs.get(OWNER, identifier)["cancel_requested"] is True
    row = await cancel
    assert row["state"] == "cancelled"
    assert r.host.written == ["pausing", "running", "resuming", "cancelled"]
    assert r.reviews == [] and r.stored() == []
    r.assert_clean()


@pytest.mark.asyncio
async def test_a_second_cancel_does_not_cut_the_wait_for_the_host_short(
    rig,
    broker_dir,  # noqa: F811
    job_root,  # noqa: F811
):
    r = rig(host=Host(broker_dir, job_root, stall_at="running"))
    identifier, _ = await r.run(None, "running")
    task = r.jobs.tasks[identifier]
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert r.host.written[-1] == "cancelled"
    r.assert_clean()


@pytest.mark.asyncio
async def test_cancel_during_the_review_keeps_nothing(rig):
    r = rig()
    r.review_gate = asyncio.Event()
    identifier, _ = await r.run(None, "reviewing")
    while not r.reviews:
        await asyncio.sleep(0)
    assert (await r.jobs.cancel(OWNER, identifier))["state"] == "cancelled"
    assert r.stored() == []
    r.assert_clean()


@pytest.mark.asyncio
async def test_cancelling_the_gpu_card_itself_cancels_the_clip(rig):
    r = rig()
    identifier = r.start()
    row = await r.until(identifier, "awaiting_approval")
    await r.gpu_jobs.cancel(OWNER, row["gpu_job_id"])
    row = await r.until(identifier, *FINAL)
    assert row["state"] == "cancelled" and "error" not in row
    r.assert_clean()


@pytest.mark.asyncio
async def test_cancelling_the_gpu_card_while_the_clip_is_packed_keeps_nothing(rig):
    r = rig()
    packing, go = asyncio.Event(), asyncio.Event()
    real = r.mux.mux

    async def mux(*args):
        packing.set()
        await go.wait()
        return await real(*args)

    r.mux.mux = mux
    identifier = r.start()
    row = await r.until(identifier, "awaiting_approval")
    r.decide(row)
    await packing.wait()
    await r.gpu_jobs.cancel(OWNER, row["gpu_job_id"])
    go.set()
    row = await r.until(identifier, *FINAL)
    assert row["state"] == "cancelled" and r.stored() == []
    r.assert_clean()


@pytest.mark.asyncio
async def test_a_cancelled_clip_leaves_memory(rig):
    def clips():
        return sum(
            type(item) is GeneratedMedia and item.mime_type == "video/mp4"
            for item in gc.get_objects()
        )

    r = rig()
    r.review_gate = asyncio.Event()
    gc.collect()
    before = clips()
    identifier, _ = await r.run(None, "reviewing")
    while not r.reviews:
        await asyncio.sleep(0)
    assert clips() == before + 1
    await r.jobs.cancel(OWNER, identifier)
    gc.collect()
    assert clips() == before


@pytest.mark.asyncio
async def test_a_restart_removes_what_a_finished_job_left(rig, broker_dir, job_root):  # noqa: F811
    r = rig(host=Host(broker_dir, job_root, stall_at="running"))
    await r.run(None, "running")
    await r.gpu_jobs.close()
    await r.jobs.close()
    make_jobs(broker_dir, job_root)
    assert len(os.listdir(job_root)) == 1  # the host still works there
    while r.host.job is not None:
        r.host.step()
    make_jobs(broker_dir, job_root)
    assert os.listdir(job_root) == []


@pytest.mark.asyncio
async def test_closing_the_app_mid_job_asks_the_host_to_stop(
    rig,
    broker_dir,  # noqa: F811
    job_root,  # noqa: F811
):
    r = rig(host=Host(broker_dir, job_root, stall_at="running"))
    identifier, _ = await r.run(None, "running")
    await r.gpu_jobs.close()
    await r.jobs.close()
    assert r.jobs.get(OWNER, identifier)["state"] == "cancelled"
    assert (broker_dir / gpu_broker.CANCEL).exists() and r.stored() == []
    assert not r.admission.locked() and r.gpu.exclusive is None


# -- failures after the approval ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("receipt", "host_code", "code"),
    [
        ({"ok": False, "code": "video_vram_insufficient"}, "worker_failed", None),
        ({"ok": False, "code": "video_memory_insufficient"}, "worker_failed", None),
        ({"ok": False, "code": "PRIVATE"}, "worker_failed", "worker_failed"),
        ({"ok": False, "code": "video_worker_failed"}, "gpu_job_timeout", "host"),
        (None, "core_resume_failed", "host"),
        (None, "gpu_job_memory_floor", "host"),
    ],
)
async def test_a_failed_host_job_keeps_nothing_and_names_the_cause(
    rig,
    broker_dir,  # noqa: F811
    job_root,  # noqa: F811
    receipt,
    host_code,
    code,
):
    host = Host(
        broker_dir,
        job_root,
        receipt=receipt,
        states=("pausing", "running", "resuming", "failed"),
        code=host_code,
    )
    r = rig(host=host)
    _, row = await r.run()
    expected = {None: (receipt or {}).get("code"), "host": host_code}.get(code, code)
    assert (row["state"], row["error"]) == ("failed", {"code": expected})
    assert r.reviews == [] and r.stored() == [] and r.mux.calls == []
    r.assert_clean()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("options", "mux", "code"),
    [
        (dict(short=1), None, "video_output_invalid"),
        (dict(receipt={"ok": True}), None, "video_output_invalid"),
        ({}, FakeMux("media_mux_failed"), "video_mux_failed"),
    ],
)
async def test_an_unusable_output_fails_both_rows(
    rig,
    broker_dir,  # noqa: F811
    job_root,  # noqa: F811
    options,
    mux,
    code,
):
    r = rig(host=Host(broker_dir, job_root, **options), mux=mux or FakeMux())
    _, row = await r.run()
    assert (row["state"], row["error"]) == ("failed", {"code": code})
    gpu_row = r.gpu_jobs.get(OWNER, row["gpu_job_id"])
    assert (gpu_row["state"], gpu_row["code"]) == ("failed", "gpu_job_failed")
    assert r.stored() == []
    r.assert_clean()


@pytest.mark.asyncio
async def test_a_refused_review_keeps_nothing(rig):
    r = rig()
    r.review_code = "media_review_refused"
    _, row = await r.run()
    assert row["error"] == {"code": "media_review_refused"} and r.stored() == []
    r.assert_clean()


@pytest.mark.asyncio
async def test_a_clip_that_never_gets_the_slot_back_is_dropped(rig, monkeypatch):
    monkeypatch.setattr(generation_module, "RETURN_SECONDS", 0.05)
    r = rig()
    collected = r.backend.finish

    async def finish(plan, job_dir, progress=None):
        result = await collected(plan, job_dir, progress)
        # A chat turn queued during the pause takes the slot first and does not end.
        r.admission.pause_gate = None
        asyncio.get_running_loop().create_task(r.admission.acquire())
        await asyncio.sleep(0)
        return result

    r.backend.finish = finish
    _, row = await r.run()
    assert row["error"] == {"code": "generation_busy"}
    assert r.reviews == [] and r.stored() == []


# -- refusals before anything is drawn ----------------------------------------------------------


async def refused(r, request=None):
    """Run a job that must be refused before the image model and the card; return its code."""
    row = await r.until(r.start(request), *FINAL)
    assert row["state"] == "failed", row
    assert r.image.calls == [] and r.gpu_jobs.rows == {} and r.host.requests == []
    r.assert_clean()
    return row["error"]["code"]


@pytest.mark.asyncio
async def test_gpu_refusals_come_before_the_first_frame(rig, tmp_path):
    r = rig()
    lease = r.gpu.acquire()
    assert await refused(r) == "gpu_exclusive_voice_resident"
    r.gpu.release(lease)
    write_lock(state_root_for(r.job_root))
    assert await refused(r) == "measurement_lock_held"
    r.gpu_jobs.directory = tmp_path / "missing"
    assert await refused(r) == "gpu_broker_unavailable"
    r.gpu_jobs.approvals = None
    assert await refused(r) == "approval_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("options", "over", "code"),
    [
        (dict(disk_probe=lambda path: 0), {}, "video_disk_insufficient"),
        (dict(mux_tools=lambda: False), {}, "video_unavailable"),
        (dict(image=None), {}, "video_first_frame_unavailable"),
        ({}, dict(width=288), "video_request_invalid"),
        ({}, dict(seconds=3), "video_request_invalid"),
        ({}, dict(width=320), "video_first_frame_unavailable"),
    ],
)
async def test_backend_refusals_come_before_the_first_frame(rig, options, over, code):
    image = options.get("image", True)
    r = rig(**{key: value for key, value in options.items() if key != "image"})
    if image is None:
        r.backend.image_backend = None
    assert await refused(r, video(**over)) == code


@pytest.mark.asyncio
async def test_disk_is_checked_where_the_host_writes_and_where_ffmpeg_works(
    rig,
    layout,  # noqa: F811
    job_root,  # noqa: F811
):
    seen = []
    r = rig(disk_probe=lambda path: seen.append(path) or 500 * 1024**3)
    await r.until(r.start(), "awaiting_approval")
    assert seen == [job_root, layout["work"]]
    await r.jobs.close()


@pytest.mark.asyncio
async def test_missing_weights_refuse_before_the_first_frame(rig, layout):  # noqa: F811
    r = rig()
    (layout["models"] / "candidates/video/fake-gguf/High/high.gguf").unlink()
    assert await refused(r) == "video_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raised", "code"),
    [
        ("media_input_refused", "media_safety_refused"),
        ("media_safety_unavailable", "media_safety_unavailable"),
    ],
)
async def test_a_refused_first_frame_shows_no_card(rig, raised, code):
    r = rig()
    r.screen_code = raised
    row = await r.until(r.start(), *FINAL)
    assert row["error"] == {"code": code}
    assert len(r.image.calls) == 1 and r.gpu_jobs.rows == {}
    r.assert_clean()


@pytest.mark.asyncio
async def test_voice_that_took_the_gpu_meanwhile_shows_no_card(rig):
    r = rig()
    draw = r.image.generate

    async def generate(request):
        r.gpu.acquire()
        return await draw(request)

    r.image.generate = generate
    row = await r.until(r.start(), *FINAL)
    assert row["error"] == {"code": "gpu_exclusive_voice_resident"}
    assert r.gpu_jobs.rows == {} and not r.admission.locked()


@pytest.mark.asyncio
async def test_a_picture_without_consent_is_refused_first(rig):
    r = rig(prepare=media_prompt.generation_prepare(None, {}))
    upload = r.store.put(OWNER, FIRST_PNG, name="a.png", kind="files", source="upload")
    request = video(inputs=[MediaInput(artifact_id=upload["id"], role="first_frame")])
    assert await refused(r, request) == "media_consent_required"


@pytest.mark.asyncio
async def test_every_prerequisite_is_needed_to_offer_video(rig):
    r = rig()
    assert r.jobs.available("video")
    for name in ("exclusive_jobs", "screen", "store", "review", "prepare"):
        kept = getattr(r.jobs, name)
        setattr(r.jobs, name, None)
        assert not r.jobs.available("video"), name
        with pytest.raises(HarnessError):
            r.jobs.start(OWNER, video())
        setattr(r.jobs, name, kept)
    r.jobs.prepare = lambda owner, request, inputs: None
    assert not r.jobs.available("video")


# -- the job directory contract -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"", None),
        (b'{"event":"progress","phase":"loading"}\n', None),
        (b'{"ok":false,"code":"video_worker_failed"}', "video_worker_failed"),
        (b'{"ok":false,"code":"/home/PRIVATE"}\n', None),
        (b'{"ok":false,"code":["video_worker_failed"]}\n', None),
        (b"not json\n", None),
        (b"x" * (module.STDOUT_BYTES + 1), None),
    ],
)
def test_failure_codes_are_finite(tmp_path, raw, expected):
    (tmp_path / module.JOB_RECEIPT).write_bytes(raw)
    assert module.WanVideoBackend.failure_code(tmp_path) == expected


def test_a_missing_or_linked_receipt_has_no_code(tmp_path):
    assert module.WanVideoBackend.failure_code(tmp_path) is None
    (tmp_path / "real").write_bytes(b'{"ok":false,"code":"video_worker_failed"}')
    (tmp_path / module.JOB_RECEIPT).symlink_to(tmp_path / "real")
    assert module.WanVideoBackend.failure_code(tmp_path) is None


@pytest.mark.parametrize(
    "raw",
    [
        b'{"ok":true}\n{"ok":true}\n',
        b'{"ok":true}\n{"event":"progress","phase":"loading"}\n',
        b'{"ok":true,"x":"' + b"y" * module.LINE_BYTES + b'"}\n',
    ],
)
def test_malformed_receipts_are_refused(tmp_path, raw):
    path = tmp_path / module.JOB_RECEIPT
    path.write_bytes(raw)
    with pytest.raises(GenerationError) as error:
        module.read_receipt(path)
    assert error.value.code == "video_output_invalid"


# -- /status and the composed app ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_status_describes_video_only_while_its_flag_is_on(rig, broker_dir):  # noqa: F811
    from apps.harness.routes import video_capability

    r = rig()
    app = SimpleNamespace(
        state=SimpleNamespace(
            video_readiness=module.VideoReadiness(False, "video_weights_missing")
        )
    )
    assert video_capability(app, r.jobs) == dict(
        available=True,
        reason="configured",
        sizes=[[WIDTH, HEIGHT], [320, 256]],
        seconds=2,
        fps=FPS,
        consent_required=True,
        minutes=13,
    )

    def reason():
        block = video_capability(app, r.jobs)
        assert block["available"] is False
        return block["reason"]

    os.rmdir(broker_dir)
    assert reason() == "gpu_broker_unavailable"
    r.gpu_jobs.approvals = None
    assert reason() == "approval_unavailable"
    r.jobs.prepare = None
    assert reason() == "generation_capability_unavailable"
    r.jobs.exclusive_jobs = None
    assert reason() == "generation_capability_unavailable"
    r.jobs.backends = {}
    assert reason() == "video_weights_missing"
    assert video_capability(app, r.jobs)["sizes"] == []
    r.jobs.enabled = frozenset({"image"})
    assert video_capability(app, r.jobs) == {}


@pytest.mark.asyncio
async def test_the_app_wires_video_to_the_exclusive_jobs(
    tmp_path,
    monkeypatch,
    auth_settings,
    layout,  # noqa: F811
    private_home,
):
    from apps.harness import main
    from test_harness_voice_composition import UI, build, client, pair

    (tmp_path / "runtime" / gpu_broker.DIRECTORY_NAME).mkdir(mode=0o700)
    monkeypatch.setenv("ASSISTANT_VIDEO_GENERATION_ENABLED", "1")
    monkeypatch.delenv("ASSISTANT_VOICE_ENABLED", raising=False)
    options = {}

    def create(**given):
        options.update(given)
        return backend_for(layout, no_spawn), module.VideoReadiness(True, "configured")

    monkeypatch.setattr(main, "create_video_backend", create)
    app, _, _ = build(tmp_path, monkeypatch, voice=False)
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        jobs = app.state.generation_jobs
        assert "gpu_coordinator" not in options and "exclusive_broker" not in options
        assert jobs.exclusive_jobs is app.state.gpu_jobs is not None
        assert jobs.screen is not None and jobs.review is not None
        block = (await http.get("/api/v1/harness/status", headers=UI)).json()["video"]
        assert block["minutes"] == 13 and block["fps"] == FPS
        # This CORE cannot answer the prompt screen, so no clip is ever admitted.
        assert block["reason"] == "generation_capability_unavailable"
        assert not jobs.available("video")


@pytest.mark.asyncio
@pytest.mark.parametrize("on", [True, False])
async def test_faces_and_sounds_are_looked_for_only_with_the_clips(
    tmp_path,
    monkeypatch,
    auth_settings,
    layout,  # noqa: F811
    private_home,
    on,
):
    """Music alone wants the GPU jobs, but never reads the files of the clip workers."""
    from apps.harness import main
    from test_harness_voice_composition import build

    monkeypatch.setenv("ASSISTANT_MUSIC_GENERATION_ENABLED", "1")
    if on:
        monkeypatch.setenv("ASSISTANT_VIDEO_GENERATION_ENABLED", "1")
        ready = module.VideoReadiness(True, "configured")
        monkeypatch.setattr(
            main,
            "create_video_backend",
            lambda **_: (backend_for(layout, no_spawn), ready),
        )
    asked = []
    for name in ("create_talking_film", "create_effects_backend"):
        monkeypatch.setattr(
            main, name, lambda name=name, **_: asked.append(name) or (None, None)
        )
    app, _, _ = build(tmp_path, monkeypatch, voice=False)
    async with app.router.lifespan_context(app):
        assert app.state.gpu_jobs is not None
        assert ("video" in app.state.generation_jobs.enabled) is on
    assert sorted(asked) == ["create_effects_backend", "create_talking_film"] * on


# -- background music ---------------------------------------------------------------------------


class Music:
    """Stand in for ClipMusic: one answer, or none; keeps what it was asked."""

    def __init__(self, content=b"RIFF music", ready=True):
        self.content, self.up, self.asked = content, ready, []

    def ready(self):
        return self.up

    async def __call__(self, scene, kind, seconds):
        self.asked.append((scene, kind, seconds))
        return self.content


@pytest.mark.asyncio
async def test_music_is_made_before_the_card_and_mixed_into_the_clip(rig, caplog):
    caplog.set_level(logging.INFO)
    music = Music()
    r = rig(music=music)
    _, row = await r.run(video(music="PRIVATE piano"))
    assert row["state"] == "succeeded", row
    frames = r.host.requests[0][1]["frames"]
    # The owner's words and the exact length; the video model never hears of the music.
    assert music.asked == [(PROMPT, "PRIVATE piano", frames / FPS)]
    assert "piano" not in json.dumps(r.host.requests[0][1])
    call = r.mux.calls[0]
    assert call["music"] == b"RIFF music" and call["audio"] is None
    assert call["spec"].music and not call["spec"].audio
    assert row["music"] == "ready" and row["options"]["music"] is True
    assert "PRIVATE piano" not in caplog.text + json.dumps(row, default=str)
    r.assert_clean()


@pytest.mark.asyncio
async def test_a_clip_whose_music_fails_goes_on_and_says_so_on_the_card(rig):
    r = rig(music=Music(None))
    identifier = r.start(video(music=""))
    row = await r.until(identifier, "awaiting_approval", *FINAL)
    assert (row["state"], row["music"]) == ("awaiting_approval", "failed")
    card = r.gpu_jobs.rows[row["gpu_job_id"]]["artifact"].decode()
    assert card.endswith("Video này sẽ không có nhạc nền, vì chưa làm được nhạc.")
    r.decide(row)
    row = await r.until(identifier, *FINAL)
    assert row["state"] == "succeeded" and "music" not in r.mux.calls[0]
    assert not r.mux.calls[0]["spec"].music


@pytest.mark.parametrize("music", [None, Music(ready=False)])
@pytest.mark.asyncio
async def test_music_is_refused_at_once_without_the_song_backend(rig, music):
    r = rig(music=music)
    with pytest.raises(HarnessError) as caught:
        r.start(video(music=""))
    assert caught.value.code == "clip_music_unavailable" and r.jobs.jobs == {}
    # A clip without music does not need it, and its row says nothing of music.
    _, row = await r.run(video())
    assert row["state"] == "succeeded"
    assert "music" not in row and "music" not in row["options"]


# -- background sounds (ADR-241) ----------------------------------------------------------------


class Sounds(Music):
    """Stand in for ClipEffects: words before the card, sounds for the finished clip."""

    async def words(self, scene, kind, spoken):
        assert spoken is False
        self.asked.append((scene, kind))
        return "words"

    async def __call__(self, media, shots, fps, words, beside, place_only):
        self.asked.append((media.content, shots, fps, words, beside, place_only))
        self.paused = self.admission.paused(), self.admission.locked()
        return self.content and replace(media, content=self.content)


@pytest.mark.parametrize("tune, beside", [(None, "alone"), (Music(), "music")])
@pytest.mark.asyncio
async def test_sounds_are_made_for_the_finished_clip_before_its_review(
    rig, caplog, tune, beside
):
    caplog.set_level(logging.INFO)
    sounds = Sounds(MP4 + b"sounds")
    r = rig(music=tune, effects=sounds)
    sounds.admission = r.admission
    identifier = r.start(
        video(effects="PRIVATE waves", music=None if tune is None else "")
    )
    waiting = await r.until(identifier, "awaiting_approval", *FINAL)
    assert waiting["state"] == "awaiting_approval" and "effects" not in waiting
    assert sounds.asked == [(PROMPT, "PRIVATE waves")]
    r.decide(waiting)
    row = await r.until(identifier, *FINAL)
    assert row["state"] == "succeeded", row
    frames = r.host.requests[0][1]["frames"]
    assert sounds.asked[1][1:] == ([frames], FPS, "words", beside, False)
    # CORE is back, and the slot is held: another GPU job waits instead of failing.
    assert sounds.paused == (None, True)
    # The song is in the clip already; the review and the store get the clip with its sounds.
    assert r.mux.calls[0]["spec"].music is (tune is not None)
    assert r.reviews == [(PROMPT, MP4 + b"sounds")]
    assert row["effects"] == "ready" and row["options"]["effects"] is True
    assert "PRIVATE waves" not in caplog.text + json.dumps(row, default=str)
    r.assert_clean()


@pytest.mark.asyncio
async def test_a_clip_whose_sounds_fail_is_kept_as_it_is(rig):
    sounds = Sounds(None)
    r = rig(effects=sounds)
    sounds.admission = r.admission
    _, row = await r.run(video(effects=""))
    assert (row["state"], row["effects"]) == ("succeeded", "failed")
    assert r.reviews == [(PROMPT, sounds.asked[1][0])] == [(PROMPT, MP4)]


@pytest.mark.parametrize("effects", [None, Sounds(ready=False)])
@pytest.mark.asyncio
async def test_sounds_are_refused_at_once_without_their_model(rig, effects):
    r = rig(effects=effects)
    with pytest.raises(HarnessError) as caught:
        r.start(video(effects=""))
    assert caught.value.code == "clip_effects_unavailable" and r.jobs.jobs == {}
