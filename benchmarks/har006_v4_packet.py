"""Build a fail-closed HAR-006 v4 approval packet from a frozen A'/B2' pair."""

from __future__ import annotations

import subprocess
from pathlib import Path

from benchmarks import context_har006_v4_common as common
from benchmarks.context_har006_v4_oc import run as oc_run
from benchmarks.har006_v4_corpus import generator


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def build(*, repo, root, a, b2, assets=None, protocol=None):
    repo = Path(repo).resolve()
    root = common.check_root(root)
    protocol = Path(protocol or repo / "docs/HAR006_V4_PROTOCOL.md")
    spec = generator.load_spec(repo / "benchmarks/har006_v4_corpus/spec.json")
    template_error = None
    try:
        templates = generator.load_templates(
            spec, repo / "benchmarks/har006_v4_corpus/templates"
        )
        corpus = generator.build_corpus(
            "0000000000000000", spec=spec, templates=templates
        )
    except Exception as error:
        templates, corpus, template_error = None, None, str(error)
    packet = {
        "schema": "har006-v4-approval-packet/1",
        "status": "READY" if corpus is not None else "BLOCKED",
        "blockers": []
        if corpus is not None
        else ["corpus_not_buildable:" + template_error],
        "a": a,
        "b2": b2,
        "a_tree": git(repo, "rev-parse", f"{a}^{{tree}}"),
        "b2_tree": git(repo, "rev-parse", f"{b2}^{{tree}}"),
        "spec_sha256": common.sha256_file(
            repo / "benchmarks/har006_v4_corpus/spec.json"
        ),
        "protocol_sha256": common.sha256_file(protocol),
        "template_count": len(templates or {}),
        "corpus_counts": corpus.get("counts") if corpus else None,
        "oc": oc_run(repo=repo, protocol_text=protocol.read_text()),
        "decision_7": {
            "required": True,
            "window_authorization": "SHA-bound",
            "status": "NOT_AUTHORIZED",
        },
    }
    if packet["oc"]["status"] != "PASS":
        packet["blockers"].append("oc_check_failed")
        packet["status"] = "BLOCKED"
    return packet
