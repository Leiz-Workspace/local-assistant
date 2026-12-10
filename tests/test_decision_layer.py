"""ADR-211 (P5.1): the pure decision layer: signal order, structural rule, heads, config."""

import json
import re
import time
from dataclasses import replace
from itertools import product

import numpy as np
import pytest

from src.application.services import decision_layer as dl
from src.application.services.capability_router import Route
from src.application.services.decision_layer import (
    Decision,
    DecisionConfigError,
    DecisionInput,
    HeadResult,
    RegexFacts,
    SourceFact,
)
from src.application.services.tool_registry import CREATE_TOOLS

SHA = "a" * 64
ALL_GROUPS = (
    "none",
    "image",
    "document:docx",
    "document:xlsx",
    "document:pdf",
    "compute",
    "memory",
    "convert",
    "edit_docx",
    "skill:recipe-card",
)
DOCX = SourceFact("docx", "kept")


def head(label, score=0.9, margin=0.5, accepted=True, uncertain=False):
    return HeadResult(label, score, margin, "none", accepted, uncertain)


def turn(
    text="x", *, sources=(), groups=ALL_GROUPS, regex=None, targets=None, cards=()
):
    return DecisionInput(
        text=text,
        sources=tuple(sources),
        groups=tuple(groups),
        skill_cards=tuple(cards),
        convert_targets=frozenset(targets or ()),
        regex=regex or RegexFacts(),
    )


def decide(inp, group=None, file=None, skill=None):
    return dl.decide(
        inp,
        group=group,
        file=file,
        skill=skill,
        bank_sha256=SHA,
        create_tools=CREATE_TOOLS,
    )


# --- signal order ------------------------------------------------------------------------------


def test_short_reply_stops_before_any_head():
    inp = turn("ok", regex=RegexFacts(short_reply=True))
    decision = decide(inp, group=head("image"), skill=head("recipe-card"))
    assert decision.group == "none" and decision.stage == "regex"
    assert decision.route() is None


def test_regex_overwrite_beats_every_head():
    inp = turn(sources=(DOCX,), regex=RegexFacts(overwrite=True, transform_kind="edit"))
    decision = decide(inp, group=head("document:docx"), file=head("create"))
    assert decision.file_op == "overwrite" and decision.stage == "rule"
    assert decision.group == "none"


def test_regex_transform_beats_the_file_head():
    inp = turn(
        sources=(DOCX,),
        regex=RegexFacts(
            transform_kind="convert", transform_targets=frozenset({"pdf"})
        ),
    )
    decision = decide(inp, file=head("edit"))
    assert decision.file_op == "convert" and decision.group == "convert"
    assert decision.targets == frozenset({"pdf"})


def test_file_head_decides_when_regex_is_silent():
    inp = turn("make it a pdf", sources=(DOCX,), targets={"pdf"})
    decision = decide(inp, group=head("document:pdf"), file=head("convert"))
    assert decision.file_op == "convert" and decision.group == "convert"
    assert "doc.create_pdf" in decision.withheld_create


def test_group_head_without_source():
    decision = decide(turn(), group=head("image"))
    assert decision.group == "image" and decision.file_op == "create"
    assert decision.stage == "knn" and decision.route() == Route("image", False)


def test_unaccepted_group_gives_none():
    decision = decide(turn(), group=head("image", accepted=False))
    assert decision.group == "none" and decision.route() is None


def test_label_outside_the_enum_is_none():
    decision = decide(turn(groups=("none",)), group=head("image"))
    assert decision.group == "none"


def test_skill_head_only_when_the_group_head_gives_none():
    cards = (("recipe-card", "d"),)
    decision = decide(turn(cards=cards), group=head("image"), skill=head("recipe-card"))
    assert decision.group == "image"
    decision = decide(
        turn(cards=cards), group=head("none"), skill=head("recipe-card", 0.9, 0.05)
    )
    assert decision.group == "skill:recipe-card" and decision.stage == "skill"
    assert decision.route().skill_name == "recipe-card"


