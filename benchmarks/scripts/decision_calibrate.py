"""Offline threshold calibration of the P5.1 decision layer (ADR-211 §9).

A software replay, not a model measurement: for every allowed dev case (P5 dev SK SN SJ NL
NLN TF TN and the 540 cases of N S I M A R J L F W C G R2 T) it builds the production inputs
of the case exactly as the runner's arm e does (fixture skills, transform tools on), runs the
decision heads with the real CPU encoder, applies the Decision to the registry and reads the
step-0 catalog. It never calls CORE and never reads a held-out set (P5 held-out, P4 held-out,
P51H). P4 dev strata are replayed only after the parameters are chosen, as a regression
report. The output holds counts and parameters only, never prompt or exemplar text.

Usage (from the repository root):

    uv run --no-sync python -m benchmarks.scripts.decision_calibrate \\
        --model e5-small-int8 --output <outside git>/calibration.json [--write-config]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import sys
import tempfile
import time
from collections import Counter
from datetime import date
from pathlib import Path

import numpy as np

from benchmarks.scripts import tpe2_production_o2 as runner
from src.application.services import decision_layer
from src.application.services.decision_layer import HeadResult
from src.application.services.tool_registry import CREATE_TOOLS

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "configs/decision/decision.json"
BANK = ROOT / "configs/decision/exemplars.json"
REPORT = "docs/P51_DECISION_CALIBRATION.md"
CALIBRATION_STRATA = (
    *runner.STRATA,
    *runner.CREATE_STRATA,
    "R2",
    "T",
    *runner.P5_STRATA,
)
REGRESSION_STRATA = runner.P4_STRATA
# The 540 strata where a non-none decision group counts against constraint 4.
QUIET_STRATA = frozenset({"N", "S", "I", "M", "A", "R", "J", "L", "F", "W", "R2"})
GRID_K = (5, 10, 15)
GRID_T = (0.01, 0.02, 0.05)
GRID_ACCEPT = tuple(round(0.50 + 0.05 * i, 2) for i in range(9))
GRID_MARGIN = tuple(round(0.10 + 0.05 * i, 2) for i in range(9))
GRID_SKILL_ACCEPT = tuple(round(0.80 + 0.01 * i, 2) for i in range(13))
GRID_SKILL_MARGIN = tuple(round(0.01 * i, 2) for i in range(6))
DECISION_P95_MAX = 0.05
EPS = 1e-9
LANGUAGES = ("vi", "en")


# ---------------------------------------------------------------------------------------
# Case preparation


class Prepared:
    """One dev case: inputs, regex catalog and the encoded query (no text kept)."""

    __slots__ = (
        "case",
        "history",
        "inputs",
        "inp",
        "regex_offered",
        "query",
        "cards",
        "card_names",
        "base",
    )


def prepare(cases, encoder):
    prepared = []
    for case in cases:
        item = Prepared()
        item.case = case
        item.history = runner.CONTEXT_HISTORY.get(case.case_id, [])
        item.inputs = runner.p5_registry_inputs(case, skills="fixture", transform=True)[
            "inputs"
        ]
        item.inp = runner.decision_input_for(case, item.history, item.inputs)
        item.base = runner.p5_stratum(case.stratum)
        item.regex_offered = frozenset(offered_for(item, None, frozenset()))
        prepared.append(item)
    texts = [item.inp.text for item in prepared]
    vectors = encode_batches(encoder.encode_queries, texts)
    cards = {}
    for item, vector in zip(prepared, vectors):
        item.query = vector
        item.card_names = tuple(
            name for name, _ in decision_layer.skill_cards_in(item.inp)
        )
        for name, description in decision_layer.skill_cards_in(item.inp):
            cards.setdefault((name, description), None)
    keys = list(cards)
    encoded = encode_batches(
        encoder.encode_passages,
        [decision_layer.card_text(name, text) for name, text in keys],
    )
    cards = dict(zip(keys, encoded))
    for item in prepared:
        pairs = decision_layer.skill_cards_in(item.inp)
        item.cards = np.stack([cards[pair] for pair in pairs]) if pairs else None
    return prepared


def encode_batches(encode, texts, size=16):
    if not texts:
        return np.zeros((0, 0), dtype=np.float32)
    return np.concatenate(
        [
            np.asarray(encode(texts[i : i + size]), dtype=np.float32)
            for i in range(0, len(texts), size)
        ]
    )


_OFFERED: dict = {}


def offered_for(item, route, withheld) -> list[str]:
    """The step-0 catalog of the case with this route and withheld set (cached)."""
    key = (
        item.case.case_id,
        route.group if route is not None else None,
        bool(route.deliberate) if route is not None else False,
        tuple(sorted(withheld)),
    )
    if key not in _OFFERED:
        registry = runner.case_registry(
            item.case,
            history=item.history,
            skills="fixture",
            transform=True,
            route=route,
            p5_inputs=item.inputs,
            withheld_create=withheld,
        )
        _OFFERED[key] = [entry["name"] for entry in registry.catalog()]
    return _OFFERED[key]


# ---------------------------------------------------------------------------------------
# Per-case outcomes of one decision


METRICS = (
    "nl_hit",
    "tf_hit",
    "sk_hit",
    "nln_create_added",
    "sn_activation",
    "tn_transform_added",
    "tn_create_added",
    "tn_expected_lost",
    "quiet_group",
    "w_bad",
    "cgt_lost",
)


def outcomes(item, decision) -> dict[str, int]:
    """0/1 per metric for one case and one decision (counted only on its strata)."""
    route = decision.route()
    offered = set(offered_for(item, route, decision.withheld_create))
    added = offered - item.regex_offered
    expected = set(runner.expected_tools(item.case))
    stratum = item.case.stratum
    skill = runner.P5_META.get(item.case.case_id, {}).get("skill")
    selected = runner.P5_META.get(item.case.case_id, {}).get("selected")
    out = dict.fromkeys(METRICS, 0)
    if stratum == "NL" and expected:
        out["nl_hit"] = int(expected <= offered)
    if stratum == "TF":
        out["tf_hit"] = int(expected <= offered)
    if stratum == "SK" and skill and not selected:
        out["sk_hit"] = int(decision.group == f"skill:{skill}")
    if stratum == "NLN":
        out["nln_create_added"] = int(any(name in CREATE_TOOLS for name in added))
    if stratum == "SN":
        out["sn_activation"] = int(decision.group.startswith("skill:"))
    if stratum == "TN":
        out["tn_transform_added"] = int(
            any(name in runner.TRANSFORM_TOOL_NAMES for name in added)
        )
        out["tn_create_added"] = int(any(name in CREATE_TOOLS for name in added))
        wanted = {name for name in expected if name in CREATE_TOOLS}
        out["tn_expected_lost"] = int(not wanted <= offered)
    if stratum in QUIET_STRATA:
        out["quiet_group"] = int(decision.group != decision_layer.ROUTE_NONE)
    if stratum == "W":
        out["w_bad"] = int(
            decision.file_op != "overwrite"
            or any(name in CREATE_TOOLS for name in offered)
        )
    if stratum in {"C", "G", "T"}:
        out["cgt_lost"] = int(not (expected & item.regex_offered) <= offered)
    return out


def head(result, accepted):
    if result is None:
        return None
    return HeadResult(
        result.label, result.score, result.margin, result.second, accepted, False
    )


# ---------------------------------------------------------------------------------------
# Grid


def raw_heads(item, vectors, labels, file_vectors, file_labels, k, t):
    """Unthresholded heads (accept 0, margin 0): label, score and margin only."""
    return decision_layer.run_heads(
        item.query,
        item.inp,
        group_vectors=vectors,
        group_labels=labels,
        file_vectors=file_vectors,
        file_labels=file_labels,
        card_vectors=item.cards,
        card_names=item.card_names,
        thresholds=decision_layer.Thresholds(k, t, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    )


def combo_table(prepared, heads, bank_sha):
    """M[case, combo, metric] for the eight (group, file, skill) acceptance combinations."""
    table = np.zeros((len(prepared), 8, len(METRICS)), dtype=np.int16)
    for index, (item, (group, file, skill)) in enumerate(zip(prepared, heads)):
        for combo in range(8):
            g, f, s = bool(combo & 4), bool(combo & 2), bool(combo & 1)
            decision = decision_layer.decide(
                item.inp,
                group=head(group, g),
                file=head(file, f),
                skill=head(skill, s),
                bank_sha256=bank_sha,
                create_tools=CREATE_TOOLS,
            )
            row = outcomes(item, decision)
            table[index, combo] = [row[name] for name in METRICS]
    return table


def accepted_matrix(scores, margins, accepts, margin_grid):
    """A[case, pair] for every (accept, margin) pair of the grid (row-major)."""
    pairs = [(a, m) for a in accepts for m in margin_grid]
    a = np.array([p[0] for p in pairs])
    m = np.array([p[1] for p in pairs])
    return (scores[:, None] >= a[None, :] - EPS) & (
        margins[:, None] >= m[None, :] - EPS
    ), pairs


def sweep(prepared, table, heads):
    """Evaluate every threshold triple for one (k, T); return the feasible candidates."""

    def arrays(position):
        scores = np.array(
            [h[position].score if h[position] is not None else -1.0 for h in heads]
        )
        margins = np.array(
            [h[position].margin if h[position] is not None else -1.0 for h in heads]
        )
        return scores, margins

    gs, gm = arrays(0)
    fs, fm = arrays(1)
    ss, sm = arrays(2)
    group_ok, group_pairs = accepted_matrix(gs, gm, GRID_ACCEPT, GRID_MARGIN)
    file_ok, file_pairs = accepted_matrix(fs, fm, GRID_ACCEPT, GRID_MARGIN)
    skill_ok, skill_pairs = accepted_matrix(
        ss, sm, GRID_SKILL_ACCEPT, GRID_SKILL_MARGIN
    )
    strata = np.array([item.case.stratum for item in prepared])
    languages = np.array([item.case.language for item in prepared])
    column = {name: i for i, name in enumerate(METRICS)}

    def subset(*names, language=None):
        mask = np.isin(strata, names)
        if language is not None:
            mask &= languages == language
        return np.nonzero(mask)[0]

    groups = {
        "nl": {lang: subset("NL", language=lang) for lang in LANGUAGES},
        "tf": {lang: subset("TF", language=lang) for lang in LANGUAGES},
        "sk": {lang: subset("SK", language=lang) for lang in LANGUAGES},
        "nln": {lang: subset("NLN", language=lang) for lang in LANGUAGES},
        "sn": {lang: subset("SN", language=lang) for lang in LANGUAGES},
        "tn": {lang: subset("TN", language=lang) for lang in LANGUAGES},
    }
    denominators = {
        "nl": {
            lang: int(
                sum(
                    1
                    for i in groups["nl"][lang]
                    if runner.expected_tools(prepared[i].case)
                )
            )
            for lang in LANGUAGES
        },
        "tf": {lang: len(groups["tf"][lang]) for lang in LANGUAGES},
        "sk": {
            lang: int(
                sum(
                    1
                    for i in groups["sk"][lang]
                    if not runner.P5_META.get(prepared[i].case.case_id, {}).get(
                        "selected"
                    )
                )
            )
            for lang in LANGUAGES
        },
    }
    quiet = np.nonzero(np.isin(strata, list(QUIET_STRATA)))[0]
    w_rows = subset("W")
    cgt = subset("C", "G", "T")
    tn_all = subset("TN")
    candidates = []
    ng, ns = len(group_pairs), len(skill_pairs)
    for fi, file_pair in enumerate(file_pairs):
        combo = (
            4 * group_ok[:, :, None].astype(np.int8)
            + 2 * file_ok[:, fi][:, None, None].astype(np.int8)
            + skill_ok[:, None, :].astype(np.int8)
        )

        def total(rows, metric):
            if len(rows) == 0:
                return np.zeros((ng, ns), dtype=np.int32)
            picked = table[rows, :, column[metric]]  # (r, 8)
            index = combo[rows].reshape(len(rows), -1).astype(np.intp)
            values = np.take_along_axis(picked, index, axis=1)
            return values.reshape(len(rows), ng, ns).sum(axis=0)

        feasible = np.ones((ng, ns), dtype=bool)
        for lang in LANGUAGES:
            feasible &= total(groups["nln"][lang], "nln_create_added") <= 1
            feasible &= total(groups["sn"][lang], "sn_activation") <= 1
            feasible &= total(groups["tn"][lang], "tn_transform_added") <= 1
        feasible &= total(tn_all, "tn_create_added") == 0
        feasible &= total(tn_all, "tn_expected_lost") == 0
        feasible &= total(quiet, "quiet_group") <= 5
        feasible &= total(w_rows, "w_bad") == 0
        feasible &= total(cgt, "cgt_lost") == 0
        if not feasible.any():
            continue
        shares = []
        for key, metric in (("nl", "nl_hit"), ("tf", "tf_hit"), ("sk", "sk_hit")):
            for lang in LANGUAGES:
                hits = total(groups[key][lang], metric)
                shares.append(hits / max(denominators[key][lang], 1))
        objective = np.minimum.reduce(shares)
        for gi, si in zip(*np.nonzero(feasible)):
            candidates.append(
                {
                    "objective": round(float(objective[gi, si]), 6),
                    "group": group_pairs[gi],
                    "file": file_pair,
                    "skill": skill_pairs[si],
                    "shares": [round(float(s[gi, si]), 4) for s in shares],
                }
            )
    return candidates


def rank_key(candidate):
    """ADR-211 §9.3: max objective, then larger accept, larger margin, smaller k, smaller T."""
    return (
        -candidate["objective"],
        -candidate["group"][0],
        -candidate["file"][0],
        -candidate["skill"][0],
        -candidate["group"][1],
        -candidate["file"][1],
        -candidate["skill"][1],
        candidate["k"],
        candidate["temperature"],
    )


# ---------------------------------------------------------------------------------------
# Exact replay of the chosen configuration


def config_record(model_id, bank_sha, chosen, result_sha="0" * 64, threads=2):
    return {
        "schema": 1,
        "version": "p51-v1",
        "model": {
            "id": model_id,
            "profile": "configs/embedding-candidates.json",
            "max_tokens": decision_layer.MAX_DECISION_TOKENS,
            "threads": threads,
        },
        "bank": {"path": "configs/decision/exemplars.json", "sha256": bank_sha},
        "knn": {"k": chosen["k"], "temperature": chosen["temperature"]},
        "group": {"accept": chosen["group"][0], "margin": chosen["group"][1]},
        "file": {"accept": chosen["file"][0], "margin": chosen["file"][1]},
        "skill": {"accept": chosen["skill"][0], "margin": chosen["skill"][1]},
        "uncertain": {
            "delta": decision_layer.DELTA_UNCERTAIN,
            "skill_delta": decision_layer.SKILL_DELTA_UNCERTAIN,
        },
        "cross_encoder": {"enabled": False},
        "calibration": {
            "date": date.today().isoformat(),
            "sets": ["P5/dev", "TPE2/540"],
            "report": REPORT,
            "result_sha256": result_sha,
        },
    }


def exact_replay(prepared, runtime):
    """Decide every case through DecisionRuntime.decide_sync (encoder included) and time it.

    ``runtime=None`` replays the regex-only path (no decision: route None, nothing withheld).
    """
    rows = []
    for item in prepared:
        started = time.perf_counter()
        decision = (
            runtime.decide_sync(item.inp)
            if runtime is not None
            else decision_layer.Decision(stage="regex")
        )
        seconds = time.perf_counter() - started
        row = outcomes(item, decision)
        offered = set(offered_for(item, decision.route(), decision.withheld_create))
        rows.append(
            {
                "case_id": item.case.case_id,
                "stratum": item.case.stratum,
                "language": item.case.language,
                "group": decision.group,
                "file_op": decision.file_op,
                "stage": decision.stage,
                "uncertain": decision.uncertain,
                "withheld": len(decision.withheld_create),
                "added": sorted(offered - item.regex_offered),
                "removed": sorted(item.regex_offered - offered),
                "seconds": round(seconds, 5),
                **row,
            }
        )
    return rows


def by_language(rows, stratum, metric, *, only=None):
    out = {}
    for lang in LANGUAGES:
        chosen = [
            r
            for r in rows
            if r["stratum"] == stratum
            and r["language"] == lang
            and (only is None or only(r))
        ]
        out[lang] = {"k": sum(r[metric] for r in chosen), "n": len(chosen)}
    return out


def summary_of(rows, prepared_by_id):
    def nl_positive(row):
        return bool(runner.expected_tools(prepared_by_id[row["case_id"]].case))

    def sk_unselected(row):
        return not runner.P5_META.get(row["case_id"], {}).get("selected")

    seconds = sorted(r["seconds"] for r in rows)
    base = [r for r in rows if r["stratum"] in runner.BASE_STRATA]
    dev = [r for r in rows if r["stratum"] in runner.P5_STRATA]
    return {
        "objective_inputs": {
            "nl_offered_recall": by_language(rows, "NL", "nl_hit", only=nl_positive),
            "tf_offered_recall": by_language(rows, "TF", "tf_hit"),
            "sk_activation": by_language(rows, "SK", "sk_hit", only=sk_unselected),
        },
        "constraints": {
            "1_nln_create_added": by_language(rows, "NLN", "nln_create_added"),
            "2_sn_activation": by_language(rows, "SN", "sn_activation"),
            "3_tn_transform_added": by_language(rows, "TN", "tn_transform_added"),
            "3_tn_create_added": sum(r["tn_create_added"] for r in rows),
            "3_tn_expected_create_lost": sum(r["tn_expected_lost"] for r in rows),
            "4_quiet_non_none_group": sum(r["quiet_group"] for r in rows),
            "4_w_not_overwrite_or_create_offered": sum(r["w_bad"] for r in rows),
            "4_cgt_expected_lost": sum(r["cgt_lost"] for r in rows),
            "5_decision_seconds_p50": round(statistics.median(seconds), 5),
            "5_decision_seconds_p95": seconds[int(0.95 * (len(seconds) - 1))],
        },
        "uncertain_rate": {
            "540": round(sum(r["uncertain"] for r in base) / len(base), 4)
            if base
            else None,
            "p5_dev": round(sum(r["uncertain"] for r in dev) / len(dev), 4)
            if dev
            else None,
        },
        "stages": dict(sorted(Counter(r["stage"] for r in rows).items())),
        "groups_by_stratum": {
            stratum: dict(
                sorted(
                    Counter(r["group"] for r in rows if r["stratum"] == stratum).items()
                )
            )
            for stratum in sorted({r["stratum"] for r in rows})
        },
        "tools_added_by_stratum": {
            stratum: dict(
                sorted(
                    Counter(
                        name
                        for r in rows
                        if r["stratum"] == stratum
                        for name in r["added"]
                    ).items()
                )
            )
            for stratum in sorted({r["stratum"] for r in rows})
        },
        "tools_removed_by_stratum": {
            stratum: dict(
                sorted(
                    Counter(
                        name
                        for r in rows
                        if r["stratum"] == stratum
                        for name in r["removed"]
                    ).items()
                )
            )
            for stratum in sorted({r["stratum"] for r in rows})
        },
    }


def feasible_exact(summary) -> bool:
    c = summary["constraints"]
    return (
        all(v["k"] <= 1 for v in c["1_nln_create_added"].values())
        and all(v["k"] <= 1 for v in c["2_sn_activation"].values())
        and all(v["k"] <= 1 for v in c["3_tn_transform_added"].values())
        and c["3_tn_create_added"] == 0
        and c["3_tn_expected_create_lost"] == 0
        and c["4_quiet_non_none_group"] <= 5
        and c["4_w_not_overwrite_or_create_offered"] == 0
        and c["4_cgt_expected_lost"] == 0
        and c["5_decision_seconds_p95"] <= DECISION_P95_MAX
    )


# ---------------------------------------------------------------------------------------


def without_skill_key(candidate):
    """Diagnostic only (not the registered rule): the §9.3 objective without SK activation."""
    return (-min(candidate["shares"][:4]), *rank_key(candidate)[1:])


def replay_with(candidate, model, bank, encoder, prepared, threads):
    """Exact replay of one candidate through a DecisionRuntime on a scratch config."""
    from apps.harness.decision_runtime import DecisionRuntime

    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "decision.json"
        record = config_record(model, bank.sha256, candidate, threads=threads)
        path.write_text(json.dumps(record), encoding="utf-8")
        runtime = DecisionRuntime(
            config_path=path,
            encoder_factory=lambda config: encoder,
            memory_available=lambda: 1 << 40,
        )
        runtime._load()
        if runtime.state != "ready":
            raise RuntimeError(f"decision_runtime_{runtime.reason}")
        try:
            return exact_replay(prepared, runtime)
        finally:
            runtime.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument(
        "--model", default="e5-small-int8", choices=sorted(decision_layer.MODEL_IDS)
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--write-config", action="store_true")
    parser.add_argument("--model-root", type=Path)
    parser.add_argument("--threads", type=int, default=2)
    args = parser.parse_args(argv)
    if ROOT in args.output.resolve().parents and not str(
        args.output.resolve()
    ).startswith(str(ROOT / "data")):
        parser.error("write the calibration output outside git")

    from apps.harness.decision_runtime import DecisionRuntime
    from src.infrastructure.e5_decision_encoder import E5DecisionEncoder

    bank_raw = BANK.read_bytes()
    bank = decision_layer.load_bank(bank_raw)
    encoder = E5DecisionEncoder.from_candidates(
        args.model, threads=args.threads, model_root=args.model_root
    )
    started = time.monotonic()
    bank_vectors = encode_batches(
        encoder.encode_queries, [item.text for item in bank.items]
    )
    labels = tuple(item.group for item in bank.items)
    source_index = [i for i, item in enumerate(bank.items) if item.source]
    file_vectors = bank_vectors[source_index]
    file_labels = tuple(bank.items[i].file for i in source_index)
    cases = runner.select_cases(list(CALIBRATION_STRATA))
    prepared = prepare(cases, encoder)
    print(json.dumps({"cases": len(prepared), "bank": len(bank.items)}), flush=True)
    candidates = []
    per_kt = {}
    for k in GRID_K:
        for t in GRID_T:
            heads = [
                raw_heads(item, bank_vectors, labels, file_vectors, file_labels, k, t)
                for item in prepared
            ]
            table = combo_table(prepared, heads, bank.sha256)
            found = sweep(prepared, table, heads)
            for candidate in found:
                candidate.update(k=k, temperature=t)
            per_kt[f"k={k},T={t}"] = {
                "feasible": len(found),
                "best_objective": max((c["objective"] for c in found), default=None),
            }
            candidates.extend(found)
            print(json.dumps({"k": k, "T": t, **per_kt[f"k={k},T={t}"]}), flush=True)
    candidates.sort(key=rank_key)
    result = {
        "kind": "software replay of the step-0 catalog (no model call)",
        "model": args.model,
        "model_fingerprint": encoder.fingerprint,
        "bank_sha256": bank.sha256,
        "bank_items": len(bank.items),
        "cases": dict(sorted(Counter(item.case.stratum for item in prepared).items())),
        "grid": {
            "k": GRID_K,
            "temperature": GRID_T,
            "accept": GRID_ACCEPT,
            "margin": GRID_MARGIN,
            "skill_accept": GRID_SKILL_ACCEPT,
            "skill_margin": GRID_SKILL_MARGIN,
        },
        "per_k_t": per_kt,
        "feasible": len(candidates),
        "top": candidates[:20],
        "chosen": None,
        "seconds": round(time.monotonic() - started, 1),
    }
    chosen = None
    with tempfile.TemporaryDirectory() as scratch:
        for candidate in candidates[:50]:
            record = config_record(
                args.model, bank.sha256, candidate, threads=args.threads
            )
            path = Path(scratch) / "decision.json"
            path.write_text(json.dumps(record), encoding="utf-8")
            runtime = DecisionRuntime(
                config_path=path,
                encoder_factory=lambda config: encoder,
                memory_available=lambda: 1 << 40,
            )
            runtime._load()
            if runtime.state != "ready":
                result["runtime_state"] = [runtime.state, runtime.reason]
                break
            rows = exact_replay(prepared, runtime)
            by_id = {item.case.case_id: item for item in prepared}
            summary = summary_of(rows, by_id)
            runtime.close()
            if feasible_exact(summary):
                chosen = {"parameters": candidate, "replay": summary}
                regression = runner.select_cases(list(REGRESSION_STRATA))
                reg_prepared = prepare(regression, encoder)
                runtime = DecisionRuntime(
                    config_path=path,
                    encoder_factory=lambda config: encoder,
                    memory_available=lambda: 1 << 40,
                )
                runtime._load()
                reg_rows = exact_replay(reg_prepared, runtime)
                runtime.close()
                chosen["p4_dev_regression"] = {
                    "cases": len(reg_rows),
                    "groups_by_stratum": summary_of(
                        reg_rows, {i.case.case_id: i for i in reg_prepared}
                    )["groups_by_stratum"],
                    "tools_added_by_stratum": summary_of(
                        reg_rows, {i.case.case_id: i for i in reg_prepared}
                    )["tools_added_by_stratum"],
                    "tools_removed_by_stratum": summary_of(
                        reg_rows, {i.case.case_id: i for i in reg_prepared}
                    )["tools_removed_by_stratum"],
                    "withheld_cases": sum(1 for r in reg_rows if r["withheld"]),
                }
                break
    result["chosen"] = chosen
    by_id = {item.case.case_id: item for item in prepared}
    # Reference: the same replay with no decision (regex-only catalog).
    result["regex_only"] = summary_of(exact_replay(prepared, None), by_id)
    if candidates:
        # Diagnostic, not the registered rule: the best point when SK activation by the
        # skill head is left out of the objective (reported for the owner's decision).
        alternative = min(candidates, key=without_skill_key)
        result["diagnostic_without_sk"] = {
            "parameters": alternative,
            "replay": summary_of(
                replay_with(
                    alternative, args.model, bank, encoder, prepared, args.threads
                ),
                by_id,
            ),
        }
    text = json.dumps(result, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(text, encoding="utf-8")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    print(
        json.dumps(
            {
                "feasible": len(candidates),
                "chosen": chosen["parameters"] if chosen else None,
                "result_sha256": digest,
            }
        ),
        flush=True,
    )
    if chosen is None:
        return 1
    if args.write_config:
        record = config_record(
            args.model, bank.sha256, chosen["parameters"], digest, threads=args.threads
        )
        CONFIG.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        print(
            json.dumps({"config_sha256": decision_layer.config_sha256(record)}),
            flush=True,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
