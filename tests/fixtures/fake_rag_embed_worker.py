"""Speak the rag-embed-v1 protocol without a model, for host-side tests of the E1 arm.

Usage: fake_rag_embed_worker.py MODE PROFILE_SHA256 STATE_DIR

A text's vector puts weight on one axis per character class (a deterministic stand-in);
replies are unit vectors of the requested width.
"""

import json
import math
import os
import sys
import time
from pathlib import Path


def vector(role, text, dims):
    values = [0.0] * dims
    for index, char in enumerate(f"{role}:{text}"):
        values[(ord(char) * 31 + index) % dims] += 1.0
    norm = math.sqrt(sum(v * v for v in values))
    return [v / norm for v in values]


def main():
    mode, profile_sha256, state = sys.argv[1], sys.argv[2], Path(sys.argv[3])
    out = sys.stdout.buffer
    (state / f"embed-{os.getpid()}").write_text(
        json.dumps(
            {
                name: os.environ.get(name)
                for name in (
                    "CUDA_VISIBLE_DEVICES",
                    "RAG_EMBED_DEVICE",
                    "RAG_EMBED_MEMORY_BYTES",
                    "RAG_EMBED_PROFILE",
                    "RAG_EMBED_MODEL_DIR",
                )
            }
        )
    )
    if mode == "start_error":
        out.write(b'{"error": "embed_unavailable"}\n')
        out.flush()
        return 1
    device = os.environ.get("RAG_EMBED_DEVICE") or "cpu"
    out.write(
        json.dumps(
            dict(
                ready="rag-embed-v1",
                profile_sha256=profile_sha256,
                fingerprint="e" * 64,
                dimensions=[2048, 1024],
                max_tokens=2048,
                device=device,
            )
        ).encode()
        + b"\n"
    )
    out.flush()
    for line in sys.stdin.buffer:
        request = json.loads(line)
        (state / "requests").open("a").write(json.dumps(request) + "\n")
        if mode == "hang":
            time.sleep(60)
        if mode == "refuse":
            reply = dict(id=request["id"], error="embed_token_limit")
        elif mode == "short":
            reply = dict(id=request["id"], vectors=[], tokens=[])
        else:
            reply = dict(
                id=request["id"],
                vectors=[
                    vector(request["role"], text, request["dimensions"])
                    for text in request["texts"]
                ],
                tokens=[len(text.split()) + 2 for text in request["texts"]],
            )
        out.write(json.dumps(reply).encode() + b"\n")
        out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