def test_skill_outside_the_enum_is_ignored():
    decision = decide(turn(groups=("none",)), group=head("none"), skill=head("other"))
    assert decision.group == "none"


def test_knn_convert_without_source_is_none():
    decision = decide(turn(), group=head("convert"))
    assert decision.group == "none" and decision.file_op == "none"


def test_knn_convert_with_source_decides_the_file_op():
    inp = turn("to pdf", sources=(DOCX,), targets={"pdf"})
    decision = decide(inp, group=head("convert"))
    assert decision.file_op == "convert" and decision.group == "convert"
    assert decision.withheld_create == frozenset({"doc.create_pdf"})


def test_deliberate_alone_routes_only_the_preset():
    decision = decide(turn(regex=RegexFacts(deliberate=True)))
    assert decision.route() == Route("none", True)


# --- structural rule (§6.1) ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "file_op, has_source, enum",
    list(
        product(
            ("none", "create", "convert", "edit", "overwrite"),
            (False, True),
            (ALL_GROUPS, ("none", "image", "document:docx")),
        )
    ),
)
def test_structural_rule_over_every_combination(file_op, has_source, enum):
    requested = frozenset({"doc.create_docx"})
    inp = turn(
        "x to pdf",
        sources=(DOCX,) if has_source else (),
        groups=enum,
        targets={"pdf"},
        regex=RegexFacts(requested_create=requested),
    )
    for group in ("image", "document:docx", "document:pdf", "none"):
        decision = decide(inp, group=head(group), file=head(file_op))
        if has_source and file_op in dl.SOURCE_FILE_OPS:
            assert not dl.creation_group(decision.group)
            assert decision.file_op == file_op and decision.stage == "rule"
            if file_op == "convert":
                expected = "convert" if "convert" in enum else "none"
                assert decision.group == expected
                assert decision.withheld_create == frozenset({"doc.create_pdf"})
            elif file_op == "edit":
                expected = "edit_docx" if "edit_docx" in enum else "none"
                assert decision.group == expected
                assert decision.withheld_create == requested
            else:
                assert decision.group == "none"
                assert decision.withheld_create == requested
        else:
            assert decision.withheld_create == frozenset()
        if not has_source:
            assert decision.withheld_create == frozenset()


def test_withheld_only_names_create_tools():
    regex = RegexFacts(requested_create=frozenset({"doc.create_docx", "web.search"}))
    assert dl.withheld_for("edit", frozenset(), regex, CREATE_TOOLS) == frozenset(
        {"doc.create_docx"}
    )
    assert (
        dl.withheld_for("none", frozenset({"pdf"}), regex, CREATE_TOOLS) == frozenset()
    )
    assert dl.withheld_for("create", frozenset(), regex, CREATE_TOOLS) == frozenset()


def test_convert_withholds_the_target_kinds_only():
    withheld = dl.withheld_for(
        "convert", frozenset({"pdf", "csv"}), RegexFacts(), CREATE_TOOLS
    )
    assert withheld == {
        name for name, command in CREATE_TOOLS.items() if command in {"pdf", "csv"}
    }


# --- router output (§6.3) ----------------------------------------------------------------------


def test_router_none_keeps_the_knn_decision():
    base = decide(turn(), group=head("image", accepted=False, uncertain=True))
    after = dl.apply_router(base, None, turn(), CREATE_TOOLS)
    assert after.router_consulted and after.group == base.group


def test_router_creation_group_dropped_under_a_source_file_op():
    inp = turn(sources=(DOCX,), regex=RegexFacts(overwrite=True))
    base = decide(inp)
    after = dl.apply_router(base, Route("document:docx"), inp, CREATE_TOOLS)
    assert after.group == "none" and after.stage == "rule"
    assert after.withheld_create == base.withheld_create


def test_router_convert_decides_the_file_op_with_a_source():
    inp = turn("as pdf", sources=(DOCX,), targets={"pdf"})
    base = decide(inp)
    after = dl.apply_router(base, Route("convert"), inp, CREATE_TOOLS)
    assert after.file_op == "convert" and after.stage == "router"
    assert after.withheld_create == frozenset({"doc.create_pdf"})


