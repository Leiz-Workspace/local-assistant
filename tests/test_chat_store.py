"""Test the conversations kept on the server: privacy, limits, deletion, search and records."""

import os
from pathlib import Path
from uuid import uuid4

import pytest

from src.infrastructure import chat_store as module
from src.infrastructure.chat_store import ChatStore, ChatStoreError

DAY = 24 * 3600 * 1000
NOW = 1_798_600_000_000
RECORD = dict(
    topic="Thuê kho Gia Lâm",
    points=["Chốt giá thuê 17.500.000 đồng một tháng."],
    other_words=["nhà xưởng"],
    files=["bao-gia.xlsx"],
    first=NOW,
    last=NOW,
    questions=2,
)


class Clock:
    """A clock the test moves."""

    def __init__(self):
        """Start at a fixed time."""
        self.now = NOW

    def __call__(self):
        """Return the time in milliseconds."""
        return self.now


@pytest.fixture
def clock():
    """One clock per test."""
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    """An open store that ignores how full this machine is."""
    made = ChatStore(tmp_path / "state-chats", clock, reserve_bytes=0)
    yield made
    made.close()


def chat_row(identifier, **values):
    """A conversation as the page stores it."""
    return dict(id=identifier, title="Kho", createdAt=NOW, savedAt=NOW) | values


def message(identifier, text, role="user", chat="c1", **values):
    """A message as the page stores it."""
    row = dict(id=identifier, convId=chat, role=role, content=text, parent=None)
    return row | dict(createdAt=NOW, savedAt=NOW) | values


def add(store, owner, *rows, chat="c1", **values):
    """Keep a conversation with these messages; return its revision."""
    store.open(owner, create=True)
    rev = store.merge(owner, chat, row=chat_row(chat, **values))["rev"]
    return store.add_messages(owner, chat, rev, rows)["rev"] if rows else rev


def pair(number, question, answer, chat="c1", at=NOW, **values):
    """A question and its answer."""
    first = message(f"q{number}", question, chat=chat, createdAt=at, **values)
    return first, message(
        f"a{number}", answer, "assistant", chat, createdAt=at + 1, parent=f"q{number}"
    )


def on_disk(store):
    """Every byte the store keeps."""
    return b"".join(
        path.read_bytes() for path in Path(store.root).rglob("*") if path.is_file()
    )


def refused(code, call, *arguments, **options):
    """Assert that a call is refused with this code."""
    with pytest.raises(ChatStoreError) as error:
        call(*arguments, **options)
    assert error.value.code == code


def test_nothing_is_kept_before_it_is_switched_on_and_accounts_never_mix(store):
    owner, other = uuid4(), uuid4()
    assert store.open(owner) is False
    assert store.listing(owner)["on"] is False and os.listdir(store.root) == []
    refused("chat_store_off", store.merge, owner, "c1", row=chat_row("c1"))
    add(store, owner, message("m1", "Giá thuê kho HD-2207"))
    store.open(other, create=True)
    assert store.listing(other)["chats"] == []
    assert store.search(other, "HD-2207") == [] and store.latest(other, 8) == []
    refused("chat_not_found", store.merge, other, "c1")
    assert store.delete(other, [("c1", 0)]) == 0
    assert store.search(owner, "HD-2207")[0].id == "c1"


def test_a_restart_keeps_everything(store, clock):
    owner = uuid4()
    add(store, owner, message("m1", "Xin chào"))
    before = store.listing(owner)
    store.close()
    refused("chat_store_unavailable", store.listing, owner)
    again = ChatStore(store.root, clock, reserve_bytes=0)
    assert again.listing(owner) == before
    assert again.merge(owner, "c1")["messages"] == [message("m1", "Xin chào")]
    again.close()


@pytest.mark.parametrize("way", ["edited", "message", "chat", "store"])
def test_removed_text_leaves_the_disk(store, way):
    """In the rows, in the index and in the record that was written from it."""
    owner = uuid4()
    secret = "matkhaubimat"
    noise = [message(f"n{i}", f"noise{i} " * 40) for i in range(60)]
    rev = add(store, owner, message("m1", secret), message("m2", "khác"), *noise)
    assert store.save_record(owner, "c1", rev, RECORD | dict(topic=secret + "2"))
    assert secret.encode() in on_disk(store)
    if way == "edited":
        rows = [message("m1", "đã sửa", savedAt=NOW + 1)]
        store.add_messages(owner, "c1", rev, rows)
    elif way == "message":
        store.merge(owner, "c1", gone=["m1"])
    elif way == "chat":
        assert store.delete(owner, [("c1", rev)]) == 1
    else:
        assert store.drop(owner) is True
    assert secret.encode() not in on_disk(store)
    listing = store.listing(owner)
    if way == "store":
        # No device may take this for a deletion of its own conversations.
        assert listing["on"] is False and os.listdir(store.root) == []
    else:
        assert (listing["chats"][0][2] is not None) == (way == "chat")
        assert [found.record for found in store.latest(owner, 8)] in ([], [None])


