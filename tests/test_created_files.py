"""A follow-up edit opens the file the assistant created, and never claims one it lacks."""

import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from apps.harness import edit_plan_tool, routes
from src.application.services.created_files import (
    NO_FILE_ANSWER,
    NO_NEW_FILE_ANSWER,
    asks_created_edit,
    claims_file_edit,
    newest_versions,
    offers_unknown_file,
    plain_messages,
)
from src.application.services.file_turn_answer import (
    CREATED_KEPT,
    ORIGINAL_KEPT,
    decide_guarded,
    status_line,
    turn_facts,
)
from tests.test_agent_file_code import store, upload  # noqa: F401

NAME = "Noi quy chung cu.docx"
MADE = f'Đã tạo tệp Word "{NAME}" với ba câu.'


@pytest.mark.parametrize(
    "text",
    [
        f'Sửa file "{NAME}" vừa tạo: đổi câu về hút thuốc',
        "sửa noi quy chung cu giúp tôi, thêm một câu",
        "đổi câu 2 thành cấm hút thuốc",
        "doi cau 2 thanh cam hut thuoc",
        "thêm một mục về thú cưng vào cuối",
        "sửa lại tệp vừa tạo giúp mình được không?",
        "thêm cột ghi chú vào file excel vừa tạo",
        'đổi "A" thành "B"',
        "bỏ dòng cuối đi",
        "in đậm tiêu đề",
    ],
)
def test_a_follow_up_edit_means_the_created_file(text):
    assert asks_created_edit(text, [NAME], MADE)


@pytest.mark.parametrize(
    "text",
    [
        "kể thêm về phòng cháy",
        "thêm một câu hỏi nữa về phòng cháy",
        "cập nhật giá vàng hôm nay",
        "ghi nhớ là tôi thích trà",
        "đổi 5 USD sang VND",
        "sửa lỗi code python này",
        "sửa bài thơ trên cho hay hơn",
        "chuyển file word đó sang pdf",
        "đổi file sang định dạng xlsx",
        "tóm tắt tệp vừa tạo",
        "thay đổi khí hậu là gì?",
        "cảm ơn",
        "",
        None,
    ],
)
def test_an_ordinary_message_keeps_its_turn(text):
    assert not asks_created_edit(text, [NAME], MADE)


def test_a_part_means_the_file_only_right_after_it_was_given():
    assert not asks_created_edit("đổi câu 2 thành cấm", [NAME], "Hà Nội là thủ đô.")
    assert not asks_created_edit("đổi câu 2 thành cấm", [], MADE)


def test_a_new_file_request_edits_only_a_named_file():
    assert not asks_created_edit("tạo thêm một file word", [NAME], MADE, True)
    assert asks_created_edit(f"tạo bản mới, sửa {NAME}", [NAME], MADE, True)


def test_only_the_newest_version_stays_unless_the_older_one_is_named():
    rows = [
        (3, "artifacts", "Bao cao - bản sửa 2.docx"),
        (2, "artifacts", "Bao cao - bản sửa.docx"),
        (4, "artifacts", "Bao cao.xlsx"),
        (1, "files", "Bao cao.docx"),
    ]

    def ids(text):
        return [row[0] for row in newest_versions(rows, text)]

    assert ids("đổi câu 2") == [3, 4]
    assert ids("sửa Bao cao.docx") == [3, 4, 1]
    assert ids("sửa bản gốc") == [3, 2, 4, 1]
    twice = [(2, "artifacts", NAME), (1, "artifacts", NAME)]
    assert newest_versions(twice, f"sửa {NAME}") == twice[:1]


def test_a_claimed_file_edit():
    ask = f'Sửa file "{NAME}": đổi câu 2'
    assert claims_file_edit(ask, f'Tôi đã cập nhật nội quy trong tệp "{NAME}".')
    assert claims_file_edit(ask, "Xong. **Đã sửa** file theo yêu cầu.")
    assert not claims_file_edit(ask, "Tôi chưa sửa được tệp nào.")
    assert not claims_file_edit(ask, "Bạn hãy gửi lại tệp.")
    assert not claims_file_edit("Sửa câu này giúp tôi", "Đã sửa: file hỏng.")


# --- the turn's inputs -----------------------------------------------------------------------


