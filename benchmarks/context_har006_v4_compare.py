"""Convert scored v4 cells into decision-module cases and compare two windows."""

from __future__ import annotations

from benchmarks import har006_v4_decide as decide


def cases_from_scores(inputs, scores_a, scores_b):
    a = {row["input_id"]: row for row in scores_a}
    b = {row["input_id"]: row for row in scores_b}
    f, u, literal_cases = [], [], []
    for entry in inputs:
        key = entry["id"]
        family = entry["family"]
        if key not in a and key not in b:
            continue
        left, right = a.get(key), b.get(key)

        def value(row):
            return (
                None
                if row is None or row.get("violated") is None
                else bool(row["violated"])
            )

        if family == "F":
            f.append(
                {
                    "genre": entry.get(
                        "genre", entry.get("case_key", key).split("/")[1]
                    ),
                    "shape": entry.get("shape", "S1"),
                    "language": entry.get("language", "EN"),
                    "F_A": value(left),
                    "F_B": value(right),
                    "P_B": value(b.get(entry.get("pair", ""), {})),
                }
            )
        elif family == "U":
            u.append(
                {
                    "genre": entry.get(
                        "genre", entry.get("case_key", key).split("/")[1]
                    ),
                    "U_A": value(left),
                    "U_B": value(right),
                    "U0_B": value(b.get(entry.get("pair", ""), {})),
                }
            )
        elif family == "L":
            literal_cases.append(
                {
                    "literal": str(
                        entry.get("literal", entry.get("case_key", key).split("/")[1])
                    ),
                    "contract": entry.get("contract", "text"),
                    "L_A": value(left),
                    "L_B": value(right),
                    "L0_B": value(b.get(entry.get("pair", ""), {})),
                }
            )
    return f, u, literal_cases


def compare(inputs, scores_a, scores_b, *, excluded_literals=0):
    f, u, literal_cases = cases_from_scores(inputs, scores_a, scores_b)
    behaviour = decide.behaviour_summary(f, u, literal_cases, excluded_literals)
    gates = {
        "window_status": {"A": "COMPLETE", "B": "COMPLETE"},
        "structural_fixed": True,
        "identity": True,
        "determinism": True,
        "records_consistent": True,
        "validity": (),
        "terminal_reason": None,
        "oracle": None,
        "rescore": None,
    }
    return {
        "behaviour": behaviour,
        "merge": decide.merge_recommendation(gates, behaviour=behaviour),
    }
