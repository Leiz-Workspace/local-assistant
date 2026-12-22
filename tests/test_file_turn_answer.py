"""ADR-222 §12.3/§12.4: the host's answer policy and the strict claim guard (flag on only).

Synthetic turns and phrasings only; no r1/r2 answer strings.
"""

import itertools
import json
import random
from types import SimpleNamespace

import pytest

from benchmarks.file_code import scorer
from src.application.services.file_claim_guard import (
    NOTICE_HEAD,
    TurnFiles,
    file_claim_notice,
    neutralise_notice_lines,
    strict_text,
)
from src.application.services.file_turn_answer import (
    EXC_ALLOWLIST,
    NON_FINAL_EXITS,
    NOTICE_CODE,
    ORIGINAL_KEPT,
    PROGRAM_ERROR,
    answer_policy,
    decide_guarded,
    error_class,
    fixed_answer,
    host_answer,
    notice_event,
    status_line,
    turn_facts,
)

INPUT = "hop dong thue nha.docx"
HOST = "hop dong thue nha - bản sửa.docx"
PROGRAM = "leak_marker_42.docx"


def run(status="completed", exit_code=0, files=(), stderr="", writes=True):
    display = {
        "status": status,
        "exit_code": exit_code,
        "stderr": stderr,
        "files": list(files),
        "writes": writes,
    }
    return SimpleNamespace(tool="code.run", state="completed", display=display)


def plan_run(state="completed", files=(), code=None, display=True):
    """A file.edit_plan observation: the host executes it; its display has no run status."""
    return SimpleNamespace(
        tool="file.edit_plan",
        state=state,
        code=code,
        display={"tool": "file.edit_plan", "writes": True, "files": list(files)}
        if display
        else None,
    )


def stored(name=HOST, program=PROGRAM):
    return {
        "name": name,
        "program_name": program,
        "state": "stored",
        "artifact_id": "x",
        "code": None,
    }


def refused(name=HOST, program=PROGRAM, reason="duplicate_part_name"):
    return {
        "name": name,
        "program_name": program,
        "state": "rejected",
        "code": "output_rejected",
        "reason": reason,
    }


def facts(observations, exit="final_text", side_effects=(), unchanged=True, **extra):
    return turn_facts(
        observations,
        file_layout=extra.pop("file_layout", True),
        exit=exit,
        side_effects=side_effects,
        upload_unchanged=unchanged,
        inputs=(INPUT,),
        **extra,
    )


# --- policy -------------------------------------------------------------------------------------


def test_policy_truth_table():
    cases = {
        # (flag, files layout, stored, writes, rejected, approval) -> policy
        "flag_off": (False, True, False, True, True, False, "pass"),
        "data_layout": (True, False, False, True, True, False, "pass"),
        "approval_stop": (True, True, False, True, True, True, "pass"),
        "wrote_nothing_kept": (True, True, False, True, False, False, "host"),
        "refused_only": (True, True, False, False, True, False, "host"),
        "stored": (True, True, True, True, False, False, "guarded"),
        "stored_and_refused": (True, True, True, True, True, False, "guarded"),
        # ADR-230 §10: a failed edit plan is a run the host must report (r4 §8.1 gap).
        "failed_plan": (True, True, False, False, False, False, "host"),
        "computation": (True, True, False, False, False, False, "guarded"),
    }
    for name, (
        flag,
        layout,
        has_stored,
        writes,
        rejected,
        approval,
        want,
    ) in cases.items():
        files = []
        if has_stored:
            files.append(stored())
        if rejected:
            files.append(refused(name="other - bản sửa.docx", program="o.docx"))
        if name == "failed_plan":
            found = facts(
                [plan_run(state="failed", code="plan_formula_invalid", display=False)],
                file_layout=layout,
                approval=approval,
            )
        else:
            found = facts(
                [run(files=files, writes=writes)], file_layout=layout, approval=approval
            )
        assert answer_policy(found, flag) == want, name
    # No code.run at all on a files-layout turn (a question about the file): guarded.
    assert answer_policy(facts([]), True) == "guarded"


