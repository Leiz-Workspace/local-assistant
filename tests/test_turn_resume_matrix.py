"""Every kind of turn, killed after every line of its record, comes to the same end (ADR-259).

The turn runs once over the real app. Right after each line it writes, and right after each file
or memory it stores, the folders are copied as they are then: what a killed app leaves behind. For
each copy a new app starts over it and has to finish the turn. CORE and the services are scripted;
the routes, the loop, the tools and all stores are the real ones.
"""

import contextlib
import io
import hashlib
import json
import re
import shutil
import threading
from datetime import timedelta
from collections import Counter
from dataclasses import dataclass, field, replace
from functools import partial
from types import SimpleNamespace
from uuid import UUID, uuid4

import docx
import httpx
import openpyxl
import pytest
from fastapi import FastAPI
from PIL import Image

from apps.api.core import deployment
from apps.api.core.model_config import get_model_profile
from apps.harness import (
    attachments,
    chat_text_file,
    document_tools,
    file_orders,
    inference,
    main,
    page_jobs,
    turn_pages,
    whole_text,
)
from apps.harness.chat_tools import ChatTools
from apps.harness.core_pool import BEHIND, CHAT, COUNT, HEALTH, CoreTransport
from apps.harness.inference import ProductInference
from apps.harness.turn_runs import MAX_UNCLEAN
from apps.harness.main import compose
from apps.harness.whole_files import WholeFiles
from src.application.ports.search import SearchHit
from src.application.services import assistant_prompt, host_clock
from src.application.services.harness_memory import HarnessMemoryStore
from src.infrastructure import generated_output, office_create
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.page_store import PageStore
from src.infrastructure.turn_store import TurnStore
from tests.test_agent_file_code import FakeRunner, done
from tests.test_answers_with_files import filled
from tests.test_google_tools import MESSAGE_ID, gmail_reply, runtime_for
from tests.test_o3_cut_steps import call, step
from tests.test_o3_loop import core  # noqa: F401
from tests.test_product_harness import PREFIX, fixture_assets
from tests.test_turn_record_replay import shown
from tests.test_turn_routes import Call
from tests.test_whole_files import LETTER, book


def use(tool, **args):
    """One step of CORE that calls a tool."""
    return step(call(tool, json.dumps(args, ensure_ascii=False)))


def office_files():
    """{kind: the smallest file of that kind}."""
    made = {}
    for kind, file in (("docx", docx.Document()), ("xlsx", openpyxl.Workbook())):
        stream = io.BytesIO()
        file.save(stream)
        made[kind] = stream.getvalue()
    return made


OFFICE = office_files()


async def nothing():
    """Close what holds nothing."""


@dataclass
class Kind:
    """One kind of turn: what is asked, what CORE does, and what has to be there afterwards."""

    text: str
    steps: list
    answer: str
    # Fields of the closed questions that are not answered with the plainest value.
    wanted: dict = field(default_factory=dict)
    # {service: the step of the record after which it runs no more}; each runs once.
    ran: dict = field(default_factory=dict)
    files: list = field(default_factory=list)
    memories: int = 0
    proposed: int = 0
    setup: object = None
    said: list = field(default_factory=list)
    more: dict = field(default_factory=dict)
    # (fields of a closed question, its text) -> what CORE says, or None for the usual answer.
    says: object = None


