"""Encode queries and passages with pinned Nemotron-3-Embed-1B in a bounded worker (ADR-224 §10).

MODEL-EVAL-002 embedder arm E1. The worker verifies the pinned profile
(``configs/embedding-nemotron-3-embed-1b.json``), loads the tokenizer and the bfloat16
``Ministral3Model`` once (transformers 5.20, no remote code: the checkpoint has none) and
answers one line-delimited JSON request at a time:

- in: ``{"id": n, "role": "query" | "passage", "texts": [...], "dimensions": 2048 | 1024}``;
- out: ``{"id": n, "vectors": [[...], ...], "tokens": [...]}``, unit-length float vectors.

The model card's formulation: the ``query: `` / ``passage: `` prefix (sentence-transformers
prompts), bidirectional attention, mean pooling over real tokens, L2 normalization; MRL
slices the first ``dimensions`` values of the pooled vector and normalizes again. The
attention mask is always materialized (``rag_reranker_runtime.bidirectional_hidden``): with
an all-ones mask transformers would otherwise fall back to the module's causal flag. A text
over ``max_tokens`` is refused (``embed_token_limit``), never truncated; special-token
markers in the text are split into plain text.

The worker never writes Qdrant and is used only by the offline evaluation runner
(``benchmarks/rag_model_eval_002.py``); production retrieval keeps Qwen3-Embedding-0.6B
(ASSISTANT_RAG_EMBEDDER=qwen3-0.6b). CPU by default; ``RAG_EMBED_DEVICE=cuda`` with one
CUDA_VISIBLE_DEVICES index is for the registered GPU window only (the CPU torch build in this
environment refuses it).
"""
# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["torch==2.10.0+cpu", "transformers==5.20.0", "numpy==2.5.4", "httpx==0.28.1", "typing-extensions==4.15.0"]
# [tool.uv.sources]
# torch = { index = "pytorch-cpu" }
# [[tool.uv.index]]
# name = "pytorch-cpu"
# url = "https://download.pytorch.org/whl/cpu"
# explicit = true
# ///

import hashlib
import json
import logging
import math
import os
import re
import resource
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
logger = logging.getLogger(__name__)

PROTOCOL = "rag-embed-v1"
PROFILE = ROOT / "configs/embedding-nemotron-3-embed-1b.json"
PROFILE_ENV = "RAG_EMBED_PROFILE"
MODEL_DIR_ENV = "RAG_EMBED_MODEL_DIR"
DEVICE_ENV = "RAG_EMBED_DEVICE"
MEMORY_ENV = "RAG_EMBED_MEMORY_BYTES"
MAX_TEXTS = 16
MAX_TEXT_BYTES = 8192
# 16 texts of 8 KiB, JSON-escaped.
MAX_REQUEST_BYTES = 512 * 1024
DEFAULT_MEMORY_BYTES = 6 * 1024**3
MAX_MEMORY_BYTES = 16 * 1024**3
CPU_SECONDS = 7200
ROLES = ("query", "passage")
REFUSALS = ("embed_input_invalid", "embed_token_limit")


class TokenLimit(ValueError):
    """A text exceeds the profile's token cap; nothing is truncated."""


def _bounded_int(value, low, high):
    return type(value) is int and low <= value <= high


def load_profile(path=None):
    """Return (profile, sha256 of its bytes) after checking the pinned fields."""
    path = Path(path or os.environ.get(PROFILE_ENV) or PROFILE)
    raw = path.read_bytes()
    profile = json.loads(raw)
    if not isinstance(profile, dict):
        raise ValueError("embed_profile_invalid")
    dimensions = profile.get("dimensions")
    prefixes = profile.get("prefixes")
    names = [
        a.get("local") for a in profile.get("artifacts", []) if isinstance(a, dict)
    ]
    if (
        profile.get("kind") != "nemotron_mean_pool"
        or not re.fullmatch(r"[0-9a-f]{40}", str(profile.get("revision")))
        or profile.get("dtype") not in {"float32", "bfloat16"}
        or not isinstance(dimensions, list)
        or not dimensions
        or any(not _bounded_int(d, 32, 4096) for d in dimensions)
        or dimensions[0] != max(dimensions)
        or not isinstance(prefixes, dict)
        or set(prefixes) != set(ROLES)
        or not all(isinstance(v, str) and v for v in prefixes.values())
        or not _bounded_int(profile.get("max_tokens"), 8, 32768)
        or not _bounded_int(profile.get("micro_batch"), 1, MAX_TEXTS)
        or not _bounded_int(profile.get("threads"), 1, 16)
        or not _bounded_int(profile.get("memory_bytes"), 1024**3, MAX_MEMORY_BYTES)
        or not isinstance(profile.get("directory"), str)
        or not re.fullmatch(
            r"models(/[A-Za-z0-9][A-Za-z0-9._-]{0,127})+", profile["directory"]
        )
        or profile.get("devices") not in (["cpu"], ["cpu", "cuda"])
        or "model.safetensors" not in names
        or len(set(names)) != len(names)
        or any(n.endswith((".bin", ".pt", ".pth", ".pkl")) for n in names)
    ):
        raise ValueError("embed_profile_invalid")
    for artifact in profile["artifacts"]:
        if not _bounded_int(artifact.get("bytes"), 1, 2**45) or not re.fullmatch(
            r"[0-9a-f]{64}", str(artifact.get("sha256"))
        ):
            raise ValueError("embed_profile_invalid")
    return profile, hashlib.sha256(raw).hexdigest()


