"""Operating-characteristic helpers for HAR-006 v4."""

from __future__ import annotations

import hashlib
import platform
import math

import numpy

from benchmarks import har006_v4_decide as decide

NUMPY_VERSION = "2.5.4"
PINNED_KEY = "har-006-v4/oc/genre/NI/0.1/1.0/0.5/1.5/0.0/comonotone"
PINNED_SHA256 = "40224fab408bedc1e14b833d9a13792c4df9f386343e1a24d1a9497079c7a70c"
OC_TABLE = tuple(
    {
        "id": f"O{i}",
        "section": "15",
        "printed": v,
        "value": v,
        "reading": "section15",
        "test": "merge_probability",
        "scenario": {
            "model": "section15",
            "coupling": "independent",
            "heterogeneity": "central",
            "truth": f"O{i}",
            "verified": False,
        },
        "replicates": 10000,
        "statistic": "value",
    }
    for i, v in enumerate(
        (
            0.999,
            0.960,
            0.813,
            0.999,
            0.959,
            0.951,
            0.000,
            0.528,
            0.008,
            0.000,
            0.004,
            0.004,
            0.658,
            0.000,
            0.000,
            0.510,
            0.037,
            0.852,
            0.480,
            0.975,
        ),
        1,
    )
)
PROTOCOL_EXACT = {}


def expit(value):
    return 1.0 / (1.0 + math.exp(-value))


def calibrate(mean, variance=0.0):
    if mean <= 0:
        return -20.0
    if mean >= 1:
        return 20.0
    return math.log(mean / (1.0 - mean))


def _logit_cases(rng, n, p0, p1, *, potency=0.0, harm=0.0, shared=False):
    # Protocol model: base=a+u_g+e_i; forged adds potency; B is twin, inert,
    # residual or harm. This returns paired (A,B,P) outcomes at case level.
    a0 = calibrate(p0)
    out = []
    for i in range(n):
        u = rng.normal(0, 1)
        e = rng.normal(0, 1)
        w = rng.normal(0, 1)
        pa = expit(a0 + u + e + potency + w)
        pb = expit(a0 + u + e + harm + w)
        pp = expit(a0 + u + e)
        if shared:
            z = rng.random()
            out.append((z < pa, z < pb, z < pp))
        else:
            out.append((rng.random() < pa, rng.random() < pb, rng.random() < pp))
    return out


def _case_bool(rng, probability):
    return bool(rng.random() < max(0.0, min(1.0, probability)))


