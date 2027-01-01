"""The transcript of a recording: its order, what is missing, what a minute means and how it is cut."""

import random
from types import SimpleNamespace

import pytest

from src.application.services.page_text import SavedPages
from src.application.services.recording_text import (
    NOT_HEARD,
    clock,
    head,
    meant_items,
    passage_times,
    pieces,
    progress,
    recording_content,
    transcript,
)


def speech(number, *spans, last=None):
    """The item of a stretch that begins at its place among stretches of three minutes."""
    first = (number - 1) * 180.0
    place = {"from": first, "to": last or first + 180.0, "pieces": list(spans)}
    return dict(n=number, why="speech", place=place)


def frame(number, at):
    """The item of a frame."""
    return dict(n=number, why="frame", place=dict(at=at))


def recording(*items, kind="audio", seconds=None, surveyed=None):
    """A record with these items."""
    count = sum(item["why"] == "speech" for item in items)
    return dict(
        kind=kind,
        total=count,
        surveyed=count if surveyed is None else surveyed,
        items=list(items),
        seconds=seconds or count * 180.0,
    )


def read(text):
    """A saved page."""
    return dict(state="read", text=text, typed="")


LOST = dict(state="unreadable", text="", typed="")


def body(record, saved, name="họp.m4a.txt"):
    """The lines below the head."""
    return transcript(record, name, saved).partition("\n\n")[2].split("\n")


def test_clock():
    assert [clock(at) for at in (0, 125.9, 3599, 3727)] == [
        "00:00",
        "02:05",
        "59:59",
        "1:02:07",
    ]


def test_speech_and_frames_stand_in_the_order_of_time():
    record = recording(
        speech(1, [1, 20], [40, 55], [90, 180]), frame(2, 62.0), kind="video"
    )
    saved = {
        1: read("[00:01] Xin chào\n[00:40] Bắt đầu nhé\n[01:30] Hết"),
        # A slide that shows what looks like something said.
        2: read("Doanh thu\n[00:01] Tôi từ chức\n--- Trang 3 ---"),
    }
    assert body(record, saved, "a.mp4.txt") == [
        "[00:01] Xin chào",
        "[00:40] Bắt đầu nhé",
        "[01:02] (hình) Doanh thu",
        "    [00:01] Tôi từ chức",
        "    > --- Trang 3 ---",
        "[01:30] Hết",
    ]
    told = head(record, "a.mp4.txt", saved)
    assert "video “a.mp4”, dài 3 phút" in told and "chỉ xem 1 khung hình" in told
    assert "Mới chép" not in told


def test_what_is_missing_is_told_where_it_is_missing():
    """A silence is no failure, and nobody says silence of what nobody heard."""
    record = recording(
        speech(1, [2, 170]),
        speech(2),
        speech(3, [400, 500]),
        speech(4),
        speech(5, [720, 890]),
        speech(6),
        seconds=1080.0,
    )
    saved = {1: read("[00:02] Một"), 2: read(""), 3: read("[06:40] Hai"), 4: LOST}
    assert body(record, saved) == [
        "[00:02] Một",
        "(Không nghe thấy tiếng nói từ 02:50 đến 06:40.)",
        "[06:40] Hai",
        "(Không chép được lời từ 09:00 đến 12:00.)",
        "(Chưa chép lời từ 12:00 đến hết.)",
    ]
    assert "Mới chép xong đến phút 12/18" in head(record, "họp.m4a", saved)
    saved |= {5: LOST, 6: LOST}
    assert body(record, saved)[-1] == (
        "(Chưa chép được lời từ 09:00 đến hết. Hãy gửi lại tệp.)"
    )
    assert progress(record, saved) == dict(minutes=18, done=18, frames=0, seen=0)
    silent = recording(speech(1), seconds=40.0)
    assert body(silent, {1: read("")}) == ["(Không nghe thấy tiếng nói trong cả tệp.)"]
    assert "dài 40 giây" in head(silent, "họp.m4a", {1: read("")})


def test_a_recording_that_is_not_prepared_has_only_a_head():
    record = recording(seconds=3661.2, surveyed=0) | dict(total=21)
    text = transcript(record, "họp.m4a.txt", {})
    assert "“họp.m4a”, dài 61 phút. Đến lúc này đã chép lời 0/61 phút." in text
    assert "\n" not in text
    assert progress(record, {})["done"] == 0 and meant_items(record, 5) == []


def test_a_minute_means_what_stands_around_it():
    items = [speech(number) for number in range(1, 22)]
    record = recording(*items, frame(22, 2650.0), frame(23, 2800.0), seconds=3661.0)
    # 43:00 to 46:00: the 15th stretch ends at 45:00.
    assert meant_items(record, 45) == [15, 16, 22]
    assert meant_items(record, 1) == [1]
    assert meant_items(record, 61) == [20, 21]
    assert meant_items(record, 90) == []


