"""Speak the resident Qwen query worker protocol without a model, for host-side tests.

Usage: fake_qwen_query_worker.py MODE FINGERPRINT STATE_DIR
"""

import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

PROTOCOL = "qwen-query-v1"


def unit(seed):
    """Return a deterministic 1024-dimension unit vector."""
    values = [math.sin(seed * 31 + index) for index in range(1024)]
    norm = math.sqrt(sum(value * value for value in values))
    return [value / norm for value in values]


def first_time(state, name):
    """Return True only the first time a named marker is seen in this test's state dir."""
    marker = state / name
    if marker.exists():
        return False
    marker.write_text("1")
    return True


def main():
    mode, fingerprint, state = sys.argv[1], sys.argv[2], Path(sys.argv[3])
    out = sys.stdout.buffer
    (state / f"worker-{os.getpid()}").write_text("started")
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
        out.write(b'{"error": "retrieval_encoder_unavailable"}\n')
        out.flush()
        return 1
    ready = dict(ready=PROTOCOL, model_fingerprint=fingerprint, max_tokens=512)
    if mode == "bad_identity":
        ready["model_fingerprint"] = "b" * 64
    out.write(json.dumps(ready).encode() + b"\n")
    out.flush()
    for line in sys.stdin.buffer:
        request = json.loads(line)
        identifier, text = request["id"], request["text"]
        with (state / "requests").open("a") as log:
            log.write(f"{os.getpid()} {identifier} {time.monotonic()}\n")
        reply = dict(
            id=identifier,
            model_fingerprint=fingerprint,
            count=min(len(text), 512),
            vector=unit(len(text)),
        )
        if mode == "hang_once" and first_time(state, "hung"):
            time.sleep(600)
        if mode == "crash_once" and first_time(state, "crashed"):
            return 3
        if mode == "slow":
            time.sleep(0.4)
        if mode == "limit":
            reply = dict(id=identifier, error="ingestion_token_limit")
        elif mode == "input_invalid":
            reply = dict(id=identifier, error="retrieval_input_invalid")
        elif mode == "oversize":
            reply["pad"] = "x" * (70 * 1024)
        elif mode == "wrong_id":
            reply["id"] = identifier + 1
        elif mode == "wrong_model":
            reply["model_fingerprint"] = "c" * 64
        elif mode == "nan":
            reply["vector"][0] = float("nan")
        elif mode == "not_unit":
            reply["vector"] = [value * 2 for value in reply["vector"]]
        elif mode == "bool_value":
            # Still a unit vector, so only the bool check can reject it.
            reply["vector"] = [True] + [0.0] * 1023
        elif mode == "short_vector":
            reply["vector"] = reply["vector"][:1023]
        elif mode == "count_zero":
            reply["count"] = 0
        elif mode == "count_over":
            reply["count"] = 513
        elif mode == "unknown_error":
            reply = dict(id=identifier, error="something_else")
        elif mode == "extra_key":
            reply["text"] = text
        if mode == "non_json":
            out.write(b"not json\n")
        elif mode == "no_newline":
            out.write(json.dumps(reply).encode())
            out.flush()
            time.sleep(600)
        else:
            out.write(json.dumps(reply).encode() + b"\n")
        out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
