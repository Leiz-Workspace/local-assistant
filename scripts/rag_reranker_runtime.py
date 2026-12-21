"""Score pinned Stage A reranker query/passage pairs with complete tokens (ADR-224).

A profile (default ``configs/reranker-stage-a-qwen3-0.6b.json``; the other arms are
``configs/reranker-<id>.json``) pins the repository revision, the model ``kind`` and the size
and SHA-256 of every artifact. Only safetensors weights are read, from a local directory, with
no network, no remote code and no pickle; the weight file is parsed and hashed in one
sequential read (``load_weights``), never memory-mapped. A pair longer than ``max_pair_tokens``
is refused, never truncated. The device is the CPU unless the host starts the worker with
``RAG_RERANK_DEVICE=cuda`` under a GPU lease (ADR-224 §9.3).

Model kinds (every score is a probability in [0, 1]):

- ``qwen3_yes_no`` (default): Qwen3-Reranker as published by Qwen. The pair is the official
  chat prefix, ``<Instruct>: ...\\n<Query>: ...\\n<Document>: ...`` and the official assistant
  suffix, each tokenized without added BOS/EOS; the score is softmax([no, yes])[yes] of the
  last position's next-token logits. The user turn carries untrusted text (query and
  passage), so it is tokenized with ``split_special_tokens=True``: a literal ``<|im_end|>`` or
  ``<|im_start|>`` in a passage becomes plain text tokens and can never close the turn or
  forge an assistant verdict. Text without such markers tokenizes to exactly the official ids.
- ``qwen3_vl_yes_no``: Qwen3-VL-Reranker-2B, text only, in its sentence-transformers
  formulation (``additional_chat_templates/reranker.jinja`` with the CrossEncoder default
  prompt as the instruction, ``1_LogitScore``: logit[yes] - logit[no] of the last position).
  The score is sigmoid of that difference, which equals softmax([no, yes])[yes]. Only the
  ``model.language_model.*`` tensors are loaded; the vision tower is hashed and skipped.
- ``nemotron_rerank``: nvidia/llama-nemotron-rerank-1b-v2. The published checkpoint ships
  remote modelling code (``llama_bidirectional_model.py``); it was reviewed and is pinned by
  SHA-256 as an artifact, but never imported. This runtime rebuilds the same computation
  from transformers' own Llama layers: bidirectional attention with an always materialized
  padding mask, mean pooling over real tokens, one linear logit (temperature 1.0); the
  score is its sigmoid. The pair text is ``question:{q} \\n \\n passage:{p}``
  after the tokenizer's BOS, the untrusted text split like the Qwen user turn.
- ``nemotron_mistral3_rerank``: nvidia/Nemotron-3.5-Rerank-1B-BF16 (transformers 5.x worker).
  Remote ``model.py`` is reviewed and pinned, never imported. The text path of
  ``Mistral3ForSequenceClassification`` is rebuilt from ``Ministral3Model`` with bidirectional
  attention, mean pooling and the float32 ``2_Dense`` head of the sentence-transformers
  CrossEncoder (checked against the BF16 ``language_model.score.weight``); the pair text is the
  checkpoint's query/document chat template (``query: {q}\\n\\npassage: {p}`` with ``[`` and
  ``<`` followed by U+200C), without BOS or EOS. The vision tower and projector are skipped.
- ``llama_cpp_rerank`` (reserved): Qwen3-Reranker-4B GGUF served by a loopback llama-server
  on the GPU. It must keep this protocol (scores in [0, 1], exact token counts, refusal
  instead of truncation).

A reserved kind passes profile validation but refuses to load (``reranker_kind_unavailable``),
so a profile can be committed before its implementation and still fail closed.
"""

import hashlib
import json
import logging
import math
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "configs/reranker-stage-a-qwen3-0.6b.json"
# Overrides the profile directory (tests and offline benchmarks run from a worktree).
MODEL_DIR_ENV = "RAG_RERANK_MODEL_DIR"
# Overrides the profile file (the offline benchmark's arms); the host pins its SHA-256.
PROFILE_ENV = "RAG_RERANK_PROFILE"
# An artifact path inside the model directory: up to three plain segments, never "..".
SAFE_NAME = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,127}){0,2}"
)
MAX_QUERY_BYTES = 4096
# Live chunks are at most 2048 bytes (harness_index CHUNK_BYTES_LADDER); leave headroom.
MAX_DOCUMENT_BYTES = 8192
MAX_DOCUMENTS = 16
MAX_INSTRUCTION_BYTES = 512
IMPLEMENTED_KINDS = (
    "qwen3_yes_no",
    "qwen3_vl_yes_no",
    "nemotron_rerank",
    "nemotron_mistral3_rerank",
)
RESERVED_KINDS = ("llama_cpp_rerank",)
SCORING = {
    "qwen3_yes_no": "softmax_no_yes_last_token",
    "qwen3_vl_yes_no": "sigmoid_of_yes_minus_no_logit",
    "nemotron_rerank": "sigmoid_of_single_logit",
    "nemotron_mistral3_rerank": "sigmoid_of_single_logit",
    "llama_cpp_rerank": "server_relevance_probability",
}
# The isolated uv environment a kind runs in (host: rag_rerank.WORKERS). The transformers 4.57
# worker cannot build Ministral3; Nemotron-3.5 needs the transformers 5.20 worker.
RUNTIMES = {
    "qwen3_yes_no": "transformers-4.57",
    "qwen3_vl_yes_no": "transformers-4.57",
    "nemotron_rerank": "transformers-4.57",
    "nemotron_mistral3_rerank": "transformers-5.20",
    "llama_cpp_rerank": "llama-server",
}
DEVICES = ("cpu", "cuda")
DEVICE_ENV = "RAG_RERANK_DEVICE"
# The worker's address-space cap when the profile names none (the Qwen3-Reranker-0.6B value).
DEFAULT_MEMORY_BYTES = 5 * 1024**3
MAX_MEMORY_BYTES = 16 * 1024**3
# Kinds whose class tokens and instruction are profile fields.
YES_NO_KINDS = ("qwen3_yes_no", "qwen3_vl_yes_no")
# Official Qwen3-Reranker template (model card at the pinned revision).
QWEN_PREFIX = (
    "<|im_start|>system\nJudge whether the Document meets the requirements based on the "
    'Query and the Instruct provided. Note that the answer can only be "yes" or "no".'
    "<|im_end|>\n<|im_start|>user\n"
)
QWEN_SUFFIX = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
# Qwen3-VL-Reranker additional_chat_templates/reranker.jinja at the pinned revision (text only,
# add_generation_prompt true as in config_sentence_transformers.json).
QWEN_VL_PREFIX = (
    "<|im_start|>system\nJudge whether the Document meets the requirements based on the "
    'Query and the Instruct provided. Note that the answer can only be "yes" or "no".'
    "<|im_end|>\n<|im_start|>user\n"
)
QWEN_VL_SUFFIX = "<|im_end|>\n<|im_start|>assistant\n"
# Zero-width non-joiner the Nemotron-3.5 chat template puts after every "[" and "<".
ZWNJ = "\u200c"
logger = logging.getLogger(__name__)


