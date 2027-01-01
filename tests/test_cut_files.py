"""What the model and the user learn of a file only read in part (ADR-252 §2.6, ADR-203 §53)."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import chat_tools, cut_files, document_tools, routes
from src.application.services import agent_loop
from src.application.services import earlier_files as files_block
from src.application.services.context_files import (
    SEARCHED_BYTES,
    after_search,
    is_cut,
)
from src.application.services.earlier_files import render, shown_parts, shrunk
from src.application.services.tool_registry import ToolRegistry
from test_earlier_files import FILE_ID, block_of, body, earlier, loop_answer
from test_full_window import text_of, window  # noqa: F401
from test_o3_cut_steps import Tools, answer, call, run, step
from test_o3_loop import core  # noqa: F401
from tests.test_agent_create_tools import agent_client
from tests.test_agent_create_tools import answer as reply
from tests.test_agent_file_code import (
    content_frames,
    store,  # noqa: F401
    upload,
)
from tests.test_agent_file_code import turn as http_turn

OTHER_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"
ONLY = "Lỗi ERROR duy nhất trong toàn bộ nhật ký là ở yêu cầu 12."
LOG = earlier("may-chu.log", "dòng 1 INFO", file_id=FILE_ID, cut=True)


# --- small files whole before a long one (F7) ----------------------------------------------------


def test_a_long_file_leaves_the_small_ones_whole():
    parts = [files_block.part("may-chu.log", "dòng nhật ký\n" * 4000)]
    parts += [files_block.part(f"nho-{n}.txt", f"chữ {n} " * 250) for n in range(6)]
    form = shrunk(render(parts), 30000)
    assert len(form) <= 30000
    assert shown_parts(form) == ["part", *["all"] * 6]
    kept = files_block.parse(form)
    assert [item.label for item in kept] == [item.label for item in parts]
    assert kept[1:] == parts[1:] and len(kept[0].text.encode()) > 10000


# --- what the model reads (F3, F9) ---------------------------------------------------------------


def test_the_text_of_a_cut_file_ends_with_words_that_say_so():
    text = block_of(LOG, earlier("du.txt", "đủ chữ")).decode()
    start, whole = text.split("[File 2]")
    assert start.rstrip().endswith(files_block.CUT_END)
    assert files_block.CUT_END not in whole
    assert "file.grep" in files_block.HEAD and "background" in files_block.HEAD
    again = files_block.parse(text.encode())
    assert [item.text for item in again] == ["dòng 1 INFO", "đủ chữ"]


def test_an_attachment_the_extraction_cut_is_marked_for_the_model():
    kept = routes.ChatAttachment(name="a.log", content="x", file_id=FILE_ID, cut=True)
    gone = routes.ChatAttachment(name="b.log", content="y" * 65000, cut=True)
    chat = body(attachments=[kept, gone])
    for texts in (routes.turn_evidence(chat), routes.agent_evidence(chat)):
        assert all(is_cut(raw) and len(raw) <= 65536 for raw in texts)
        assert FILE_ID.encode() in texts[0] and b"file.grep" in texts[0]
        assert b"file.grep" not in texts[1]
    whole = routes.ChatAttachment(name="a.log", content="x", file_id=FILE_ID)
    assert routes.turn_evidence(body(attachments=[whole])) == [
        b"Attached file: a.log\n\nx"
    ]


@pytest.mark.parametrize(
    "latest, count", [("Cảm ơn nhé", 0), ("Đổi tên bên A thành An", 1)]
)
def test_thanks_open_no_file_of_the_conversation(store, latest, count):  # noqa: F811
    """The files task note closes a files turn: thanks got the last answer once more."""
    owner = uuid4()
    kept = upload(store, owner, "hop-dong.docx")["id"]
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(artifact_store=store)),
        state=SimpleNamespace(),
    )
    chat = body(latest, conversation_file_ids=[kept])
    assert len(routes.turn_file_code_inputs(request, owner, chat)) == count


# --- the rest of a cut file is searched before the answer (F9) -----------------------------------

READS = {"file.grep": "R", "file.read_range": "R"}
GREP = call("file.grep", json.dumps({"file_id": FILE_ID, "pattern": "ERROR"}))


TWO = "Có 2 lỗi: yêu cầu 12 và 907."


class Check:
    """The host's check of a draft: what it looks for, and which answer it takes."""

    def __init__(self, pattern="ERROR", first=False, others=()):
        self.pattern, self.first, self.asked = pattern, first, []
        self.others = others

    def unused(self):
        return frozenset()

    def beside(self, draft):
        return self.others

    async def to_search(self, draft, report, searched):
        self.asked.append((draft, set(searched)))
        found = [("may-chu.log", FILE_ID, self.pattern)]
        return found if self.pattern and FILE_ID not in searched else []

    async def keeps_draft(self, draft, answer):
        self.asked.append((draft, answer))
        return self.first


class Log(Tools):
    """The file tools over one log; ``found`` is what each search gives."""

    searched_files = frozenset()

    def __init__(self, executed, *found, effects=READS, cut=False):
        super().__init__(executed, effects)
        self.found, self.cut = list(found), cut

    async def execute(self, name, args):
        if name != "file.grep":
            return await super().execute(name, args)
        self.executed.append((name, args))
        total = self.found.pop(0)
        # As ToolRegistry.note_opened counts it.
        if total and not self.cut:
            self.searched_files = frozenset({FILE_ID})
        fields = {"text": f"{total} dòng khớp", "total_matches": total}
        return type("R", (), {**fields, "truncated": self.cut})()


