"""A wait for room in the memory of CORE is no work: no clock counts it, and it ends (ADR-258)."""

import ast
import asyncio
import contextlib
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from apps.api.services import vision_ocr
from apps.harness import (
    attachments,
    clip_effects,
    clip_music,
    core_pool,
    document_tools,
    file_pictures,
    gpu_jobs,
    knowledge,
    media_review,
    memory_jobs,
    picture_look,
    routes,
)
from apps.harness.core_pool import CoreTransport, moving, stopped_clocks, working
from apps.harness.inference import ProductInference, stream_limits
from apps.harness.memory_jobs import MemoryJobs
from apps.harness.picture_description import DescriptionTime
from apps.harness.service import (
    AdmissionPreempted,
    CorePausedError,
    HarnessError,
    PreemptibleAdmission,
)
from src.application.services.media_safety import MediaSafetyError
from tests.test_core_pool import Core, call, until
from tests.test_plan_formula_retry import GOOD, plan_with
from tests.test_plan_truncated_retry import Sequence
from tests.test_product_inference import delta, sse, streaming_backend

pytestmark = pytest.mark.asyncio
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def quick(monkeypatch):
    """No margin and a small "small", so that the numbers of a test are the whole story."""
    monkeypatch.setattr(core_pool, "CLOSED_SECONDS", 0.02)
    monkeypatch.setattr(core_pool, "SPARE_TOKENS", 0)
    monkeypatch.setattr(core_pool, "SMALL_TOKENS", 100)


@contextlib.asynccontextmanager
async def busy(core, pool, tokens=900):
    """Another person's answer has most of the memory until the block sets the gate."""
    core.gate = asyncio.Event()
    other = asyncio.create_task(call(pool, tokens - 1, 1))
    await until(lambda: pool.free() == pool.pool - tokens)
    try:
        yield core.gate
    finally:
        core.gate.set()
        await other


# --- the clocks ------------------------------------------------------------------------------


async def test_a_clock_around_a_call_counts_its_work_and_not_its_wait(quick):
    core = Core()
    pool = CoreTransport(4, 1000, core)
    async with busy(core, pool) as gate:
        asyncio.get_running_loop().call_later(0.2, gate.set)
        async with working(0.1):
            assert (await call(pool, 200, 100)).status_code == 200
    # The same clock still ends work that takes too long, after a wait too.
    async with busy(core, pool) as gate:
        asyncio.get_running_loop().call_later(0.1, gate.set)
        with pytest.raises(TimeoutError):
            async with working(0.05):
                await call(pool, 200, 100)
                await asyncio.sleep(5)


async def test_one_of_two_waits_that_ends_does_not_start_the_clock_of_both():
    async def wait(seconds):
        """Wait as a call without room does."""
        with stopped_clocks():
            await asyncio.sleep(seconds)

    call = SimpleNamespace(ends=10.0)
    async with asyncio.timeout(0.05) as bound:
        with moving(bound, call):
            await asyncio.gather(wait(0.02), wait(0.2))
            left = bound.when() - asyncio.get_running_loop().time()
            assert 0 < left <= 0.05
    # Both waited at the same time, so it counts once.
    assert 10.19 <= call.ends < 10.3


async def test_waits_put_a_clock_off_for_a_limited_time_only(monkeypatch):
    monkeypatch.setattr(core_pool, "PUT_OFF_SECONDS", 0.1)
    now = asyncio.get_running_loop().time
    started = now()
    with pytest.raises(TimeoutError):
        async with working(0.05):
            for _ in range(3):
                with stopped_clocks():
                    await asyncio.sleep(0.06)
    assert 0.14 <= now() - started < 0.3
    with pytest.raises(TimeoutError):
        async with working(0.05):
            with stopped_clocks():
                await asyncio.sleep(5)


async def test_a_task_that_outlives_its_clock_waits_as_any_other():
    async def later():
        """What a turn leaves running, for example the job of a clip."""
        with stopped_clocks():
            await asyncio.sleep(0.03)
        with stopped_clocks():
            return "done"

    async with working(0.5):
        task = asyncio.create_task(later())
        await asyncio.sleep(0.01)
    assert await task == "done"


# --- room for a call inside a clock of others ------------------------------------------------