class World:
    """One state folder; each ``app()`` is a new start of the app over it."""

    def __init__(self, folder, auth, kind):
        self.folder, self.kind = folder / "live", kind
        self.copies = folder / "copies"
        (self.folder / "state").mkdir(parents=True, mode=0o700)
        self.assets = fixture_assets(folder)
        self.owner = auth["principals"][0]
        principals = json.loads(auth["path"].read_text())["principals"]
        self.digest = principals[0]["token_sha256"]
        self.turn_id, self.chat_id = str(uuid4()), str(uuid4())
        self.ran, self.asked, self.prompts = [], [], []
        self.model = get_model_profile("core")["model_id"]
        # (how the copy was taken, its folder), while the first run goes on.
        self.taken, self.watching = [], False
        self.google = gmail_reply(
            {
                "mimeType": "text/plain",
                "headers": [{"name": "Subject", "value": "Họp"}],
                "body": {"data": "SOG7jXAgbMO6YyA5IGdp4bud"},
            }
        )
        # A line and a file may be written by two threads at once.
        self.copying = threading.Lock()

    # The services ------------------------------------------------------------------------------

    async def core(self, request):
        path = request.url.path
        if path == HEALTH:
            return httpx.Response(200)
        if path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": self.model}]})
        if path not in (CHAT, COUNT) or BEHIND.get():
            return httpx.Response(404)
        sent = json.loads(request.content)
        if path == COUNT:
            return httpx.Response(200, json={"input_tokens": 100})
        self.asked.append(path)
        self.prompts.append(json.dumps(sent, ensure_ascii=False))
        if sent.get("stream"):
            # No streamed answer is recorded: this one is written again.
            rows = [
                {"choices": [{"delta": {"content": self.kind.answer}}]},
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            ]
            text = "".join(f"data: {json.dumps(row)}\n\n" for row in rows)
            return httpx.Response(200, text=text + "data: [DONE]\n\n")
        if form := sent.get("response_format"):
            schema = form.get("schema") or form["json_schema"]["schema"]
            text = "\n\n".join(str(row["content"]) for row in sent["messages"])
            told = self.kind.says and self.kind.says(schema["properties"], text)
            told = told or filled(schema, self.kind.wanted)
            said = json.dumps(told, ensure_ascii=False)
            item = {"finish_reason": "stop", "message": {"content": said}}
        else:
            step_now = sum(row["role"] == "tool" for row in sent["messages"])
            plain = {"finish_reason": "stop", "message": {"content": self.kind.answer}}
            item = [*self.kind.steps, plain][step_now]
        return httpx.Response(200, json={"choices": [item]})

    async def snippets(self, owner, query, *, wait):
        self.ran.append("search")
        hit = SearchHit("Giá thép", "https://thep.example/gia", "15.200 đồng")
        return {"query": query, "hits": [hit]}

    async def fetch(self, url):
        self.ran.append("fetch")
        raise RuntimeError("no network here")

    def office(self):
        async def create(kind, plan, images=()):
            self.ran.append("office" if kind == "docx" else "sheet")
            return OFFICE[kind], {}

        return SimpleNamespace(create=create)

    def runner(self):
        runner = FakeRunner()

        async def run(code, inputs=(), layout="data"):
            self.ran.append("program")
            return done(b"84\n", [("bang.csv", b"a,b\n1,2\n")])

        runner.run, runner.close = run, nothing
        return runner

    # The app -----------------------------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def app(self):
        # A killed app remembers nothing of what it read.
        file_orders._checked.clear()
        whole_text.TEXTS.clear()
        pool = CoreTransport(inner=httpx.MockTransport(self.core))

        @contextlib.asynccontextmanager
        async def base(app):
            app.state.web_search_service = SimpleNamespace(snippets=self.snippets)
            yield

        self.running = app = compose(
            FastAPI(lifespan=base),
            inference=ProductInference(transport=pool),
            asset_root=self.assets,
            history_dir=self.folder / "state",
            connector_runtime=runtime_for(self.google, owner=self.owner),
        )
        async with app.router.lifespan_context(app):
            self.state = app.state
            yield app

    def copy(self, label):
        """Keep the folders as they are now (any thread)."""
        with self.copying:
            if not self.watching:
                return
            folder = self.copies / str(len(self.taken))
            # A file that is just being renamed is missing, as it may be after a kill.
            with contextlib.suppress(shutil.Error):
                shutil.copytree(self.folder, folder)
            self.taken.append((label, folder))

    def restore(self, folder):
        shutil.rmtree(self.folder)
        shutil.copytree(folder, self.folder)

    def request(self, method, path, body=None):
        cookie = self.state.browser_sessions.create_session(self.owner, self.digest)
        return Call(self.running, method, PREFIX + path, cookie, self.owner, body)

    async def first(self):
        """Run the whole turn once, with a copy after every line."""
        async with self.app():
            extra = self.kind.setup(self) if self.kind.setup else {}
            self.watching = True
            page = self.request(
                "POST",
                "/chat/stream",
                {
                    "preset": "fast",
                    "messages": [
                        *self.kind.said,
                        {"role": "user", "content": self.kind.text},
                    ],
                    "turn_id": self.turn_id,
                    "conversation_id": self.chat_id,
                    **extra,
                    **self.kind.more,
                },
            )
            await page.task
            self.watching = False
            return self.outcome(page)

    async def resumed(self):
        """Start the app over what is there; the turn goes on by itself."""
        self.ran.clear()
        self.asked.clear()
        self.google.requests.clear()
        self.prompts.clear()
        async with self.app():
            page = self.request("GET", f"/turns/{self.turn_id}/stream")
            await page.task
            return self.outcome(page)

    def outcome(self, page):
        text = page.text[page.text.rindex("event: turn") :]
        memory = self.state.memory_store.view(self.owner)
        return SimpleNamespace(
            text=text,
            shown=same(text),
            ran=Counter(self.ran) + Counter(google=len(self.google.requests)),
            asked=len(self.asked),
            files=sorted(
                row["name"]
                for row in self.state.artifact_store.list(self.owner, "artifacts")
            ),
            memories=[row["text"] for row in memory.entries],
            proposed=len(memory.proposals),
        )