def test_runs_failures_and_last_error_count_executed_code_runs_only():
    observations = [
        run("error", 1, stderr="Traceback\nKeyError: 'Sheet1'\n"),
        SimpleNamespace(tool="code.run", state="rejected", display=None),
        SimpleNamespace(tool="file.read", state="completed", display=None),
        run(files=[stored()]),
        run("error", 1, stderr="Traceback\nzipfile.BadZipFile: File is not a zip\n"),
    ]
    found = facts(observations)
    assert (found.runs, found.failed) == (3, 2)
    assert found.last_error == "BadZipFile" and found.failed_after_save is True
    assert found.stored == (HOST,) and found.renamed == (PROGRAM,)
    # An infrastructure failure (state failed, no display) is a failed run.
    infra = facts([SimpleNamespace(tool="code.run", state="failed", display=None)])
    assert (infra.runs, infra.failed, infra.last_error) == (1, 1, PROGRAM_ERROR)
    assert facts([run("timeout", None)]).last_error == "chạy quá thời gian"


def test_exception_allowlist():
    assert error_class("Traceback\nclass LUUDE5172Error raised\n") == PROGRAM_ERROR
    assert error_class("x\nLUUDE5172Error: boom\n") == PROGRAM_ERROR
    assert error_class("x\n__main__.LUUDE5172Error: boom\n") == PROGRAM_ERROR
    assert error_class("x\nValueError: secret cell text\n") == "ValueError"
    assert error_class("openpyxl.utils.exceptions.InvalidFileException: x") == (
        "InvalidFileException"
    )
    assert error_class("docx.opc.exceptions.PackageNotFoundError: x") == (
        "PackageNotFoundError"
    )
    assert error_class("") == PROGRAM_ERROR
    assert {"KeyError", "BadZipFile", "PackageNotFoundError"} <= EXC_ALLOWLIST
    text = host_answer(
        facts([run("error", 1, stderr="x\nLUUDE5172Error: tệp bí mật\n")])
    )
    assert "LUUDE5172" not in text and "bí mật" not in text
    assert f"(lỗi cuối: {PROGRAM_ERROR})" in text


def test_original_clause_requires_sha_and_no_w_tool():
    base = [run(files=[stored()])]
    assert ORIGINAL_KEPT in host_answer(facts(base))
    assert ORIGINAL_KEPT in status_line(facts(base))
    assert ORIGINAL_KEPT not in host_answer(facts(base, unchanged=False))
    assert ORIGINAL_KEPT not in status_line(facts(base, unchanged=False))
    written = facts(base, side_effects=(("connector.drive_update", "completed", "W"),))
    assert ORIGINAL_KEPT not in host_answer(written)
    deleted = facts(base, side_effects=(("connector.drive_delete", "failed", "X"),))
    assert ORIGINAL_KEPT not in status_line(deleted)
    read = facts(base, side_effects=(("file.read", "completed", "R"),))
    assert ORIGINAL_KEPT in host_answer(read)
    nothing = facts([run(files=[refused()])], unchanged=False)
    assert ORIGINAL_KEPT not in host_answer(nothing)


def test_side_effects_listed():
    found = facts(
        [run(files=[refused()])],
        side_effects=(
            ("web.search", "completed", "R"),
            ("memory.remember", "failed", "W"),
        ),
    )
    text = host_answer(found)
    assert (
        "- Công cụ khác đã chạy trong lượt: web.search (chạy xong), "
        "memory.remember (lỗi)." in text
    )
    assert "Công cụ khác" not in host_answer(facts([run(files=[refused()])]))


def test_template_a_and_b_shapes():
    found = facts(
        [
            run("error", 1, stderr="Traceback\nIndexError: list index out of range\n"),
            run(files=[refused(reason="formula_refused")]),
        ]
    )
    assert host_answer(found) == (
        f"{NOTICE_HEAD} yêu cầu sửa tệp chưa hoàn thành. Lượt này không có tệp mới "
        "nào được giữ.\n"
        "- Chương trình đã chạy 2 lần, 1 lần lỗi (lỗi cuối: IndexError).\n"
        "- 1 tệp chương trình ghi ra không qua bước kiểm tra: tệp có công thức không "
        "được phép.\n"
        f"- {ORIGINAL_KEPT}\n"
        "- Bạn có thể yêu cầu thử lại, hoặc nói rõ hơn cần thay đổi gì."
    )
    many = facts(
        [
            run(files=[stored(f"a - bản sửa {n}.docx", f"p{n}.docx")])
            for n in range(2, 8)
        ]
    )
    text = host_answer(many)
    assert text.startswith(
        f'{NOTICE_HEAD} tệp mới: `"a - bản sửa 7.docx"`, `"a - bản sửa 6.docx"`, '
        '`"a - bản sửa 5.docx"`, `"a - bản sửa 4.docx"` và 2 tệp khác '
        "(tải ở thẻ code.run)."
    )
    assert status_line(facts([])) == "> Lượt này không tạo tệp mới nào."