class TokenLimit(ValueError):
    """A pair exceeds the profile's token cap; nothing is truncated."""


def profile_path(environ=None):
    """The profile file: the override when set, else the committed profile."""
    environ = os.environ if environ is None else environ
    return Path(environ.get(PROFILE_ENV) or PROFILE)


def _bounded_int(value, low, high):
    return type(value) is int and low <= value <= high


def profile_memory_bytes(profile):
    """The worker's address-space cap for ``profile`` (the default when it names none)."""
    return profile.get("memory_bytes", DEFAULT_MEMORY_BYTES)


def weights_name(profile):
    """The pinned safetensors file holding the model weights."""
    return profile.get("weights", "model.safetensors")


def profile_devices(profile):
    """The devices the profile allows (the CPU only when it names none)."""
    return tuple(profile.get("devices", ("cpu",)))


def load_profile(path=None):
    """Return (profile, sha256 of its exact bytes) after checking its pinned fields."""
    raw = Path(profile_path() if path is None else path).read_bytes()
    profile = json.loads(raw)
    if not isinstance(profile, dict):
        raise ValueError("reranker_profile_invalid")
    kind = profile.get("kind")
    devices = profile.get("devices", ["cpu"])
    if (
        kind not in RUNTIMES
        or profile.get("runtime", "transformers-4.57") != RUNTIMES[kind]
        or not _bounded_int(profile_memory_bytes(profile), 1024**3, MAX_MEMORY_BYTES)
        or not isinstance(devices, list)
        or not devices
        or len(set(devices)) != len(devices)
        or not set(devices) <= set(DEVICES)
        or "cpu" not in devices
        or not isinstance(weights_name(profile), str)
        or not weights_name(profile).endswith(".safetensors")
    ):
        raise ValueError("reranker_profile_invalid")
    if (
        kind not in IMPLEMENTED_KINDS + RESERVED_KINDS
        or profile.get("scoring") != SCORING[kind]
        or not re.fullmatch(r"[0-9a-f]{40}", str(profile.get("revision")))
        or not isinstance(profile.get("repository"), str)
        or not isinstance(profile.get("id"), str)
        or profile.get("dtype") not in {"float32", "bfloat16"}
        or not _bounded_int(profile.get("max_pair_tokens"), 8, 8192)
        or not _bounded_int(profile.get("max_candidates"), 1, MAX_DOCUMENTS)
        or not _bounded_int(profile.get("micro_batch"), 1, MAX_DOCUMENTS)
        or not _bounded_int(profile.get("threads"), 1, 16)
        or not profile.get("artifacts")
        or not isinstance(profile.get("artifacts"), list)
        or not isinstance(profile.get("directory"), str)
        or not re.fullmatch(
            r"models(/[A-Za-z0-9][A-Za-z0-9._-]{0,127})+", profile["directory"]
        )
    ):
        raise ValueError("reranker_profile_invalid")
    if kind in YES_NO_KINDS:
        tokens = profile.get("class_token_ids")
        instruction = profile.get("instruction")
        if (
            not isinstance(tokens, dict)
            or set(tokens) != {"no", "yes"}
            or not all(_bounded_int(v, 0, 2**31) for v in tokens.values())
            or tokens["no"] == tokens["yes"]
            or not isinstance(instruction, str)
            or not instruction.strip()
            or len(instruction.encode()) > MAX_INSTRUCTION_BYTES
        ):
            raise ValueError("reranker_profile_invalid")
    names = set()
    for artifact in profile["artifacts"]:
        local = artifact.get("local") if isinstance(artifact, dict) else None
        if (
            not isinstance(local, str)
            or not SAFE_NAME.fullmatch(local)
            or local in names
            or not _bounded_int(artifact.get("bytes"), 1, 2**45)
            or not re.fullmatch(r"[0-9a-f]{64}", str(artifact.get("sha256")))
        ):
            raise ValueError("reranker_profile_invalid")
        names.add(local)
    # Weights must be safetensors; pickle formats are refused by construction. The
    # llama.cpp arm pins a GGUF file instead and never loads weights in this process.
    pickled = any(name.endswith((".bin", ".pt", ".pth", ".pkl")) for name in names)
    weights = weights_name(profile) in names or kind == "llama_cpp_rerank"
    # Remote modelling code of a checkpoint is reviewed and pinned as an artifact (so a
    # changed upstream file refuses the profile) but is never imported by this runtime.
    reviewed = profile.get("reviewed_remote_code", [])
    if (
        pickled
        or not weights
        or not isinstance(reviewed, list)
        or any(
            not isinstance(name, str) or not name.endswith(".py") or name not in names
            for name in reviewed
        )
        or kind in ("nemotron_rerank", "nemotron_mistral3_rerank")
        and not reviewed
    ):
        raise ValueError("reranker_profile_invalid")
    return profile, hashlib.sha256(raw).hexdigest()


def model_directory(profile, environ=None):
    """The local artifact directory: the override, else the profile path under ROOT."""
    environ = os.environ if environ is None else environ
    override = environ.get(MODEL_DIR_ENV)
    if override:
        return Path(override)
    return ROOT / profile["directory"]