async def test_room_is_kept_for_the_call_it_was_asked_for(quick):
    """Otherwise the next in the line has it before the caller has written its request."""
    core = Core()
    pool = CoreTransport(4, 1000, core)
    order = []

    async def reading():
        """Ask for room, then do what comes before the call."""
        assert await pool.room(300)
        await asyncio.sleep(0.03)
        order.append("reading")
        await call(pool, 200, 100)

    async def whole():
        """A call that needs everything, right behind."""
        await call(pool, 500, 500)
        order.append("whole")

    async with busy(core, pool) as gate:
        first = asyncio.create_task(reading())
        await until(lambda: len(pool._line) == 1)
        second = asyncio.create_task(whole())
        await until(lambda: len(pool._line) == 2)
        gate.set()
        await asyncio.gather(first, second)
    assert order == ["reading", "whole"] and pool.free() == 1000


async def test_a_call_larger_than_what_was_kept_stands_in_line_without_it(quick):
    core = Core()
    pool = CoreTransport(4, 1000, core)
    async with busy(core, pool, 600) as gate:
        assert await pool.room(200) and pool.free() == 200
        large = asyncio.create_task(call(pool, 300, 300))
        await until(lambda: pool._line)
        # What was kept is free again: nothing waits for itself.
        assert pool.free() == 400
        gate.set()
        assert (await large).status_code == 200
    assert pool.free() == 1000


class Page:
    """CORE as the page reader sees it, behind the shared memory."""

    def __init__(self):
        self.core = Core(pool=core_pool.POOL_TOKENS)
        self.pool = CoreTransport(4, core_pool.POOL_TOKENS, self)
        self.read = 0

    async def handle_async_request(self, request):
        """Name the model, count 4,000 tokens for a picture, transcribe a page."""
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen3.5-9b-core"}]})
        body = json.loads(request.content)
        if "prompt" in body:
            return await self.core.handle_async_request(request)
        if request.url.path == core_pool.COUNT:
            return httpx.Response(200, json={"input_tokens": 4000})
        self.read += 1
        page = {"text": "Một trang chữ " * 40, "tables": [], "uncertain_regions": []}
        message = {"content": json.dumps(page)}
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": message}]}
        )