def test_a_new_file_never_looks_like_the_one_before_it(store):
    owner = uuid4()
    add(store, owner)
    before = store.listing(owner)
    store.drop(owner)
    add(store, owner)
    assert store.listing(owner)["chats"] == before["chats"]
    assert store.listing(owner)["store"] != before["store"]


def test_what_does_not_fit_is_refused_and_deleting_still_works(store, monkeypatch):
    owner = uuid4()
    rev = add(store, owner, message("m1", "một"))
    huge = message("m2", "x" * module.MESSAGE_BYTES)
    refused("chat_row_too_large", store.add_messages, owner, "c1", rev, [huge])
    store.quota = 100_000
    rows = [message("m3", "hai"), message("m4", "x" * 100_000)]
    refused("chat_store_full", store.add_messages, owner, "c1", rev, rows)
    assert [row["id"] for row in store.merge(owner, "c1")["messages"]] == ["m1"]
    monkeypatch.setattr(module, "MAX_CHATS", 1)
    refused("chat_store_full", store.merge, owner, "c2", row=chat_row("c2"))
    assert store.delete(owner, [("c1", rev)]) == 1
    store.merge(owner, "c2", row=chat_row("c2"))
    store.reserve = 2**62
    refused(
        "chat_store_full", store.merge, owner, "c2", row=chat_row("c2", savedAt=NOW + 1)
    )


@pytest.mark.parametrize(
    "fault", ["link", "open file", "open folder", "damaged", "later"]
)
def test_a_file_that_is_not_ours_alone_is_refused_for_that_account_only(
    store, tmp_path, fault
):
    owner, other = uuid4(), uuid4()
    add(store, owner)
    add(store, other)
    folder = os.path.join(store.root, str(owner))
    path = os.path.join(folder, module.FILE)
    if fault == "link":
        os.rename(path, tmp_path / "elsewhere.db")
        os.symlink(tmp_path / "elsewhere.db", path)
    elif fault == "open file":
        os.chmod(path, 0o644)
    elif fault == "open folder":
        os.chmod(folder, 0o755)
    elif fault == "damaged":
        with open(path, "r+b") as stream:
            stream.write(b"not a database at all")
    else:
        db = module.sqlite3.connect(path)
        db.execute("PRAGMA user_version=2")
        db.close()
    refused("chat_store_unavailable", store.listing, owner)
    assert store.listing(other)["on"] is True
    assert store.due(NOW + DAY) is None
    if fault == "damaged":
        # The user can still have it deleted.
        assert store.drop(owner) is True and store.listing(owner)["on"] is False


def test_a_long_conversation_comes_in_parts_that_always_move_on(store, monkeypatch):
    owner = uuid4()
    add(store, owner, *(message(f"m{i}", "x" * 300) for i in range(5)))
    monkeypatch.setattr(module, "ANSWER_BYTES", 1000)
    have, answers = {}, []
    while not answers or answers[-1]["more"]:
        answers.append(store.merge(owner, "c1", have=list(have.items())))
        have |= {row["id"]: row["savedAt"] for row in answers[-1]["messages"]}
        assert answers[-1]["messages"] and len(answers) < 9
    assert sorted(have) == ["m0", "m1", "m2", "m3", "m4"] and len(answers) > 1
    assert [answer["done"] for answer in answers] == [False] * (len(answers) - 1) + [
        True
    ]


def test_a_row_the_page_cannot_have_sent_right_is_still_kept_or_refused(store):
    """Half an emoji, and a number that JSON does not know."""
    owner = uuid4()
    rev = add(store, owner, message("m1", "nửa \ud83d chữ"), title="\ud83d")
    assert store.merge(owner, "c1")["messages"][0]["content"] == "nửa ? chữ"
    rows = [message("m2", "x", usage=float("nan"))]
    refused("chat_request_invalid", store.add_messages, owner, "c1", rev, rows)