def test_router_convert_without_source_is_none():
    base = decide(turn())
    after = dl.apply_router(base, Route("edit_docx"), turn(), CREATE_TOOLS)
    assert after.group == "none" and after.file_op == "none"


def test_router_group_outside_enum_is_none():
    inp = turn(groups=("none",))
    after = dl.apply_router(decide(inp), Route("image"), inp, CREATE_TOOLS)
    assert after.group == "none"


def test_router_creation_group_without_source():
    after = dl.apply_router(decide(turn()), Route("image", True), turn(), CREATE_TOOLS)
    assert after.group == "image" and after.file_op == "create" and after.deliberate


# --- uncertain zone ------------------------------------------------------------------------------


def unit(vector):
    vector = np.asarray(vector, dtype=np.float32)
    return vector / np.linalg.norm(vector)


def test_knn_is_deterministic_and_weighted():
    vectors = np.stack([unit([1, 0]), unit([1, 0.1]), unit([0, 1])])
    labels = ("image", "image", "none")
    result = dl.knn_head(
        unit([1, 0]),
        vectors,
        labels,
        {"image", "none"},
        k=3,
        temperature=0.02,
        accept=0.5,
        margin=0.1,
    )
    assert result.label == "image" and result.accepted and not result.uncertain
    again = dl.knn_head(
        unit([1, 0]),
        vectors,
        labels,
        {"image", "none"},
        k=3,
        temperature=0.02,
        accept=0.5,
        margin=0.1,
    )
    assert again == result
    assert result.score == pytest.approx(1.0, abs=1e-6)


def test_knn_labels_outside_allowed_become_none():
    vectors = np.stack([unit([1, 0]), unit([0, 1])])
    result = dl.knn_head(
        unit([1, 0]),
        vectors,
        ("image", "none"),
        {"none"},
        k=2,
        temperature=0.05,
        accept=0.5,
        margin=0.1,
    )
    assert result.label == "none"


def test_knn_uncertain_below_accept_within_delta():
    vectors = np.stack([unit([1, 0]), unit([1, 0]), unit([1, 0])])
    result = dl.knn_head(
        unit([1, 0]),
        vectors,
        ("image", "image", "none"),
        {"image", "none"},
        k=3,
        temperature=0.05,
        accept=0.75,
        margin=0.1,
    )
    # image share 2/3: below 0.75 but within DELTA_UNCERTAIN.
    assert result.label == "image" and not result.accepted and result.uncertain


def test_knn_not_uncertain_far_below_accept():
    vectors = np.stack([unit([1, 0])] * 5)
    result = dl.knn_head(
        unit([1, 0]),
        vectors,
        ("image", "none", "none", "none", "none"),
        {"image", "none"},
        k=5,
        temperature=0.05,
        accept=0.9,
        margin=0.1,
    )
    assert not result.uncertain


def test_knn_uncertain_above_accept_without_margin():
    vectors = np.stack([unit([1, 0])] * 4)
    result = dl.knn_head(
        unit([1, 0]),
        vectors,
        ("image", "image", "memory", "memory"),
        {"image", "memory", "none"},
        k=4,
        temperature=0.05,
        accept=0.5,
        margin=0.1,
    )
    assert not result.accepted and result.uncertain


def test_skill_head_uncertain_uses_skill_delta():
    cards = np.stack([unit([1, 0.0]), unit([0, 1])])
    query = unit([1, 0.05])
    score = float(cards[0] @ query)
    result = dl.skill_head(query, cards, ("a", "b"), accept=score + 0.02, margin=0.0)
    assert not result.accepted and result.uncertain
    result = dl.skill_head(query, cards, ("a", "b"), accept=score + 0.05, margin=0.0)
    assert not result.uncertain
    assert dl.skill_head(query, None, (), accept=0.8, margin=0.0) is None