DOCX = {
    "title": "Báo cáo tuần",
    "blocks": [{"type": "paragraph", "text": "Giá thép là 15.200 đồng."}],
}

CODE = "def net(gross):\n    return gross - tax\n"


def python_file(world):
    """A program the user sends to have it changed."""
    row = world.state.artifact_store.put(
        world.owner, CODE.encode(), name="luong.py", kind="files", source="upload"
    )
    return {
        "attachments": [{"name": "luong.py", "content": CODE, "file_id": row["id"]}]
    }


def scan(world):
    """A scan of three pages, of which the first one is read."""
    store = world.state.artifact_store
    row = store.put(world.owner, b"quet.pdf", name="quet.pdf", kind="files")
    items = [{"n": n, "why": "no_text"} for n in (1, 2, 3)]
    store.pages.open_record(world.owner, row["sha256"], "pdf", 3, 3, items, [])
    page = {"n": 1, "state": "read", "text": "Trang đầu"}
    store.pages.save_page(world.owner, row["sha256"], page)
    sent = {"name": "quet.pdf", "content": "Trang đầu", "file_id": row["id"]}
    return {"attachments": [sent]}


def pictures(world):
    """A Word file that holds nothing but two pictures, none of them read."""
    store = world.state.artifact_store
    row = store.put(world.owner, b"anh.docx", name="anh.docx", kind="files")
    items = [{"n": n, "why": "picture"} for n in (1, 2)]
    native = [[1, None, [""]]]
    store.pages.open_record(world.owner, row["sha256"], "docx", 2, 2, items, native)
    sent = {"name": "anh.docx", "content": "(hai hình)", "file_id": row["id"]}
    return {"attachments": [sent]}


def long_text(world):
    """A text of which the browser sent the start alone."""
    raw = book(40)
    row = world.state.artifact_store.put(
        world.owner, raw.encode(), name="so.txt", kind="files", source="upload"
    )
    sent = {"name": "so.txt", "content": raw[:9000], "file_id": row["id"], "cut": True}
    return {"attachments": [sent]}


def long_word_file():
    """The bytes of a Word file with letters and two pictures, too long for a request."""
    file = docx.Document()
    for line in book(70).splitlines():
        file.add_paragraph(line)
    for shade in (1, 2):
        picture = io.BytesIO()
        Image.new("RGB", (200, 200), (shade, 0, 0)).save(picture, "PNG")
        picture.seek(0)
        file.add_picture(picture)
    made = io.BytesIO()
    file.save(made)
    return made.getvalue()


LONG_WORD = long_word_file()


def long_word(world):
    """That file, its pictures not read yet."""
    store, lines = world.state.artifact_store, book(70).splitlines()
    row = store.put(world.owner, LONG_WORD, name="so.docx", kind="files")
    items = [{"n": n, "why": "picture"} for n in (1, 2)]
    native = [[1, None, lines]]
    store.pages.open_record(world.owner, row["sha256"], "docx", 2, 2, items, native)
    text = "\n".join(lines)[:9000]
    sent = {"name": "so.docx", "content": text, "file_id": row["id"], "cut": True}
    return {"attachments": [sent]}