def test_search_finds_words_codes_and_dates(store):
    owner = uuid4()
    long = "Đoạn mở đầu dài dòng. " * 200
    add(
        store,
        owner,
        *pair(
            1, "Giá thuê kho?", long + "Chốt 17.500.000 đồng cho kho Gia Lâm." + long
        ),
        title="Báo giá thuê kho",
    )
    add(
        store,
        owner,
        *pair(2, "Hợp đồng HD-2207 ở đâu?", "Trong tệp.", "c2", NOW + 9 * DAY),
        chat="c2",
        title="Hợp đồng",
    )
    (found,) = store.search(owner, "gia lam 17.500.000")
    assert (found.id, found.title, found.at) == ("c1", "Báo giá thuê kho", NOW + 1)
    (passage,) = found.pairs
    assert passage["at"] == NOW and passage["user"] == "Giá thuê kho?"
    assert "Chốt 17.500.000 đồng cho kho Gia Lâm." in passage["assistant"]
    assert len(passage["assistant"]) < 3020
    assert [chat.id for chat in store.search(owner, ['HD-2207" OR "', "xyz"])] == ["c2"]
    assert store.search(owner, "HD-2207", skip="c2") == []
    # Nothing in the asked days: better an older one than none.
    assert [chat.id for chat in store.search(owner, "kho", since=NOW + DAY)] == ["c1"]
    assert [chat.id for chat in store.search(owner, "kho tệp", since=NOW + DAY)] == [
        "c2"
    ]
    assert store.search(owner, "?!") == [] and store.search(owner, "mèo") == []
    assert [chat.id for chat in store.latest(owner, 8)] == ["c2", "c1"]
    assert [chat.id for chat in store.latest(owner, 8, skip="c2")] == ["c1"]
    assert [chat.id for chat in store.latest(owner, 8, since=NOW + DAY)] == ["c2"]


def test_the_best_answer_keeps_its_table(store):
    """Live 2027-01-01: of six contracts the last one, the largest, was cut off."""
    owner = uuid4()
    rows = [f"| HĐ-{n} | Công ty số {n} | {n}.000.000 đồng | 2026 |" for n in range(60)]
    asked = "Liệt kê hợp đồng của mảng Dự án"
    add(store, owner, *pair(1, asked, "\n".join(rows[:40])), title=asked)
    again = pair(3, asked, "\n".join(rows[:40]), "c3")
    add(store, owner, *again, chat="c3", title="Mảng Dự án")
    best, second = store.search(owner, "hợp đồng mảng Dự án của tôi")
    assert {best.id, second.id} == {"c1", "c3"}
    assert best.pairs[0]["assistant"].endswith(rows[39])
    assert len(second.pairs[0]["assistant"]) < 1520


def test_an_answer_that_only_repeats_another_chat_comes_after_it(store):
    """Live 2027-01-01: the second time the same was asked, the poor first answer won."""
    owner = uuid4()
    asked = "Hôm trước tôi hỏi hợp đồng mảng Dự án, hợp đồng nào lớn nhất?"
    add(store, owner, *pair(1, "Liệt kê hợp đồng mảng Dự án", "HĐ-127: 1.621.000.000"))
    for number in range(2, 6):
        name = f"c{number}"
        rows = pair(number, asked, "HĐ-125 lớn nhất.", name, NOW + number)
        rows[1]["earlierChats"] = [{"id": "c1", "title": "Hợp đồng", "at": NOW}]
        add(store, owner, *rows, chat=name, title=asked)
    found = store.search(owner, asked)
    assert found[0].id == "c1" and len(found) == 3
    assert "HĐ-127" in found[0].pairs[0]["assistant"]
    # Without the first one, what was told of it is still found.
    assert store.search(owner, asked, skip="c1")[0].pairs


def test_a_passage_brings_the_question_that_corrects_it(store):
    owner = uuid4()
    add(
        store,
        owner,
        *pair(1, "Tiền thuê kho Gia Lâm là 17,5 triệu một tháng", "Đã ghi."),
        *pair(2, "À nhầm, 18 triệu mới đúng", "Vâng.", at=NOW + 10),
        *pair(3, "Cảm ơn", "Không có gì.", at=NOW + 20),
        *pair(4, "Tiền thuê kho Đông Anh thì sao?", "Chưa rõ.", at=NOW + 30),
        *pair(5, "Lấy 9 triệu", "Vâng.", at=NOW + 40),
    )
    (found,) = store.search(owner, "tiền thuê kho")
    assert [passage["user"] for passage in found.pairs] == [
        "Tiền thuê kho Gia Lâm là 17,5 triệu một tháng",
        "À nhầm, 18 triệu mới đúng",
        "Tiền thuê kho Đông Anh thì sao?",
        "Lấy 9 triệu",
    ]