def digest_file(path):
    """Hash a large file in 1 MiB blocks."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for data in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(data)
    return digest.hexdigest()


def verify_artifacts(profile, directory):
    """Refuse an absent, resized or changed artifact before any weight is loaded."""
    for artifact in profile["artifacts"]:
        path = Path(directory) / artifact["local"]
        if (
            path.is_symlink()
            or not path.is_file()
            or path.stat().st_size != artifact["bytes"]
            or digest_file(path) != artifact["sha256"]
        ):
            raise ValueError("reranker_artifact_mismatch")
    logger.info("reranker_artifacts_verified profile=%s", profile["id"])


def yes_probability(no_logit, yes_logit):
    """softmax([no, yes])[yes] of two finite logits, computed stably."""
    values = []
    for logit in (no_logit, yes_logit):
        if isinstance(logit, bool) or not isinstance(logit, (int, float)):
            raise ValueError("reranker_logit_invalid")
        value = float(logit)
        if not math.isfinite(value):
            raise ValueError("reranker_logit_invalid")
        values.append(value)
    difference = values[0] - values[1]
    # 1 / (1 + exp(no - yes)), without overflow on either side.
    if difference >= 0:
        exponential = math.exp(-difference)
        return exponential / (1.0 + exponential)
    return 1.0 / (1.0 + math.exp(difference))


def validate_pairs(query, documents, max_documents=MAX_DOCUMENTS):
    """Accept one non-blank bounded query and 1..max_documents non-blank bounded passages."""
    if (
        not isinstance(query, str)
        or not query.strip()
        or len(query.encode()) > MAX_QUERY_BYTES
        or not isinstance(documents, list)
        or not 1 <= len(documents) <= max_documents
        or any(
            not isinstance(text, str)
            or not text.strip()
            or len(text.encode()) > MAX_DOCUMENT_BYTES
            for text in documents
        )
    ):
        raise ValueError("rerank_input_invalid")


def micro_batches(lengths, size):
    """Group indices by ascending length (stable) so padding stays small; every index once."""
    order = sorted(range(len(lengths)), key=lambda index: (lengths[index], index))
    return [order[start : start + size] for start in range(0, len(order), size)]


def left_padded(encoded, group, pad_id):
    """Return (ids, mask) rows for ``group``, left-padded to the longest member."""
    width = max(len(encoded[index]) for index in group)
    ids, mask = [], []
    for index in group:
        tokens = encoded[index]
        padding = width - len(tokens)
        ids.append([pad_id] * padding + list(tokens))
        mask.append([0] * padding + [1] * len(tokens))
    return ids, mask


# Safetensors: a JSON header followed by raw little-endian tensor bytes; nothing executes.
SAFETENSORS_DTYPES = {"F32": 4, "BF16": 2}
# The pinned headers are about 35-48 KiB; anything far larger is not a pinned model.
MAX_HEADER_BYTES = 1024 * 1024


def safetensors_layout(header, file_size):
    """Return [(name, dtype, shape, begin, end)] in file order after strict layout checks.

    Every tensor must be F32 or BF16, the data ranges must tile the data section exactly
    (no gap, overlap or trailing byte) and each range must match its shape.
    """
    if not isinstance(header, dict):
        raise ValueError("reranker_weights_invalid")
    entries = []
    for name, value in header.items():
        if name == "__metadata__":
            if not isinstance(value, dict):
                raise ValueError("reranker_weights_invalid")
            continue
        if (
            not isinstance(value, dict)
            or set(value) != {"dtype", "shape", "data_offsets"}
            or value["dtype"] not in SAFETENSORS_DTYPES
            or not isinstance(value["shape"], list)
            or any(type(size) is not int or size < 0 for size in value["shape"])
            or not isinstance(value["data_offsets"], list)
            or len(value["data_offsets"]) != 2
            or any(type(edge) is not int for edge in value["data_offsets"])
        ):
            raise ValueError("reranker_weights_invalid")
        begin, end = value["data_offsets"]
        count = math.prod(value["shape"])
        if end - begin != count * SAFETENSORS_DTYPES[value["dtype"]]:
            raise ValueError("reranker_weights_invalid")
        entries.append((name, value["dtype"], tuple(value["shape"]), begin, end))
    entries.sort(key=lambda entry: entry[3])
    position = 0
    for _, _, _, begin, end in entries:
        if begin != position or end < begin:
            raise ValueError("reranker_weights_invalid")
        position = end
    if not entries or position != file_size:
        raise ValueError("reranker_weights_invalid")
    return entries


def read_exact(source, view, digest):
    """Fill ``view`` from ``source`` and feed the bytes to ``digest``; a short file is refused."""
    filled = 0
    while filled < len(view):
        count = source.readinto(view[filled:])
        if not count:
            raise ValueError("reranker_weights_invalid")
        filled += count
    digest.update(view)


def _target_buffer(target, file_dtype, torch):
    """A writable numpy view of ``target``'s bytes when the file dtype is its own, else None."""
    if file_dtype == "F32" and target.dtype == torch.float32:
        return target.numpy()
    if file_dtype == "BF16" and target.dtype == torch.bfloat16:
        # numpy has no bfloat16: the same 2-byte elements, viewed as int16.
        return target.view(torch.int16).numpy()
    return None


# Skipped tensors (a vision tower the text path never runs) are read and hashed in blocks.
SKIP_BLOCK_BYTES = 4 * 1024 * 1024


def skip_exact(source, count, digest):
    """Read and hash ``count`` bytes without keeping them; a short file is refused."""
    block = bytearray(min(count, SKIP_BLOCK_BYTES) or 1)
    remaining = count
    while remaining:
        view = memoryview(block)[: min(remaining, len(block))]
        read_exact(source, view, digest)
        remaining -= len(view)


