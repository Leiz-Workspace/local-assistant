"""Serve Stage A reranker pair scores from one resident credential-free bounded CPU worker (ADR-224)."""
# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["torch==2.10.0+cpu", "transformers==4.57.6", "numpy==2.5.4", "httpx==0.28.1", "typing-extensions==4.15.0"]
# [tool.uv.sources]
# torch = { index = "pytorch-cpu" }
# [[tool.uv.index]]
# name = "pytorch-cpu"
# url = "https://download.pytorch.org/whl/cpu"
# explicit = true
# ///

import json
import logging
import os
import resource
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
logger = logging.getLogger(__name__)

PROTOCOL = "rag-rerank-v1"
# One request line: {"id": n, "query": text, "documents": [text, ...]}.  At most 16 passages
# of 8 KiB plus a 4 KiB query, sent as UTF-8 JSON; 256 KiB bounds the line with escapes.
MAX_REQUEST_BYTES = 256 * 1024
# Address-space cap of this process.  The Qwen3-Embedding-0.6B query worker of the same size
# peaked at VmPeak 3.06 GiB while loading; the reranker adds batched activations of up to four
# 1536-token pairs, so it gets 5 GiB.  The host admits a start only with this cap plus 512 MiB
# free (src/infrastructure/rag_rerank.py WORKER_MEMORY_BYTES); keep the two equal.
MEMORY_BYTES = 5 * 1024**3
# Cumulative CPU over the worker's resident life; the host restarts it if exceeded.
CPU_SECONDS = 3600
REFUSALS = ("rerank_input_invalid", "rerank_token_limit")


def parse_request(line):
    """Return (id, query, documents) from one bounded request line, or raise ValueError."""
    if len(line) > MAX_REQUEST_BYTES or not line.endswith(b"\n"):
        raise ValueError("rerank_request_invalid")
    request = json.loads(line)
    if (
        not isinstance(request, dict)
        or set(request) != {"id", "query", "documents"}
        or type(request["id"]) is not int
        or not 1 <= request["id"] < 2**53
    ):
        raise ValueError("rerank_request_invalid")
    return request["id"], request["query"], request["documents"]


def handle(model, identifier, query, documents):
    """Score one request; a bad input or an over-long pair is a refusal, not a fault."""
    from scripts.rag_reranker_runtime import TokenLimit, validate_pairs

    try:
        validate_pairs(query, documents)
        scores, counts = model.score(query, documents)
    except TokenLimit:
        return dict(id=identifier, error="rerank_token_limit")
    except ValueError as error:
        if str(error) == "rerank_input_invalid":
            return dict(id=identifier, error="rerank_input_invalid")
        raise
    return dict(id=identifier, scores=scores, tokens=counts)


def private_stdout():
    """Keep the protocol on a private descriptor and send stray library output to stderr."""
    descriptor = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return os.fdopen(descriptor, "wb", buffering=0)


def send(out, message):
    """Write one complete JSON line; NaN or infinity is refused before it leaves."""
    out.write(json.dumps(message, allow_nan=False).encode() + b"\n")


def serve(out, source, model):
    """Answer requests until the host closes stdin; end on bad framing or an internal fault."""
    while True:
        line = source.readline(MAX_REQUEST_BYTES + 1)
        if not line:
            return 0
        try:
            identifier, query, documents = parse_request(line)
        except ValueError:
            logger.warning("rag_rerank_request_rejected")
            send(out, dict(error="rerank_request_invalid"))
            return 1
        try:
            send(out, handle(model, identifier, query, documents))
        except Exception:
            logger.warning("rag_rerank_scoring_failed")
            send(out, dict(id=identifier, error="rerank_failed"))
            return 1


def main():
    """Load once, announce readiness bound to the profile, then serve line requests."""
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS + 1))
    out = private_stdout()
    try:
        # The host always clears the GPU list; a worker started any other way stays off it.
        if os.environ.get("CUDA_VISIBLE_DEVICES") != "":
            raise ValueError("reranker_cpu_runtime_required")
        from scripts.qwen_ingestion_encoder import supervise_parent
        from scripts.rag_reranker_runtime import create_reranker, load_profile

        supervise_parent()
        profile, profile_sha256 = load_profile()
        model = create_reranker(profile, profile_sha256)
    except Exception:
        logger.warning("rag_rerank_worker_start_failed")
        send(out, dict(error="rerank_unavailable"))
        return 1
    send(
        out,
        dict(
            ready=PROTOCOL,
            profile_sha256=profile_sha256,
            kind=profile["kind"],
            fingerprint=model.fingerprint,
            max_tokens=model.max_tokens,
        ),
    )
    logger.info("rag_rerank_worker_ready fingerprint=%s", model.fingerprint[:12])
    return serve(out, sys.stdin.buffer, model)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
