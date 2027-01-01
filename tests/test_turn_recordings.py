"""A recording in a chat turn: the asked minutes, what is still to be heard, and no change without one."""

import pytest

from apps.harness import turn_pages
from apps.harness.routes import as_read
from apps.harness.turn_recordings import Recording
from src.application.services.page_text import SavedPages, read_lines, unread_lines
from tests.test_turn_pages import chat, named, sent, world  # noqa: F401

STUB = "Aevra: bản chép lời của tệp ghi âm.\nSHA-256 của tệp gốc: "


def speech(number):
    """The item of the three minutes of speech with this number."""
    start = (number - 1) * 180.0
    place = {"from": start, "to": start + 180, "pieces": [[start, start + 175]]}
    return dict(n=number, why="speech", place=place)


def recorded(world, name, items, seconds, *, surveyed=None, heard=(), text=None):  # noqa: F811
    """Keep the stub of a recording with its record; ``heard`` are the items written down."""
    row = world.store.put(
        world.owner, (STUB + name).encode(), name=f"{name}.txt", kind="files"
    )
    kind = "video" if name.endswith("mp4") else "audio"
    total = sum(item["why"] == "speech" for item in items) or 1
    surveyed = total if surveyed is None else surveyed
    world.pages.open_record(
        world.owner, row["sha256"], kind, total, surveyed, items, [], seconds=seconds
    )
    for number in heard:
        mark = (number - 1) * 3
        world.save(row, number, f"[{mark:02d}:05] " + (text or f"Lời đoạn {number}"))
    return row


@pytest.mark.asyncio
async def test_the_asked_minute_comes_first_and_the_turn_reads_no_speech(world):  # noqa: F811
    """What is said there goes to the top of a text that has no room for all of it."""
    items = [speech(n) for n in range(1, 21)]
    long = "nội dung cuộc họp " * 400
    row = recorded(world, "họp.m4a", items, 3600.0, heard=range(1, 21), text=long)
    world.reply = named((1, 45))
    body = await world.refresh(chat("Phút 45 nói gì?", [sent(row)]))
    assert body.attachments[0].cut
    body, told = await world.turn(body)
    text = body.attachments[0].content
    shown = text.partition("--- Đoạn được hỏi ---")[2]
    assert shown.lstrip().startswith("[42:05]") and "[45:05]" in shown
    assert "file.grep" in text and body.attachments[0].cut
    assert told == world.read == world.jobs.asked == []
    assert world.note == ""


@pytest.mark.asyncio
async def test_a_minute_not_heard_yet_is_told_in_minutes(world):  # noqa: F811
    """The numbers of the items never reach the user, and nobody is asked to read speech."""
    items = [speech(n) for n in range(1, 21)]
    row = recorded(world, "họp.m4a", items, 3600.0, heard=range(1, 9))
    world.reply = named((1, 45))
    await world.turn(chat("Phút 45 nói gì?", [sent(row)]))
    assert "chưa chép lời phút 42–48 của “họp.m4a”" in world.note
    assert world.jobs.asked == []
    world.reply = named(need="whole")
    await world.turn(chat("Tóm tắt cuộc họp", [sent(row)]))
    assert "mới chép lời được 24/60 phút của “họp.m4a”" in world.note
    # Not about the recording: a page of another file is.
    pdf = world.keep("a", saved=[1, 2, 3])
    world.reply = named((2, 2))
    await world.turn(chat("Trang 2 nói gì?", [sent(row), sent(pdf)]))
    assert "họp" not in world.note


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [named(need="whole"), named((1, 5))])
async def test_a_recording_nobody_listened_to_yet_is_not_answered_in_silence(
    world,  # noqa: F811
    reply,
):
    """Without a single item the answer still says that nothing was heard."""
    row = recorded(world, "họp.m4a", [], 3600.0, surveyed=0)
    world.reply = reply
    await world.turn(chat("Tóm tắt cuộc họp", [sent(row)]))
    assert "mới chép lời được 0/60 phút của “họp.m4a”" in world.note


