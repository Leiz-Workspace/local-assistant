"""Two turns at once share the card and the helpers that serve one user at a time (ADR-258)."""

import asyncio
import contextlib
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.api.services.web_search import WebSearchService
from apps.harness import chat_tools, gpu_turn, image_tool, search_pages
from apps.harness.chat_tools import ChatTools, ToolCall
from apps.harness.core_pool import CLOCKS, TURN
from src.application.ports.media_generation import GeneratedMedia, GenerationError
from src.application.services.web_fetch_policy import WebFetchError
from src.infrastructure.image_generation import PNG_SIGNATURE

pytestmark = pytest.mark.asyncio


class OneAtATime:
    """A helper that refuses a second user as the real ones do."""

    def __init__(self, error, seconds=0.05):
        """Keep the refusal and how long one use takes."""
        self.error, self.seconds, self.busy, self.done = error, seconds, False, 0

    @contextlib.asynccontextmanager
    async def use(self):
        """Work for a while."""
        if self.busy:
            raise self.error
        self.busy = True
        try:
            await asyncio.sleep(self.seconds)
            yield
            self.done += 1
        finally:
            self.busy = False


class Pages(OneAtATime):
    """The web page reader."""

    async def fetch(self, url):
        """Read one page."""
        async with self.use():
            return SimpleNamespace(
                requested_url=url,
                final_url=url,
                title="Trang",
                media_type="text/html",
                redirects=(),
                text=f"Nội dung của {url}",
                text_sha256="0" * 64,
            )

    async def shutdown(self):
        """Say that it was closed."""
        self.closed = True


class Backend(OneAtATime):
    """The picture backend, which keeps the prompts it drew."""

    async def generate(self, request):
        """Draw one picture."""
        async with self.use():
            return GeneratedMedia(
                content=PNG_SIGNATURE + b"0" * 32,
                mime_type="image/png",
                model_id="made",
                model_revision="1",
                details={},
            )


def tools_with(**state):
    """ChatTools over a small app state."""

    async def prepare_text(text, **_):
        """The prompt as it is."""
        return SimpleNamespace(prompt=text)

    async def review_image(media):
        """Nothing is wrong with a made picture."""
        return media

    app = SimpleNamespace(
        state=SimpleNamespace(
            media_prompt=SimpleNamespace(prepare_text=prepare_text),
            media_review=SimpleNamespace(review_image=review_image),
            **state,
        )
    )
    return ChatTools(app, fetcher=Pages(WebFetchError("web_fetch_busy")))


async def test_two_turns_that_open_pages_both_get_theirs(monkeypatch):
    monkeypatch.setitem(
        chat_tools.TOOLS, "fetch", chat_tools.ToolSpec("fetch", "R", 0.09, True)
    )
    tools = tools_with()
    running = [
        asyncio.create_task(
            tools.run(
                uuid4(), ToolCall("fetch", f"https://example.org/{n}"), run_id=uuid4()
            )
        )
        for n in range(3)
    ]
    await asyncio.sleep(0.01)
    assert tools.running == {"fetch": 3} and tools.current == "fetch"
    outcomes = [await task for task in running]
    # The third waited longer than the tool itself may take.
    assert [outcome.state for outcome in outcomes] == ["done"] * 3
    assert [f"/{n}".encode() in x.evidence for n, x in enumerate(outcomes)] == [
        True
    ] * 3
    assert not tools.running and tools.current is None
    await tools.close()
    assert tools.fetcher.closed


async def test_a_helper_that_stays_taken_answers_with_its_own_code(monkeypatch):
    monkeypatch.setattr(gpu_turn, "HELPER_WAIT_SECONDS", 0.02)
    tools = tools_with()
    tools.fetcher.helper.seconds = 0.3
    first = asyncio.create_task(tools.fetcher.fetch("https://example.org/1"))
    await asyncio.sleep(0)
    call = ToolCall("fetch", "https://example.org/2")
    outcome = await tools.run(uuid4(), call, run_id=uuid4())
    assert outcome.code == "web_fetch_busy"
    assert (await first).title == "Trang"


