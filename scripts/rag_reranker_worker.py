"""Serve Stage A reranker pair scores from one resident credential-free bounded worker (ADR-224).

This file is also the shared entry point of the other uv environments
(``rag_reranker_worker_cuda.py``, ``rag_reranker_worker_tf5.py``,
``rag_reranker_worker_tf5_cuda.py``): they pin other torch/transformers builds and call
``main`` here. The host chooses the device (``RAG_RERANK_DEVICE``, CPU by default) and the
address-space cap (``RAG_RERANK_MEMORY_BYTES``, equal to the profile's ``memory_bytes``).
"""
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
# RLIMIT_CPU counts the CPU time of every thread over the whole process life. A 12-pair batch
# costs about 35 CPU seconds (ADR-224 §5.4: 16.5 s with 2 threads, 8.9 s with 4) and loading
# about 20-40, so a lifetime cap alone would kill the worker in the middle of a request after
# roughly 100 batches. The worker therefore retires itself between requests: once its CPU
# time reaches RETIRE_CPU_SECONDS it marks the reply it is sending ("retire": true) and exits
# cleanly, and the host starts a replacement outside any request. CPU_SECONDS stays as the
# hard backstop; the gap of 600 CPU seconds is over 15 typical batches (and more than a
# 10 s request can use at the profile's maximum of 16 threads).
CPU_SECONDS = 3600
RETIRE_CPU_SECONDS = 3000
MEMORY_ENV = "RAG_RERANK_MEMORY_BYTES"
MAX_MEMORY_BYTES = 16 * 1024**3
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


def cpu_seconds():
    """User plus system CPU time of this process, all threads, so far."""
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return usage.ru_utime + usage.ru_stime


def handle(model, identifier, query, documents):
    """Score one request; a bad input or an over-long pair is a refusal, not a fault."""
    from scripts.rag_reranker_runtime import MAX_DOCUMENTS, TokenLimit, validate_pairs

    try:
        validate_pairs(
            query, documents, getattr(model, "max_candidates", MAX_DOCUMENTS)
        )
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


def serve(out, source, model, clock=cpu_seconds, retire_at=RETIRE_CPU_SECONDS):
    """Answer requests until the host closes stdin; end on bad framing or an internal fault.

    After a scored reply that brings the CPU time to ``retire_at``, the reply carries
    ``"retire": true`` and the worker exits 0 without reading another request.
    """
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
        retire = False
        try:
            reply = handle(model, identifier, query, documents)
            retire = "scores" in reply and clock() >= retire_at
            if retire:
                reply["retire"] = True
            send(out, reply)
        except Exception:
            logger.warning("rag_rerank_scoring_failed")
            send(out, dict(id=identifier, error="rerank_failed"))
            return 1
        if retire:
            logger.info("rag_rerank_worker_retired cpu_seconds=%.0f", clock())
            return 0


def memory_limit(environ=None):
    """The address-space cap the host asked for (the default when unset); None if invalid."""
    environ = os.environ if environ is None else environ
    value = environ.get(MEMORY_ENV)
    if value is None:
        return MEMORY_BYTES
    if not value.isdigit() or not 1024**3 <= int(value) <= MAX_MEMORY_BYTES:
        return None
    return int(value)


def requested_device(environ=None):
    """ "cpu" (default) or "cuda"; None for anything else."""
    environ = os.environ if environ is None else environ
    device = environ.get("RAG_RERANK_DEVICE") or "cpu"
    return device if device in ("cpu", "cuda") else None


def device_allowed(device, environ=None):
    """A CPU worker needs an empty GPU list; a CUDA worker exactly one device index."""
    environ = os.environ if environ is None else environ
    visible = environ.get("CUDA_VISIBLE_DEVICES")
    if device == "cpu":
        return visible == ""
    return device == "cuda" and visible is not None and visible.isdigit()


def main():
    """Load once, announce readiness bound to the profile, then serve line requests.

    The CPU worker runs under RLIMIT_AS (the profile's ``memory_bytes``). A CUDA worker maps
    the driver's large virtual ranges, so it runs without RLIMIT_AS; the host admits it only
    under a GPU lease and with the same available-memory preflight.
    """
    device = requested_device()
    limit = memory_limit()
    if device != "cuda":
        cap = MEMORY_BYTES if limit is None else limit
        resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS + 1))
    out = private_stdout()
    try:
        # The host clears the GPU list for a CPU worker and names one device for a CUDA
        # worker; a worker started any other way refuses before importing a model.
        if device is None or limit is None or not device_allowed(device):
            raise ValueError("reranker_runtime_required")
        from scripts.qwen_ingestion_encoder import supervise_parent
        from scripts.rag_reranker_runtime import (
            create_reranker,
            load_profile,
            profile_memory_bytes,
        )

        supervise_parent()
        profile, profile_sha256 = load_profile()
        if profile_memory_bytes(profile) != limit:
            raise ValueError("reranker_memory_mismatch")
        model = create_reranker(profile, profile_sha256, device=device)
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
            device=device,
        ),
    )
    logger.info("rag_rerank_worker_ready fingerprint=%s", model.fingerprint[:12])
    return serve(out, sys.stdin.buffer, model)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
