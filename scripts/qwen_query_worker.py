"""Serve instructed Qwen query encodings from one resident credential-free bounded CPU worker."""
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

PROTOCOL = "qwen-query-v1"
MAX_TOKENS = 512
# One request line: {"id": n, "text": instructed query}; the host sends at most 64 KiB.
MAX_REQUEST_BYTES = 64 * 1024
# Instruction prefix (about 90 bytes) plus the 4096-byte retrieval query bound.
MAX_TEXT_BYTES = 8192
# Measured 2026-12-10: VmPeak 3.06 GiB (reached while loading, unchanged by a 512-token
# query), RSS about 1.3 GiB.  The host admits a start only with this cap plus 512 MiB free
# (src/infrastructure/qwen_query_worker.py WORKER_MEMORY_BYTES); keep the two equal.
MEMORY_BYTES = 4 * 1024**3
# Cumulative CPU over the worker's whole resident life; the host restarts it if exceeded.
CPU_SECONDS = 3600


class QueryEncoder:
    """Load the pinned tokenizer and CPU model once and encode one instructed query per call."""

    def __init__(self):
        """Verify pinned artifacts and the runtime fingerprint before loading weights once."""
        from scripts.qwen_embedding_evaluation import (
            QwenCpu,
            input_text,
            qwen_fingerprint,
            qwen_profile,
        )

        profile = qwen_profile()
        self.identity = qwen_fingerprint(profile)
        self.input_text = input_text
        self.profile = profile
        self.cpu = QwenCpu(profile)

    def handle(self, identifier, text):
        """Count exactly like the token preflight, then encode exactly like the ingestion encoder."""
        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text.encode()) > MAX_TEXT_BYTES
        ):
            return dict(id=identifier, error="retrieval_input_invalid")
        # Same tokenizer files, arguments and "passage" formatting (empty passage prefix) as
        # scripts/qwen_ingestion_preflight.py applied to the already-instructed query text.
        tokens = self.cpu.tokenizer.encode(
            self.input_text(self.profile, text, "passage"),
            add_special_tokens=True,
            truncation=False,
        )
        if not 1 <= len(tokens) <= MAX_TOKENS:
            return dict(id=identifier, error="ingestion_token_limit")
        # A single-text batch, as scripts/qwen_ingestion_encoder.py encodes a one-point plan.
        vector = self.cpu.encode([text], "passage")[0]
        return dict(
            id=identifier,
            model_fingerprint=self.identity,
            count=len(tokens),
            vector=vector.tolist(),
        )


def parse_request(line):
    """Return (id, text) from one bounded request line, or raise ValueError on bad framing."""
    if len(line) > MAX_REQUEST_BYTES or not line.endswith(b"\n"):
        raise ValueError("query_request_invalid")
    request = json.loads(line)
    if (
        not isinstance(request, dict)
        or set(request) != {"id", "text"}
        or type(request["id"]) is not int
        or not 1 <= request["id"] < 2**53
    ):
        raise ValueError("query_request_invalid")
    return request["id"], request["text"]


def private_stdout():
    """Keep the protocol on a private descriptor and send any stray library output to stderr."""
    descriptor = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return os.fdopen(descriptor, "wb", buffering=0)


def send(out, message):
    """Write one complete JSON line; NaN or infinity is refused before it leaves the worker."""
    out.write(json.dumps(message, allow_nan=False).encode() + b"\n")


def serve(out, source, encoder):
    """Answer requests until the host closes stdin; end on bad framing or an internal fault."""
    while True:
        line = source.readline(MAX_REQUEST_BYTES + 1)
        if not line:
            return 0
        try:
            identifier, text = parse_request(line)
        except ValueError:
            logger.warning("qwen_query_request_rejected")
            send(out, dict(error="retrieval_request_invalid"))
            return 1
        try:
            reply = encoder.handle(identifier, text)
            send(out, reply)
        except Exception:
            logger.warning("qwen_query_encoding_failed")
            send(out, dict(id=identifier, error="retrieval_encoding_failed"))
            return 1


def main():
    """Load once, announce readiness with the model fingerprint, then serve line requests."""
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS + 1))
    out = private_stdout()
    try:
        from scripts.qwen_ingestion_encoder import supervise_parent

        supervise_parent()
        encoder = QueryEncoder()
    except Exception:
        logger.warning("qwen_query_worker_start_failed")
        send(out, dict(error="retrieval_encoder_unavailable"))
        return 1
    send(
        out,
        dict(
            ready=PROTOCOL,
            model_fingerprint=encoder.identity,
            max_tokens=MAX_TOKENS,
        ),
    )
    logger.info("qwen_query_worker_ready")
    return serve(out, sys.stdin.buffer, encoder)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