@pytest.mark.asyncio
async def test_the_host_searches_when_the_answer_needs_the_rest(core):  # noqa: F811
    """Reminded, the model claimed a search it never ran (measured 2026-12-31)."""
    check = Check("ERROR|FATAL")
    result = await run(
        core,
        Log(core["executed"], 2),
        answer(ONLY),
        answer(TWO),
        loop={"cut_check": check},
    )
    found = {"file_id": FILE_ID, "pattern": "ERROR|FATAL"}
    assert core["executed"] == [("file.grep", found)]
    assert result.answer == TWO and result.exit == "final_text"
    assert check.asked == [(ONLY, set()), (ONLY, TWO)]
    told = text_of(core["bodies"][1])
    # The model reads the lines as its own search and answers the user's words, not the host's.
    assert "2 dòng khớp" in told and ONLY not in told and "[Host]" not in told
    shown = [kind for kind, _ in core["events"]]
    assert "tool_call" in shown and "tool_result" in shown


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replies",
    [
        [answer("Nhật ký có 700 yêu cầu.")],
        [answer("")],
        [],
        [{"finish_reason": "length", "message": {"content": "Nhật"}}],
    ],
)
async def test_a_right_draft_is_never_lost_to_the_search(core, replies):  # noqa: F811
    """An answer about something else, none at all, a dead model and a cut answer."""
    registry = Log(core["executed"], 2)
    result = await run(
        core,
        registry,
        answer(ONLY),
        *replies,
        loop={"cut_check": Check(first=True)},
    )
    assert result.answer == ONLY and result.final_text
    assert [item.tool for item in result.observations] == ["file.grep"]
    # The draft rests on the start of the file, so it is told as before the search.
    assert not registry.searched_files


@pytest.mark.asyncio
async def test_a_refusal_after_the_search_is_still_a_refusal(core):  # noqa: F811
    loop = agent_loop.AgentLoop(
        core["inference"], Log(core["executed"], 2), cut_check=Check()
    )
    cancel = asyncio.Event()

    async def on_event(kind, payload):
        cancel.set()

    core["replies"].append(answer(ONLY))
    with pytest.raises(agent_loop.AgentError, match="agent_cancelled"):
        await loop.run(
            [{"role": "user", "content": "Có lỗi nào?"}],
            cancel=cancel,
            on_event=on_event,
        )


@pytest.mark.asyncio
async def test_a_search_that_finds_nothing_keeps_the_draft_and_says_so(core):  # noqa: F811
    result = await run(
        core,
        Log(core["executed"], 0),
        answer("Không có lỗi FATAL."),
        loop={"cut_check": Check("FATAL|PANIC")},
    )
    assert len(core["bodies"]) == 1
    head, line = result.answer.split("\n\n")
    assert head == "Không có lỗi FATAL."
    assert "“FATAL”, “PANIC”" in line and "“may-chu.log”" in line