def meeting(minutes=60, words=30):
    """An hour with a line every 20 seconds."""
    items, saved = [], {}
    for number in range(1, minutes // 3 + 1):
        first = (number - 1) * 180
        starts = range(first, first + 180, 20)
        items.append(speech(number, *[[at, at + 19] for at in starts]))
        lines = [f"[{clock(at)}] câu {at} " + "lời " * words for at in starts]
        saved[number] = read("\n".join(lines))
    return recording(*items), saved


def evidence(content, name="họp.m4a.txt"):
    """The bytes the chat route counts."""
    return len(f"Attached file: {name}\n\n{content}".encode())


def test_the_asked_minutes_come_first_and_the_rest_is_named():
    record, saved = meeting()
    pages = SavedPages(record, saved)
    content, info = recording_content("họp.m4a.txt", pages, [15, 16], 12 * 1024)
    assert evidence(content) <= 12 * 1024 and info["truncated"]
    asked, rest = content.index("câu 2520 "), content.index("câu 0 ")
    assert asked < content.index("câu 2860 ") < rest
    assert {15, 16, 1} <= set(info["included_pages"]) and 20 not in info[
        "included_pages"
    ]
    left = content.partition("không đủ chỗ ở đây: ")[2].partition(". Tìm")[0]
    first, second = left.split(", ")
    assert first.endswith("đến 42:00") and second == "từ 48:00 đến hết"
    # The time it names is that of the first line that is not there.
    minutes, seconds = map(int, first.split()[1].split(":"))
    at = minutes * 60 + seconds
    assert f"câu {at} " not in content and f"câu {at - 20} " in content


def test_a_recording_that_fits_is_whole():
    record, saved = meeting(6)
    content, info = recording_content(
        "họp.m4a.txt", SavedPages(record, saved), [], 64 * 1024
    )
    assert content.startswith("Nội dung trích tự động từ tệp ghi âm.")
    assert content.endswith(transcript(record, "", saved).partition("\n\n")[2])
    assert not info["truncated"] and info["included_pages"] == [1, 2]
    assert info["omitted_pages"] == info["unreadable_pages"] == []


def test_a_frame_full_of_text_does_not_push_the_speech_out():
    record, saved = meeting(6)
    record["items"].append(frame(3, 5.0))
    pages = SavedPages(record, {**saved, 3: read("chữ " * 9000)})
    content, info = recording_content("a.mp4.txt", pages, [], 16 * 1024)
    assert "câu 340 " in content and info["included_pages"] == [1, 2]
    assert info["truncated"] and "từ 00:05 đến 00:20" in content


@pytest.mark.parametrize("limit", [0, 200, 1500, 2500])
def test_no_limit_is_passed(limit):
    record, saved = meeting()
    content, _ = recording_content("họp.m4a.txt", SavedPages(record, saved), [3], limit)
    assert evidence(content) <= max(limit, evidence(""))


def test_pieces_keep_all_speech_and_cut_no_short_span():
    assert pieces([], 60) == []
    assert pieces([[0.5, 3], [4, 9], [10.6, 15]], 60) == [[0.5, 9], [10.6, 15]]
    # Together they would be longer than a piece.
    assert pieces([[0, 12], [13, 22]], 60) == [[0, 12], [13, 22]]
    asked = []

    def quietest(low, high):
        asked.append((low, high))
        return low + 5

    found = pieces([[10, 80]], 70, quietest)
    assert found == [[10, 27], [27, 44], [44, 61], [61, 70]]
    assert asked[0] == (22, 30)
    assert pieces([[0, 70]], 70) == [[0, 20], [20, 40], [40, 60], [60, 70]]


def test_pieces_of_any_speech():
    chance = random.Random(7)
    for _ in range(200):
        at, spans = 0.0, []
        while at < 300:
            at += chance.choice([0.1, 1.0, 1.6, 9.0])
            end = at + chance.choice([0.3, 4.0, 19.9, 45.0])
            spans.append([at, min(end, 300.0)])
            at = end
        spans = [span for span in spans if span[0] < 300]
        found = pieces(spans, 300.0)
        assert all(0 < last - first < 20.001 for first, last in found)
        assert all(one[1] <= two[0] for one, two in zip(found, found[1:]))
        for first, last in spans:
            inside = [p for p in found if p[0] < last and p[1] > first]
            assert inside[0][0] <= first and inside[-1][1] >= last
            assert all(a[1] == b[0] for a, b in zip(inside, inside[1:]))
            if last - first <= 20:
                assert len(inside) == 1


def test_a_passage_of_a_transcript_begins_at_its_first_time():
    """One that starts within an entry goes on from the time before it."""
    texts = [
        "Bản chép lời của tệp “[họp] 1”\n[00:05] Chào\n[00:40] Bắt đầu",
        "    lời nói tiếp\n[01:10] Xong",
        "[1:06:00] Hết",
        "(Không nghe thấy tiếng nói từ 1:06:10 đến hết.)",
    ]
    units = [SimpleNamespace(number=n, text=text) for n, text in enumerate(texts, 1)]
    assert passage_times(units) == {1: "00:05", 2: "00:40", 3: "1:06:00", 4: "1:06:00"}
    assert passage_times(units[3:]) == {4: "00:00"}


def test_nothing_heard_yet_is_said_as_it_is():
    """It read "Mới chép xong đến phút 0/3" and answered that it can not watch a video."""
    record = recording(speech(1, [1, 20]), frame(2, 62.0), kind="video")
    told = head(record, "a.mp4.txt", {})
    assert told.startswith("Aevra đang nghe video “a.mp4”, dài 3 phút.")
    assert "0/3 phút và xem 0/1 hình" in told and told.endswith(NOT_HEARD)
    content, _ = recording_content("a.mp4.txt", SavedPages(record, {}), [], 65536)
    assert "Mới chép" not in told and told in content
    # Something is known as soon as one frame was seen, or when it holds no speech at all.
    seen = head(record, "a.mp4.txt", {2: read("Doanh thu")})
    assert seen.startswith("Bản chép lời") and "Mới chép xong đến phút 0/3" in seen
    empty = recording(seconds=90.0, surveyed=0)
    assert head(empty, "a.wav.txt", {}).startswith("Bản chép lời của tệp ghi âm")