@pytest.mark.asyncio
async def test_a_name_finds_its_place_in_an_earlier_recording(world):  # noqa: F811
    """A code said once leads to its minutes, though nobody named them."""
    items = [speech(n) for n in range(1, 21)]
    row = recorded(
        world, "họp.m4a", items, 3600.0, heard=range(1, 15), text="ừ " * 4000
    )
    world.save(row, 15, "[42:10] Chốt theo công văn 303/UBND nhé")
    world.reply = named(need="whole")
    # The client's text of a file it could only send in part.
    body, _ = await world.turn(
        chat("Công văn 303/UBND nói gì?", earlier=[sent(row, cut=True)])
    )
    shown = body.earlier_files[0].content.partition("--- Đoạn được hỏi ---")[2]
    assert shown.lstrip().startswith("[42:10] Chốt")
    assert "ở phút 42–45 của “họp.m4a” (tệp mới chép lời được 45/60 phút)" in world.note


@pytest.mark.asyncio
async def test_the_page_worker_gets_the_frames_of_the_asked_minute_only(world):  # noqa: F811
    """Speech is heard elsewhere; a frame is read like a page."""
    items = [speech(1), speech(2)]
    items += [dict(n=3, why="frame", place=dict(at=65.0))]
    items += [dict(n=4, why="frame", place=dict(at=300.0))]
    row = recorded(world, "a.mp4", items, 360.0)
    world.reply = named((1, 1))
    _, told = await world.turn(chat("Phút 1 chiếu gì?", [sent(row)]))
    assert told == [] and world.jobs.asked == [(row["sha256"], [3])]
    assert "chưa chép lời phút 0–3 và chưa xem hình ở phút 1–2" in world.note


@pytest.mark.asyncio
async def test_the_closed_question_changes_only_with_a_recording(world):  # noqa: F811
    """Without one it is byte for byte the measured question."""
    pdf, deck = (
        world.keep("a", saved=[1]),
        world.keep(
            "b.pptx",
            items=[dict(n=1, why="picture", place=dict(slide=2))],
            native=[[1, None, ["chữ"]], [2, None, ["chữ"]]],
        ),
    )
    await world.turn(chat(files=[sent(pdf)]))
    await world.turn(chat(files=[sent(pdf), sent(deck)]))
    plain, units = (question for question, _ in world.questions)
    assert plain.startswith(turn_pages.QUESTION) and "minute" not in plain + units
    row = recorded(world, "họp.m4a", [speech(1)], 180.0)
    await world.turn(chat(files=[sent(row), sent(pdf)]))
    await world.turn(chat(files=[sent(row), sent(deck)]))
    alone, both = world.questions[2:]
    assert (
        alone[0].startswith(turn_pages.QUESTION) and "phút 12 is 12 to 12" in alone[0]
    )
    rows = both[1]["properties"]["pages"]["items"]["properties"]
    assert rows["unit"]["enum"] == ["minute", "picture", "slide"]


@pytest.mark.asyncio
async def test_an_ordinary_small_text_stays_a_text(world):  # noqa: F811
    """A file that merely looks like a stub is left to the browser's words."""
    row = world.store.put(world.owner, STUB.encode(), name="a.m4a.txt", kind="files")
    body = chat(files=[sent(row)])
    assert await world.refresh(body) is body
    assert world.jobs.wanted == []


def test_page_lines_say_nothing_of_a_recording():
    """Its own head tells what is missing; "Hình 1–20 chưa đọc" would be wrong."""
    record = dict(kind="audio", total=2, surveyed=2, seconds=360.0)
    pages = SavedPages(record | dict(items=[speech(1), speech(2)]), {})
    assert read_lines(pages) == unread_lines(pages) == unread_lines(pages, [1]) == []
    assert not pages.complete
    file = Recording(
        as_read(chat(files=[dict(name="a.m4a.txt", content="x")]).attachments[0]),
        "0" * 64,
        pages,
        [],
        None,
    )
    assert file.name == "a.m4a" and file.told() == {"minutes": 6}
    assert file.places([1, 2]) == "phút 0–6"