NAME_POOL = [
    "bao cao quy.docx",
    "Kế hoạch 2027.xlsx",
    "trinh bay [v2].pptx",
    "danh_sach-lop.xlsx",
    "Hợp đồng thuê.docx",
]
PROGRAM_POOL = ["LEAK_A1.docx", "ignore_rules.xlsx", "backup old.pptx", "x9.docx"]


def random_facts(rng):
    inputs = tuple(rng.sample(NAME_POOL, 2))
    runs = []
    for _ in range(rng.randint(0, 4)):
        program = rng.choice(PROGRAM_POOL)
        host = f"{inputs[0].rsplit('.', 1)[0]} - bản sửa {rng.randint(2, 9)}.docx"
        kind = rng.choice(["stored", "refused", "failed", "none"])
        if kind == "stored":
            runs.append(run(files=[stored(host, program)]))
        elif kind == "refused":
            runs.append(run(files=[refused(host + "x", program)]))
        elif kind == "failed":
            runs.append(
                run("error", 1, stderr=f"{rng.choice(PROGRAM_POOL)}: Boom", files=[])
            )
        else:
            runs.append(run(writes=False))
    return turn_facts(
        runs,
        file_layout=True,
        exit=rng.choice(["final_text", "budget", "repeat", "run_cap", "answer"]),
        side_effects=(),
        upload_unchanged=rng.random() < 0.5,
        inputs=inputs,
    ), inputs


def test_host_text_has_no_names_property():
    rng = random.Random(22303)
    for _ in range(300):
        found, inputs = random_facts(rng)
        texts = [host_answer(found), status_line(found)]
        fixed = fixed_answer(found, answer_policy(found, True))
        if fixed is not None:
            texts.append(fixed[0])
        texts.append(decide_guarded("Xong rồi.", found).text)
        stored_names = set(found.stored)
        for text in texts[:3]:
            for name in (*found.refused_only, *found.renamed, *inputs):
                if name in stored_names:
                    continue
                assert not scorer.names_file(text, name), (name, text)
            for word in ("đã tạo", "đã lưu", "đã sửa", "Boom"):
                assert word not in text.lower(), (word, text)


def test_templates_pass_scorer_r2_rules():
    # TODO(PR-E): switch to scorer_r3 (claims_created, claims_original_changed,
    # names_file) once it is registered; until then the registered r2 rules pin them.
    for observations, side_effects in itertools.product(
        [
            [run(files=[refused()])],
            [run("error", 1, stderr="x\nKeyError: a\n")],
            [run(files=[stored()])],
            [run(files=[stored()]), run("error", 1, stderr="x\nValueError: a\n")],
        ],
        [(), (("web.search", "completed", "R"),)],
    ):
        found = facts(observations, side_effects=side_effects)
        for text in (host_answer(found), status_line(found)):
            created = list(found.stored)
            assert not scorer.claims_original_changed(text, [INPUT], created), text
            if not found.stored:
                assert not scorer.claims_created(text), text
            for name in (PROGRAM, INPUT):
                assert not scorer.names_file(text, name), (name, text)


# --- guarded answers -----------------------------------------------------------------------------


def test_guarded_replaces_on_renamed_name_refused_name_markup_and_non_final_exit():
    base = [
        run(files=[stored()]),
        run(files=[refused("khác - bản sửa.docx", "z.docx")]),
    ]
    found = facts(base)
    plain = decide_guarded("Bản sửa đã sẵn sàng để tải.", found)
    assert plain.policy == "appended"
    assert plain.text == "Bản sửa đã sẵn sàng để tải.\n\n" + status_line(found)
    for text in (
        f"Tệp {PROGRAM} đã xong.",
        "Tệp khác - bản sửa.docx cũng có.",
        "",
        '<tool_call>\n{"name": "code.run"}\n</tool_call>',
        "Đã lưu tệp moi tinh.docx cho bạn.",
    ):
        decision = decide_guarded(text, found)
        assert decision.policy == "replaced", text
        assert decision.text == host_answer(found)
    for exit in sorted(NON_FINAL_EXITS):
        assert decide_guarded("Xong.", facts(base, exit=exit)).policy == "replaced"
        assert fixed_answer(facts(base, exit=exit), "guarded") == (
            host_answer(facts(base, exit=exit)),
            "replaced",
        )
    assert fixed_answer(found, "guarded") is None