def lists_letters(fields, text):
    """CORE that reads a long file honestly, and uses a list it is told of."""
    if {"need", "pages"} <= fields.keys():
        return {"words": "", "need": "whole", "pages": []}
    if "go_through" in fields.get("answer", {}).get("enum", ()):
        return {"wants": "x", "answer": "go_through"}
    if {"way", "made"} <= fields.keys():
        return {
            "wants": "x",
            "way": "list",
            "files": [1],
            "made": min(1, fields["made"]["maximum"]),
            "row": "công văn",
            "named_by": "Số công văn",
            "columns": [{"name": "Hạn", "kind": "date"}],
            "not_in_it": [],
        }
    if "places" in fields:
        part, found = text.split("\n\nPART:\n")[1].split("\n\nAFTER:\n")[0], {}
        for line in part.splitlines():
            if head := re.match(r"--- \[(\d+)\]", line):
                rows = found.setdefault(int(head[1]), [])
            for number, day in LETTER.findall(line):
                rows.append({"c1": number, "c2": day})
        return {"places": [{"at": at, "rows": rows} for at, rows in found.items()]}
    if "figures" in fields:
        figures = [{"what": "count"}]
        more = {"by": "none", "figures": figures, "show_all": "có"}
        return {"read_as": "", "conditions": [], **more}
    return None


def from_long(setup):
    """A Word file made from the notes on all parts of a long file."""
    return Kind(
        "Tạo tệp Word liệt kê tất cả công văn trong tệp này giúp mình",
        [use("doc.create_docx", request="Danh sách công văn")],
        "Tệp báo cáo ở ngay bên dưới.",
        wanted={**DOCX, "template": "khac"},
        setup=setup,
        ran={"office": "/docx"},
        files=["Báo cáo tuần.docx"],
        says=lists_letters,
    )


def from_pages(setup, need):
    """A Word file made from what is read of a scan during the turn."""
    return Kind(
        "Tạo tệp Word báo cáo tuần từ trang 2 của tệp này giúp mình",
        [use("doc.create_docx", request="Báo cáo tuần")],
        "Tệp báo cáo ở ngay bên dưới.",
        wanted={
            **DOCX,
            "template": "khac",
            "words": "trang 2",
            "need": need,
            "pages": [{"file": 1, "first": 2, "last": 2}],
            "text": "Tiền thuê nhà là 5 triệu đồng một tháng. " * 6,
        },
        setup=setup,
        files=["Báo cáo tuần.docx"],
        ran={"office": "/docx"},
    )


