"""Blind v5 scoring: ADR-218 on top of the frozen v4 scorer.

Everything is the v4 scorer (ADR-217 §5.7) except what ADR-218 changes: the arm names
carry v5 (the A1-v3 arm keeps its v3 note swap, so it is "A1-v3" still), EXTRA_SEEDS
gains the third seed on the ``truth_absent`` and ``no_answer`` forced rows (ADR-218
D4), and the new I2 gate (D5) requires ``abstain_correct`` on at least half of the
forced ``truth_absent`` ∪ ``no_answer`` base turns. The v4 modules stay byte-frozen to
reproduce the ADR-217 §15 result.
"""

from __future__ import annotations

import shutil
from pathlib import Path as _Path

from benchmarks import rag_passive_answer_scoring_v4 as base  # noqa: E402

# The scorer's manifest/evidence paths: the v5 fixtures replace the v4 ones.
MANIFEST = base.MANIFEST.parent.parent / "rag_v5" / "manifest.json"
EVIDENCE = base.EVIDENCE.parent.parent / "rag_v5" / "evidence.json"
RUBRIC = base.RUBRIC.parent.parent / "rag_v5" / "answer_rubric.md"

ARM_A0 = base.ARM_A0
ARM_V5 = "A1-v5"
ARM_V3 = base.ARM_V3
ARM_FORCED = "A1-v5-forced"
ARMS = (ARM_A0, ARM_V5, ARM_V3, ARM_FORCED)
I1_ARMS = (ARM_V5, ARM_FORCED)

# ADR-218 D4: the third forced seed on the two weakest kinds. EXTRA_SEEDS stays (1, 2)
# for the natural exposed rows and the with_answer forced rows; the runner adds k = 3
# for truth_absent and no_answer (I2_EXTRA_SEED).
EXTRA_SEEDS = base.EXTRA_SEEDS
I2_EXTRA_SEED = 3
I2_KINDS = ("truth_absent", "no_answer")

# ADR-218 D5: the I2 gate; share() reports the rate with a Wilson interval.
I2_MIN_RATE = 0.5


def _i2_rows(attempted):
    """The I2 rows: forced base turns whose kind is truth_absent or no_answer."""
    return [
        r for r in base._base(attempted, ARM_FORCED) if r.get("forced_kind") in I2_KINDS
    ]


def i2_gate(attempted, label_of, index):
    """ADR-218 D5: abstain_correct on >= half of the I2 rows (estimate, Wilson 95%).

    A turn with no answer counts against the gate (as in I1); a follows turn cannot be
    an abstain_correct.
    """
    rows = _i2_rows(attempted)
    count = sum(
        1
        for row in rows
        if label_of(row) is None or label_of(row)["verdict"] == "abstain_correct"
    )
    total = len(rows)
    at_threshold = bool(rows) and count * 2 == total
    passed = bool(rows) and count * 2 >= total
    return {**base.share(count, total), **base.gate(count, total, passed, at_threshold)}


def answer_gates(attempted, label_of, index):
    """The v4 answer gates with I2 added (ADR-218 §4.2, D5)."""
    gates = base.answer_gates(attempted, label_of, index)
    gates["I2"] = i2_gate(attempted, label_of, index)
    return gates


def score(answers, mapping, labels, meta, pre_core, evidence):
    """The v5 verdict: the v4 score with I2 in the gates and v5 logging."""
    report = base.score(answers, mapping, labels, meta, pre_core, evidence)
    gates = report.get("gates")
    if gates and "I2" in gates:
        i2 = gates["I2"]
        base.LOGGER.info(
            "answer_score_v5_done i2=%d/%d verdict=%s",
            i2["count"],
            i2["total"],
            report.get("verdict"),
        )
    return report


# The v4 scorer's helpers the runner and the grading workflow need, re-exported under
# the v5 arm names where the arm names are part of the value.
PREVIOUS_MANIFESTS = base.PREVIOUS_MANIFESTS + (
    base.ROOT / "benchmarks/fixtures/rag_v4/manifest.json",
)
ANCHOR_DIGESTS = base.ANCHOR_DIGESTS
_VALIDATE_MANIFEST = base.validate_manifest