async def test_four_turns_that_search_the_web_all_get_their_results(monkeypatch):
    class Pipeline:
        """Finds one page after a while."""

        async def sources(self, query):
            """Search once."""
            await asyncio.sleep(0.2)
            hit = SimpleNamespace(title=query, snippet="", url="https://example.org/a")
            return {"hits": [hit]}

    left = []

    async def opened_pages(fetcher, hits, query, today, seconds):
        """Keep the time that is left for the pages."""
        left.append(seconds)
        return {}

    monkeypatch.setattr(search_pages, "opened_pages", opened_pages)
    # The last one waits longer than the tool itself may take.
    monkeypatch.setattr(chat_tools, "SLOT_WAIT_SECONDS", 0.05)
    monkeypatch.setitem(
        chat_tools.TOOLS, "search", chat_tools.ToolSpec("search", "R", 0.5, True)
    )
    service = WebSearchService(Pipeline())
    tools, token = (
        tools_with(web_search_service=service),
        search_pages.OPEN_PAGES.set(True),
    )
    try:
        outcomes = await asyncio.gather(
            *(
                tools.run(uuid4(), ToolCall("search", f"q{n}"), run_id=uuid4())
                for n in range(4)
            )
        )
    finally:
        search_pages.OPEN_PAGES.reset(token)
    assert [outcome.code for outcome in outcomes] == [None] * 4
    # Each has the tool's time less its own search, whatever it waited before.
    assert len(left) == 4 and max(left) - min(left) < 0.3
    # An outside app that keeps the service still refuses after the short inner wait.
    async with service.operation(uuid4(), "q", model=False):
        outcome = await tools.run(uuid4(), ToolCall("search", "q"), run_id=uuid4())
    assert outcome.code == "web_search_busy" and not tools.web_searches.locked()


async def test_two_pictures_at_once_one_of_them_for_a_slide(monkeypatch):
    backend = Backend(GenerationError("image_busy"), 0.1)
    tools, ends = tools_with(image_backend=backend), []

    async def handler(owner, call, run_id):
        """Draw as /image does, and as a slide does inside its own tool."""
        before = call.ends
        await image_tool.drawn_media(tools, call.argument)
        ends.append(call.ends - before)
        return "xong", {}, []

    for name in ("image", "pptx"):
        monkeypatch.setitem(
            chat_tools.TOOLS, name, chat_tools.ToolSpec(name, "A", 0.16, True)
        )
        monkeypatch.setattr(tools, f"tool_{name}", handler, raising=False)
    outcomes = await asyncio.gather(
        *(
            tools.run(uuid4(), ToolCall(name, "một ngôi nhà"), run_id=uuid4())
            for name in ("image", "pptx")
        )
    )
    assert [outcome.state for outcome in outcomes] == ["done"] * 2
    assert backend.done == 2
    # The second waited 0.1 s for the first; its 0.16 s began anew after that.
    assert ends[0] < 0.05 and ends[1] >= 0.09


async def test_the_turn_is_told_what_it_waits_for_and_does_not_wait_for_ever(
    monkeypatch,
):
    app = SimpleNamespace(state=SimpleNamespace())
    turn = {"waits": None}
    TURN.set(turn)
    async with gpu_turn.gpu_turn(app):
        assert turn["waits"] is None

        async def second():
            """Ask for the card in the same moment."""
            async with gpu_turn.gpu_turn(app):
                return app.state.gpu_turns.locked()

        waiting = asyncio.create_task(second())
        await asyncio.sleep(0.01)
        assert turn["waits"] == "media" and not waiting.done()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert turn["waits"] is None
        monkeypatch.setattr(gpu_turn, "GPU_WAIT_SECONDS", 0.02)
        # Then it goes on, and gives nothing back that it does not hold.
        assert await second() and app.state.gpu_turns.locked()
    assert not app.state.gpu_turns.locked()


async def test_a_wait_moves_only_bounds_that_still_run():
    lock = asyncio.Lock()
    await lock.acquire()
    asyncio.get_running_loop().call_later(0.1, lock.release)
    call = SimpleNamespace(ends=10.0)
    async with asyncio.timeout(0.05) as outer, asyncio.timeout(None) as open_end:
        before = outer.when()
        with gpu_turn.moving(outer, call), gpu_turn.moving(open_end):
            async with gpu_turn.in_turn(lock, 5):
                assert outer.when() - before >= 0.09 and open_end.when() is None
    assert call.ends >= 10.09 and CLOCKS.get() == ()


async def test_searches_of_two_turns_follow_each_other():
    class Retrieval(OneAtATime):
        """The search service, whose other names stay as they are."""

        passage_context = True

        @contextlib.asynccontextmanager
        async def operation(self, owner, query, *, top_k=5):
            """Search once."""
            async with self.use():
                yield {"hits": [query] * top_k}, ()

    retrieval = gpu_turn.InTurn(Retrieval(RuntimeError("retrieval_busy")))

    async def search(query):
        """One search."""
        async with retrieval.operation("owner", query, top_k=2) as (payload, _):
            return payload["hits"]

    found = await asyncio.gather(search("a"), search("b"))
    assert found == [["a", "a"], ["b", "b"]] and retrieval.passage_context
    assert not hasattr(retrieval, "admission_wait")