def parse_request(line):
    """Return (id, role, texts, dims) from one bounded request line, or raise ValueError."""
    if len(line) > MAX_REQUEST_BYTES or not line.endswith(b"\n"):
        raise ValueError("embed_request_invalid")
    request = json.loads(line)
    if (
        not isinstance(request, dict)
        or set(request) != {"id", "role", "texts", "dimensions"}
        or type(request["id"]) is not int
        or not 1 <= request["id"] < 2**53
    ):
        raise ValueError("embed_request_invalid")
    return request["id"], request["role"], request["texts"], request["dimensions"]


def validate(role, texts, dims, dimensions):
    """Refuse a bad role, dimension or text list (a refusal, not a fault)."""
    if (
        role not in ROLES
        or type(dims) is not int
        or dims not in dimensions
        or not isinstance(texts, list)
        or not 1 <= len(texts) <= MAX_TEXTS
        or any(
            not isinstance(text, str)
            or not text.strip()
            or len(text.encode()) > MAX_TEXT_BYTES
            for text in texts
        )
    ):
        raise ValueError("embed_input_invalid")


def normalized(values, dims):
    """The first ``dims`` values scaled to unit length (MRL slice, then L2), as floats."""
    head = [float(v) for v in values[:dims]]
    if len(head) != dims or not all(math.isfinite(v) for v in head):
        raise ValueError("embed_output_invalid")
    norm = math.sqrt(sum(v * v for v in head))
    if not norm > 0:
        raise ValueError("embed_output_invalid")
    return [v / norm for v in head]


class NemotronEmbedder:
    """One verified offline Nemotron-3-Embed session; ``pooled`` is the only torch part."""

    def __init__(self, profile, profile_sha256, directory, device="cpu"):
        from transformers import AutoConfig
        from transformers.modeling_utils import no_init_weights
        from transformers.models.ministral3.modeling_ministral3 import Ministral3Model

        from scripts import rag_reranker_runtime as rt

        torch, weights, path = rt.prepare(profile, directory, device)
        self.torch, self.device, self.profile = torch, device, profile
        self.max_tokens = profile["max_tokens"]
        self.dimensions = tuple(profile["dimensions"])
        self.prefixes = dict(profile["prefixes"])
        self.tokenizer = rt.load_tokenizer(directory, "right")
        self.special_ids = rt.special_token_ids(self.tokenizer)
        if self.tokenizer.pad_token_id is None or self.tokenizer.encode(
            "x", add_special_tokens=True
        ) != self.tokenizer.encode("x", add_special_tokens=False):
            # The pinned tokenizer adds no BOS/EOS, so the official tokenizer(text) call and
            # add_special_tokens=False give the same ids.
            raise ValueError("embed_tokenizer_invalid")
        config = AutoConfig.from_pretrained(
            directory, local_files_only=True, trust_remote_code=False
        )
        pooling = json.loads((Path(directory) / "1_Pooling/config.json").read_text())
        if (
            config.model_type != "ministral3"
            or config.architectures != ["Ministral3Model"]
            or getattr(config, "is_causal", True) is not False
            or config.hidden_size != self.dimensions[0]
            or pooling.get("pooling_mode_mean_tokens") is not True
            or pooling.get("include_prompt") is not True
        ):
            raise ValueError("embed_model_contract_invalid")
        config._attn_implementation = "sdpa"
        dtype = getattr(torch, profile["dtype"])
        with no_init_weights():
            model = Ministral3Model(config).to(dtype)
            for layer in model.layers:
                layer.self_attn.is_causal = False
        rt.load_weights(model, path, weights, torch)
        self.model = model.to(device).eval()
        rt.check_placement(self.model, torch, dtype, device)
        self.contract = dict(
            profile_sha256=profile_sha256,
            repository=profile["repository"],
            revision=profile["revision"],
            dtype=profile["dtype"],
            device=device,
            attention="sdpa_bidirectional_materialized",
            pooling="mean",
            normalize="l2_after_mrl_slice",
            prefixes=self.prefixes,
            dimensions=list(self.dimensions),
            max_tokens=self.max_tokens,
            micro_batch=profile["micro_batch"],
            threads=profile["threads"],
            remote_code_executed=False,
            runtime=rt.runtime_versions(),
        )
        self.fingerprint = rt.contract_fingerprint(self.contract)

    def text_ids(self, role, text):
        """Prefix + text ids; special markers in the text never become control tokens."""
        ids = self.tokenizer.encode(
            self.prefixes[role] + text,
            add_special_tokens=False,
            truncation=False,
            split_special_tokens=True,
        )
        if not self.special_ids.isdisjoint(ids):
            raise ValueError("embed_tokenizer_invalid")
        if not 1 <= len(ids) <= self.max_tokens:
            raise TokenLimit("embed_token_limit")
        return ids

    def pooled(self, ids, mask):
        """Mean-pooled float32 rows of one right-padded micro batch."""
        from scripts import rag_reranker_runtime as rt

        torch = self.torch
        input_ids = torch.tensor(ids, dtype=torch.long, device=self.device)
        attention = torch.tensor(mask, dtype=torch.long, device=self.device)
        with torch.inference_mode():
            hidden = rt.bidirectional_hidden(self.model, input_ids, attention, torch)
            return rt.mean_pool(hidden, attention).float().cpu().tolist()

    def encode(self, role, texts, dims):
        """Return (unit vectors of ``dims`` values, token counts) in input order."""
        from scripts import rag_reranker_runtime as rt

        validate(role, texts, dims, self.dimensions)
        encoded = [self.text_ids(role, text) for text in texts]
        lengths = [len(ids) for ids in encoded]
        vectors = [None] * len(encoded)
        for group in rt.micro_batches(lengths, self.profile["micro_batch"]):
            ids, mask = rt.right_padded(encoded, group, self.tokenizer.pad_token_id)
            rows = self.pooled(ids, mask)
            if len(rows) != len(group):
                raise ValueError("embed_output_invalid")
            for index, row in zip(group, rows, strict=True):
                vectors[index] = normalized(row, dims)
        return vectors, lengths