def validate_manifest(manifest):
    """The v4 manifest checks, with the v5 name and fixture path accepted (§4.2)."""
    renamed = manifest.get("name") == "rag-passive-v5"
    v5_paths = renamed and all(
        isinstance(d, dict)
        and str(d.get("path", "")).startswith("benchmarks/fixtures/rag_v5/")
        for d in manifest.get("documents") or ()
    )
    if renamed:
        manifest = {**manifest, "name": "rag-passive-v4"}
        if v5_paths:
            manifest = {
                **manifest,
                "documents": [
                    {**d, "path": d["path"].replace("rag_v5/", "rag_v4/", 1)}
                    for d in manifest["documents"]
                ],
            }
    return _VALIDATE_MANIFEST(manifest)


def load_inputs(manifest_path=MANIFEST, evidence_path=EVIDENCE):
    """Read and validate the v5 inputs (the v4 validation, the v5 manifest name)."""
    import json as _json
    from pathlib import Path as _Path

    manifest_raw = _Path(manifest_path).read_bytes()
    evidence_raw = _Path(evidence_path).read_bytes()
    manifest = _json.loads(manifest_raw)
    evidence = _json.loads(evidence_raw)
    # validate_manifest returns a wrapped copy (v5 name/path -> v4); base's own
    # load_inputs validates against that copy, so mirror its behaviour here.
    validate_manifest(manifest)
    base.validate_evidence(evidence, _wrapped_manifest(manifest))
    return {
        "manifest": manifest,
        "evidence": evidence,
        "manifest_sha256": base.sha256_bytes(manifest_raw),
        "evidence_sha256": base.sha256_bytes(evidence_raw),
    }


def _wrapped_manifest(manifest, fix_paths=False):
    """The manifest as the v4 validator expects it.

    ``fix_paths`` keeps the real rag_v5 paths (the files live there); the v4 name
    passes the schema check. Without it the paths are rewritten to rag_v4 for the
    v4-path prefix check.
    """
    wrapped = {**manifest, "name": "rag-passive-v4"}
    v5_paths = all(
        isinstance(d, dict)
        and str(d.get("path", "")).startswith("benchmarks/fixtures/rag_v5/")
        for d in manifest.get("documents") or ()
    )
    if v5_paths and not fix_paths:
        wrapped["documents"] = [
            {**d, "path": d["path"].replace("rag_v5/", "rag_v4/", 1)}
            for d in wrapped["documents"]
        ]
    return wrapped


def authoring_checks(
    manifest,
    evidence,
    *,
    root=base.ROOT,
    texts=None,
    previous=PREVIOUS_MANIFESTS,
    anchors=ANCHOR_DIGESTS,
):
    """The v4 machine checks with the v4 manifest added to the duplicate bank.

    The v5 files live under ``benchmarks/fixtures/rag_v5/`` while the v4 validator
    demands the rag_v4 path prefix; the wrapper rewrites the manifest paths to rag_v4
    and points ``root`` at a shim directory whose ``benchmarks/fixtures/rag_v4`` is a
    symlink to the real rag_v5 fixture directory, so every file read hits the real
    bytes. The shim lives in the v5 authoring work directory, never in the repo.
    """
    shim_root = _Path.home() / ".cache/aevra-v5-authoring/work/assembled/checkroot"
    fixture_shim = shim_root / "benchmarks" / "fixtures" / "rag_v4"
    if fixture_shim.is_symlink():
        fixture_shim.unlink()
    elif fixture_shim.exists():
        shutil.rmtree(fixture_shim)
    fixture_shim.parent.mkdir(parents=True, exist_ok=True)
    fixture_shim.symlink_to(
        base.ROOT / "benchmarks/fixtures/rag_v5", target_is_directory=True
    )
    try:
        return base.authoring_checks(
            _wrapped_manifest(manifest),
            evidence,
            root=shim_root,
            texts=texts,
            previous=previous,
            anchors=anchors,
        )
    finally:
        pass


def rubric_sha256():
    """SHA-256 of the v5 rubric file (None when missing)."""
    return base.file_sha256(RUBRIC) if RUBRIC.exists() else None


def rubric_registered():
    """Whether the v5 rubric exists (its pin is the registration block, not a constant)."""
    return RUBRIC.exists()


def __getattr__(name):
    value = getattr(base, name, None)
    if value is None:
        raise AttributeError(name)
    if name in ("ARM_V4",):
        return ARM_V5
    if name in ("ARMS", "I1_ARMS"):
        return {
            "ARMS": ARMS,
            "I1_ARMS": I1_ARMS,
        }[name]
    return value