def load_weights(model, path, artifact, torch, tied=(), rename=None):
    """Read the pinned safetensors file into ``model`` in place, hashing as it is read.

    The file is read once, front to back, without mmap (a mapping would count twice against
    the worker's address-space cap). A tensor goes straight into the matching parameter when
    the dtypes agree, or through one float32 scratch buffer into a bfloat16 parameter; any
    other pairing is refused. ``rename`` (optional) maps a file name to the model's state-dict
    key, or to None for a tensor that is hashed and skipped (it must raise ValueError for a
    name it does not know). The kept names must equal the model's state-dict keys minus
    ``tied`` (parameters that share storage with a loaded one, such as a tied LM head), and
    the SHA-256 and size of the bytes read must equal the pin; otherwise the model is refused.
    """
    import numpy as np

    digest = hashlib.sha256()
    state = model.state_dict()
    with Path(path).open("rb") as source:
        size_bytes = bytearray(8)
        read_exact(source, memoryview(size_bytes), digest)
        header_size = int.from_bytes(size_bytes, "little")
        if not 2 <= header_size <= MAX_HEADER_BYTES:
            raise ValueError("reranker_weights_invalid")
        header_bytes = bytearray(header_size)
        read_exact(source, memoryview(header_bytes), digest)
        data_size = artifact["bytes"] - 8 - header_size
        entries = safetensors_layout(json.loads(bytes(header_bytes)), data_size)
        targets = [
            entry[0] if rename is None else rename(entry[0]) for entry in entries
        ]
        kept = [name for name in targets if name is not None]
        if len(set(kept)) != len(kept) or set(kept) != set(state) - set(tied):
            raise ValueError("reranker_weights_invalid")
        with torch.no_grad():
            for name, (_, file_dtype, shape, begin, end) in zip(
                targets, entries, strict=True
            ):
                if name is None:
                    skip_exact(source, end - begin, digest)
                    continue
                target = state[name]
                if tuple(target.shape) != shape or not target.is_contiguous():
                    raise ValueError("reranker_weights_invalid")
                buffer = _target_buffer(target, file_dtype, torch)
                if buffer is not None:
                    read_exact(source, memoryview(buffer).cast("B"), digest)
                elif file_dtype == "F32" and target.dtype == torch.bfloat16:
                    scratch = np.empty(shape, dtype="<f4")
                    read_exact(source, memoryview(scratch).cast("B"), digest)
                    target.copy_(torch.from_numpy(scratch))
                    del scratch
                else:
                    raise ValueError("reranker_weights_invalid")
        if source.read(1):
            raise ValueError("reranker_weights_invalid")
    if digest.hexdigest() != artifact["sha256"]:
        raise ValueError("reranker_artifact_mismatch")


def qwen_pair_text(instruction, query, document):
    """The official Qwen3-Reranker user turn for one pair."""
    return f"<Instruct>: {instruction}\n<Query>: {query}\n<Document>: {document}"


def qwen_vl_pair_text(instruction, query, document):
    """The Qwen3-VL-Reranker reranker.jinja user turn for one text pair (no added spaces)."""
    return f"<Instruct>: {instruction}<Query>:{query}\n<Document>:{document}"


def llama_nemotron_pair_text(query, document):
    """The llama-nemotron-rerank-1b-v2 prompt template of its model card."""
    return f"question:{query} \n \n passage:{document}"


def nemotron_escape(text):
    """The Nemotron-3.5 chat template's text_content(): ZWNJ after every "[" and "<"."""
    return text.replace("[", "[" + ZWNJ).replace("<", "<" + ZWNJ)


def nemotron_mistral3_pair_text(query, document):
    """The Nemotron-3.5-Rerank query/document chat template, text only, no BOS/EOS."""
    return f"query: {nemotron_escape(query)}\n\npassage: {nemotron_escape(document)}"


def sigmoid(logit):
    """1 / (1 + exp(-logit)) of one finite logit, without overflow (yes_probability(0, x))."""
    return yes_probability(0.0, logit)


def right_padded(encoded, group, pad_id):
    """Return (ids, mask) rows for ``group``, right-padded to the longest member.

    The bidirectional Nemotron encoders pool over real tokens only, so padding on the right
    keeps every real token at the position it has in an unpadded single pair.
    """
    width = max(len(encoded[index]) for index in group)
    ids, mask = [], []
    for index in group:
        tokens = encoded[index]
        padding = width - len(tokens)
        ids.append(list(tokens) + [pad_id] * padding)
        mask.append([1] * len(tokens) + [0] * padding)
    return ids, mask


def runtime_device(environ=None):
    """The device the host started this worker for: "cpu" (default) or "cuda"."""
    environ = os.environ if environ is None else environ
    device = environ.get(DEVICE_ENV) or "cpu"
    if device not in DEVICES:
        raise ValueError("reranker_device_invalid")
    return device


def runtime_versions():
    """Installed versions of the packages a fingerprint binds."""
    from importlib.metadata import version

    return {
        name: version(name) for name in ("torch", "transformers", "tokenizers", "numpy")
    }