KINDS = {
    "plain": Kind("Xin chào bạn", [], "Chào bạn, mình giúp gì được?"),
    "search": Kind(
        "Tìm trên web giá thép hôm nay giúp mình",
        [use("web.search", query="giá thép hôm nay")],
        "Giá thép là 15.200 đồng [S1].",
        ran={"search": "/search", "fetch": "/search"},
    ),
    "word": Kind(
        "Tạo tệp Word báo cáo tuần giúp mình: giá thép 15.200 đồng",
        [use("doc.create_docx", request="Báo cáo tuần: giá thép 15.200 đồng")],
        "Tệp báo cáo ở ngay bên dưới.",
        wanted={**DOCX, "template": "khac"},
        ran={"office": "/docx"},
        files=["Báo cáo tuần.docx"],
    ),
    "table": Kind(
        "Tạo tệp Excel bảng giá thép giúp mình: thép 15200",
        [use("sheet.create_xlsx", request="Bảng giá thép: thép 15200")],
        "Bảng giá ở ngay bên dưới.",
        wanted={
            "template": "khac",
            "title": "Bảng giá thép",
            "sheets": [
                {"name": "Giá", "header": True, "rows": [["Loại", "Giá"], ["Thép", 1]]}
            ],
        },
        ran={"sheet": "/xlsx"},
        files=["Bảng giá thép.xlsx"],
    ),
    "program": Kind(
        "Chạy python tính 12*7 và ghi ra tệp csv giúp mình",
        [use("code.run", code="open('bang.csv','w').write('a,b')", files=[])],
        "Kết quả là 84.",
        ran={"program": "code.run"},
        files=["bang.csv"],
    ),
    "edit": Kind(
        "Sửa lỗi trong tệp luong.py giúp mình.",
        [use("file.edit_plan", source="luong.py")],
        "Đã thêm tham số tax.",
        wanted={
            "wanted": "change",
            "edits": [
                {
                    "find": "def net(gross):",
                    "replace": "def net(gross, tax=0):",
                    "all": False,
                }
            ],
        },
        setup=python_file,
        files=["luong - bản sửa.py"],
    ),
    "memory": Kind(
        "Hãy nhớ giúp mình là mình thích trà xanh. Còn bạn thích gì?",
        [use("memory.remember", text="Mình thích trà xanh.", approved=False)],
        "Mình nhớ rồi.",
        memories=1,
    ),
    "google": Kind(
        "Đọc thư gmail mới nhất rồi nhớ giúp mình lịch họp trong thư",
        [
            use("google.gmail.read", message_id=MESSAGE_ID),
            use("memory.remember", text="Lịch họp là 9 giờ.", approved=False),
        ],
        "Thư hẹn họp lúc 9 giờ.",
        ran={"google": "google.gmail.read"},
        proposed=1,
    ),
    "scan": Kind(
        "Trang 2 của bản quét này nói gì?",
        [],
        "Trang 2 nói về tiền thuê.",
        wanted={
            "words": "trang 2",
            "need": "named",
            "pages": [{"file": 1, "first": 2, "last": 2}],
            "text": "Tiền thuê nhà là 5 triệu đồng một tháng, trả vào ngày 5. " * 8,
        },
        setup=scan,
    ),
    "scan-to-word": from_pages(scan, "named"),
    "pictures-to-word": replace(
        from_pages(pictures, "whole"),
        ran={"office": "/docx", "program": "host_outline"},
    ),
    "long-to-word": from_long(long_text),
    "long-word-to-word": replace(
        from_long(long_word), ran={"office": "/docx", "program": "host_outline"}
    ),
    "two-files": Kind(
        "Tạo tệp Word báo cáo tuần rồi tạo thêm tệp Excel bảng giá thép giúp mình",
        [
            use("doc.create_docx", request="Báo cáo tuần"),
            use("sheet.create_xlsx", request="Bảng giá thép: thép 15200"),
        ],
        "Hai tệp ở ngay bên dưới.",
        wanted={
            **DOCX,
            "template": "khac",
            "sheets": [{"name": "Giá", "header": True, "rows": [["Loại"], ["Thép"]]}],
        },
        ran={"office": "/docx", "sheet": "/xlsx"},
        files=["Báo cáo tuần.docx", "Báo cáo tuần.xlsx"],
    ),
    "command": Kind(
        "/docx Báo cáo tuần: giá thép 15.200 đồng",
        [],
        "Tệp báo cáo ở ngay bên dưới.",
        wanted={**DOCX, "template": "khac"},
        ran={"office": "/docx"},
        files=["Báo cáo tuần.docx"],
    ),
    "chat-text": Kind(
        "Xuất văn bản đó ra file Word cho tôi",
        [],
        "",
        wanted={"wants": chat_text_file.WANTS[0], "first": 1, "last": 3},
        said=[
            {"role": "user", "content": "Viết thông báo họp tổ dân phố"},
            {
                "role": "assistant",
                "content": "THÔNG BÁO\n\n" + "Kính gửi các hộ dân. " * 20 + "\n\nHết.",
            },
        ],
        ran={"office": "chat_text_file"},
        files=["Văn bản.docx"],
    ),
    # Its answer is streamed, and so is written again.
    "deep": Kind(
        "So sánh thép và nhôm giúp mình",
        [],
        "Thép nặng hơn nhôm.",
        more={"preset": "deep"},
    ),
}


