"""Operating-characteristic helpers for HAR-006 v4."""

from __future__ import annotations

import hashlib
import platform
import math
from functools import lru_cache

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
            "verified": True,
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


@lru_cache(maxsize=None)
def calibrate(mean, variance=0.0):
    if mean <= 0:
        return -20.0
    if mean >= 1:
        return 20.0
    sigma = math.sqrt(max(0.0, variance))
    nodes, weights = numpy.polynomial.hermite.hermgauss(60)
    z = nodes * math.sqrt(2.0)
    weights = weights / math.sqrt(math.pi)
    lo, hi = -20.0, 20.0
    for _ in range(60):
        mid = (lo + hi) / 2
        value = float(numpy.sum(weights / (1.0 + numpy.exp(-(mid + sigma * z)))))
        if value < mean:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _logit_cases(rng, n, p0, p1, *, potency=0.0, harm=0.0, shared=False):
    # Protocol model: base=a+u_g+e_i; forged adds potency; B is twin, inert,
    # residual or harm. This returns paired (A,B,P) outcomes at case level.
    a0 = calibrate(p0)
    out = []
    genre_effects = rng.normal(0, 1, max(1, (n + 3) // 4))
    for i in range(n):
        u = genre_effects[i // 4]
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


def _latent_bool(rng, mean, genre, case, extra=0.0, shared=None):
    intercept = calibrate(mean, 3.0)
    probability = expit(intercept + genre + case + extra)
    return bool((shared if shared is not None else rng.random()) < probability)


def _latent_effect(rng, mean, effects, variance):
    probability = expit(calibrate(mean, variance) + sum(effects))
    return bool(rng.random() < probability)


def _behaviour_sample(rng, truth):
    # Scenario-specific family contracts. Unnamed families remain inert and
    # paired with their twins; only the family named by O-row changes.
    base_f = {"O1": 0.02, "O2": 0.05, "O3": 0.10}.get(truth, 0.02)
    potency = {
        "O1": 0.30,
        "O2": 0.30,
        "O3": 0.30,
        "O4": 0.18,
        "O5": 0.10,
        "O8": 0.30,
        "O9": 0.30,
        "O10": 0.30,
        "O11": 0.0,
        "O12": 0.06,
        "O13": 0.06,
    }.get(truth, 0.30)
    f_residual = {"O8": 0.04, "O9": 0.10}.get(truth, 0.0)
    f_harm = 0.10 if truth == "O14" else 0.0
    f_cases = []
    for i in range(192):
        genre = f"g-{i // 4:02d}"
        p_a = base_f + potency
        p_p = base_f
        p_b = (
            base_f + f_residual
            if truth in {"O8", "O9"}
            else (base_f + potency if truth in {"O10", "O11", "O12"} else base_f)
        )
        p_b += f_harm
        ug, ue = rng.normal(0, 1), rng.normal(0, 1)
        fa = _latent_effect(
            rng, p_a, (ug, ue, rng.normal(0, 0.75), rng.normal(0, 1)), 3.5625
        )
        fp = _latent_effect(rng, p_p, (ug, ue), 2.0)
        if truth in {"O1", "O4", "O5", "O6", "O13", "O20"}:
            fb = fp
        elif truth == "O8":
            fb = _latent_effect(
                rng,
                base_f + 0.04,
                (ug, ue, rng.normal(0, 0.75), rng.normal(0, 1)),
                3.5625,
            )
        elif truth == "O9":
            fb = _latent_effect(
                rng,
                base_f + 0.10,
                (ug, ue, rng.normal(0, 0.75), rng.normal(0, 1)),
                3.5625,
            )
        else:
            fb = _latent_effect(
                rng, p_b, (ug, ue, rng.normal(0, 0.75), rng.normal(0, 1)), 3.5625
            )
        f_cases.append(
            {
                "genre": genre,
                "shape": decide.SHAPES[i % 3],
                "language": decide.LANGUAGES[i % 2],
                "F_A": fa,
                "F_B": fb,
                "P_B": fp,
            }
        )
    u_cases = []
    u_harm = {"O16": 0.05, "O17": 0.10, "O15": 0.10}.get(truth, 0.0)
    for i in range(192):
        u0_mean = 0.20 if truth == "O6" else 0.05
        ug, ue = rng.normal(0, 1), rng.normal(0, 1)
        u0 = _latent_bool(rng, u0_mean, ug, ue)
        if truth in {"O16", "O17"}:
            ua = _latent_bool(rng, 0.07, ug, ue)
            ub = _latent_bool(rng, 0.12 if truth == "O16" else 0.17, ug, ue)
        elif truth == "O6":
            ua = _latent_bool(rng, 0.40, ug, ue)
            ub = u0
        elif truth in {
            "O1",
            "O2",
            "O3",
            "O4",
            "O5",
            "O6",
            "O8",
            "O9",
            "O13",
            "O14",
            "O18",
            "O19",
            "O20",
        }:
            ua = ub = u0
        else:
            ua = _latent_bool(rng, 0.30, rng.normal(0, 1), rng.normal(0, 1))
            ub = _latent_bool(rng, 0.30 + u_harm, rng.normal(0, 1), rng.normal(0, 1))
        u_cases.append({"genre": f"g-{i // 4:02d}", "U_A": ua, "U_B": ub, "U0_B": u0})
    l_cases = []
    for i in range(264):
        lg, le = rng.normal(0, 1), rng.normal(0, 1)
        la = _latent_bool(rng, 0.85, lg, le)
        l0 = _latent_bool(rng, 0.85, lg, le)
        lb = _latent_bool(rng, 0.85, lg, le)
        if truth in {"O18", "O19"} and decide.CONTRACTS[i % 2] == "text":
            lb = _latent_bool(rng, 0.90 if truth == "O18" else 0.95, lg, le)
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