def handle(model, identifier, role, texts, dims):
    try:
        vectors, tokens = model.encode(role, texts, dims)
    except TokenLimit:
        return dict(id=identifier, error="embed_token_limit")
    except ValueError as error:
        if str(error) == "embed_input_invalid":
            return dict(id=identifier, error="embed_input_invalid")
        raise
    return dict(id=identifier, vectors=vectors, tokens=tokens)


def send(out, message):
    out.write(json.dumps(message, allow_nan=False).encode() + b"\n")


def serve(out, source, model):
    """Answer requests until the host closes stdin; end on bad framing or a fault."""
    while True:
        line = source.readline(MAX_REQUEST_BYTES + 1)
        if not line:
            return 0
        try:
            identifier, role, texts, dims = parse_request(line)
        except ValueError:
            send(out, dict(error="embed_request_invalid"))
            return 1
        try:
            send(out, handle(model, identifier, role, texts, dims))
        except Exception:
            logger.warning("rag_embed_failed")
            send(out, dict(id=identifier, error="embed_failed"))
            return 1


def main():
    """Load once under the profile's memory cap, announce readiness, then serve."""
    from scripts.rag_reranker_worker import device_allowed, private_stdout

    device = os.environ.get(DEVICE_ENV) or "cpu"
    raw = os.environ.get(MEMORY_ENV, str(DEFAULT_MEMORY_BYTES))
    limit = int(raw) if raw.isdigit() else None
    if device == "cpu" and limit is not None and limit <= MAX_MEMORY_BYTES:
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS + 1))
    out = private_stdout()
    try:
        if device not in ("cpu", "cuda") or not device_allowed(device):
            raise ValueError("embed_runtime_required")
        from scripts.qwen_ingestion_encoder import supervise_parent

        supervise_parent()
        profile, profile_sha256 = load_profile()
        if profile["memory_bytes"] != limit:
            raise ValueError("embed_memory_mismatch")
        directory = Path(os.environ.get(MODEL_DIR_ENV) or ROOT / profile["directory"])
        model = NemotronEmbedder(profile, profile_sha256, directory, device)
    except Exception:
        logger.warning("rag_embed_worker_start_failed")
        send(out, dict(error="embed_unavailable"))
        return 1
    send(
        out,
        dict(
            ready=PROTOCOL,
            profile_sha256=profile_sha256,
            fingerprint=model.fingerprint,
            dimensions=list(model.dimensions),
            max_tokens=model.max_tokens,
            device=device,
        ),
    )
    return serve(out, sys.stdin.buffer, model)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