def test_a_conversation_somebody_went_on_with_is_not_deleted(store):
    owner = uuid4()
    rev = add(store, owner, *pair(1, "một", "hai"))
    # A new title elsewhere is no reason to keep it, a new message is.
    row = chat_row("c1", title="Mới", savedAt=NOW + 1)
    renamed = store.merge(owner, "c1", row=row)["rev"]
    store.add_messages(owner, "c1", renamed, [message("q2", "việc của ba ngày sau")])
    assert store.delete(owner, [("c1", rev)]) == 0
    assert len(store.merge(owner, "c1")["messages"]) == 3
    rev = add(store, owner, message("m1", "xong", chat="c2"), chat="c2")
    row = chat_row("c2", title="Mới", savedAt=NOW + 1)
    store.merge(owner, "c2", row=row)
    assert store.delete(owner, [("c2", rev)]) == 1


def test_a_record_is_found_by_words_nobody_wrote_in_the_chat(store):
    owner = uuid4()
    rev = add(store, owner, *pair(1, "Chỗ để hàng?", "Gia Lâm."))
    assert store.search(owner, "nha xuong") == []
    store.save_record(owner, "c1", rev, RECORD)
    (found,) = store.search(owner, "nha xuong")
    assert found.record == RECORD and found.pairs == []


def test_a_record_is_due_once_after_a_quiet_quarter_of_an_hour(store, clock):
    owner, other = uuid4(), uuid4()
    rev = add(store, owner, *pair(1, "một", "hai"))
    assert store.due(NOW + DAY) is None
    rev = store.add_messages(owner, "c1", rev, pair(2, "ba", "bốn"))["rev"]
    assert store.due() is None
    clock.now += module.SETTLED_MS
    job = (str(owner), "c1", rev)
    assert store.due() == job and store.due(leave={job}) is None
    # Accounts take turns.
    rows = [*pair(1, "một", "hai"), *pair(2, "ba", "bốn")]
    add(store, other, *rows)
    clock.now += module.SETTLED_MS
    turns = [store.due()[0] for _ in range(4)]
    assert turns[0] != turns[1] and turns[:2] == turns[2:]
    assert store.save_record(owner, "c1", rev, RECORD)
    # A new title is nothing to write about, a new message is.
    row = chat_row("c1", title="Mới", savedAt=NOW + 1)
    rev = store.merge(owner, "c1", row=row)["rev"]
    clock.now += module.SETTLED_MS
    assert {store.due()[0] for _ in range(2)} == {str(other)}
    rev = store.add_messages(owner, "c1", rev, [message("q3", "năm")])["rev"]
    clock.now += module.SETTLED_MS
    assert (str(owner), "c1", rev) in {store.due() for _ in range(2)}
    found = store.transcript(owner, "c1")
    assert found["record"] == RECORD and found["questions"] == 3
    assert found["messages"] == [("user", "năm", [])]


def test_a_record_of_what_has_changed_meanwhile_is_not_kept(store):
    owner = uuid4()
    rev = add(store, owner, *pair(1, "một", "hai"))
    store.merge(owner, "c1", gone=["q1"])
    assert store.save_record(owner, "c1", rev, RECORD) is False
    store.delete(owner, [("c1", rev)])
    assert store.save_record(owner, "c1", rev, RECORD) is False
    assert store.transcript(owner, "c1") is None
    assert "Gia Lâm".encode() not in on_disk(store)


def test_what_a_search_found_is_known_to_stand_or_not(store):
    owner = uuid4()
    rev = add(store, owner, *pair(1, "một", "hai"))
    assert store.standing(owner, ["c1", "c2"]) == {"c1": [rev, False]}
    store.save_record(owner, "c1", rev, RECORD)
    assert store.standing(owner, ["c1"]) == {"c1": [rev, True]}
    assert store.standing(uuid4(), ["c1"]) == {}
    changed = store.merge(owner, "c1", gone=["q1"])["rev"]
    assert changed != rev and store.standing(owner, ["c1"])["c1"][0] == changed
    store.delete(owner, [("c1", changed)])
    assert store.standing(owner, ["c1"]) == {}