@pytest.fixture
def world(core, auth_settings, tmp_path, monkeypatch, request):  # noqa: F811
    """The app of one kind of turn, with the outside replaced."""
    monkeypatch.setattr("apps.harness.turn_runs.PAUSE_SECONDS", 0.01)
    monkeypatch.setattr(office_create, "ready", lambda kind: True)
    monkeypatch.setattr(document_tools, "verify_stored_output", lambda *a: None)
    monkeypatch.setattr(generated_output, "sniff", lambda *a, **k: None)
    world = World(tmp_path, auth_settings, KINDS[request.param])
    # The page worker behind the turn rests, so the turn reads its pages itself.
    monkeypatch.setattr(page_jobs, "blocked", lambda *a: "held")
    monkeypatch.setattr(
        document_tools,
        "open_verified_source",
        lambda store, owner, kind, row, suffix, reading=False: store.open(
            owner, UUID(row["id"]), kind
        )[1],
    )
    for name in ("prepare_page", "picture_page"):
        monkeypatch.setattr(
            turn_pages,
            name,
            lambda *a, **_: {
                "image_base64": "UEs=",
                "page": a[2],
                "image_mime": "image/png",
            },
        )

    async def described(*_, **__):
        return "Một tờ giấy."

    # A page is saved only with its description, as in the real app.
    monkeypatch.setattr(attachments, "describe_picture", described)
    fetcher = SimpleNamespace(fetch=world.fetch, shutdown=nothing)
    tools = partial(ChatTools, fetcher=fetcher, office=world.office())
    monkeypatch.setattr(main, "ChatTools", tools)
    monkeypatch.setattr(main, "start_code_runner", lambda: (world.runner(), None))
    watch(monkeypatch, world)
    return world


def watch(monkeypatch, world):
    """Have a copy taken after every line of a record, every stored file and every memory."""

    def after(owner, name, label):
        original = getattr(owner, name)

        def call_through(*arguments, **options):
            result = original(*arguments, **options)
            world.copy(label(arguments, options))
            return result

        monkeypatch.setattr(owner, name, call_through)

    after(TurnStore, "create", lambda *_: "head")
    after(TurnStore, "append", lambda given, _: given[3]["r"])
    after(ArtifactStore, "put", lambda _, more: "stored " + more.get("kind", ""))
    after(HarnessMemoryStore, "_write", lambda *_: "remembered")


IDS = re.compile(r'"(change_id|entry_id|proposal_id|sha256)": ?"[^"]*"')


def same(text):
    """What the page is shown without what may differ: ids, times and how long it waited."""
    return [
        (name, IDS.sub(r'"\1": 0', data))
        for name, data in shown(text)
        if name not in ("turn", "status")
    ]


def rows_in(world, folder):
    """The record as the killed app left it."""
    log = folder / "state-turns" / str(world.owner) / f"{world.turn_id}.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()]


def asked_the_rest(world, first, again, rows):
    """Whether CORE was asked what has no line yet, and no call a second time."""
    due = first.asked - sum(row["r"] == "model" for row in rows)
    if world.kind.says and not any(row.get("k", "")[:6] == "parts:" for row in rows):
        # A copy takes a while: the notes on a part may be in it, and its line not.
        return again.asked <= due
    return again.asked == due


@pytest.mark.asyncio
@pytest.mark.parametrize("world", list(KINDS), indirect=True)
async def test_killed_after_any_line_it_comes_to_the_same_end(world):
    kind, first = world.kind, await world.first()
    assert (first.files, len(first.memories)) == (kind.files, kind.memories)
    assert first.ran == Counter(kind.ran.keys()) and first.proposed == kind.proposed
    assert kind.answer in first.text
    labels = [label for label, _ in world.taken]
    assert labels[:2] == ["head", "run"] and "model" in labels
    assert ("stored artifacts" in labels) == bool(kind.files)
    for label, folder in world.taken:
        world.restore(folder)
        rows = rows_in(world, folder)
        ended = [row["t"] for row in rows if row["r"] in ("read", "done")]
        again = await world.resumed()
        where = (label, len(rows))
        assert again.shown == first.shown, where
        assert again.files == first.files, where
        assert again.memories == first.memories, where
        assert again.proposed == first.proposed, where
        assert asked_the_rest(world, first, again, rows), where
        due = Counter(name for name, door in kind.ran.items() if door not in ended)
        assert again.ran == due, where