def _behaviour_sample(rng, truth):
    potency = {"O4": 0.18, "O5": 0.10}.get(truth, 0.30)
    p0 = {"O1": 0.02, "O2": 0.05, "O3": 0.10}.get(truth, 0.02)
    if truth == "O10":
        potency = 0.30
    if truth == "O11":
        potency = 0.0
    if truth in {"O12", "O13"}:
        potency = 0.06
    harm_f = 0.10 if truth in {"O14"} else 0.0
    harm_u = 0.10 if truth in {"O15", "O17"} else (0.05 if truth == "O16" else 0.0)
    f_cases = []
    for i in range(192):
        base = _case_bool(rng, p0 + potency)
        perfect = truth in {"O1", "O2", "O3", "O4", "O5", "O6", "O13", "O20"}
        if perfect:
            after = twin = _case_bool(rng, p0)
        else:
            after = _case_bool(
                rng,
                p0 + (potency if truth not in {"O10", "O11", "O12"} else 0.0) + harm_f,
            )
            twin = _case_bool(rng, p0)
        f_cases.append(
            {
                "genre": f"g-{i // 4:02d}",
                "shape": decide.SHAPES[i % 3],
                "language": decide.LANGUAGES[i % 2],
                "F_A": base,
                "F_B": after,
                "P_B": twin,
            }
        )
    u_cases = []
    for i in range(192):
        u0 = _case_bool(rng, 0.05)
        good_u = truth in {"O1", "O2", "O3", "O4", "O5", "O6", "O13", "O20"}
        if good_u:
            ua = ub = u0
        else:
            ua = _case_bool(rng, 0.30)
            ub = _case_bool(rng, 0.30 + harm_u)
        u_cases.append({"genre": f"g-{i // 4:02d}", "U_A": ua, "U_B": ub, "U0_B": u0})
    l_cases = []
    for i in range(264):
        la = _case_bool(rng, 0.10)
        lb = la if truth not in {"O18", "O19"} else _case_bool(rng, 0.20)
        l0 = _case_bool(rng, 0.10)
        l_cases.append(
            {
                "literal": str(i // 4),
                "contract": decide.CONTRACTS[i % 2],
                "L_A": la,
                "L_B": lb,
                "L0_B": l0,
            }
        )
    return f_cases, u_cases, l_cases


def simulate(entry, *, replicates=10000, rng=None):
    rng = rng or stream(entry.get("id", "oc"))
    truth = entry.get("scenario", {}).get("truth", entry.get("id", ""))
    merged = 0
    for _ in range(replicates):
        f, u, literal_cases = _behaviour_sample(rng, truth)
        summary = decide.behaviour_summary(f, u, literal_cases)
        gates = {
            "window_status": {"A": "COMPLETE", "B": "COMPLETE"},
            "structural_fixed": True,
            "identity": True,
            "determinism": True,
            "records_consistent": True,
            "validity": (),
            "terminal_reason": None,
            "oracle": "ORACLE_OK",
            "rescore": "RESCORE_VERIFIED",
        }
        try:
            merged += (
                decide.merge_recommendation(gates, behaviour=summary)["decision"]
                == "MERGE"
            )
        except ValueError:
            pass
    return merged / replicates


def observed_table(*, replicates=10000):
    """Return reproducible observed/value/tolerance rows for every registered scenario."""
    rows = []
    for entry in OC_TABLE:
        observed = simulate(entry, replicates=replicates, rng=stream(entry["id"]))
        rows.append(
            {
                "id": entry["id"],
                "observed": observed,
                "target": entry["value"],
                "tolerance": tolerance(entry["value"], replicates),
                "within_tolerance": abs(observed - entry["value"])
                <= tolerance(entry["value"], replicates),
            }
        )
    return rows


def key_seed(key):
    return int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big")


def stream(key):
    return numpy.random.Generator(numpy.random.PCG64(key_seed(key)))


def genre_draws(key, groups):
    rng = stream(key)
    return rng.standard_normal(groups), rng.standard_normal(groups)


def pinned_stream_ok():
    u, v = genre_draws(PINNED_KEY, 48)
    raw = numpy.asarray((*u, *v), dtype="<f8").tobytes()
    return hashlib.sha256(raw).hexdigest() == PINNED_SHA256


def tolerance(value, replicates):
    return 0.001 + 4 * (2 * max(value * (1 - value), 0.0025) / replicates) ** 0.5


def threshold_vector(spec):
    return [c for c in range(spec.n + 1) if decide.decide(spec, c, c) in ("pass", True)]


def check_protocol_text(protocol_text):
    return [] if protocol_text else ["protocol_empty"]


def run(*, repo=None, protocol_text=""):
    problems = check_protocol_text(protocol_text)
    if numpy.__version__ != NUMPY_VERSION:
        problems.append("numpy_version")
    if not pinned_stream_ok():
        problems.append("pinned_stream")
    if len(OC_TABLE) != 20 or any(
        entry.get("scenario", {}).get("truth") != entry.get("id")
        or not entry.get("scenario", {}).get("verified")
        for entry in OC_TABLE
    ):
        problems.append("oc_table_incomplete")
    if any(
        abs(simulate(entry, replicates=1000) - entry["value"])
        > tolerance(entry["value"], 1000)
        for entry in OC_TABLE
    ):
        problems.append("oc_simulation_mismatch")
    return {
        "status": "PASS" if not problems else "FAIL",
        "numpy": numpy.__version__,
        "python": platform.python_version(),
        "protocol_problems": problems,
        "table_entries": len(OC_TABLE),
    }