@pytest.fixture
def page(monkeypatch):
    """A service whose CORE is shared with the long answer of somebody else."""
    monkeypatch.setattr(core_pool, "SPARE_TOKENS", 0)
    monkeypatch.setattr(vision_ocr, "VISION_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(attachments, "is_picture", lambda vision: False)
    made = Page()
    made.service = SimpleNamespace(
        inference=SimpleNamespace(transport=made.pool),
        profile="core",
        admission=PreemptibleAdmission(4),
    )
    made.service.admission.join(made.pool)
    return made


RASTER = {"image_base64": "aW1hZ2U="}


async def test_a_photo_waits_for_the_long_answer_of_somebody_else(page):
    async with busy(page.core, page.pool, 22916) as gate:
        asyncio.get_running_loop().call_later(0.3, gate.set)
        result = await attachments.read_with_vision(
            page.service, RASTER, DescriptionTime(), "owner"
        )
    assert result["text"].startswith("Một trang chữ") and page.read == 1


async def test_a_photo_without_room_says_busy_so_that_the_page_asks_again(
    page, monkeypatch
):
    monkeypatch.setattr(core_pool, "WAIT_SECONDS", 0.05)
    async with busy(page.core, page.pool, 22916):
        with pytest.raises(HarnessError) as raised:
            await attachments.read_with_vision(
                page.service, RASTER, DescriptionTime(), "owner"
            )
        assert (raised.value.code, raised.value.status) == ("inference_busy", 503)
        # A page read in the background is simply read later.
        with pytest.raises(AdmissionPreempted):
            async with page.service.admission.background():
                await attachments.read_page(page.service, RASTER, DescriptionTime())
    assert not page.read and not page.service.admission.taken


class Look:
    """The image adapter: its call goes through the pool, inside its own short clock."""

    def __init__(self, pool, answer="SAFE"):
        self.transport, self.answer, self.calls = pool, answer, 0

    async def complete_image(self, *, image, question):
        """Answer when there is room."""
        self.calls += 1
        async with asyncio.timeout(0.1):
            await call(self.transport, 200 - 1, 1)
        answer = json.dumps({"answer": self.answer, "uncertainties": []})
        return SimpleNamespace(content=answer)


async def test_the_review_of_an_edited_picture_waits_for_room(quick, monkeypatch):
    monkeypatch.setattr(media_review, "VISION_SECONDS", 0.1)
    monkeypatch.setattr(media_review, "SMALL_TOKENS", 200)
    core = Core()
    pool = CoreTransport(4, 1000, core)
    adapter = Look(pool)
    review = media_review.CoreVisionReviewer(adapter)
    async with busy(core, pool) as gate:
        asyncio.get_running_loop().call_later(0.3, gate.set)
        assert await review(b"png", 320, 240, "image_edit") is None
    assert adapter.calls == 1
    # Without room it refuses, and a clip gives up when its own wait is over.
    monkeypatch.setattr(media_review, "WAIT_SECONDS", 0.05)
    monkeypatch.setattr(media_review, "VISION_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(media_review, "VISION_RETRY_SECONDS", 0)
    async with busy(core, pool):
        for kind in ("image_edit", "video"):
            with pytest.raises(MediaSafetyError) as raised:
                async with asyncio.timeout(2):
                    await review(b"png", 320, 240, kind)
            assert raised.value.code == "media_review_unavailable"
    assert adapter.calls == 1


async def test_the_input_review_has_time_for_the_wait_too():
    bound = media_review.INPUT_REVIEW_SECONDS
    assert bound == media_review.VISION_SECONDS + core_pool.WAIT_SECONDS


async def test_a_second_look_waits_for_room(quick, monkeypatch):
    monkeypatch.setattr(picture_look, "LOOK_SECONDS", 0.1)
    monkeypatch.setattr(core_pool, "PICTURE_TOKENS", 200)
    core = Core()
    pool = CoreTransport(4, 1000, core)
    adapter = Look(pool, "Mắt mèo màu vàng.")
    monkeypatch.setattr(picture_look, "CoreVisionChatAdapter", lambda **_: adapter)

    async def prepared(*_):
        """The kept picture as the sandbox gives it."""
        return {"image_base64": "aW1hZ2U=", "width": 320, "height": 240}

    monkeypatch.setattr(picture_look, "file_io", prepared)
    items = [
        routes.ChatAttachment(name=f"{n}.jpg", content="Mèo", file_id=uuid4())
        for n in range(2)
    ]
    async with busy(core, pool) as gate:
        asyncio.get_running_loop().call_later(0.3, gate.set)
        seen = await picture_look.looked_at(
            None, "owner", items, (0, 1), "Màu gì?", "core", 10**6, transport=pool
        )
    # The wait before the first picture takes nothing from the second.
    assert all("Thấy: Mắt mèo màu vàng." in item.content for item in seen)


# --- the clocks around closed questions ------------------------------------------------------


class Waiting:
    """An inference whose calls wait for room much longer than their clock runs."""

    transport = None

    def __init__(self, *answers):
        self.answers, self.options = list(answers), []

    async def plan(self, messages, **options):
        """Wait, then give the next answer."""
        self.options.append(options)
        with stopped_clocks():
            await asyncio.sleep(0.15)
        return json.dumps(self.answers.pop(0), ensure_ascii=False), {}


async def test_the_question_whether_to_look_again_waits_for_room(monkeypatch):
    monkeypatch.setattr(picture_look, "DECISION_SECONDS", 0.05)
    item = routes.ChatAttachment(name="meo.jpg", content="Mèo", file_id=uuid4())
    inference = Waiting(
        dict(kind="picture_question", pictures=[1], question="Màu gì?", stated="")
    )
    found = await picture_look.pictures_to_look_at(inference, [item], [], "Màu gì?")
    assert found == ((0,), "Màu gì?")
    # It books no more of the memory than its answer can need.
    assert inference.options[0]["max_output_tokens"] == 1024


async def test_the_words_for_the_sound_of_a_clip_wait_for_room(monkeypatch):
    monkeypatch.setattr(clip_music, "STYLE_SECONDS", 0.05)
    monkeypatch.setattr(clip_effects, "WORDS_SECONDS", 0.05)
    music = clip_music.ClipMusic(Waiting({"style": "slow piano, 60 BPM"}), None)
    assert (await music.style("Biển", "")).startswith("slow piano")
    words = dict(
        sounds="waves on sand", background="wind", avoid="", voices=False, music=False
    )
    effects = clip_effects.ClipEffects(Waiting({**words, "flowing": True}), None, 1)
    assert (await effects.words("Biển", "")).sounds.startswith("waves on sand")


async def test_the_plan_of_a_file_waits_for_room(monkeypatch):
    class Slow(Sequence):
        """The planner of the retry tests, behind a wait."""

        async def plan(self, messages, **options):
            """Wait, then plan."""
            with stopped_clocks():
                await asyncio.sleep(0.4)
            return await super().plan(messages, **options)

    monkeypatch.setattr(document_tools, "PLAN_SECONDS", 0.3)
    planner = Slow(GOOD)
    decoded, _ = await plan_with(planner)
    assert decoded["sheets"] and len(planner.calls) == 1


async def test_what_a_finished_file_made_up_is_looked_for_after_a_wait(monkeypatch):
    monkeypatch.setattr(document_tools, "DETAIL_SECONDS", 0.05)
    seen = []

    class Asked(Waiting):
        """Say that something was asked and answered."""

        async def plan(self, messages, **options):
            """Wait, then answer."""
            await super().plan(messages, **options)
            seen.append(len(seen))
            raise ValueError("enough")

    call = SimpleNamespace(identifier="1", owner_text="Viết thông báo", ends=None)
    inference = Asked({}, {})
    monkeypatch.setattr(document_tools, "planner", lambda tools: inference)
    tools = SimpleNamespace(clock=datetime.now)
    lines = ["Quán đã phục vụ 1200 khách trong tháng 5."]
    await document_tools.made_up_details(tools, call, "Viết thông báo", lines, ())
    await document_tools.made_up_claims(tools, call, "Viết thông báo", lines, [])
    assert seen == [0, 1]


def around_plans(path):
    """The names of what bounds each ``plan`` call of a module from inside its function."""

    class Bounds(ast.NodeVisitor):
        """Walk with the ``async with`` blocks around."""

        def __init__(self):
            self.around, self.found = [], []

        def visit_AsyncWith(self, node):
            """Keep the names of the managers while inside."""
            names = [
                ast.unparse(item.context_expr).split("(")[0] for item in node.items
            ]
            self.around.append(names)
            self.generic_visit(node)
            self.around.pop()

        def visit_Call(self, node):
            """Note a question to CORE."""
            if isinstance(node.func, ast.Attribute) and node.func.attr == "plan":
                self.found.append([name for names in self.around for name in names])
            self.generic_visit(node)

    walk = Bounds()
    walk.visit(ast.parse(path.read_text(encoding="utf-8")))
    return walk.found


@pytest.mark.parametrize(
    "module",
    [
        "chat_records",
        "clip_effects",
        "clip_music",
        "document_tools",
        "file_pictures",
        "knowledge",
        "memory_jobs",
        "picture_look",
    ],
)
async def test_no_question_of_these_modules_stands_in_a_clock_that_counts_waits(module):
    path = ROOT / "apps" / "harness" / f"{module}.py"
    text = path.read_text(encoding="utf-8")
    found = around_plans(path)
    assert found and "working(" in text
    assert not [names for names in found if "asyncio.timeout" in names]


async def test_a_picture_choice_and_a_need_for_facts_wait_for_room(monkeypatch):
    inference = Waiting(
        {"pictures": [{"part": "2", "description": "A quiet beach at dawn, wide view"}]}
    )
    inference.answers[0]["pictures"][0]["style"] = next(iter(file_pictures.STYLES))
    state = SimpleNamespace(product_harness=SimpleNamespace(inference=inference))
    tools = SimpleNamespace(app=SimpleNamespace(state=state), clock=lambda: None)
    chosen = await file_pictures.choose(
        tools, {"title": "Biển"}, {1: "Bãi biển"}, 1, seconds=0.05
    )
    assert [number for number, _ in chosen] == [1]
    monkeypatch.setattr(knowledge, "NEED_SECONDS", 0.05)
    monkeypatch.setattr(knowledge, "internet_on", lambda app: True)
    asked = Waiting(dict(needed=True, articles=["Kim Lân"], queries=[], subject=""))
    state.web_search_service, reached = object(), []

    async def articles(*arguments):
        """The need was answered in time."""
        reached.append(arguments[2])

    async def searched(*arguments):
        """Nothing more is looked for."""

    monkeypatch.setattr(knowledge, "articles", articles)
    monkeypatch.setattr(knowledge, "searched", searched)
    call = SimpleNamespace(
        identifier="1", argument="Viết về Kim Lân", messages=(), ends=None
    )
    await knowledge.gathered(tools, "owner", call, asked, None)
    assert reached == [["Kim Lân"]]


# --- the stream of an answer -----------------------------------------------------------------


async def test_the_clocks_of_a_stream_do_not_count_the_wait_for_room(
    quick, monkeypatch
):
    core = Core()
    text = sse(delta("hello"), delta(finish="stop"))
    backend = streaming_backend(text)

    class Shared(httpx.AsyncBaseTransport):
        """The memory of ``core`` around the made backend of the stream tests."""

        async def handle_async_request(self, request):
            """Count and answer both kinds of calls."""
            if b'"prompt"' in request.content and request.url.path.startswith("/v1/ch"):
                return await core.handle_async_request(request)
            if request.url.path == core_pool.COUNT:
                return httpx.Response(200, json={"input_tokens": 100})
            return await backend.handle_async_request(request)

    pool = CoreTransport(4, 1000, Shared())
    monkeypatch.setattr(
        "apps.harness.inference.stream_limits",
        lambda plan, product: (stream_limits(plan, product)[0], 0.1),
    )
    messages = [{"role": "user", "content": "Hi"}]

    async def answered(**options):
        """Read one whole stream."""
        stream = ProductInference(transport=pool).stream(
            messages, max_tokens=512, **options
        )
        return [chunk async for chunk in stream]

    async with busy(core, pool) as gate:
        asyncio.get_running_loop().call_later(0.4, gate.set)
        assert (await answered())[-1] == b"data: [DONE]\n\n"
    # A deadline that the caller gave is the caller's: it bounds the whole request.
    async with busy(core, pool):
        ends = asyncio.get_running_loop().time() + 0.3
        with pytest.raises(Exception, match="stream_timeout"):
            await answered(deadline=ends)


# --- background work and the line of people --------------------------------------------------


async def test_background_work_stays_out_while_a_person_waits_for_room(quick):
    core = Core(pool=30000)
    pool = CoreTransport(4, 30000, core)
    admission = PreemptibleAdmission(4)
    admission.join(pool)
    await admission.acquire("a")
    async with busy(core, pool, 15000) as gate:
        assert admission.spare() == 1
        person = asyncio.create_task(call(pool, 20000 - 1, 1))
        await until(lambda: pool.people_wait)
        # 15,000 tokens are free, but the call of the work would stand behind the person.
        assert pool.free() == 15000 and admission.spare() == 0
        turn = asyncio.create_task(admission.wait_turn("memory"))
        await asyncio.sleep(0.02)
        assert not turn.done()
        gate.set()
        await asyncio.gather(person, turn)
    assert not pool.people_wait


async def test_a_told_fact_outlives_a_wait_for_room(quick, monkeypatch):
    """The wait is no time of the job, and a job whose room never came is done later."""
    core = Core()
    pool = CoreTransport(4, 1000, core)
    monkeypatch.setattr("apps.harness.service.PAGE_TOKENS", 0)
    service = SimpleNamespace(admission=PreemptibleAdmission(4), profile="core")
    service.admission.join(pool)
    jobs = MemoryJobs(service, SimpleNamespace(), quiet_seconds=0, call_seconds=0.1)
    jobs._loop = asyncio.get_running_loop()
    done = []

    async def extract(job):
        """Two questions, as the real extraction asks them."""
        job.tries += 1
        for _ in range(2):
            await call(pool, 200 - 1, 1, behind=core_pool.BEHIND.get())
        done.append(job)
        return "saved", None, (1, 0, 0, 0)

    monkeypatch.setattr(jobs, "_extract", extract)
    turn = SimpleNamespace(owner="o", conversation_id=None, turn_id=None)
    job = memory_jobs._Job(turn)
    async with busy(core, pool) as gate:
        asyncio.get_running_loop().call_later(0.3, gate.set)
        await jobs._extract_job("o", job)
    assert done == [job]
    monkeypatch.setattr(core_pool, "WAIT_SECONDS", 0.03)
    later = memory_jobs._Job(turn)
    async with busy(core, pool):
        await jobs._extract_job("o", later)
    assert list(jobs._jobs["o"]) == [later] and done == [job]
    assert not service.admission.taken


# --- a clip that waits for all places ---------------------------------------------------------


async def test_a_message_behind_a_clip_hears_of_the_pause_at_once():
    admission, state = PreemptibleAdmission(4), [None]
    admission.pause_gate = lambda: state[0]
    await admission.acquire("a")
    clip = asyncio.create_task(admission.acquire(whole=True))
    await asyncio.sleep(0)

    async def message():
        """A chat that waits its whole time."""
        async for _ in admission.queue(5, 0.02, "b"):
            pass

    waiting = asyncio.create_task(message())
    await asyncio.sleep(0.01)
    admission.release("a")
    await clip
    state[0] = SimpleNamespace(retry_after=9)
    with pytest.raises(CorePausedError):
        async with asyncio.timeout(1):
            await waiting
    admission.release(whole=True)
    assert not admission.waited_for and not admission.in_use()


async def test_a_gpu_job_gives_up_before_the_chats_behind_it_do():
    assert gpu_jobs.ADMISSION_SECONDS < routes.ADMISSION_SECONDS