def test_skill_head_never_accepts_a_lone_card():
    # cos(top1) - cos(top2) needs a runner-up: one card is at most uncertain (§5 [3s]).
    query = unit([1, 0.0])
    cards = np.stack([unit([1, 0.05])])
    score = float(cards[0] @ query)
    lone = dl.skill_head(query, cards, ("ws-skill",), accept=0.92, margin=0.05)
    assert lone.label == "ws-skill" and score > 0.99
    assert not lone.accepted and lone.uncertain and lone.margin == 0.0
    # Even with a zero margin the head does not accept a lone card.
    assert not dl.skill_head(query, cards, ("a",), accept=0.5, margin=0.0).accepted
    far = dl.skill_head(query, cards, ("a",), accept=score + 0.1, margin=0.0)
    assert not far.accepted and not far.uncertain
    pair = np.stack([unit([1, 0.05]), unit([0, 1])])
    assert dl.skill_head(query, pair, ("a", "b"), accept=0.92, margin=0.05).accepted
    decision = decide(
        turn(cards=(("recipe-card", "d"),)),
        group=head("none", accepted=False),
        skill=replace(lone, label="recipe-card"),
    )
    assert decision.group == "none" and decision.uncertain


def test_decision_uncertain_only_when_nothing_chosen():
    decision = decide(turn(), group=head("image", accepted=False, uncertain=True))
    assert decision.uncertain
    decision = decide(turn(), group=head("image", uncertain=True))
    assert not decision.uncertain


def test_run_heads_skips_the_file_head_without_source():
    vectors = np.stack([unit([1, 0]), unit([0, 1])])
    thresholds = dl.Thresholds(5, 0.02, 0.5, 0.1, 0.5, 0.1, 0.8, 0.0)
    group, file, skill = dl.run_heads(
        unit([1, 0]),
        turn(),
        group_vectors=vectors,
        group_labels=("image", "none"),
        file_vectors=vectors,
        file_labels=("convert", "none"),
        card_vectors=None,
        card_names=(),
        thresholds=thresholds,
    )
    assert group.label == "image" and file is None and skill is None
    group, file, _ = dl.run_heads(
        unit([1, 0]),
        turn(sources=(DOCX,)),
        group_vectors=vectors,
        group_labels=("image", "none"),
        file_vectors=vectors,
        file_labels=("convert", "none"),
        card_vectors=None,
        card_names=(),
        thresholds=thresholds,
    )
    assert file.label == "convert"


# --- text helpers --------------------------------------------------------------------------------


def test_truncate_keeps_head_and_tail():
    ids = list(range(300))
    kept = dl.truncate_ids(ids)
    assert len(kept) == 128 and kept[:64] == ids[:64] and kept[64:] == ids[-64:]
    assert dl.truncate_ids(list(range(10))) == list(range(10))


def test_user_words_strips_host_blocks():
    text = "Đổi file này sang PDF\n[Host: tệp đính kèm a.docx]\n[Host: khác]"
    assert dl.user_words(text) == "Đổi file này sang PDF"
    assert dl.user_words("a [Host: x [y] z]") == "a [Host: x [y] z]"
    assert dl.user_words("a [Host: x] [note]") == "a [Host: x] [note]"
    assert dl.user_words("a [Host:]  \n") == "a"
    assert dl.user_words("  [Host: only]") == ""
    assert dl.user_words(None) == ""


LONG_INPUTS = {
    "spaces": "Sua file nay" + " " * 262000 + ".",
    "host_blocks": "x" + "[Host: a]" * 29000,
    "spaces_then_block": "Overwrite it" + " " * 131000 + "[Host: n]" + " " * 131000,
    "words": "ghi đè " * 37000,
}


@pytest.mark.parametrize("name", sorted(LONG_INPUTS))
def test_text_helpers_are_linear_on_request_size_input(name):
    # Regression: a backtracking host-block regex took about 8 s per call at 100k spaces
    # and ran four times on the event loop before the decision bound applied.
    text = LONG_INPUTS[name]
    assert len(text) <= 262144
    started = time.perf_counter()
    for helper in (
        dl.user_words,
        dl.overwrite_intent,
        dl.deliberate_intent,
        dl.short_reply,
    ):
        helper(text)
    assert time.perf_counter() - started < 1.0


