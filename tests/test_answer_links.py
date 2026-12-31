"""Invented file links leave the answer; real addresses stay (ADR-230 §22)."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from apps.harness import routes
from apps.harness.answer_links import LinkStream, without_made_up_links

NAME = "Ca làm - bản sửa.xlsx"


@pytest.mark.parametrize(
    ("answer", "shown"),
    [
        # All seen in saved answers of the real model.
        (
            f"Tải ở đây: [{NAME}](sandbox:/tmp/242568/Ca_l%C3%A0m.xlsx).",
            f"Tải ở đây: {NAME}.",
        ),
        (f"**[{NAME}](attachment://{NAME})**", f"**{NAME}**"),
        (f"[{NAME}](sandbox://2409996722721700500)", NAME),
        (f"[{NAME}](https://example.com/file/Ca%20l.xlsx)", NAME),
        (f"[{NAME}]({NAME})", NAME),
        ("Xem:\n\n![Biểu đồ](bieu-do.png)", "Xem:\n\n*Biểu đồ*"),
        ("![Biểu đồ](https://files.usercontent.dev/2c85.png)", "*Biểu đồ*"),
        ("![Biểu đồ](https://a.dev/chart?t=(triệu)&x=1) xong", "*Biểu đồ* xong"),
        ("[![Biểu đồ](https://a.dev/b)](https://a.dev/c.png)", "*Biểu đồ*"),
        ("[Tải về](https://files.a.dev/2c85)", "Tải về"),
        ("[![Biểu đồ](https://via.a.dev/6)](https://via.a.dev/6)", "*Biểu đồ*"),
        ("![](sandbox:/mnt/data/a.png)Xong", "Xong"),
    ],
)
def test_an_invented_link_keeps_only_its_text(answer, shown):
    assert without_made_up_links(answer) == shown


@pytest.mark.parametrize(
    "answer",
    [
        "Xem [hướng dẫn](https://support.microsoft.com/excel).",
        "Viết cho [Lan](mailto:lan@example.com).",
        "Dùng `[a.xlsx](sandbox:/mnt/a.xlsx)` trong ví dụ.",
        "```md\n![a](bieu-do.png)\n```",
        "Cột [Lương](nghìn) giữ nguyên, mảng a[1](2).",
        "Không có liên kết nào.",
        "",
    ],
)
def test_other_text_stays_as_written(answer):
    assert without_made_up_links(answer) == answer


def test_an_address_the_turn_knows_stays():
    answer = "[Báo cáo.pdf](https://congty.vn/a/Bao-cao.pdf)"
    assert without_made_up_links(answer, "Nguồn: https://Congty.vn/a/") == answer
    assert without_made_up_links(answer, "không có nguồn") == "Báo cáo.pdf"


def test_the_target_name_stays_when_nothing_was_stored():
    answer = "[Tải về](sandbox:/mnt/data/B%C3%A1o%20c%C3%A1o.xlsx)"
    assert without_made_up_links(answer, stored=False) == "Tải về (Báo cáo.xlsx)"
    assert without_made_up_links(answer) == "Tải về"


@pytest.mark.parametrize(
    ("tool", "answer", "cleaned"),
    [
        ("file.edit_plan", f"Xong: [{NAME}](sandbox:/a.xlsx)", f"Xong: {NAME}"),
        ("code.run", "![Biểu đồ](a.png)", "*Biểu đồ*"),
        ("code.run", "[Nguồn.pdf](https://congty.vn/n.pdf)", None),
        ("web.search", f"[{NAME}](sandbox:/a.xlsx)", None),
        # Live 2026-12-28: a new deck was offered as "[a.pptx](sandbox:/mnt/data/a.pptx)".
        (
            "deck.create_pptx",
            f"Xong: **[{NAME}](sandbox:/a b.xlsx)**.",
            f"Xong: **{NAME}**.",
        ),
        ("doc.create_docx", "[a.docx](https://artifact-viewer.internal/1)", "a.docx"),
        ("sheet.create_xlsx", "[Nguồn.pdf](https://congty.vn/n.pdf)", None),
        # Nothing would be left to show: the answer path decides, as before.
        ("code.run", "![](a.png)", None),
    ],
)
def test_only_file_turns_are_cleaned(tool, answer, cleaned):
    result = SimpleNamespace(
        answer=answer,
        observations=(SimpleNamespace(tool=tool, text="ok"),),
        artifacts=("a",),
    )
    messages = [{"role": "user", "content": "Theo https://congty.vn, sửa giúp"}]
    assert routes.answer_without_made_up_links(result, messages) == cleaned


def test_a_link_of_an_earlier_answer_stays():
    link = "[Nghị định 30.pdf](https://vanban.example.vn/nd30.pdf)"
    result = SimpleNamespace(
        answer=f"Tệp đã tạo. Nguồn: {link}",
        observations=(SimpleNamespace(tool="doc.create_docx", text="ok"),),
        artifacts=("a",),
    )
    messages = [
        {"role": "user", "content": "Tìm nghị định 30"},
        {"role": "assistant", "content": f"Đây: {link}"},
        {"role": "user", "content": "Tạo file Word tóm tắt, nhắc lại link"},
    ]
    assert routes.answer_without_made_up_links(result, messages) is None
    assert routes.answer_without_made_up_links(result, messages[-1:])


STREAMED = (
    "Tôi sẽ vẽ [lại]:\n\n```python\nplt.show()  # ![a](b.png)\n```\n\n**Kết quả!** ok\n\n"
    "![Biểu đồ doanh thu](https://i.imgur.com/placeholder.png) *(sẽ được tạo)*\n"
    f"Tệp: [{NAME}](sandbox:/a.xlsx) và `x`"
)


@pytest.mark.parametrize("size", [1, 2, 3, 7, 50, 5000])
def test_a_streamed_answer_is_cleaned_the_same_way(size):
    links = LinkStream()
    pieces = [STREAMED[i : i + size] for i in range(0, len(STREAMED), size)]
    shown = [links.feed(piece) for piece in pieces]
    assert not any("imgur" in text or "sandbox" in text for text in shown)
    assert "".join([*shown, links.feed("", last=True)]) == without_made_up_links(
        STREAMED
    )


def frame(content=None, finish=None):
    choice = {"delta": {"content": content}} if content is not None else {"delta": {}}
    if finish:
        choice["finish_reason"] = finish
    return ("data: " + json.dumps({"choices": [choice]}) + "\n\n").encode()


def frames_of(tool, chunks):
    async def stream():
        for chunk in chunks:
            yield chunk

    async def collect():
        agent = SimpleNamespace(
            observations=(SimpleNamespace(tool=tool, text=""),), artifacts=()
        )
        messages = [{"role": "user", "content": "Vẽ biểu đồ"}]
        return [
            item async for item in routes.linkless_frames(stream(), agent, messages)
        ]

    return asyncio.run(collect())


CONTEXT = b"event: context\ndata: {}\n\n"
DONE = b"data: [DONE]\n\n"


def test_the_second_answer_call_is_cleaned_before_the_finish():
    """Development: two failed programs, then a streamed answer with an imgur picture."""
    chunks = [CONTEXT, frame("Xong.\n![Biểu"), frame(" đồ](https://i.imgur.com/p.png)")]
    out = frames_of("code.run", [*chunks, frame(finish="length"), DONE])
    assert "".join(map(routes.stream_delta_text, out)) == "Xong.\n*Biểu đồ*"
    assert out[0] == CONTEXT and out[-2:] == [frame(finish="length"), DONE]


def test_text_and_finish_in_one_frame_keep_the_reason():
    out = frames_of("code.run", [frame("![a](b.png)", finish="length"), DONE])
    choice = json.loads(out[0][6:])["choices"][0]
    assert (
        choice["delta"]["content"] == "*a* (b.png)"
        and choice["finish_reason"] == "length"
    )
    assert out[1:] == [DONE]


def test_a_cut_stream_still_shows_the_held_text():
    out = frames_of("code.run", [frame("Xong [a")])
    assert "".join(map(routes.stream_delta_text, out)) == "Xong [a"


def test_a_turn_without_files_streams_unchanged():
    chunks = [frame("[a.xlsx](sandbox:/a.xlsx)"), frame(finish="stop"), DONE]
    assert frames_of("web.search", chunks) == chunks


CARD = '```json\n{"file_url": "https://file.example.com/a.xlsx", "file_name": "a.xlsx"}\n```'


def test_a_made_up_card_of_a_file_goes():
    from apps.harness.answer_links import LinkStream, without_made_up_links

    assert without_made_up_links(f"Tổng là 5.\n\n{CARD}").strip() == "Tổng là 5."
    assert CARD in without_made_up_links(CARD, known="https://file.example.com/x")
    data = '```json\n{"name": "An", "age": 5}\n```'
    assert without_made_up_links(data) == data
    for answer in (
        f"Tổng là 5.\n\n{CARD}",
        f"Ví dụ:\n{data}\nHết.",
        f"{data}\n{CARD}\nHết.",
    ):
        stream = LinkStream()
        shown = "".join(stream.feed(letter) for letter in answer) + stream.feed(
            "", True
        )
        assert shown == without_made_up_links(answer)
