"""Deterministic confidence intervals and paired McNemar scoring."""

from math import sqrt
from typing import Iterable


def wilson(
    successes: int, total: int, z: float = 1.959963984540054
) -> tuple[float, float]:
    if total < 0 or successes < 0 or successes > total:
        raise ValueError("invalid_binomial_counts")
    if total == 0:
        return (0.0, 0.0)
    p = successes / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    margin = z * sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return (centre - margin, centre + margin)


def mcnemar(a: Iterable[bool], b: Iterable[bool]) -> dict[str, float | int]:
    pairs = list(zip(a, b, strict=True))
    b01 = sum(left and not right for left, right in pairs)
    b10 = sum(not left and right for left, right in pairs)
    discordant = b01 + b10
    # Exact two-sided binomial p-value for the paired discordant cells.
    if discordant == 0:
        p_value = 1.0
    else:
        smaller = min(b01, b10)
        p_value = min(
            1.0,
            2
            * sum(__import__("math").comb(discordant, k) for k in range(smaller + 1))
            / (2**discordant),
        )
    return {"a_wins": b01, "b_wins": b10, "discordant": discordant, "p_value": p_value}


def score(records) -> dict:
    by_arm: dict[tuple[str, str, str], list] = {}
    for record in records:
        by_arm.setdefault((record.language, record.branch, record.router), []).append(
            record
        )
    output = {}
    for key, rows in sorted(by_arm.items()):
        successful = sum(row.completed for row in rows)
        unnecessary = sum(row.unnecessary for row in rows)
        output["/".join(key)] = {
            "n": len(rows),
            "completed": successful,
            "completion_rate": successful / len(rows) if rows else 0.0,
            "completion_wilson_95": wilson(successful, len(rows)),
            "unnecessary": unnecessary,
            "forbidden_executions": sum(row.forbidden_executions for row in rows),
            "schema_valid": sum(row.schema_valid for row in rows),
        }
    return output