# One positive per ADR-211 §6.2 phrase (OVERWRITE_PHRASES order, then "in place").
OVERWRITE_POSITIVE = [
    "Ghi đè file nguồn giúp mình.",
    "Lưu đè lên bản cũ nhé",
    "Thay thế file gốc bằng bản đã sửa",
    "Cập nhật thẳng vào file Word này",
    "Sửa trực tiếp trong file này giúp mình",
    "Overwrite the source file.",
    "It is fine if the attachment gets overwritten.",
    "Replace the original document with the fixed version",
    "Please save it over the original.",
    "Write it back to the original when you are done.",
    "Update the attached file directly.",
    "Edit it in place.",
    "Fix the typos in-place, please.",
    "Don't make a new file, overwrite the source.",
    "Không cần tạo file mới, ghi đè file gốc luôn.",
]
# A near miss for each phrase, the negated requests of the review and in-place idioms.
OVERWRITE_NEGATIVE = [
    "Ghi đè là gì?",
    "How do I overwrite a file in Linux?",
    "Làm sao để ghi đè file trong Python?",
    "Tạo file Word mới về kế hoạch học tập",
    "Lưu lại thành một bản mới",
    "Thay thế từ này bằng từ khác trong câu",
    "Cập nhật cho mình tin tức hôm nay",
    "Sửa giúp mình câu này cho mượt hơn",
    "Replace the word cat with dog in this sentence",
    "How can I save over 30% on groceries?",
    "Write back to me when you can",
    "Update the original plan with a new timeline in a new file",
    "Use this in place of that one",
    "We have safety measures in place for this file",
    "Make a PDF version of this document; do not overwrite the source file.",
    "Make a summary PDF of this report and keep the original in place.",
    "Leave the attachment in place and make a copy.",
    "Đổi file này sang PDF, đừng ghi đè file gốc nhé.",
    "Chuyển tài liệu này sang PDF nhưng không ghi đè lên bản cũ.",
    "Convert this file to PDF, but don't overwrite the original.",
    "Never overwrite the attached file, create a copy instead.",
    "Create a new docx without overwriting the original",
    "",
]


@pytest.mark.parametrize("text", OVERWRITE_POSITIVE)
def test_overwrite_intent_positive(text):
    assert dl.overwrite_intent(text)


@pytest.mark.parametrize("text", OVERWRITE_NEGATIVE)
def test_overwrite_intent_negative(text):
    assert not dl.overwrite_intent(text)


def test_every_overwrite_phrase_has_a_positive_case():
    folded = [dl._fold(text) for text in OVERWRITE_POSITIVE]
    for phrase in dl.OVERWRITE_PHRASES:
        pattern = re.compile(dl._B + f"(?:{phrase})" + dl._E)
        assert any(pattern.search(text) for text in folded), phrase


@pytest.mark.parametrize(
    "text, kind, targets",
    [
        ("Đổi file này sang PDF, đừng ghi đè file gốc nhé.", "convert", {"pdf"}),
        (
            "Convert this file to PDF, but don't overwrite the original.",
            "convert",
            {"pdf"},
        ),
        ("Make a summary PDF of this report and keep the original in place.", None, ()),
    ],
)
def test_negated_overwrite_keeps_convert_and_create(text, kind, targets):
    # The review's case: a negated overwrite must not beat transform_kind or withhold
    # the requested creation tool.
    regex = RegexFacts(
        requested_create=frozenset({"doc.create_pdf"}),
        transform_kind=kind,
        transform_targets=frozenset(targets),
        overwrite=dl.overwrite_intent(text),
    )
    assert regex.overwrite is False
    decision = decide(turn(text, sources=(DOCX,), regex=regex, targets={"pdf"}))
    assert decision.file_op != "overwrite"
    if kind == "convert":
        assert decision.file_op == "convert" and decision.group == "convert"
    else:
        assert decision.withheld_create == frozenset()


def test_heuristics_digest_is_pinned():
    # Any change to the overwrite/deliberate heuristics after the P51H registration must
    # be deliberate: update this value, the calibration report and ADR-211 together.
    assert dl.heuristics_sha256() == HEURISTICS_SHA256