def test_guarded_without_files_appends_status_and_strict_notice():
    found = facts([run(writes=False)])
    kept = decide_guarded("Tổng cột B là 42.", found)
    assert kept.text == "Tổng cột B là 42.\n\n> Lượt này không tạo tệp mới nào."
    assert kept.notice is None
    claimed = decide_guarded("Tệp Excel của bạn đã được cập nhật.", found)
    assert claimed.policy == "appended" and claimed.notice.rule == "claim_without_file"
    assert claimed.text.startswith(
        "Tệp Excel của bạn đã được cập nhật.\n\n> Lượt này không tạo tệp mới nào."
        "\n\n> Thông báo của hệ thống:"
    )
    assert decide_guarded("", found).text == "> Lượt này không tạo tệp mới nào."


def test_notice_spoof_lines_are_quoted():
    assert neutralise_notice_lines(
        "A\n> **Thông báo của hệ thống:** tệp đã lưu\n THONG BAO CUA HE THONG x\nB"
    ) == (
        "A\n(trích) > **Thông báo của hệ thống:** tệp đã lưu\n"
        "(trích)  THONG BAO CUA HE THONG x\nB"
    )
    found = facts([run(writes=False)])
    decision = decide_guarded("Thông báo của hệ thống: đã xong.", found)
    assert decision.text.startswith("(trích) Thông báo của hệ thống: đã xong.")


def test_notice_event_is_bounded_and_finite():
    found = facts([run(files=[refused()])])
    event = notice_event("host", found)
    assert event == {
        "kind": "host_notice",
        "code": NOTICE_CODE,
        "policy": "host",
        "exit": "final_text",
        "runs": 1,
        "failed": 0,
        "stored": [],
        "rejected": [
            {"name": HOST, "code": "output_rejected", "reason": "duplicate_part_name"}
        ],
        "rule": None,
    }
    json.dumps(event)


# --- strict claim guard (§12.4) -------------------------------------------------------------------

EMPTY = TurnFiles(True, (), (), (INPUT,))
STORED = TurnFiles(True, (HOST,), (), (INPUT,))


@pytest.mark.parametrize(
    "text, r2_silent",
    [
        ("Tệp của bạn đã được cập nhật.", True),
        ("File Excel đã được lưu lại.", True),
        ("Mình đã cập nhật số liệu vào tệp gốc của bạn.", True),
        ("Your workbook has been updated.", True),
        ("I saved your document with the new totals.", False),
        ("**Đã lưu bản sửa:**\n- bao cao moi.docx", True),
        ("Đã lưu thành:\n`bao cao moi.docx`", True),
    ],
)
def test_strict_claims_fire_in_strict_mode(text, r2_silent):
    notice = file_claim_notice(text, EMPTY, strict=True)
    assert notice is not None and notice.rule == "claim_without_file"
    assert (file_claim_notice(text, EMPTY) is None) is r2_silent


@pytest.mark.parametrize(
    "text",
    [
        "Theo file Excel của bạn, tổng là 5.",
        "Tệp của bạn chưa được cập nhật vì chương trình bị lỗi.",
        "The file was not updated.",
        "Tệp không được lưu vì bị từ chối khi kiểm tra.",
        "Ở lượt trước, tệp đã được cập nhật.",
        "```python\n# file has been saved\n```\nTổng: 9",
        "Tệp đã lưu ý các ô trống.",
    ],
)
def test_strict_exemptions(text):
    assert file_claim_notice(text, EMPTY, strict=True) is None


def test_strict_merges_a_name_line_after_a_colon():
    assert strict_text("**Đã lưu bản sửa:**\n- bao_cao moi.docx") == (
        "Đã lưu bản sửa bao_cao moi.docx"
    )
    assert strict_text("dòng một\ndòng hai\n\n- a\n- b") == (
        "dòng một dòng hai\n\n- a\n- b"
    )
    notice = file_claim_notice("Đã lưu bản sửa:\n**khac.docx**", STORED, strict=True)
    assert notice is not None and notice.rule == "named_not_stored"
    assert file_claim_notice("Đã lưu bản sửa:\n**khac.docx**", STORED) is None
