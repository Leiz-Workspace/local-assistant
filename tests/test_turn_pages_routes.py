"""Scanned pages beside the host's own answers, commands and the files made in the chat."""

import json
from types import SimpleNamespace
from uuid import UUID

import pytest

from apps.harness import (
    attached_orders,
    attachments,
    chat_text_file,
    chat_tools,
    made_files,
    routes,
    turn_pages,
    whole_text,
)
from apps.harness.chat_tools import ToolOutcome
from apps.harness.service import HarnessError
from src.application.services.earlier_files import is_earlier_files, part, render
from tests.test_harness_artifacts import PREFIX
from tests.test_text_edit_tool import http_turn
from tests.test_agent_create_tools import answer, call
from tests.test_turn_pages import keep, named, product, sent, vision  # noqa: F401
from tests.test_whole_files import Core, book, started

NOTE = "mới đọc 1/40 trang"


def whole(product, monkeypatch):  # noqa: F811
    """CORE takes every message as one about the whole file; nothing more is read."""

    async def plan(messages, *, schema, **options):
        """Answer the question about the pages only."""
        assert "need" in schema["properties"]
        return json.dumps(named(need="whole")), {}

    product.inference.plan = plan


def post(product, path, text, row=None, **more):  # noqa: F811
    """One turn, with the kept file attached when given."""
    body = {"messages": [{"role": "user", "content": text}], **more}
    if row is not None:
        body["attachments"] = [sent(row)]
    response = product.client.post(PREFIX + path, headers=product.headers, json=body)
    assert response.status_code == 200, response.text
    return response.text


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_a_command_that_writes_a_file_reads_the_pages_first(path, product, monkeypatch):  # noqa: F811
    """The upload reads nothing by itself: "/docx" at once had an empty scan to write from."""

    async def read_page(service, page, describing):
        """Read under the admission of the turn."""
        assert service.admission.in_use()
        return vision(f"Nội dung trang {page}")

    async def run(owner, call, run_id=None):
        """Note what the file would be written from."""
        written.append(b"".join(call.evidence).decode())
        return ToolOutcome(
            call, "done", evidence=b"xong", result={"answer": "Tệp đây ạ."}
        )

    written = []
    monkeypatch.setattr(attachments, "read_page", read_page)
    monkeypatch.setattr(product.client.app.state.chat_tools, "run", run)
    row = keep(product)
    shown = post(product, path, "/docx tóm tắt trang 31", row)
    assert "Nội dung trang 31" in written[0] and "Đã lưu trang 1" in written[0]
    assert "Tệp đây ạ." in shown
    assert not product.client.app.state.product_harness.admission.in_use()
    whole(product, monkeypatch)
    row = keep(product, "khac.pdf")
    assert NOTE in post(product, path, "/docx tóm tắt bản quét này", row)


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_a_file_sent_again_has_no_line_about_a_scan(path, product, monkeypatch):  # noqa: F811
    """The answer is the host's and rests on no page."""
    whole(product, monkeypatch)
    row = keep(product)
    assert NOTE in post(product, path, "Bản quét nói gì?", row)
    store = product.client.app.state.artifact_store
    made = store.put(product.owner, b"PK", name="bao-cao.docx", kind="artifacts")

    async def wish(*args):
        """The message asks for the file once more."""
        return made_files.Wish(made_files.SEND, UUID(made["id"]), made["name"])

    monkeypatch.setattr(routes, "made_file_wish", wish)
    shown = post(product, path, "Gửi lại tệp cho tôi", row)
    assert "bao-cao.docx" in shown and NOTE not in shown


@pytest.mark.parametrize(
    ("edited", "unread", "shown"),
    [
        (True, {"a.py"}, False),
        (False, {"a.py"}, True),
        # The edit took its content from a scan that is half read.
        (True, {"a.py", "quet.pdf"}, True),
    ],
)
def test_a_finished_edit_has_no_line_about_its_unread_pictures(
    edited, unread, shown, auth_settings, tmp_path, monkeypatch
):
    """ "Hãy hỏi lại khi tệp đã đọc xong" stood under an edit that was complete."""

    class Reading:
        """A turn whose file still has unread pictures."""

        note, searched, about = "> Còn hình chưa đọc.", frozenset(), unread
        whole_note = ""

        def __init__(self, request, owner, service, body, patient=False):
            self.body = body

        async def frames(self):
            """Nothing is read."""
            for frame in ():
                yield frame

    monkeypatch.setattr(turn_pages, "AskedPages", Reading)
    steps = [answer("Đã xong.")]
    if edited:
        steps.insert(0, call("file.edit_plan", {"source": "a.py"}))
    text, made, _ = http_turn(
        auth_settings,
        tmp_path,
        monkeypatch,
        steps,
        wants=edited,
        name="a.py",
        said="Sửa lỗi trong tệp a.py giúp mình." if edited else "Tệp này làm gì?",
    )
    assert (bool(made), Reading.note in text) == (edited, shown)