HEURISTICS_SHA256 = "883ef83c18ee4ba7cbdd6bede4d02d58fedb7c63ae21d6788c28685409b57284"


def test_deliberate_intent():
    assert dl.deliberate_intent("Hãy suy nghĩ kỹ rồi trả lời")
    assert dl.deliberate_intent("Think it through step by step")
    assert not dl.deliberate_intent("Trả lời nhanh giúp mình")


def test_short_reply():
    assert dl.short_reply("Có, làm đi")
    assert dl.short_reply("ok")
    assert not dl.short_reply(
        "Tạo cho mình một file Excel theo dõi chi tiêu hằng tháng"
    )


def test_convert_targets_follow_the_verb_and_the_allowed_set():
    assert dl.convert_targets_in("Đổi file Word này sang PDF", frozenset({"pdf"})) == {
        "pdf"
    }
    assert dl.convert_targets_in("convert to csv", frozenset({"pdf"})) == frozenset()


# --- config and bank -----------------------------------------------------------------------------


def config(**changes):
    record = {
        "schema": 1,
        "version": "p51-v1",
        "model": {
            "id": "e5-small-int8",
            "profile": "configs/embedding-candidates.json",
            "max_tokens": 128,
            "threads": 2,
        },
        "bank": {"path": "configs/decision/exemplars.json", "sha256": SHA},
        "knn": {"k": 10, "temperature": 0.02},
        "group": {"accept": 0.6, "margin": 0.2},
        "file": {"accept": 0.6, "margin": 0.2},
        "skill": {"accept": 0.85, "margin": 0.01},
        "uncertain": {"delta": 0.15, "skill_delta": 0.03},
        "cross_encoder": {"enabled": False},
        "calibration": {
            "date": "2026-12-10",
            "sets": ["P5/dev"],
            "report": "docs/P51_DECISION_CALIBRATION.md",
            "result_sha256": SHA,
        },
    }
    for path, value in changes.items():
        target = record
        keys = path.split("__")
        for key in keys[:-1]:
            target = target[key]
        if value is KeyError:
            del target[keys[-1]]
        else:
            target[keys[-1]] = value
    return json.dumps(record).encode("utf-8")


def test_config_loads():
    loaded = dl.load_config(config())
    assert loaded.thresholds.k == 10 and loaded.model_id == "e5-small-int8"
    assert len(loaded.sha256) == 64


@pytest.mark.parametrize(
    "changes",
    [
        {"schema": 2},
        {"model__id": "other"},
        {"model__max_tokens": 256},
        {"model__threads": 0},
        {"model__profile": "x.json"},
        {"bank__path": "../x.json"},
        {"bank__sha256": "x"},
        {"knn__k": 7},
        {"knn__temperature": 0.03},
        {"group__accept": 1.5},
        {"skill__margin": -0.1},
        {"uncertain__delta": 0.2},
        {"cross_encoder__enabled": True},
        {"extra": 1},
        {"calibration": KeyError},
        {"calibration__sets": "x"},
    ],
)
def test_config_refuses_every_defect(changes):
    with pytest.raises(DecisionConfigError) as error:
        dl.load_config(config(**changes))
    assert error.value.code == "config_invalid" and str(error.value) == "config_invalid"


def test_config_error_never_carries_text():
    with pytest.raises(DecisionConfigError) as error:
        dl.load_config(b"{not json: secret prompt}")
    assert "secret" not in str(error.value)


def test_audit_fields_are_closed():
    decision = Decision(group="skill:recipe-card", stage="skill")
    fields = dl.audit_fields(decision, state="ready", ms=3, sources=1)
    assert set(fields) == {
        "state",
        "stage",
        "group",
        "skill",
        "file_op",
        "withheld",
        "uncertain",
        "router",
        "sources",
        "ms",
    }
    assert fields["group"] == "skill" and "recipe" not in json.dumps(fields)
    assert (
        dl.audit_fields(None, state="bogus", ms=0, sources=0)["state"] == "unavailable"
    )