@pytest.mark.asyncio
@pytest.mark.parametrize("preset", ["balanced", "deep"])
async def test_a_draft_is_not_thought_over_after_an_empty_search(core, preset):  # noqa: F811
    """The 24 months of the contract became an answer about the log (2026-12-31)."""
    result = await run(
        core,
        Log(core["executed"], 0),
        answer("Thời hạn thuê là 24 tháng."),
        answer("Tôi đã tìm trong nhật ký và không thấy."),
        loop={"cut_check": Check("thời hạn thuê")},
        preset=preset,
    )
    assert result.answer.startswith("Thời hạn thuê là 24 tháng.\n\n")
    assert len(core["bodies"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tried", "found", "cut", "words", "searched", "said"),
    [
        # Its own search already showed that the word stands nowhere.
        ("ERROR", 0, False, "ERROR", True, "“ERROR”"),
        ("zzz", 0, False, "", False, ""),
        # Too many lines: nobody saw them all.
        ("INFO", 3998, True, "INFO", False, ""),
    ],
)
async def test_a_search_of_the_model_without_help_is_told(
    core,  # noqa: F811
    tried,
    found,
    cut,
    words,
    searched,
    said,
):
    registry = Log(core["executed"], found, cut=cut)
    result = await run(
        core,
        registry,
        step(call("file.grep", json.dumps({"file_id": FILE_ID, "pattern": tried}))),
        answer(ONLY),
        loop={"cut_check": Check(words)},
    )
    assert len(core["executed"]) == 1 and result.answer.startswith(ONLY)
    assert bool(registry.searched_files) is searched
    assert (said in result.answer) if said else result.answer == ONLY


@pytest.mark.asyncio
async def test_a_search_of_the_model_that_did_not_help_is_not_the_last_word(core):  # noqa: F811
    """It looked for "INFO" when asked for the last error, and answered 591."""
    common = call("file.grep", json.dumps({"file_id": FILE_ID, "pattern": "INFO"}))
    check, registry = Check(), Log(core["executed"], 3998, 2, cut=True)
    result = await run(
        core,
        registry,
        step(common),
        answer("Yêu cầu 591."),
        answer(TWO),
        loop={"cut_check": check},
    )
    assert check.asked[0] == ("Yêu cầu 591.", set())
    assert [args["pattern"] for _, args in core["executed"]] == ["INFO", "ERROR"]
    assert result.answer == TWO
    offered = {item["function"]["name"] for item in core["bodies"][1]["tools"]}
    assert offered == {"file.grep", "file.read_range"}


@pytest.mark.asyncio
async def test_a_search_that_showed_all_it_found_is_enough(core):  # noqa: F811
    check = Check()
    result = await run(
        core,
        Log(core["executed"], 2),
        step(GREP),
        answer(TWO),
        loop={"cut_check": check},
    )
    assert result.answer == TWO and len(core["bodies"]) == 2
    assert check.asked == [(TWO, {FILE_ID})]
    offered = {item["function"]["name"] for item in core["bodies"][1]["tools"]}
    assert offered == {"file.read_range"}


@pytest.mark.asyncio
@pytest.mark.parametrize("effects", [READS, {"web.search": "R"}])
async def test_an_answer_is_kept_when_nothing_is_to_be_searched(core, effects):  # noqa: F811
    check = Check(pattern="")
    result = await run(
        core,
        Tools(core["executed"], effects),
        answer(ONLY),
        loop={"cut_check": check},
    )
    assert result.answer == ONLY and len(core["bodies"]) == 1
    assert bool(check.asked) is ("file.grep" in effects)


def asking(monkeypatch, *kinds, about=None, words=("ERROR",)):
    """CORE's closed answers on the cut files; returns what it was asked about.

    ``about`` names the files the message is about, all of them by default.
    """
    asked = []

    async def ask(inference, kind, question, schema, data):
        if kind == "file_words":
            assert set(schema["properties"]) == set(data["files"])
            return {key: list(words) for key in data["files"]}
        asked.append(data)
        if None in kinds:
            return None
        names = list(data["files"])
        assert schema["properties"]["about"]["items"]["enum"] == names
        keys = [name for name in schema["properties"] if name != "about"]
        meant = names if about is None else about
        chosen = [key for key in names if data["files"][key]["name"] in meant]
        return {"about": chosen or list(meant)} | dict(zip(keys, kinds))

    monkeypatch.setattr(routes.request_intent, "ask", ask)
    return asked


@pytest.mark.parametrize(
    "kind, searched, due, told",
    [
        ("rest_needed", (), 1, 1),
        ("rest_needed", (FILE_ID,), 0, 0),
        ("start_is_enough", (), 0, 1),
        ("not_used", (), 0, 0),
        (None, (), 0, 1),
    ],
)
def test_the_check_tells_what_to_search_and_what_to_say(
    monkeypatch, kind, searched, due, told
):
    asked = asking(monkeypatch, kind)
    evidence = [b"Attached file: moi.txt\n\nm", block_of(LOG, earlier("b.txt", "đủ"))]
    check = cut_files.CutFileCheck(None, evidence, "Lỗi cuối cùng?", "Có lỗi nào?")
    found = asyncio.run(check.to_search(ONLY, {}, searched))
    assert found == [("may-chu.log", FILE_ID, "ERROR")] * due
    assert check.told_for(searched) == frozenset({("earlier", 0)} if told else ())
    asyncio.run(check.judge(ONLY))
    # A file whose start is enough is asked about again, without the draft.
    again = [""] * (kind == "start_is_enough")
    assert [data["draft"] for data in asked] == [ONLY, *again]
    files = list(asked[0]["files"].values())
    assert [item["name"] for item in files] == ["may-chu.log", "moi.txt", "b.txt"]
    assert ["start" in item for item in files] == [True, False, False]


@pytest.mark.parametrize(
    "second, needed",
    [
        ({"about": ["file_1"], "file_1": "rest_needed"}, "rest_needed"),
        ({"about": ["file_1"], "file_1": "start_is_enough"}, "start_is_enough"),
        ({"about": [], "file_1": "rest_needed"}, "start_is_enough"),
        (None, "start_is_enough"),
    ],
)
def test_a_draft_that_calls_its_find_the_only_one_is_not_believed(
    monkeypatch, second, needed
):
    """Live 2026-12-31: "có một lỗi duy nhất" of a log of 4000 lines, read to line 591."""
    answers = [{"about": ["file_1"], "file_1": "start_is_enough"}, second]
    drafts = []

    async def ask(inference, kind, question, schema, data):
        drafts.append(data["draft"])
        return answers.pop(0)

    monkeypatch.setattr(routes.request_intent, "ask", ask)
    check = cut_files.CutFileCheck(
        None, [block_of(LOG)], "Trong nhật ký này có những lỗi nào?"
    )
    asyncio.run(check.judge(ONLY))
    assert drafts == [ONLY, ""]
    assert list(check.needs.values()) == [needed]


def test_a_question_about_another_file_searches_no_log(monkeypatch):
    """Among ten files CORE judged the one log alone, and the user got an answer about it."""
    asking(monkeypatch, "rest_needed", about=["hop-dong.docx"])
    evidence = [block_of(LOG, earlier("hop-dong.docx", "Thời hạn: 24 tháng"))]
    check = cut_files.CutFileCheck(None, evidence, "Trong hợp đồng, thuê bao lâu?")
    assert asyncio.run(check.to_search("24 tháng.", {})) == []
    assert check.told_for(()) == frozenset()


@pytest.mark.parametrize(
    "words, tried, new, absent",
    [
        (["ERROR", " loi ", "", "ERROR"], None, "ERROR|loi", None),
        (["ERROR|FATAL"], None, "ERROR|FATAL", None),
        (["ERROR", "loi"], "error|x", "loi", None),
        (["ERROR"], "error", None, "ERROR"),
        ([], None, None, None),
    ],
)
def test_only_new_words_are_looked_for(monkeypatch, words, tried, new, absent):
    asking(monkeypatch, "rest_needed", words=words)
    check = cut_files.CutFileCheck(None, [block_of(LOG)], "Lỗi cuối cùng?")
    loop = agent_loop.AgentLoop(None, Log([]), cut_check=check)
    grep = {"tool": "file.grep", "state": "completed", "found": 0, "cut": False}
    ran = [{**grep, "args": {"file_id": FILE_ID, "pattern": tried}}] if tried else []

    async def ask():
        late = asyncio.get_running_loop().time() + 9
        return await loop.files_to_search(ONLY, {}, ran, late)

    assert asyncio.run(ask()) == tuple(
        [("may-chu.log", FILE_ID, pattern)] if pattern else []
        for pattern in (new, absent)
    )


@pytest.mark.parametrize(
    "said, kept", [("first", True), ("second", False), (None, False)]
)
def test_core_chooses_between_the_draft_and_the_later_answer(monkeypatch, said, kept):
    asked = []

    async def ask(inference, kind, question, schema, data):
        asked.append(data)
        return None if said is None else {"better": said}

    monkeypatch.setattr(routes.request_intent, "ask", ask)
    check = cut_files.CutFileCheck(None, [block_of(LOG)], "Lỗi cuối cùng?")
    assert asyncio.run(check.keeps_draft(ONLY, TWO)) is kept
    assert asked[0]["first_answer"] == ONLY and asked[0]["second_answer"] == TWO
    assert asyncio.run(check.keeps_draft(ONLY, f"{ONLY}\n")) is False
    assert len(asked) == 1
    # Two lists with one beginning: CORE must see that the second goes on.
    lines = [
        f"- Yêu cầu {n * 100}: lỗi ERROR, kết nối tới cơ sở dữ liệu" for n in range(200)
    ]
    asyncio.run(check.keeps_draft("\n".join(lines[:120]), "\n".join(lines)))
    assert lines[119] in asked[1]["first_answer"]
    assert lines[199] in asked[1]["second_answer"]


# --- a message about more files than the one searched (K4 of the third trial) -------------------

EACH = "Mỗi tệp một câu: tệp này nói về gì?"
TEN = "- may-chu.log: nhật ký, lỗi ở yêu cầu 12.\n- hop-dong.txt: thuê kho 24 tháng."


def check_of_two(monkeypatch, about, better="second"):
    """The check after its search of the log, beside a contract; and what CORE was asked."""
    asked = []

    async def ask(inference, kind, question, schema, data):
        asked.append(kind)
        return {
            "cut_files": {"about": about, "file_1": "rest_needed"},
            "file_words": {"file_1": ["ERROR"]},
            "file_answer": {"better": better},
        }[kind]

    monkeypatch.setattr(routes.request_intent, "ask", ask)
    evidence = [block_of(LOG, earlier("hop-dong.txt", "Thời hạn: 24 tháng"))]
    check = cut_files.CutFileCheck(None, evidence, EACH)
    assert asyncio.run(check.to_search(TEN, {}))
    return check, asked


@pytest.mark.parametrize(
    "later, kept",
    [
        ("Tệp may-chu.log là nhật ký có 2 lỗi.", True),
        ("- may-chu.log: 2 lỗi.\n- hop-dong.txt: thuê kho 24 tháng.", False),
        ("Nhật ký có 2 lỗi; hợp đồng nói về việc thuê kho.", False),
    ],
)
def test_an_answer_that_leaves_out_a_file_never_replaces_the_draft(
    monkeypatch, later, kept
):
    """CORE said "second" to an answer about one of ten files (2026-12-31)."""
    check, asked = check_of_two(monkeypatch, ["file_1", "file_2"])
    assert [item.name for item in check.beside(TEN)] == ["hop-dong.txt"]
    assert asyncio.run(check.keeps_draft(TEN, later)) is kept
    assert ("file_answer" in asked) is not kept


def named_check(names):
    """A check on a message about all of ``names``, the first of them searched."""
    log = earlier(names[0], "dòng", file_id=FILE_ID, cut=True)
    check = cut_files.CutFileCheck(
        None, [block_of(log, *(earlier(name, "x") for name in names[1:]))], EACH
    )
    check.about = {("earlier", place) for place in range(len(names))}
    check.sought = {("earlier", 0)}
    return check


def test_files_told_in_their_own_words_are_not_left_out(monkeypatch):
    """No word of "contract.docx" stands in a right Vietnamese answer about it."""
    asked = []

    async def ask(inference, kind, question, schema, data):
        asked.append(data)
        return {"better": "second"}

    monkeypatch.setattr(routes.request_intent, "ask", ask)
    names = ["may-chu.log", "contract.docx"]
    check = named_check(names)
    draft = "- may-chu.log: chỉ có 1 lỗi.\n- contract.docx: thuê kho 24 tháng."
    for later in (
        "- Nhật ký máy chủ: 2 lỗi, ở 37 và 3980.\n- Hợp đồng: thuê kho 24 tháng.",
        "- may-chu.log: 2 lỗi.\n- Hợp đồng: thuê kho 24 tháng.",
        "Nhật ký có 2 lỗi, còn hợp đồng là thuê kho 24 tháng.",
        "Tệp may-chu.log có 2 lỗi, còn hợp đồng là thuê kho 24 tháng.",
    ):
        assert asyncio.run(check.keeps_draft(draft, later)) is False
    assert [data["files_asked_about"] for data in asked] == [names] * 4


@pytest.mark.parametrize(
    "later",
    [
        "Tệp doanh-thu-01.csv ghi doanh thu từng ngày của tháng 1.",
        "Đây là doanh thu từng ngày. Tổng là 5.",
    ],
)
def test_one_of_ten_files_with_like_names_is_not_an_answer_about_ten(later):
    names = [f"doanh-thu-{n:02}.csv" for n in range(1, 11)]
    draft = "\n".join(f"- {name}: doanh thu từng ngày." for name in names)
    check = named_check(names)
    assert asyncio.run(check.keeps_draft(draft, later)) is True
    assert not check.leaves_out(draft, draft)


def test_a_file_the_message_is_not_about_does_not_hold_the_draft(monkeypatch):
    check, _ = check_of_two(monkeypatch, ["file_1"])
    assert asyncio.run(check.keeps_draft(TEN, "may-chu.log có 2 lỗi.")) is False
    assert check.beside(ONLY) == []


@pytest.mark.asyncio
async def test_the_later_step_gets_the_draft_on_the_other_files(core):  # noqa: F811
    result = await run(
        core,
        Log(core["executed"], 2),
        answer(TEN),
        answer(TWO),
        loop={"cut_check": Check(others=["hop-dong.txt"])},
    )
    assert result.answer == TWO
    note = core["bodies"][1]["messages"][-1]
    assert note["role"] == "user" and note["content"].startswith("[Host] ")
    assert TEN in note["content"] and "“may-chu.log”" in note["content"]
    assert "[Host]" not in result.answer


def test_http_a_line_on_each_file_keeps_every_file(
    auth_settings, tmp_path, monkeypatch
):
    whole = "- may-chu.log: nhật ký, 2 lỗi.\n- hop-dong.txt: thuê kho 24 tháng."
    for later, shown in ((whole, whole), ("may-chu.log có 2 lỗi.", TEN)):
        text, asked, sent = log_turn(
            auth_settings,
            tmp_path / str(len(later)),
            monkeypatch,
            EACH,
            ["file_1", "file_2"],
            reply(TEN),
            reply(later),
        )
        assert text.startswith(shown) and TEN in sent[1][0][-1]["content"]


# --- the lines a search found come before the start of the file (H4) ----------------------------


def test_the_start_of_a_searched_file_gives_way_to_its_lines():
    long = "dòng nhật ký INFO\n" * 1000
    whole = earlier("ghi-chu.txt", "ghi chú " * 900, file_id=OTHER_ID)
    block = block_of(earlier("may-chu.log", long, file_id=FILE_ID, cut=True), whole)
    own = f"Attached file: a.log\n\n{long}".encode()
    named = f"Attached file: a.log (file_id={FILE_ID})\n\n{long}".encode()
    evidence, names = [own, block], [named, block]
    ids = {FILE_ID, OTHER_ID}
    report = {"shortened": [{"index": 0, "bytes": 30000}]}
    shorter = after_search(evidence, names, ids, report)
    assert is_cut(shorter[0]) and len(shorter[0]) <= SEARCHED_BYTES
    assert FILE_ID.encode() in shorter[0]
    first, second = files_block.parse(shorter[1])
    assert len(first.text.encode()) <= SEARCHED_BYTES and not first.whole
    assert second == files_block.parse(block)[1] and second.whole
    # A file the model read whole keeps its text, and so does one nobody searched.
    assert after_search(evidence, names, {OTHER_ID}, report) == evidence
    assert after_search(evidence, names, ids, {})[0] == own


@pytest.mark.asyncio
@pytest.mark.parametrize("found, short", [(2, True), (0, False)])
async def test_the_step_after_a_search_holds_less_of_the_file(core, found, short):  # noqa: F811
    log = earlier("may-chu.log", "dòng INFO\n" * 2000, file_id=FILE_ID, cut=True)
    block = block_of(log)
    await run(
        core,
        Log(core["executed"], found),
        step(GREP),
        step(call("file.read_range", json.dumps({"file_id": FILE_ID, "start": 9}))),
        answer(TWO),
        evidence=[block],
        attachments=[block],
    )
    sizes = [text_of(body).count("dòng INFO") for body in core["bodies"]]
    assert sizes[0] == 2000
    assert all((size < 500) is short for size in sizes[1:])


def test_two_files_of_one_step_are_searched_one_after_the_other(store):  # noqa: F811
    owner = uuid4()
    ids = [
        upload(store, owner, f"{n}.log", f"ERROR {n}\n".encode())["id"] for n in (1, 2)
    ]
    tools = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    registry = ToolRegistry(tools, owner, store=store)

    async def both():
        return await asyncio.gather(
            *(
                registry.execute("file.grep", {"file_id": item, "pattern": "ERROR"})
                for item in ids
            )
        )

    assert [item.total_matches for item in asyncio.run(both())] == [1, 1]


def test_a_file_cut_by_the_composer_is_checked_too():
    own = f"Attached file: a: b.log (file_id={FILE_ID})\n\nchữ".encode()
    block = block_of(earlier("c.log", "đủ", file_id=OTHER_ID))
    assert cut_files.cut_files([own, block]) == []
    report = {"unread_evidence": [0], "earlier_shown": ["none"]}
    found = cut_files.cut_files([own, block], report)
    assert [(item.place, item.name, item.file_id) for item in found] == [
        (("own", 0), "a: b.log", FILE_ID),
        (("earlier", 0), "c.log", OTHER_ID),
    ]


@pytest.mark.parametrize("kind, told", [("rest_needed", True), ("not_used", False)])
def test_a_later_turn_that_answers_from_the_start_says_so(
    window,  # noqa: F811
    auth_settings,
    tmp_path,
    monkeypatch,
    kind,
    told,
):
    """The message does not name the file, and no tool could search it."""
    asking(monkeypatch, kind)
    said = loop_answer(
        window, tmp_path, monkeypatch, auth_settings, "Lỗi cuối cùng ở đâu?", [LOG]
    )
    assert ("chỉ đọc phần đầu của “may-chu.log”" in said) is told


# --- what the notes say (F8, F10) ----------------------------------------------------------------


def test_a_file_a_tool_searched_is_not_told_as_unread():
    files = [
        earlier("thue-kho.docx", "", file_id=FILE_ID, cut=True),
        earlier("bao-gia.docx", "", file_id=OTHER_ID, cut=True),
    ]
    chat = body("So sánh thue-kho.docx với bao-gia.docx", earlier_files=files)
    agent = SimpleNamespace(opened_files={FILE_ID}, searched_files={FILE_ID})
    rows = routes.unread_earlier(chat, ["none", "none"], agent)
    assert rows == [{"index": 1, "shown": "none", "kept": True, "named": True}]
    note = routes.unread_earlier_note(chat, rows)
    assert "chưa đọc “bao-gia.docx”" in note and "thue-kho" not in note
    assert "tìm trong cả tệp" in note and "đính kèm lại" not in note
    chat.earlier_files[1]._kept = False
    rows = routes.unread_earlier(chat, ["none", "none"], agent)
    assert "hãy đính kèm lại tệp đó" in routes.unread_earlier_note(chat, rows)


def test_the_frame_drops_a_cut_attachment_that_was_searched():
    new = [
        {"name": "a.log", "content": "x", "file_id": FILE_ID},
        {"name": "b.log", "content": "y", "file_id": OTHER_ID},
    ]
    chat = body(attachments=new)
    ran = SimpleNamespace(tool="file.grep", state="completed")
    agent = SimpleNamespace(observations=[ran], searched_files={FILE_ID})
    context = {"shortened": [{"index": 1}, {"index": 2}]}
    assert routes.with_earlier_unread(context, chat, agent) == {
        "shortened": [{"index": 2}]
    }
    agent.searched_files = {FILE_ID, OTHER_ID}
    assert routes.with_earlier_unread(context, chat, agent) == {}


def test_the_note_on_one_cut_file_speaks_of_one_file():
    kept = f"Attached file: a.log (file_id={FILE_ID})\n\nx".encode()
    plain = b"Attached file: b.txt\n\ny"
    report = {"unread_evidence": [0]}
    said = agent_loop.with_unread("Có 1 lỗi.", report, [kept, plain])
    assert "“a.log”" in said and "từng tệp" not in said and "trong cả tệp" in said
    assert agent_loop.with_unread("Có 1 lỗi.", report, [kept, plain], {FILE_ID}) == (
        "Có 1 lỗi."
    )
    both = agent_loop.with_unread("x", {"unread_evidence": [0, 1]}, [kept, plain])
    assert "“a.log”, “b.txt”" in both and "từng tệp" in both
    # One that CORE says the message is not about is not told.
    one = agent_loop.with_unread("x", {"unread_evidence": [0]}, [kept, plain], (), {0})
    assert one == "x"
    cut = agent_loop.with_unread("x", {"cut_evidence": [1]}, [kept, plain])
    assert "“b.txt”" in cut and "từng tệp" not in cut


# --- what the user's files say is not made up (F5) -----------------------------------------------


def registry_of(evidence, **fields):
    return ToolRegistry(SimpleNamespace(), uuid4(), evidence=evidence, **fields)


def test_a_new_file_is_checked_against_the_whole_text_of_the_users_files():
    """A fact past the cut, and one of a file the planner did not get, have a source."""
    block = block_of(LOG, earlier("bao-gia.docx", "Kho số 9: 18.500.000 đồng"))
    registry = registry_of([block])
    opened = []

    def whole_text(reference):
        opened.append(reference)
        return "Bên A: Hợp tác xã Tân Lộc"

    registry.file_tools = SimpleNamespace(whole_text=whole_text)
    sources = asyncio.run(registry.file_sources())
    assert asyncio.run(registry.file_sources()) is sources and opened == [FILE_ID]
    one = chat_tools.ToolCall("docx", "Tóm tắt", owner_text="Tóm tắt", sources=sources)
    known = document_tools.stated_text(one)
    for text in ("Hợp tác xã Tân Lộc", "18.500.000 đồng"):
        assert text in document_tools.review_source(one) and known(text)
        assert text not in document_tools.template_source(one, files=False)
    assert not known("Công ty Minh Phát")


def test_an_attachment_cut_by_the_extraction_is_read_whole_for_the_checks():
    item = routes.ChatAttachment(name="a.docx", content="x", file_id=FILE_ID, cut=True)
    chat = body(attachments=[item])
    registry = registry_of(routes.turn_evidence(chat), attachment_ids=(item.file_id,))
    registry.file_tools = SimpleNamespace(whole_text=lambda reference: "Điều 40")
    assert "Điều 40" in asyncio.run(registry.file_sources())


def test_a_file_the_planner_does_not_need_still_gives_what_it_says(monkeypatch):
    async def none_needed(inference, call, request):
        call.evidence = ()

    async def stop(*arguments):
        raise document_tools.CreationFailure("stop")

    monkeypatch.setattr(document_tools, "keep_needed_pictures", none_needed)
    monkeypatch.setattr(document_tools, "planner", lambda tools: None)
    monkeypatch.setattr("apps.harness.sheet_files.templated_sheet", stop)
    one = chat_tools.ToolCall("xlsx", "Bảng", evidence=(block_of(LOG),))
    tools = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    with pytest.raises(document_tools.CreationFailure):
        asyncio.run(document_tools.planned_file(tools, uuid4(), one, "xlsx"))
    assert one.evidence == () and "dòng 1 INFO" in document_tools.review_source(one)


# --- one file asked for is made once (F6) --------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("one, files", [(True, 1), (False, 2), (None, 2)])
async def test_two_calls_for_one_file_make_one_file(core, one, files):  # noqa: F811
    asked = []

    async def one_file(text, tool):
        asked.append(tool)
        return one

    parts = ["Tóm tắt hợp đồng thuê kho", "Tóm tắt báo giá kho số 9"]
    calls = [
        call("doc.create_docx", json.dumps({"request": part}, ensure_ascii=False))
        for part in parts
    ]
    for number, item in enumerate(calls):
        item["id"] = f"call_{number}"
    await run(
        core,
        Tools(core["executed"], {"doc.create_docx": "A"}),
        step(*calls),
        answer("Đã tạo tệp."),
        messages=[{"role": "user", "content": "Tạo tệp Word tóm tắt hai tệp trên."}],
        loop={"one_file": one_file},
    )
    assert asked == ["doc.create_docx"]
    requests = [args["request"] for _, args in core["executed"]]
    assert requests == (["\n".join(parts)] if files == 1 else parts)
    told = text_of(core["bodies"][1])
    assert ("the user asked for one file" in told) is (files == 1)


@pytest.mark.parametrize("said, one", [("one", True), ("several", False), (None, None)])
def test_core_says_how_many_files_are_asked_for(monkeypatch, said, one):
    async def ask(inference, kind, question, schema, data):
        assert "docx" in question and data == {"user_message": "Tạo tệp Word"}
        return None if said is None else {"new_files": said}

    monkeypatch.setattr(routes.request_intent, "ask", ask)
    wants = routes.request_intent.wants_one_file(None, "Tạo tệp Word", "docx")
    assert asyncio.run(wants) is one


@pytest.mark.asyncio
async def test_a_balanced_answer_after_the_search_is_still_thought_about(core):  # noqa: F811
    result = await run(
        core,
        Log(core["executed"], 2),
        answer(ONLY),
        answer("Có 2 lỗi."),
        answer("Có 2 lỗi, ở yêu cầu 12 và 907."),
        loop={"cut_check": Check()},
        preset="balanced",
    )
    assert result.answer == "Có 2 lỗi, ở yêu cầu 12 và 907."


def test_a_search_and_a_new_file_know_the_kept_file_through_the_registry(store):  # noqa: F811
    """The tool the model calls marks the file, and the new file's checks get its text."""
    owner, calls = uuid4(), []
    data = "dòng 1 INFO\n" * 50 + "dòng 51 ERROR yêu cầu 907\n"
    kept = upload(store, owner, "may-chu.log", data.encode())["id"]

    async def made(owner, one, *, run_id):
        calls.append(one)
        return chat_tools.ToolOutcome(one, "done", evidence=b"ok")

    registry = ToolRegistry(
        SimpleNamespace(run=made),
        owner,
        store=store,
        evidence=[block_of(earlier("may-chu.log", "dòng 1", file_id=kept, cut=True))],
    )
    assert not registry.searched_files
    found = asyncio.run(
        registry.execute("file.grep", {"file_id": kept, "pattern": "ERROR"})
    )
    assert "907" in found.text and registry.searched_files == {kept}
    asyncio.run(registry._creation_handler("doc.create_docx")({"request": "Báo cáo"}))
    assert "yêu cầu 907" in document_tools.review_source(calls[0])


# --- a whole turn over the log of the trial (H3, H4, H5) ----------------------------------------

LINES = [
    f"2026-12-01 INFO yeu cau {n} xong"
    if n not in (37, 3980)
    else f"2026-12-01 ERROR yeu cau {n} loi"
    for n in range(1, 4001)
]


def log_turn(
    auth_settings,
    tmp_path,
    monkeypatch,
    said,
    about,
    *replies,
    words=("ERROR",),
    better="second",
    own=False,
):
    """One turn with the log and a contract; returns (text, questions, evidence).

    They came with an earlier message, or with this one (``own``).
    """
    asked, sent, kept = [], [], {}
    tmp_path.mkdir(exist_ok=True)

    async def ask(inference, kind, question, schema, data):
        asked.append(kind)
        if kind == "cut_files":
            assert [item["name"] for item in data["files"].values()] == [
                "may-chu.log",
                "hop-dong.txt",
            ]
            named = [about] if isinstance(about, str) else about
            return {"about": named, "file_1": "rest_needed"}
        return {
            "file_words": {"file_1": list(words)},
            "file_answer": {"better": better},
        }.get(kind)

    monkeypatch.setattr(routes.request_intent, "ask", ask)
    client, inference = agent_client(tmp_path, monkeypatch, list(replies))
    original = inference.agent_call

    async def agent_call(messages, **options):
        sent.append((list(messages), options["evidence"]))
        text, calls, report = await original(messages, **options)
        for item in calls:
            item["arguments"] = {**item["arguments"], **kept}
        told = {"unread_evidence": [0]}
        if not own:
            shown = files_block.shown_parts(options["evidence"][-1])
            told = {"earlier_shown": shown}
            # The real inference leaves this for the route.
            options["earlier_seen"]["shown"] = shown
        return text, calls, {**(report or {}), **told}

    inference.agent_call = agent_call
    with client:
        held = client.app.state.artifact_store
        owner = auth_settings["principals"][0]
        log = upload(held, owner, "may-chu.log", "\n".join(LINES).encode())["id"]
        kept["file_id"] = log
        start = "\n".join(LINES[:591])
        files = [
            {"name": "may-chu.log", "content": start, "file_id": log, "cut": True},
            {"name": "hop-dong.txt", "content": "Thời hạn thuê: 24 tháng"},
        ]
        response = http_turn(
            client,
            auth_settings,
            [{"role": "user", "content": said}],
            **{"attachments" if own else "earlier_files": files},
        )
    assert response.status_code == 200, response.text
    return "".join(content_frames(response.text)), asked, sent


@pytest.mark.usefixtures("files_without_orders")
def test_http_the_answer_rests_on_the_lines_the_host_found(
    auth_settings, tmp_path, monkeypatch
):
    text, asked, sent = log_turn(
        auth_settings,
        tmp_path,
        monkeypatch,
        "Lỗi cuối cùng xảy ra ở yêu cầu số mấy?",
        "file_1",
        reply("Yêu cầu 591."),
        reply("Yêu cầu 3980."),
    )
    assert text == "Yêu cầu 3980."
    assert asked == ["cut_files", "file_words", "file_answer"]
    (first, before), (second, after) = sent
    assert second[: len(first)] == first and second[-1]["role"] == "tool"
    assert "[37] " in second[-1]["content"] and "[3980] " in second[-1]["content"]
    assert len(before[-1]) > 15000 > 6000 > len(after[-1])
    assert "24 tháng".encode() in after[-1]


@pytest.mark.usefixtures("files_without_orders")
def test_http_a_question_about_the_contract_gets_its_answer(
    auth_settings, tmp_path, monkeypatch
):
    text, asked, sent = log_turn(
        auth_settings,
        tmp_path,
        monkeypatch,
        "Trong hợp đồng, thời hạn thuê là bao lâu?",
        "file_2",
        reply("Thời hạn thuê là 24 tháng."),
    )
    assert text == "Thời hạn thuê là 24 tháng."
    assert asked == ["cut_files"] and len(sent) == 1


ONLY_37 = "Lỗi ERROR duy nhất trong toàn bộ nhật ký là ở yêu cầu 37."


@pytest.mark.parametrize("own", [False, True])
def test_http_a_draft_core_prefers_still_says_it_read_the_start(
    auth_settings, tmp_path, monkeypatch, own
):
    text, asked, _ = log_turn(
        auth_settings,
        tmp_path,
        monkeypatch,
        "Có những lỗi ERROR nào?",
        "file_1",
        reply(ONLY_37),
        reply("Nhật ký có 4000 yêu cầu."),
        better="first",
        own=own,
    )
    assert asked[-1] == "file_answer" and text.startswith(ONLY_37)
    assert "“may-chu.log”" in text and "4000" not in text


@pytest.mark.parametrize("own", [False, True])
@pytest.mark.parametrize("words", [(), ("zzz",)])
def test_http_a_useless_search_of_the_model_does_not_vouch_for_the_answer(
    auth_settings, tmp_path, monkeypatch, own, words
):
    """It looked for a word that stands nowhere and then spoke of the whole log."""
    useless = {"name": "file.grep", "arguments": {"pattern": "zzz"}}
    text, asked, _ = log_turn(
        auth_settings,
        tmp_path,
        monkeypatch,
        "Có những lỗi ERROR nào?",
        "file_1",
        ("", [useless], {}),
        reply(ONLY_37),
        words=words,
        own=own,
    )
    assert text.startswith(ONLY_37) and "Lưu ý:" in text and "“may-chu.log”" in text
    assert ("đã tìm “zzz”" in text) is bool(words)


@pytest.mark.usefixtures("files_without_orders")
def test_http_an_attachment_the_message_is_not_about_is_not_told(
    auth_settings, tmp_path, monkeypatch
):
    text, asked, _ = log_turn(
        auth_settings,
        tmp_path,
        monkeypatch,
        "Trong hợp đồng, thuê bao lâu?",
        "file_2",
        reply("24 tháng."),
        own=True,
    )
    assert text == "24 tháng." and asked == ["cut_files"]


def test_a_question_sees_the_pages_and_not_the_notes_above_them():
    """The notes of a half-read scan alone are longer than what the first question shows."""
    notes = "Nội dung trích tự động từ PDF (40 trang).\n" + "Ghi chú của máy chủ. " * 25
    scan = (
        f"Attached file: quet.pdf\n\n{notes}\n\n--- Trang 7 (local_vlm) ---\nSố 766/CV"
    )
    short = "Attached file: a.pdf\n\nGhi chú.\n\n--- Trang 1 (native_pdf) ---\nChào"
    starts = [
        item.start for item in cut_files.turn_files([scan.encode(), short.encode()])
    ]
    assert starts[0].startswith("--- Trang 7")
    assert starts[1].startswith("Ghi chú.")


@pytest.mark.parametrize("notes", [5, 25])
def test_the_start_of_a_word_file_is_its_text_and_not_its_picture(notes):
    """Pictures stand after all typed text; only the host's own lines are passed over."""
    head = "Nội dung trích tự động từ tài liệu Word (DOCX).\n" + "Ghi chú. " * notes
    typed = "Báo cáo quý 3\n" + "dòng chữ\n" * 200
    word = f"{head}\n\n{typed}\n--- Hình 1 (local_vlm) ---\nLogo"
    log = "log " * 200 + "\n\n--- Trang 5 của nhật ký\nabc"
    evidence = [
        f"Attached file: {n}\n\n{t}".encode()
        for n, t in (("a.docx", word), ("a.log", log))
    ]
    first, second = (item.start for item in cut_files.turn_files(evidence))
    assert first == (word if notes == 5 else word.partition("\n\n")[2])
    assert second == log
    # Nothing but the notes is all there is to show.
    assert cut_files.content_of(f"{head * 3}\n\n") == f"{head * 3}\n\n"