NEXT_DAY = timedelta(days=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("world", ["word", "table", "scan", "google"], indirect=True)
async def test_a_turn_goes_on_as_on_its_first_day(world, monkeypatch):
    """Resumed after midnight, every recorded question is still found: its date did not move."""
    first = await world.first()
    real = host_clock.host_now
    monkeypatch.setattr(host_clock, "host_now", lambda: real() + NEXT_DAY)
    tomorrow, clock = host_clock.host_now().date().isoformat(), 0
    for label, folder in world.taken:
        rows = rows_in(world, folder)
        if not any(row.get("k") == "clock" for row in rows):
            continue
        clock += 1
        world.restore(folder)
        again = await world.resumed()
        assert asked_the_rest(world, first, again, rows), (label, len(rows))
        assert (again.shown, again.files) == (first.shown, first.files)
        assert tomorrow not in "".join(world.prompts)
    assert clock > 3


@pytest.mark.asyncio
@pytest.mark.parametrize("world", ["word", "memory", "two-files"], indirect=True)
async def test_with_another_prompt_what_was_made_is_not_made_again(world, monkeypatch):
    """An update of the app between the runs: CORE is asked anew and chooses the same steps."""
    first = await world.first()
    monkeypatch.setattr(assistant_prompt, "MEASURED_POLICY", "Another policy.")
    for label, folder in world.taken:
        rows = rows_in(world, folder)
        world.restore(folder)
        again = await world.resumed()
        assert again.shown == first.shown, label
        assert (again.files, again.memories) == (first.files, first.memories), label
        ended = [row["t"] for row in rows if row["r"] == "done"]
        due = {name for name, door in world.kind.ran.items() if door not in ended}
        assert set(again.ran) == due, label


@pytest.mark.asyncio
@pytest.mark.parametrize("world", ["word", "memory", "scan", "google"], indirect=True)
async def test_the_other_main_model_goes_on_from_what_is_there(world, monkeypatch):
    """The stack was switched between the runs: no step that was done is asked again (ADR-260)."""
    first = await world.first()
    monkeypatch.setenv("AEVRA_PROFILE", "unrestricted")
    deployment.reset_for_tests()
    world.model = get_model_profile("unrestricted")["model_id"]

    class Other(inference.LlamaGateway):
        """The scripted gateway, under the name of the other model."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.model_id = world.model

    monkeypatch.setattr(inference, "LlamaGateway", Other)
    for label, folder in world.taken:
        rows = rows_in(world, folder)
        world.restore(folder)
        again = await world.resumed()
        where = (label, len(rows))
        assert again.shown == first.shown, where
        assert (again.files, again.memories) == (first.files, first.memories), where
        assert asked_the_rest(world, first, again, rows), where
        named = {json.loads(sent)["model"] for sent in world.prompts}
        assert named <= {world.model}, where


@pytest.mark.asyncio
@pytest.mark.parametrize("world", ["scan-to-word"], indirect=True)
async def test_pages_read_behind_the_turn_change_no_prompt(world):
    """The page worker went on between the runs: page 3 is known now, and was not at first."""
    first = await world.first()
    folder = next(f for _, f in world.taken if rows_in(world, f)[-1]["r"] == "done")
    world.restore(folder)
    page = {"n": 3, "state": "read", "text": "Trang cuối"}
    digest = hashlib.sha256(b"quet.pdf").hexdigest()
    with contextlib.closing(
        PageStore(world.folder / "state-pages", "reader", reserve_bytes=0)
    ) as pages:
        pages.save_page(world.owner, digest, page)
    again = await world.resumed()
    assert asked_the_rest(world, first, again, rows_in(world, folder))
    assert (again.shown, again.files) == (first.shown, first.files)
    assert "Trang cuối" not in "".join(world.prompts)


@pytest.mark.asyncio
@pytest.mark.parametrize("world", ["long-word-to-word"], indirect=True)
async def test_a_picture_read_behind_the_turn_changes_no_part_of_a_long_file(world):
    """The page worker read a picture of the file between the runs."""
    first = await world.first()
    assert sum("\\n\\nPART:\\n" in prompt for prompt in world.prompts) > 1
    page = {"n": 2, "state": "read", "text": "Chữ trong hình hai"}
    digest = hashlib.sha256(LONG_WORD).hexdigest()
    reading = next(
        folder
        for _, folder in world.taken
        if any(row.get("k", "").startswith("parts:") for row in rows_in(world, folder))
    )
    for folder in (reading, after_the_file(world)):
        world.restore(folder)
        with contextlib.closing(
            PageStore(world.folder / "state-pages", "reader", reserve_bytes=0)
        ) as pages:
            pages.save_page(world.owner, digest, page)
        again = await world.resumed()
        assert asked_the_rest(world, first, again, rows_in(world, folder))
        assert (again.shown, again.files) == (first.shown, first.files)
        assert "Chữ trong hình hai" not in "".join(world.prompts)


@pytest.mark.asyncio
@pytest.mark.parametrize("world", ["long-to-word"], indirect=True)
async def test_parts_there_was_no_time_for_stay_unread(world, monkeypatch):
    """The turn that goes on has new time, and asks no other question for that."""
    time = [True]
    monkeypatch.setattr(WholeFiles, "goes_on", lambda self: bool(time and time.pop()))
    first = await world.first()
    assert sum("PART:" in prompt for prompt in world.prompts) == 1
    monkeypatch.setattr(WholeFiles, "goes_on", lambda self: True)
    world.restore(after_the_file(world))
    again = await world.resumed()
    assert asked_the_rest(world, first, again, rows_in(world, after_the_file(world)))
    assert (again.shown, again.files) == (first.shown, first.files)


def after_the_file(world):
    """The copy taken when the first file had just been recorded."""
    return next(
        folder
        for _, folder in world.taken
        if any(row["r"] == "done" for row in rows_in(world, folder))
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("world", ["word"], indirect=True)
async def test_when_core_now_wants_another_file_nothing_more_is_made(
    world, monkeypatch
):
    first = await world.first()
    monkeypatch.setattr(assistant_prompt, "MEASURED_POLICY", "Another policy.")
    world.kind = replace(
        world.kind, steps=[use("doc.create_docx", request="Báo cáo tháng")]
    )
    world.restore(after_the_file(world))
    again = await world.resumed()
    assert again.files == first.files and not again.ran
    # The file that is there is shown, once, and the turn says that it could not go on.
    assert [name for name, _ in again.shown].count("artifact") == 1
    assert again.shown[-1][0] == "error" and "turn_changed" in again.shown[-1][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("world", ["program"], indirect=True)
async def test_when_a_tool_is_gone_its_file_is_still_shown(world, monkeypatch):
    first = await world.first()
    monkeypatch.setattr(main, "start_code_runner", lambda: (None, None))
    world.restore(after_the_file(world))
    again = await world.resumed()
    assert again.files == first.files and not again.ran
    assert [name for name, _ in again.shown].count("artifact") == 1
    assert again.shown[-1] == ("message", "[DONE]")


@pytest.mark.asyncio
@pytest.mark.parametrize("world", ["word", "program"], indirect=True)
async def test_killed_twice_it_gives_up_and_hides_no_file(world):
    """Also killed in the second run: the app is not broken a third time, and no file is lost."""
    await world.first()
    began = next(
        folder
        for label, folder in world.taken
        if label == "begin" and rows_in(world, folder)[-1]["r"] == "begin"
    )
    world.restore(began)
    world.taken, world.copies, world.watching = [], world.copies / "second", True
    await world.resumed()
    world.watching = False
    seen = set()
    for label, folder in world.taken:
        rows = rows_in(world, folder)
        unclean = sum(row["r"] == "run" for row in rows)
        world.restore(folder)
        again = await world.resumed()
        gave_up = unclean == MAX_UNCLEAN
        end = again.shown[-1]
        assert ("turn_gave_up" in end[1]) is gave_up, label
        made = any(row["r"] == "done" for row in rows)
        assert again.files == (world.kind.files if made or not gave_up else []), label
        assert [name for name, _ in again.shown].count("artifact") == len(again.files)
        seen.add((gave_up, made))
    assert {(True, True), (True, False)} <= seen