def created(kept, owner, name, content=b"PK made"):
    return kept.put(owner, content, name=name, source="tool")


def turn_of(kept, owner, text, *, made=(), files=(), attachments=(), state=None):
    body = routes.ChatInput(
        messages=[
            {"role": "user", "content": "Tạo file word nội quy"},
            {"role": "assistant", "content": MADE},
            {"role": "user", "content": text},
        ],
        conversation_file_ids=[row["id"] for row in files],
        conversation_artifact_ids=[row["id"] for row in made],
        attachments=list(attachments),
    )
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(artifact_store=kept)),
        state=SimpleNamespace(**(state or {})),
    )
    return routes.turn_file_code_inputs(request, owner, body)


def test_an_edit_mounts_the_created_file(store):  # noqa: F811
    owner = uuid4()
    row = created(store, owner, NAME)
    (found,) = turn_of(store, owner, "đổi câu 2 thành cấm hút thuốc", made=[row])
    assert (found.name, found.id, found.kind) == (NAME, row["id"], "artifacts")
    assert found.earlier
    assert turn_of(store, owner, "kể thêm về phòng cháy", made=[row]) == ()
    # An edit command is an edit whatever its words.
    (found,) = turn_of(
        store, owner, "/edit ngắn lại", made=[row], state={"file_edit_ids": ()}
    )
    assert found.id == row["id"]


def test_an_ordinary_turn_keeps_only_the_uploads(store):  # noqa: F811
    owner = uuid4()
    sent, row = upload(store, owner, "members.docx"), created(store, owner, NAME)
    (found,) = turn_of(store, owner, "tóm tắt giúp tôi", made=[row], files=[sent])
    assert (found.name, found.kind) == ("members.docx", "files")


def test_a_second_edit_builds_on_the_first(store):  # noqa: F811
    owner = uuid4()
    sent = upload(store, owner, "members.docx")
    copy = created(store, owner, "members - bản sửa.docx")
    text = "sửa tiếp tệp đó, bỏ dòng cuối"
    (found,) = turn_of(store, owner, text, made=[copy], files=[sent])
    assert found.id == copy["id"]


def test_foreign_and_missing_created_files_are_left_out(store):  # noqa: F811
    owner, other = uuid4(), uuid4()
    foreign = created(store, other, NAME)
    gone = {"id": str(uuid4())}
    image = created(store, owner, "anh.png")
    assert turn_of(store, owner, f"sửa {NAME}", made=[foreign, gone, image]) == ()


def test_a_file_attached_now_is_the_one_meant(store):  # noqa: F811
    owner = uuid4()
    row, sent = created(store, owner, NAME), upload(store, owner, "moi.docx")
    now = {"name": "moi.docx", "content": "x", "file_id": sent["id"]}
    names = [
        item.name
        for item in turn_of(
            store, owner, "sửa file: bỏ dòng cuối", made=[row], attachments=[now]
        )
    ]
    assert names == ["moi.docx"]


def test_the_edit_command_finds_a_created_file_by_name(store):  # noqa: F811
    owner = uuid4()
    row = created(store, owner, NAME)
    body = SimpleNamespace(attachments=[], conversation_artifact_ids=[UUID(row["id"])])
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(artifact_store=store))
    )
    found = routes.file_edit_source(request, owner, body, NAME.upper(), "explicit")
    assert found == "created"
    assert routes.file_edit_source(request, uuid4(), body, NAME, "explicit") is None


@pytest.mark.asyncio
async def test_the_edit_tool_reads_a_created_file(store):  # noqa: F811
    owner = uuid4()
    row = created(store, owner, NAME, b"PK bytes")
    (found,) = turn_of(store, owner, f"sửa {NAME}", made=[row])
    resolved = await edit_plan_tool.resolve_source(store, owner, found)
    assert resolved["bytes"] == b"PK bytes"
    assert routes.uploads_unchanged(store, owner, [found])
    store.remove(owner, UUID(row["id"]), "artifacts")
    assert not routes.uploads_unchanged(store, owner, [found])


@pytest.mark.parametrize("value", [[str(uuid4()) for _ in range(11)], ["x"], [3]])
def test_the_request_bounds_the_created_ids(value):
    with pytest.raises(ValueError):
        routes.ChatInput.model_validate_json(
            json.dumps(
                {
                    "messages": [{"role": "user", "content": "x"}],
                    "conversation_artifact_ids": value,
                }
            )
        )


