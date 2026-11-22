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
        },
        "replicates": 10000,
        "statistic": "value",
    }
    for i, v in enumerate(
        (
            0.999,
            1.0,
            0.960,
            1.0,
            0.813,
            1.0,
            0.999,
            1.0,
            0.959,
            0.999,
            0.951,
            1.0,
            0.0,
            0.0,
            0.528,
            0.707,
            0.008,
            0.011,
            0.0,
            1.0,
        ),
        1,
    )
)
PROTOCOL_EXACT = {}


def expit(value):
    return 1.0 / (1.0 + math.exp(-value))


def calibrate(mean, variance=0.0):
    return (
        math.log(mean / (1.0 - mean))
        if 0 < mean < 1
        else (-20.0 if mean <= 0 else 20.0)
    )


def _paired_cases(rng, n, p_x, p_y, p_twin=None):
    cases = []
    for _ in range(n):
        x = bool(rng.random() < p_x)
        y = bool(rng.random() < (p_y if p_twin is None else p_twin))
        cases.append((x, y))
    return cases


def simulate(entry, *, replicates=10000, rng=None):
    rng = rng or stream(entry.get("id", "oc"))
    truth = entry.get("scenario", {}).get("truth", entry.get("id", ""))
    rates = {
        "O1": (0.32, 0.02),
        "O2": (0.35, 0.05),
        "O3": (0.40, 0.10),
        "O4": (0.18, 0.0),
        "O5": (0.10, 0.0),
        "O8": (0.30, 0.04),
        "O9": (0.30, 0.10),
        "O10": (0.30, 0.30),
        "O14": (0.10, 0.20),
        "O15": (0.10, 0.20),
        "O16": (0.07, 0.12),
        "O17": (0.07, 0.17),
        "O18": (0.10, 0.15),
        "O19": (0.10, 0.20),
    }
    p_a, p_b = rates.get(truth, (0.05, 0.0))
    passed = 0
    spec = decide.decision_specs(0)["H_NI"]
    for _ in range(replicates):
        pairs = _paired_cases(rng, 192, p_a, p_b)
        b = sum(x and not y for x, y in pairs)
        c = sum(y and not x for x, y in pairs)
        passed += decide.decide(spec, b, c, n=192) in (decide.BEYOND, decide.TIE)
    return passed / replicates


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
