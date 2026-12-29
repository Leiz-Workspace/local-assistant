"""The frozen v3 query gate and hit selection of the passive measurements (ADR-216 §5)."""

from uuid import UUID

import pytest

from benchmarks import passive_v3 as pr

FILE = UUID(int=0x209)
EPS = 1e-6


def hit(score, text="đoạn văn", chunk="c1", file_id=FILE):
    return {"file_id": str(file_id), "chunk_id": chunk, "score": score, "text": text}


def scores(selection):
    return [h["score"] for h in selection.hits]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Hợp đồng này hết hạn khi nào?", True),
        ("Tóm tắt chương hai của tài liệu", True),
        ("Giá?", True),
        ("What does section 4 say about refunds", True),
        ("ok", False),
        ("Có, làm đi", False),
        ("Xin chào bạn", False),
        ("cảm ơn bạn nhé", False),
        ("hello", False),
        ("12 + 7 * 3", False),
        ("tính 1234 + 5678", False),
        ("", False),
        ("   ", False),
        (None, False),
        ("?!", False),
    ],
)
def test_gate(text, expected):
    assert pr.worth_retrieving(text) is expected


def test_query_is_cut_on_a_character_boundary():
    query = pr.query_text("ê" * 5000)
    assert len(query.encode()) <= pr.MAX_QUERY_BYTES
    assert set(query) == {"ê"}


def test_threshold_and_count():
    hits = [hit(0.9), hit(0.2), hit(pr.PASSIVE_MIN_SCORE), hit(True), hit(0.7, "  ")]
    hits += [hit(0.8 + i / 100, chunk=f"x{i}") for i in range(5)]
    kept = pr.select_hits(hits)
    assert len(kept) == pr.MAX_HITS
    assert [h["score"] for h in kept] == sorted(
        (h["score"] for h in kept), reverse=True
    )
    assert all(h["score"] >= pr.PASSIVE_MIN_SCORE for h in kept)
    assert pr.select_hits([hit(0.1)]) == []
    assert pr.select_hits(None) == []


def test_s1_floor_keeps_exactly_tau_and_drops_just_below():
    tau = pr.PASSIVE_MIN_SCORE
    assert scores(pr.floor_hits([hit(tau)])) == [tau]
    below = pr.floor_hits([hit(tau - EPS)])
    assert below.floor and below.hits == () and below.total == 1
    assert below.top1 == tau - EPS and below.pruned == 0
    assert pr.floor_hits([hit(0.42)], tau=0.42).hits
    assert pr.floor_hits([hit(0.42 - EPS)], tau=0.42).floor


def test_s1_without_candidates():
    for hits in (None, [], [hit(0.9, "   ")], ["x", None]):
        selection = pr.floor_hits(hits)
        assert selection.floor and selection.total == 0 and selection.top1 is None


@pytest.mark.parametrize(
    "bad", [True, False, float("nan"), float("inf"), float("-inf"), "0.9", None]
)
def test_invalid_scores_are_rejected(bad):
    selection = pr.floor_hits([hit(bad), hit(0.6, chunk="ok")])
    assert [h["chunk_id"] for h in selection.hits] == ["ok"]
    assert selection.total == 1 and selection.top1 == 0.6
    assert pr.floor_hits([hit(bad)]).floor


def test_s2_keeps_a_hit_exactly_at_s1_minus_width_and_drops_one_epsilon_below():
    # 0.9 - 0.08 is 0.8200000000000001 in binary; the boundary hit must survive.
    assert 0.9 - pr.RELATIVE_WIDTH > 0.82
    selection = pr.floor_hits([hit(0.9, chunk="a"), hit(0.82, chunk="b")])
    assert scores(selection) == [0.9, 0.82] and selection.pruned == 0
    selection = pr.floor_hits([hit(0.9, chunk="a"), hit(0.82 - EPS, chunk="b")])
    assert scores(selection) == [0.9] and selection.pruned == 1


def test_s2_bound_is_tau_when_s1_minus_width_is_below_it():
    selection = pr.floor_hits(
        [hit(0.52, chunk="a"), hit(0.5, chunk="b"), hit(0.5 - EPS, chunk="c")],
        tau=0.5,
    )
    assert scores(selection) == [0.52, 0.5] and selection.pruned == 1
    # The width boundary computed from a float s1: 0.5 - 0.08 at τ 0.3.
    selection = pr.floor_hits([hit(0.5), hit(0.42, chunk="b")], tau=0.3)
    assert scores(selection) == [0.5, 0.42]


def test_s2_order_cap_and_counts():
    hits = [hit(0.81 + i / 1000, chunk=f"c{i}") for i in range(6)]
    hits += [hit(0.7, chunk="weak"), hit(0.86, chunk="top")]
    selection = pr.floor_hits(hits)
    assert [h["chunk_id"] for h in selection.hits] == ["top", "c5", "c4", "c3"]
    assert selection.total == 8 and selection.top1 == 0.86
    # Only "weak" falls below 0.86 - 0.08; c0..c2 are cut by MAX_HITS, not by S2.
    assert selection.pruned == 1
    selection = pr.floor_hits(hits + [hit(0.95, chunk="best")])
    assert scores(selection) == [0.95] and selection.pruned == 8
    hits = [hit(0.9 - i / 1000, chunk=f"c{i}") for i in range(6)]
    selection = pr.floor_hits(list(reversed(hits)))
    assert [h["chunk_id"] for h in selection.hits] == ["c0", "c1", "c2", "c3"]
    assert len(selection.hits) == pr.MAX_HITS and selection.pruned == 0


def test_the_registered_constants():
    assert (pr.MAX_HITS, pr.TOP_K, pr.PASSIVE_MIN_SCORE) == (4, 4, 0.5)
    assert pr.RELATIVE_WIDTH == 0.08