# --- the answer ------------------------------------------------------------------------------


def test_the_answer_does_not_call_a_created_file_an_upload():
    display = {
        "writes": True,
        "files": [
            {"name": "b - bản sửa.docx", "state": "stored", "program_name": None}
        ],
    }
    done = SimpleNamespace(tool="file.edit_plan", state="completed", display=display)
    options = {"file_layout": True, "exit": "answer", "upload_unchanged": True}
    assert CREATED_KEPT in status_line(turn_facts([done], created=True, **options))
    assert ORIGINAL_KEPT in status_line(turn_facts([done], **options))


STATUS = f'> Tệp mới: `"{NAME}"` (tải ở thẻ code.run). Bản trước của tệp giữ nguyên.'
UNMADE = (
    f'Đã thêm mẹo. Bạn có thể tải **"b - bản sửa 3.docx"** ở thẻ.\n\n(trích) {STATUS}'
)


def test_a_file_the_conversation_never_had():
    assert offers_unknown_file(UNMADE, [MADE])
    assert offers_unknown_file(STATUS, [MADE, STATUS])
    assert offers_unknown_file('Bạn tải "moi.docx" ở thẻ bên dưới.', [MADE])
    assert not offers_unknown_file(f'Tôi đã tạo tệp **"{NAME}"** lúc nãy.', [MADE])
    assert not offers_unknown_file('Đặt tên là "moi.docx" nhé.', [MADE])
    assert not offers_unknown_file("Tắt bếp trước khi ra ngoài.", [MADE])


def test_asking_again_drops_the_copied_pattern():
    history = [
        {"role": "user", "content": "đổi câu 2"},
        {"role": "assistant", "content": f"Đã sửa.\n\n{STATUS}"},
        {"role": "assistant", "content": STATUS},
        {"role": "user", "content": "kể một mẹo"},
    ]
    plain = plain_messages(history)
    assert [item["content"] for item in plain[1:3]] == ["Đã sửa.", "Đã xong."]
    assert plain[-1]["content"].startswith("kể một mẹo\n\n[Host]")
    assert history[-1]["content"] == "kể một mẹo"


def test_a_repeated_status_line_is_shown_once():
    display = {
        "writes": True,
        "files": [{"name": NAME, "state": "stored", "program_name": None}],
    }
    done = SimpleNamespace(tool="file.edit_plan", state="completed", display=display)
    facts = turn_facts(
        [done], created=True, file_layout=True, exit="answer", upload_unchanged=True
    )
    assert status_line(facts) == STATUS
    for copy in (STATUS, f"(trích) {STATUS}", f'> Tệp mới: `"{NAME}"`'):
        text = decide_guarded(f"Đã sửa xong.\n\n{copy}", facts).text
        assert text == f"Đã sửa xong.\n\n{STATUS}"
    # A line about another file is not the same status and stays quoted.
    other = decide_guarded('Xong.\n> Tệp mới: `"khac.docx"`', facts).text
    assert other != f"Xong.\n\n{STATUS}"


def turn_result(**changes):
    values = {
        "final_text": True,
        "artifacts": (),
        "observations": (),
        "steps": (),
        "answer": UNMADE,
    }
    return SimpleNamespace(**{**values, **changes})


def test_which_turns_had_no_file():
    registry = SimpleNamespace(get=lambda name: None)
    assert routes.fileless_turn((), registry, turn_result())
    ran = SimpleNamespace(tool="connector.write", state="completed")
    assert not routes.fileless_turn(
        (SimpleNamespace(name="a.docx"),), registry, turn_result()
    )
    for changes in (
        {"artifacts": ({"id": 1},)},
        {"observations": (ran,)},
        {"final_text": False},
    ):
        assert not routes.fileless_turn((), registry, turn_result(**changes))