@pytest.mark.parametrize(
    ("text", "asked"),
    [
        ("Xuất văn bản đó ra file Word cho tôi", True),
        ("File đâu, gửi lại đi", True),
        ("Xuất nội dung quet.pdf ra file Word cho tôi", False),
    ],
)
def test_a_kept_pdf_does_not_keep_a_chat_text_from_its_file(
    text,
    asked,
    product,  # noqa: F811
    monkeypatch,
):
    """The text of the chat goes into the file word for word, unless the PDF is what is meant."""
    seen = []

    async def made(*args):
        """Note the question and leave the turn to the loop."""
        seen.append(args[-1])

    whole(product, monkeypatch)
    monkeypatch.setattr(chat_text_file, "made", made)
    row = keep(product)
    said = [
        {"role": "user", "content": "Viết thông báo dựa trên công văn này"},
        {"role": "assistant", "content": "THÔNG BÁO\n\nKính gửi các hộ dân."},
        {"role": "user", "content": text},
    ]
    post(
        product,
        "/chat/stream",
        text,
        messages=said,
        earlier_files=[sent(row)],
        conversation_file_ids=[row["id"]],
    )
    assert seen == ([["quet.pdf"]] if asked else [])


def test_the_earlier_files_stay_last_behind_a_made_file():
    """Their readers look only at the last place, and lost the scan behind the made file."""
    block = render([part("quet.pdf", "chữ")])
    assert is_earlier_files(block)
    held = b"made"
    assert routes.with_made_file([b"new", block], held) == [b"new", held, block]
    assert routes.with_made_file([b"new"], held) == [b"new", held]
    assert routes.with_made_file((b"new", block), None) == [b"new", block]
    assert routes.with_made_file(None, held) == [held]


# --- long files read in parts (ADR-256) -------------------------------------------------------


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_a_long_file_is_read_whole_and_its_count_stands_below(
    path,
    product,  # noqa: F811
    monkeypatch,
):
    """The page is shown the parts; both answers end with what the host counted."""

    async def without_orders(inference, lines, **options):
        """Nothing in the notes is an order."""
        return lines

    monkeypatch.setattr(attached_orders, "without_orders", without_orders)
    monkeypatch.setattr(whole_text, "TEXTS", {})
    script = SimpleNamespace(
        reply=named(need="whole"), service=SimpleNamespace(inference=product.inference)
    )
    Core(script)
    text = book()
    row = product.client.app.state.artifact_store.put(
        product.owner, text.encode(), name="so.txt", kind="files"
    )
    more = {"attachments": [started(row, text)]}
    shown = post(product, path, "Có bao nhiêu công văn?", **more)
    assert "Aevra đếm trong “so.txt”: 120 công văn." in shown
    assert ("reading_parts" in shown) == (path == "/chat/stream")
    (raw,) = product.steps[0]["evidence"]
    assert "120/UB".encode() in raw and "[Kết quả do Aevra tính]".encode() in raw
    assert not product.client.app.state.product_harness.admission.in_use()


def test_a_stream_that_gave_core_away_does_not_release_it_again(product, monkeypatch):  # noqa: F811
    """The slot may belong to somebody else by the time the turn ends."""
    admission = product.client.app.state.product_harness.admission

    class Reading:
        """A turn that lets others go first and does not come back."""

        def __init__(self, request, owner, service, body, patient=False):
            self.state, self.owner = request.state, owner
            self.patient = patient

        async def frames(self):
            """Leave, and hand the slot to somebody else."""
            assert self.patient
            self.state.core_left = True
            admission.release(self.owner)
            await admission.acquire()
            yield chat_tools.queued_frame(1)
            raise HarnessError("inference_busy", 503)

    monkeypatch.setattr(turn_pages, "AskedPages", Reading)
    shown = post(product, "/chat/stream", "Tệp này nói gì?")
    assert '"code": "inference_busy"' in shown
    assert admission.taken == 1 and not admission._held
