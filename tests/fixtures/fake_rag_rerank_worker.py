"""Speak the Stage A rerank worker protocol without a model, for host-side tests.

Usage: fake_rag_rerank_worker.py MODE PROFILE_SHA256 STATE_DIR

A passage scores higher the more query words it contains (a deterministic stand-in for a
cross-encoder); the token count of a pair is its word count plus 4.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

PROTOCOL = "rag-rerank-v1"


def first_time(state, name):
    """Return True only the first time a named marker is seen in this test's state dir."""
    marker = state / name
    if marker.exists():
        return False
    marker.write_text("1")
    return True


def score(query, document):
    words = set(query.lower().split())
    found = sum(word in words for word in document.lower().split())
    return round(found / (found + 1), 6)


def main():
    mode, profile_sha256, state = sys.argv[1], sys.argv[2], Path(sys.argv[3])
    out = sys.stdout.buffer
    (state / f"worker-{os.getpid()}").write_text(
        json.dumps(
            {
                name: os.environ.get(name)
                for name in (
                    "CUDA_VISIBLE_DEVICES",
                    "OMP_NUM_THREADS",
                    "MALLOC_ARENA_MAX",
                    "HF_HUB_OFFLINE",
                    "QWEN_INGESTION_PARENT_PID",
                    "RAG_RERANK_DEVICE",
                    "RAG_RERANK_MEMORY_BYTES",
                    "RAG_RERANK_PROFILE",
                )
            }
        )
    )
    if mode == "grandchild":
        helper = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(600)"]
        )
        (state / "grandchild").write_text(str(helper.pid))
    if mode == "never_ready":
        time.sleep(600)
    if mode == "slow_ready":
        time.sleep(0.6)
    if mode == "start_error":
        out.write(b'{"error": "rerank_unavailable"}\n')
        out.flush()
        return 1
    # An arm profile passed by the host names the kind and token cap the ready line repeats.
    pinned = os.environ.get("RAG_RERANK_PROFILE")
    profile = json.loads(Path(pinned).read_text()) if pinned else {}
    ready = dict(
        ready=PROTOCOL,
        profile_sha256=profile_sha256,
        kind=profile.get("kind", "qwen3_yes_no"),
        fingerprint="f" * 64,
        max_tokens=profile.get("max_pair_tokens", 1536),
        device=os.environ.get("RAG_RERANK_DEVICE") or "cpu",
    )
    if mode == "bad_device":
        ready["device"] = "cpu" if ready["device"] == "cuda" else "cuda"
    if mode == "bad_identity":
        ready["profile_sha256"] = "b" * 64
    if mode == "bad_kind":
        ready["kind"] = "nemotron_rerank"
    if mode == "bad_tokens":
        ready["max_tokens"] = 4096
    out.write(json.dumps(ready).encode() + b"\n")
    out.flush()
    for line in sys.stdin.buffer:
        request = json.loads(line)
        identifier = request["id"]
        query, documents = request["query"], request["documents"]
        with (state / "requests").open("a") as log:
            log.write(json.dumps(dict(pid=os.getpid(), id=identifier)) + "\n")
        reply = dict(
            id=identifier,
            scores=[score(query, text) for text in documents],
            tokens=[len(text.split()) + 4 for text in documents],
        )
        if mode == "hang_once" and first_time(state, "hung"):
            time.sleep(600)
        if mode == "crash_once" and first_time(state, "crashed"):
            return 3
        if mode == "slow":
            time.sleep(0.4)
        if mode == "limit":
            reply = dict(id=identifier, error="rerank_token_limit")
        elif mode == "input_invalid":
            reply = dict(id=identifier, error="rerank_input_invalid")
        elif mode == "oversize":
            reply["pad"] = "x" * (20 * 1024)
        elif mode == "wrong_id":
            reply["id"] = identifier + 1
        elif mode == "nan":
            reply["scores"][0] = float("nan")
        elif mode == "above_one":
            reply["scores"][0] = 1.5
        elif mode == "bool_value":
            reply["scores"][0] = True
        elif mode == "short":
            reply["scores"] = reply["scores"][:-1]
        elif mode == "tokens_over":
            reply["tokens"][0] = 1537
        elif mode == "unknown_error":
            reply = dict(id=identifier, error="something_else")
        elif mode == "extra_key":
            reply["query"] = query
        elif mode == "bad_retire":
            reply["retire"] = "yes"
        elif mode == "retire_false":
            reply["retire"] = False
        retire = mode == "retire_once" and first_time(state, "retired")
        if retire:
            reply["retire"] = True
        if mode == "non_json":
            out.write(b"not json\n")
        elif mode == "no_newline":
            out.write(json.dumps(reply).encode())
            out.flush()
            time.sleep(600)
        else:
            out.write(json.dumps(reply, allow_nan=True).encode() + b"\n")
        out.flush()
        if retire:
            # Like the real worker: exit cleanly after the retiring reply.
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