class Again:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    async def complete(self, messages, **options):
        self.calls.append((messages, options))
        if isinstance(self.answer, Exception):
            raise self.answer
        return routes.host_completion(self.answer), {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("again", "expected"),
    [
        ("Tắt bếp khi ra ngoài.", "Tắt bếp khi ra ngoài."),
        (UNMADE, NO_NEW_FILE_ANSWER),
        ("", NO_NEW_FILE_ANSWER),
        (RuntimeError("x"), NO_NEW_FILE_ANSWER),
    ],
)
async def test_an_unmade_file_in_a_plain_answer(again, expected):
    inference = Again(again)
    history = [
        {"role": "assistant", "content": MADE},
        {"role": "user", "content": "kể một mẹo"},
    ]
    options = {"preset": "fast"}
    answer = await routes.answer_without_unmade_file(
        SimpleNamespace(inference=inference),
        history,
        "kể một mẹo",
        options,
        turn_result(),
    )
    assert answer == expected
    assert inference.calls[0][1] == {"preset": "fast"}


@pytest.mark.asyncio
async def test_the_name_of_a_selected_file_is_no_unmade_file():
    """A right answer was replaced because it named the file it was read in."""
    service = SimpleNamespace(inference=Again("x"))
    answer = turn_result(answer="Theo tài liệu **noi-quy.docx**, cổng đóng lúc 22:30.")
    history = [{"role": "user", "content": "mấy giờ đóng cổng?"}]
    call = routes.answer_without_unmade_file
    arguments = service, history, "mấy giờ đóng cổng?", {}, answer
    assert await call(*arguments) is not None
    assert await call(*arguments, known={1: "noi-quy.docx"}.values()) is None
    for shown in ("tệp Nội quy.docx", "Nội\\_quy.docx"):
        answer.answer = f"Theo quy định tại **{shown}**, cổng đóng lúc 22:30."
        names = ["Nội quy.docx", "Nội_quy.docx"]
        assert await call(*arguments, known=names) is None
        assert await call(*arguments, known=["khác.docx"]) is not None
    # A new file named after the selected one was still never made.
    for shown in ("Tom_tat_Nội quy.docx", "Bản dịch Nội quy.docx"):
        answer.answer = f"Bạn tải tệp **{shown}** ở bên dưới."
        assert await call(*arguments, known=names) is not None


@pytest.mark.asyncio
async def test_an_asked_edit_without_a_file_gets_the_host_text():
    inference = Again("x")
    service = SimpleNamespace(inference=inference)
    ask = f"Sửa file {NAME}"
    history = [{"role": "user", "content": ask}]
    done = turn_result(answer=f'Tôi đã cập nhật tệp "{NAME}".')
    call = routes.answer_without_unmade_file
    assert await call(service, history, ask, {}, done) == NO_FILE_ANSWER
    honest = turn_result(answer="Bạn hãy gửi lại tệp.")
    assert await call(service, history, ask, {}, honest) is None
    assert inference.calls == []


def test_a_long_name_cut_before_its_label_is_still_the_same_file():
    base = "Kế hoạch tổ chức hội thi nấu ăn-Chi hội Phụ"
    first, second = (1, "a", f"{base} nữ.docx"), (2, "a", f"{base} - bản sửa.docx")
    other = (3, "a", f"{base} nữ và thanh niên.xlsx")
    asked = "Chuyển phần kinh phí lên trước"
    assert newest_versions([second, first, other], asked) == [second, other]
    # The user names the first one in full, or two files of their own only begin alike.
    assert newest_versions([second, first], f"sửa {first[2]}") == [second, first]
    twin = (4, "a", f"{base} huynh.docx")
    assert newest_versions([first, twin], asked) == [first, twin]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "reason"),
    [("bao-cao.docx", "không còn giữ"), ("anh.png", "Aevra sửa được tệp Word")],
)
async def test_an_attachment_no_tool_could_edit_is_not_shown_as_edited(name, reason):
    """The words stay (they may hold the text asked for); the end says no file was made."""
    call = routes.answer_without_unmade_file
    attached = (SimpleNamespace(name=name, content="Nội dung cũ", file_id=None),)
    ask = "Sửa lỗi chính tả trong tệp này"
    history = [{"role": "user", "content": ask}]
    done = turn_result(answer="Tôi đã sửa tệp của bạn.")
    answer = await call(None, history, ask, {}, done, attachments=attached)
    assert answer.startswith("Tôi đã sửa tệp của bạn.\n\n> Lưu ý: ")
    assert reason in answer
    honest = turn_result(answer=f"Tệp {name} có hai lỗi chính tả.")
    assert await call(None, history, ask, {}, honest, attachments=attached) is None