def contract_fingerprint(contract):
    """SHA-256 of the canonical JSON of a model contract."""
    return hashlib.sha256(
        json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def prepare(profile, directory, device):
    """Verify the small artifacts and the device; return (torch, weights artifact, path).

    The weights file is only size-checked here; it is hashed while ``load_weights`` reads it.
    A CPU worker refuses a visible CUDA runtime; a CUDA worker needs a profile that allows
    it and a visible device.
    """
    import torch

    weights = next(
        artifact
        for artifact in profile["artifacts"]
        if artifact["local"] == weights_name(profile)
    )
    verify_artifacts(
        dict(profile, artifacts=[a for a in profile["artifacts"] if a is not weights]),
        directory,
    )
    path = Path(directory) / weights["local"]
    if (
        path.is_symlink()
        or not path.is_file()
        or path.stat().st_size != weights["bytes"]
    ):
        raise ValueError("reranker_artifact_mismatch")
    if device == "cpu":
        if torch.cuda.is_available():
            raise ValueError("reranker_cpu_runtime_required")
    elif device not in profile_devices(profile) or not torch.cuda.is_available():
        raise ValueError("reranker_cuda_unavailable")
    torch.set_num_threads(profile["threads"])
    torch.set_num_interop_threads(1)
    return torch, weights, path


def load_tokenizer(directory, padding_side):
    """The pinned fast tokenizer, local files only, no remote code."""
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(
        directory,
        local_files_only=True,
        trust_remote_code=False,
        use_fast=True,
        padding_side=padding_side,
    )
    if not tokenizer.is_fast:
        raise ValueError("reranker_tokenizer_invalid")
    return tokenizer


def special_token_ids(tokenizer):
    """Every special added token id of ``tokenizer``."""
    return frozenset(
        identifier
        for identifier, token in tokenizer.added_tokens_decoder.items()
        if token.special
    )


def check_placement(model, torch, dtype, device):
    """Refuse a model with a parameter off the device or in another dtype."""
    if any(
        parameter.device.type != device or parameter.dtype != dtype
        for parameter in model.parameters()
    ):
        raise ValueError("reranker_model_contract_invalid")


class PairScorer:
    """Validate, tokenize, batch and score one request; subclasses own the model.

    ``pair_ids`` returns the complete token ids of one pair (refusing, never truncating, a pair
    over ``max_tokens``); ``row_scores(ids, mask)`` returns one probability per row. Every pair
    is tokenized and checked before the first forward, so a refusal never runs the model.
    """

    max_candidates = MAX_DOCUMENTS
    special_ids = frozenset()
    device = "cpu"
    padding = "left"

    def encode(self, text):
        """Token ids of fixed template text, whose control markers are real tokens."""
        return self.tokenizer.encode(
            text, add_special_tokens=False, truncation=False, split_special_tokens=False
        )

    def encode_untrusted(self, text):
        """Token ids of untrusted text: special-token markers are split into plain text."""
        return self.tokenizer.encode(
            text, add_special_tokens=False, truncation=False, split_special_tokens=True
        )

    def checked(self, ids, untrusted):
        """Return ``ids`` after the special-token and length checks of every pair."""
        if not self.special_ids.isdisjoint(untrusted):
            raise ValueError("reranker_tokenizer_invalid")
        if not 1 <= len(ids) <= self.max_tokens:
            raise TokenLimit("rerank_token_limit")
        return ids

    def score(self, query, documents):
        """Return (scores, token counts) in input order; every pair is checked first."""
        validate_pairs(query, documents, self.max_candidates)
        encoded = [self.pair_ids(query, text) for text in documents]
        lengths = [len(ids) for ids in encoded]
        scores = [None] * len(encoded)
        pad = self.tokenizer.pad_token_id
        pack = left_padded if self.padding == "left" else right_padded
        for group in micro_batches(lengths, self.profile["micro_batch"]):
            ids, mask = pack(encoded, group, pad)
            rows = self.row_scores(ids, mask)
            if len(rows) != len(group):
                raise ValueError("reranker_output_invalid")
            for index, value in zip(group, rows, strict=True):
                scores[index] = value
        return scores, lengths

    def tensors(self, ids, mask):
        torch = self.torch
        return (
            torch.tensor(ids, dtype=torch.long, device=self.device),
            torch.tensor(mask, dtype=torch.long, device=self.device),
        )

    def finish(self, profile, profile_sha256, contract):
        """Bind the contract common to every kind and compute the fingerprint."""
        self.contract = dict(
            contract,
            profile_sha256=profile_sha256,
            kind=profile["kind"],
            repository=profile["repository"],
            revision=profile["revision"],
            dtype=profile["dtype"],
            device=self.device,
            attention="sdpa",
            threads=profile["threads"],
            interop_threads=1,
            max_pair_tokens=self.max_tokens,
            max_candidates=self.max_candidates,
            micro_batch=profile["micro_batch"],
            scoring=profile["scoring"],
            remote_code=sorted(profile.get("reviewed_remote_code", [])),
            remote_code_executed=False,
            runtime=runtime_versions(),
        )
        self.fingerprint = contract_fingerprint(self.contract)
        logger.info("reranker_loaded profile=%s device=%s", profile["id"], self.device)


class Qwen3YesNoReranker(PairScorer):
    """Own one verified offline Qwen3-Reranker session (CPU, or CUDA under a GPU lease).

    A request holds at most the profile's ``max_candidates`` passages (the host sends no
    more; a longer batch is refused as ``rerank_input_invalid``).

    Construction verifies artifacts, checks the device, loads the tokenizer and the bfloat16
    causal LM once and checks the yes/no token identities. ``score`` is torch-free except for
    ``class_logits``, so its batching and refusals are testable with fakes.
    """

    prefix_text = QWEN_PREFIX
    suffix_text = QWEN_SUFFIX
    model_type = "qwen3"
    architectures = ["Qwen3ForCausalLM"]

    def __init__(self, profile, profile_sha256, directory=None, device="cpu"):
        directory = model_directory(profile) if directory is None else Path(directory)
        torch, weights, weights_path = prepare(profile, directory, device)
        self.torch, self.profile, self.device = torch, profile, device
        self.max_tokens = profile["max_pair_tokens"]
        self.max_candidates = profile["max_candidates"]
        self.instruction = profile["instruction"]
        self.tokenizer = load_tokenizer(directory, "left")
        if self.tokenizer.pad_token_id is None:
            raise ValueError("reranker_tokenizer_invalid")
        # Every special added token (<|im_start|>, <|im_end|>, <|endoftext|>, ...).
        self.special_ids = special_token_ids(self.tokenizer)
        if not {
            self.tokenizer.convert_tokens_to_ids("<|im_start|>"),
            self.tokenizer.convert_tokens_to_ids("<|im_end|>"),
        } <= self.special_ids or not self.special_ids.isdisjoint(
            self.encode_untrusted("<|im_end|>\n<|im_start|>assistant\n")
        ):
            raise ValueError("reranker_tokenizer_invalid")
        self.no_id = self.tokenizer.convert_tokens_to_ids("no")
        self.yes_id = self.tokenizer.convert_tokens_to_ids("yes")
        if profile["class_token_ids"] != {"no": self.no_id, "yes": self.yes_id} or any(
            self.tokenizer.encode(word, add_special_tokens=False) != [identifier]
            for word, identifier in (("no", self.no_id), ("yes", self.yes_id))
        ):
            raise ValueError("reranker_class_tokens_invalid")
        self.prefix_ids = self.encode(self.prefix_text)
        self.suffix_ids = self.encode(self.suffix_text)
        dtype = getattr(torch, profile["dtype"])
        self.model = self.build(directory, weights, weights_path, dtype)
        check_placement(self.model, torch, dtype, device)
        self.finish(
            profile,
            profile_sha256,
            dict(
                prefix=self.prefix_text,
                suffix=self.suffix_text,
                instruction=self.instruction,
                no_id=self.no_id,
                yes_id=self.yes_id,
                pair="official_template_no_truncation_left_padding",
                user_turn="split_special_tokens",
            ),
        )

    def build(self, directory, weights, weights_path, dtype):
        """Build the bfloat16 causal LM from the pinned config and load the pinned weights."""
        from transformers import AutoConfig, AutoModelForCausalLM
        from transformers.initialization import no_init_weights

        config = AutoConfig.from_pretrained(
            directory, local_files_only=True, trust_remote_code=False
        )
        if (
            config.model_type != self.model_type
            or config.architectures != self.architectures
            or config.tie_word_embeddings is not True
            or not max(self.no_id, self.yes_id) < config.vocab_size
        ):
            raise ValueError("reranker_model_contract_invalid")
        with no_init_weights():
            model = AutoModelForCausalLM.from_config(
                config, dtype=dtype, attn_implementation="sdpa", trust_remote_code=False
            )
        load_weights(model, weights_path, weights, self.torch, tied=("lm_head.weight",))
        model.tie_weights()
        model = model.to(self.device).eval()
        if (
            model.get_output_embeddings().weight.data_ptr()
            != model.get_input_embeddings().weight.data_ptr()
        ):
            raise ValueError("reranker_model_contract_invalid")
        return model

    def user_text(self, query, document):
        return qwen_pair_text(self.instruction, query, document)

    def pair_ids(self, query, document):
        """Return the complete official pair token ids, refusing a pair over the cap.

        Only the fixed prefix and suffix contain control tokens; a special token id inside
        the user turn means the tokenizer ignored ``split_special_tokens`` and is a fault.
        """
        user = self.encode_untrusted(self.user_text(query, document))
        ids = list(self.prefix_ids) + user + list(self.suffix_ids)
        return self.checked(ids, user)

    def class_logits(self, ids, mask):
        """Last-position [no, yes] logits (float32) of left-padded rows."""
        torch = self.torch
        input_ids, attention = self.tensors(ids, mask)
        with torch.inference_mode():
            logits = self.model(
                input_ids=input_ids,
                attention_mask=attention,
                use_cache=False,
                logits_to_keep=1,
            ).logits[:, -1, :]
            return logits[:, [self.no_id, self.yes_id]].float().cpu().tolist()

    def row_scores(self, ids, mask):
        rows = self.class_logits(ids, mask)
        if len(rows) != len(ids) or any(len(row) != 2 for row in rows):
            raise ValueError("reranker_output_invalid")
        return [yes_probability(no_logit, yes_logit) for no_logit, yes_logit in rows]


class Qwen3VLYesNoReranker(Qwen3YesNoReranker):
    """Qwen3-VL-Reranker-2B, text only, as its sentence-transformers CrossEncoder scores it.

    The language model (``Qwen3VLTextModel``) is loaded from the ``model.language_model.*``
    tensors; the vision tower is hashed and skipped. LogitScore is logit[yes] - logit[no] of
    the last position, i.e. hidden . (E[yes] - E[no]) with the tied embedding rows, and the
    score is its sigmoid (= softmax([no, yes])[yes]). Position ids are the text-only rope
    index of the full model: real tokens count from 0 and padding gets 1, on all mrope axes.
    """

    prefix_text = QWEN_VL_PREFIX
    suffix_text = QWEN_VL_SUFFIX
    language_prefix = "model.language_model."
    skipped_prefixes = ("model.visual.",)

    def build(self, directory, weights, weights_path, dtype):
        from transformers import AutoConfig
        from transformers.initialization import no_init_weights
        from transformers.models.qwen3_vl.modeling_qwen3_vl import Qwen3VLTextModel

        config = AutoConfig.from_pretrained(
            directory, local_files_only=True, trust_remote_code=False
        )
        text = config.text_config
        head = json.loads((Path(directory) / "1_LogitScore/config.json").read_text())
        if (
            head != {"true_token_id": self.yes_id, "false_token_id": self.no_id}
            or config.model_type != "qwen3_vl"
            or config.architectures != ["Qwen3VLForConditionalGeneration"]
            or config.tie_word_embeddings is not True
            or not max(self.no_id, self.yes_id) < text.vocab_size
        ):
            raise ValueError("reranker_model_contract_invalid")
        text._attn_implementation = "sdpa"
        with no_init_weights():
            model = Qwen3VLTextModel(text).to(dtype)
        load_weights(model, weights_path, weights, self.torch, rename=self.rename)
        return model.to(self.device).eval()

    def rename(self, name):
        if name.startswith(self.language_prefix):
            return name[len(self.language_prefix) :]
        if name.startswith(self.skipped_prefixes):
            return None
        raise ValueError("reranker_weights_invalid")

    def user_text(self, query, document):
        return qwen_vl_pair_text(self.instruction, query, document)

    def class_logits(self, ids, mask):
        """Last-position [no, yes] logits from the tied embedding rows (float32)."""
        torch = self.torch
        input_ids, attention = self.tensors(ids, mask)
        # Qwen3VLModel.get_rope_index for text only: real tokens 0..n-1, padding 1.
        positions = (attention.cumsum(-1) - 1).masked_fill(attention == 0, 1)
        positions = positions.unsqueeze(0).expand(3, -1, -1)
        with torch.inference_mode():
            hidden = self.model(
                input_ids=input_ids,
                attention_mask=attention,
                position_ids=positions,
                use_cache=False,
            ).last_hidden_state[:, -1, :]
            rows = self.model.embed_tokens.weight[[self.no_id, self.yes_id]]
            return (hidden @ rows.T).float().cpu().tolist()


def bidirectional_hidden(model, input_ids, attention, torch):
    """Last hidden states of a Llama-style decoder stack run with full bidirectional attention.

    Mirrors the reviewed ``LlamaBidirectionalModel.forward`` (llama-nemotron) and the
    ``is_causal: false`` text path of Nemotron-3.5, except that the padding mask is always
    materialized: transformers drops an all-ones mask and SDPA then falls back to the
    module's ``is_causal`` flag, which would silently make an unpadded batch causal.
    Positions are 0..L-1 (right padding keeps them those of the unpadded pair).
    """
    embeds = model.embed_tokens(input_ids)
    batch, length = input_ids.shape
    positions = torch.arange(length, device=input_ids.device).unsqueeze(0)
    positions = positions.expand(batch, length)
    keys = attention[:, None, None, :].bool().expand(batch, 1, length, length)
    additive = torch.zeros(
        (batch, 1, length, length), dtype=embeds.dtype, device=embeds.device
    ).masked_fill(~keys, torch.finfo(embeds.dtype).min)
    rotary = model.rotary_emb(embeds, positions)
    hidden = embeds
    for layer in model.layers[: model.config.num_hidden_layers]:
        output = layer(
            hidden,
            attention_mask=additive,
            position_ids=positions,
            past_key_values=None,
            use_cache=False,
            cache_position=torch.arange(length, device=input_ids.device),
            position_embeddings=rotary,
        )
        hidden = output[0] if isinstance(output, tuple) else output
    return model.norm(hidden)


def mean_pool(hidden, attention):
    """Average of the real tokens' hidden states (the reviewed ``pool(..., "avg")``)."""
    masked = hidden.masked_fill(~attention[..., None].bool(), 0.0)
    return masked.sum(dim=1) / attention.sum(dim=1)[..., None]


class NemotronLlamaReranker(PairScorer):
    """nvidia/llama-nemotron-rerank-1b-v2 without its remote code (reviewed, pinned, unused).

    ``LlamaModel`` from transformers with every attention module non-causal, the explicit
    bidirectional mask of ``bidirectional_hidden``, mean pooling in the model dtype and the
    ``score`` linear head (one logit; the config temperature must be 1.0), as the reviewed
    ``LlamaBidirectionalForSequenceClassification`` computes it. Score = sigmoid(logit).
    """

    padding = "right"

    def __init__(self, profile, profile_sha256, directory=None, device="cpu"):
        directory = model_directory(profile) if directory is None else Path(directory)
        torch, weights, weights_path = prepare(profile, directory, device)
        self.torch, self.profile, self.device = torch, profile, device
        self.max_tokens = profile["max_pair_tokens"]
        self.max_candidates = profile["max_candidates"]
        self.tokenizer = load_tokenizer(directory, "right")
        self.special_ids = special_token_ids(self.tokenizer)
        self.bos_id = self.tokenizer.bos_token_id
        # The card sets pad = eos when the tokenizer has none; the pinned one has it.
        if (
            self.tokenizer.pad_token_id is None
            or self.bos_id is None
            or self.bos_id not in self.special_ids
            or self.tokenizer.encode("x", add_special_tokens=True)[:1] != [self.bos_id]
        ):
            raise ValueError("reranker_tokenizer_invalid")
        dtype = getattr(torch, profile["dtype"])
        self.model, self.temperature = self.build(
            directory, weights, weights_path, dtype
        )
        check_placement(self.model, torch, dtype, device)
        self.finish(
            profile,
            profile_sha256,
            dict(
                template="question:{q} \\n \\n passage:{p}",
                bos=self.bos_id,
                pooling="avg",
                temperature=self.temperature,
                pair="card_template_no_truncation_right_padding",
                user_turn="split_special_tokens",
                attention_mask="bidirectional_materialized",
            ),
        )

    def build(self, directory, weights, weights_path, dtype):
        import torch
        from transformers import LlamaConfig
        from transformers.initialization import no_init_weights
        from transformers.models.llama.modeling_llama import LlamaModel

        raw = json.loads((Path(directory) / "config.json").read_text())
        if (
            raw.get("model_type") != "llama_bidirec"
            or raw.get("architectures")
            != ["LlamaBidirectionalForSequenceClassification"]
            or raw.get("pooling") != "avg"
            or raw.get("id2label") != {"0": "LABEL_0"}
        ):
            raise ValueError("reranker_model_contract_invalid")
        # The reviewed config class sets ``temperature`` before PretrainedConfig.__init__,
        # which resets it to the generation default 1.0, so the reference always divides by
        # 1.0 (tests/rag_rerank_parity.py). Any other pinned value would be ambiguous.
        temperature = raw.get("temperature", 1.0)
        if temperature != 1.0:
            raise ValueError("reranker_model_contract_invalid")
        temperature = 1.0
        fields = {
            key: value
            for key, value in raw.items()
            if key
            not in ("auto_map", "architectures", "model_type", "pooling", "temperature")
        }
        config = LlamaConfig(**fields)
        config._attn_implementation = "sdpa"
        with no_init_weights():
            model = nemotron_llama_module(config, LlamaModel, torch).to(dtype)
        load_weights(model, weights_path, weights, torch)
        return model.to(self.device).eval(), temperature

    def pair_ids(self, query, document):
        """BOS plus the card template; untrusted text never yields a special token."""
        user = self.encode_untrusted(llama_nemotron_pair_text(query, document))
        return self.checked([self.bos_id] + user, user)

    def single_logits(self, ids, mask):
        """One float32 relevance logit per row."""
        torch = self.torch
        input_ids, attention = self.tensors(ids, mask)
        with torch.inference_mode():
            hidden = bidirectional_hidden(self.model.model, input_ids, attention, torch)
            pooled = mean_pool(hidden, attention)
            logits = self.model.score(pooled) / self.temperature
            return logits[:, 0].float().cpu().tolist()

    def row_scores(self, ids, mask):
        return [sigmoid(value) for value in self.single_logits(ids, mask)]


def nemotron_llama_module(config, model_class, torch):
    """``model`` (non-causal decoder stack) plus ``score``, the reviewed checkpoint layout."""
    module = torch.nn.Module()
    module.model = model_class(config)
    for layer in module.model.layers:
        layer.self_attn.is_causal = False
    module.score = torch.nn.Linear(config.hidden_size, 1, bias=False)
    return module


class NemotronMistral3Reranker(NemotronLlamaReranker):
    """nvidia/Nemotron-3.5-Rerank-1B-BF16 text path without its remote ``model.py``.

    ``Ministral3Model`` (transformers 5.x) built from ``text_config`` with non-causal
    attention and the explicit bidirectional mask; mean pooling in the model dtype, then the
    float32 ``2_Dense`` linear head of the CrossEncoder (``keep_in_fp32_modules``). The BF16
    ``language_model.score.weight`` of the main file must equal that head rounded to BF16.
    """

    language_prefix = "model.language_model."
    skipped_prefixes = ("model.vision_tower.", "model.multi_modal_projector.")
    head_name = "language_model.score.weight"
    dense = "2_Dense/model.safetensors"

    def __init__(self, profile, profile_sha256, directory=None, device="cpu"):
        directory = model_directory(profile) if directory is None else Path(directory)
        torch, weights, weights_path = prepare(profile, directory, device)
        self.torch, self.profile, self.device = torch, profile, device
        self.max_tokens = profile["max_pair_tokens"]
        self.max_candidates = profile["max_candidates"]
        self.tokenizer = load_tokenizer(directory, "right")
        self.special_ids = special_token_ids(self.tokenizer)
        if self.tokenizer.pad_token_id is None:
            raise ValueError("reranker_tokenizer_invalid")
        dtype = getattr(torch, profile["dtype"])
        self.model = self.build(directory, weights, weights_path, dtype)
        check_placement(self.model.model, torch, dtype, device)
        self.temperature = 1.0
        self.finish(
            profile,
            profile_sha256,
            dict(
                template="query: {q}\\n\\npassage: {p} (ZWNJ after [ and <)",
                pooling="avg",
                head="2_Dense float32",
                pair="chat_template_no_bos_no_truncation_right_padding",
                user_turn="split_special_tokens",
                attention_mask="bidirectional_materialized",
            ),
        )

    def build(self, directory, weights, weights_path, dtype):
        import torch
        from transformers import AutoConfig
        from transformers.initialization import no_init_weights
        from transformers.models.ministral3.modeling_ministral3 import Ministral3Model

        config = AutoConfig.from_pretrained(
            directory, local_files_only=True, trust_remote_code=False
        )
        text = config.text_config
        if (
            config.model_type != "mistral3"
            or config.architectures != ["Mistral3ForSequenceClassification"]
            or getattr(config, "pooling", None) != "avg"
            or getattr(text, "is_causal", True) is not False
            or text.model_type != "ministral3"
        ):
            raise ValueError("reranker_model_contract_invalid")
        text._attn_implementation = "sdpa"
        head = self.dense_head(directory, torch)
        with no_init_weights():
            module = torch.nn.Module()
            module.model = Ministral3Model(text).to(dtype)
            for layer in module.model.layers:
                layer.self_attn.is_causal = False
        scratch = {}
        load_weights(
            ScoreCapture(module.model, scratch),
            weights_path,
            weights,
            torch,
            rename=self.rename,
        )
        bf16 = scratch.get(ScoreCapture.KEY)
        if bf16 is None or not torch.equal(bf16, head.to(torch.bfloat16)):
            raise ValueError("reranker_model_contract_invalid")
        module.score = torch.nn.Linear(text.hidden_size, 1, bias=False).float()
        with torch.no_grad():
            module.score.weight.copy_(head)
        return module.to(self.device).eval()

    def rename(self, name):
        if name.startswith(self.language_prefix):
            return name[len(self.language_prefix) :]
        if name == self.head_name:
            return ScoreCapture.KEY
        if name.startswith(self.skipped_prefixes):
            return None
        raise ValueError("reranker_weights_invalid")

    def dense_head(self, directory, torch):
        """The float32 [1, hidden] CrossEncoder head from the pinned 2_Dense file."""
        import numpy as np

        artifact = next(
            a for a in self.profile["artifacts"] if a["local"] == self.dense
        )
        raw = (Path(directory) / self.dense).read_bytes()
        if (
            len(raw) != artifact["bytes"]
            or hashlib.sha256(raw).hexdigest() != artifact["sha256"]
        ):
            raise ValueError("reranker_artifact_mismatch")
        size = int.from_bytes(raw[:8], "little")
        if not 2 <= size <= MAX_HEADER_BYTES or 8 + size > len(raw):
            raise ValueError("reranker_weights_invalid")
        entries = safetensors_layout(json.loads(raw[8 : 8 + size]), len(raw) - 8 - size)
        if len(entries) != 1 or entries[0][:3] != ("linear.weight", "F32", (1, 2048)):
            raise ValueError("reranker_weights_invalid")
        values = np.frombuffer(raw[8 + size :], dtype="<f4").reshape(1, 2048).copy()
        return torch.from_numpy(values)

    def pair_ids(self, query, document):
        """The template text, no BOS/EOS; untrusted text never yields a special token."""
        user = self.encode_untrusted(nemotron_mistral3_pair_text(query, document))
        return self.checked(list(user), user)

    def single_logits(self, ids, mask):
        torch = self.torch
        input_ids, attention = self.tensors(ids, mask)
        with torch.inference_mode():
            hidden = bidirectional_hidden(self.model.model, input_ids, attention, torch)
            pooled = mean_pool(hidden, attention)
            logits = self.model.score(pooled.float())
            return logits[:, 0].float().cpu().tolist()


class ScoreCapture:
    """A state-dict view of ``model`` plus one scratch BF16 tensor for the checked head."""

    KEY = "__score_head__"

    def __init__(self, model, scratch):
        self.model, self.scratch = model, scratch

    def state_dict(self):
        import torch

        state = dict(self.model.state_dict())
        self.scratch[ScoreCapture.KEY] = state[ScoreCapture.KEY] = torch.empty(
            (1, self.model.config.hidden_size), dtype=torch.bfloat16
        )
        return state


KINDS = {
    "qwen3_yes_no": Qwen3YesNoReranker,
    "qwen3_vl_yes_no": Qwen3VLYesNoReranker,
    "nemotron_rerank": NemotronLlamaReranker,
    "nemotron_mistral3_rerank": NemotronMistral3Reranker,
}


def create_reranker(profile, profile_sha256, directory=None, device="cpu"):
    """Load the profile's model kind; a reserved kind fails closed until it is implemented."""
    factory = KINDS.get(profile.get("kind"))
    if factory is None:
        raise ValueError("reranker_kind_unavailable")
    if device not in profile_devices(profile):
        raise ValueError("reranker_device_unavailable")
    return factory(profile, profile_sha256, directory, device)
