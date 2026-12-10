"""ADR-211 §9.3: the registered selection rule of decision_calibrate (constraints, ranking).

Synthetic heads and per-combination outcome tables over real case records: no encoder,
no bank and no CORE. Software checks of the sweep, not a calibration.
"""

from types import SimpleNamespace

import numpy as np
import pytest

from benchmarks.scripts import decision_calibrate as cal
from benchmarks.scripts import tpe2_production_o2 as runner
from src.application.services.decision_layer import HeadResult

GROUP_SCORE = 0.72
GROUP_MARGIN = 0.30


@pytest.fixture(autouse=True)
def small_grid(monkeypatch):
    # A reduced grid around the synthetic head (the registered grid has 511,758 points per
    # (k, T)); the sweep reads these module values at call time.
    monkeypatch.setattr(cal, "GRID_ACCEPT", (0.5, 0.7, 0.75, 0.9))
    monkeypatch.setattr(cal, "GRID_MARGIN", (0.1, 0.3, 0.35))
    monkeypatch.setattr(cal, "GRID_SKILL_ACCEPT", (0.9, 0.95))
    monkeypatch.setattr(cal, "GRID_SKILL_MARGIN", (0.0,))


def cases_of(stratum, count, language="vi"):
    found = [
        case
        for case in runner.select_cases([stratum])
        if case.language == language and not case.injection
    ]
    assert len(found) >= count
    return found[:count]


def synthetic(cases, metric, value=1):
    """Each case: a group head at (0.72, 0.30), no file or skill head; ``metric`` is
    ``value`` exactly when the group head is accepted (combination bit 4)."""
    prepared = [SimpleNamespace(case=case) for case in cases]
    heads = [
        (
            HeadResult("image", GROUP_SCORE, GROUP_MARGIN, "none", False, False),
            None,
            None,
        )
        for _ in cases
    ]
    table = np.zeros((len(cases), 8, len(cal.METRICS)), dtype=np.int16)
    column = cal.METRICS.index(metric)
    for combo in range(8):
        if combo & 4:
            table[:, combo, column] = value
    return prepared, table, heads


def group_accepted(candidate):
    accept, margin = candidate["group"]
    return accept <= GROUP_SCORE + cal.EPS and margin <= GROUP_MARGIN + cal.EPS


# (stratum, metric, cases): one case more than each §9.3 constraint allows.
CONSTRAINTS = [
    ("NLN", "nln_create_added", 2),
    ("SN", "sn_activation", 2),
    ("TN", "tn_transform_added", 2),
    ("TN", "tn_create_added", 1),
    ("TN", "tn_expected_lost", 1),
    ("N", "quiet_group", 6),
    ("W", "w_bad", 1),
    ("C", "cgt_lost", 1),
]


@pytest.mark.parametrize("stratum, metric, count", CONSTRAINTS)
def test_each_constraint_makes_accepting_points_infeasible(stratum, metric, count):
    prepared, table, heads = synthetic(cases_of(stratum, count), metric)
    candidates = cal.sweep(prepared, table, heads)
    assert candidates, "a point that does not accept the group head stays feasible"
    assert not any(group_accepted(c) for c in candidates)
    if count > 1:
        # One case fewer stays within the bound: accepting points are feasible again.
        prepared, table, heads = synthetic(cases_of(stratum, count)[:-1], metric)
        assert any(group_accepted(c) for c in cal.sweep(prepared, table, heads))


def test_without_violations_every_grid_point_is_feasible():
    prepared, table, heads = synthetic(cases_of("N", 3), "quiet_group", value=0)
    candidates = cal.sweep(prepared, table, heads)
    grid = (
        len(cal.GRID_ACCEPT) ** 2
        * len(cal.GRID_MARGIN) ** 2
        * len(cal.GRID_SKILL_ACCEPT)
        * len(cal.GRID_SKILL_MARGIN)
    )
    assert len(candidates) == grid
    assert {c["objective"] for c in candidates} == {0.0}


def candidate(
    objective=0.5, group=(0.8, 0.3), file=(0.8, 0.3), skill=(0.9, 0.02), **kw
):
    record = {
        "objective": objective,
        "group": group,
        "file": file,
        "skill": skill,
        "shares": [objective] * 6,
        "k": 5,
        "temperature": 0.02,
    }
    record.update(kw)
    return record


def test_rank_key_follows_the_registered_order():
    # §9.3: max objective, then larger accept (group, file, skill), larger margin
    # (group, file, skill), smaller k, smaller T.
    ordered = [
        candidate(objective=0.9, group=(0.5, 0.1)),
        candidate(objective=0.8, group=(0.9, 0.5)),
        candidate(objective=0.8, group=(0.85, 0.5)),
        candidate(objective=0.8, group=(0.85, 0.5), file=(0.7, 0.5)),
        candidate(objective=0.8, group=(0.85, 0.5), file=(0.7, 0.5), skill=(0.8, 0.05)),
        candidate(objective=0.8, group=(0.85, 0.4), file=(0.7, 0.5), skill=(0.8, 0.05)),
        candidate(objective=0.8, group=(0.85, 0.4), file=(0.7, 0.4), skill=(0.8, 0.05)),
        candidate(objective=0.8, group=(0.85, 0.4), file=(0.7, 0.4), skill=(0.8, 0.0)),
        candidate(
            objective=0.8, group=(0.85, 0.4), file=(0.7, 0.4), skill=(0.8, 0.0), k=10
        ),
        candidate(
            objective=0.8,
            group=(0.85, 0.4),
            file=(0.7, 0.4),
            skill=(0.8, 0.0),
            k=10,
            temperature=0.05,
        ),
    ]
    shuffled = [ordered[i] for i in (5, 2, 9, 0, 7, 3, 8, 1, 6, 4)]
    assert sorted(shuffled, key=cal.rank_key) == ordered
