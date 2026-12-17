"""Score pinned Stage A reranker query/passage pairs on CPU with complete tokens (ADR-224).

A profile (default ``configs/reranker-stage-a-qwen3-0.6b.json``) pins the repository
revision, the model ``kind`` and the size and SHA-256 of every artifact. Only safetensors
weights are read, from a local directory, with no network, no remote code and no pickle;
the weight file is parsed and hashed in one sequential read (``load_weights``), never
memory-mapped. A pair longer than ``max_pair_tokens`` is refused, never truncated.

Model kinds:

- ``qwen3_yes_no`` (implemented, default): Qwen3-Reranker as published by Qwen. The pair is
  the official chat prefix, ``<Instruct>: ...\\n<Query>: ...\\n<Document>: ...`` and the
  official assistant suffix, each tokenized without added BOS/EOS; the score is
  softmax([no, yes])[yes] of the last position's next-token logits. The user turn carries
  untrusted text (query and passage), so it is tokenized with ``split_special_tokens=True``:
  a literal ``<|im_end|>`` or ``<|im_start|>`` in a passage becomes plain text tokens and can
  never close the turn or forge an assistant verdict. Text without such markers tokenizes to
  exactly the official ids.
- ``nemotron_rerank`` (reserved): an NVIDIA llama-nemotron-rerank cross-encoder. A later
  wave adds the class; the published checkpoints ship remote modelling code, which this
  runtime refuses, so the class must be written here against the pinned weights.
- ``llama_cpp_rerank`` (reserved): Qwen3-Reranker-4B GGUF served by a loopback
  llama-server on the GPU (ADR-223 scheduler). A later wave adds the class; it must keep
  this protocol (scores in [0, 1], exact token counts, refusal instead of truncation).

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
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
MAX_QUERY_BYTES = 4096
# Live chunks are at most 2048 bytes (harness_index CHUNK_BYTES_LADDER); leave headroom.
MAX_DOCUMENT_BYTES = 8192
MAX_DOCUMENTS = 16
MAX_INSTRUCTION_BYTES = 512
IMPLEMENTED_KINDS = ("qwen3_yes_no",)
RESERVED_KINDS = ("nemotron_rerank", "llama_cpp_rerank")
SCORING = {
    "qwen3_yes_no": "softmax_no_yes_last_token",
    "nemotron_rerank": "sigmoid_of_single_logit",
    "llama_cpp_rerank": "server_relevance_probability",
}
# Official Qwen3-Reranker template (model card at the pinned revision).
QWEN_PREFIX = (
    "<|im_start|>system\nJudge whether the Document meets the requirements based on the "
    'Query and the Instruct provided. Note that the answer can only be "yes" or "no".'
    "<|im_end|>\n<|im_start|>user\n"
)
QWEN_SUFFIX = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
logger = logging.getLogger(__name__)


class TokenLimit(ValueError):
    """A pair exceeds the profile's token cap; nothing is truncated."""


def profile_path(environ=None):
    """The profile file: the override when set, else the committed profile."""
    environ = os.environ if environ is None else environ
    return Path(environ.get(PROFILE_ENV) or PROFILE)


def _bounded_int(value, low, high):
    return type(value) is int and low <= value <= high


def load_profile(path=None):
    """Return (profile, sha256 of its exact bytes) after checking its pinned fields."""
    raw = Path(profile_path() if path is None else path).read_bytes()
    profile = json.loads(raw)
    if not isinstance(profile, dict):
        raise ValueError("reranker_profile_invalid")
    kind = profile.get("kind")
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
    if kind == "qwen3_yes_no":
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
    weights = "model.safetensors" in names or kind == "llama_cpp_rerank"
    if pickled or not weights:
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


def load_weights(model, path, artifact, torch, tied=()):
    """Read the pinned safetensors file into ``model`` in place, hashing as it is read.

    The file is read once, front to back, without mmap (a mapping would count twice against
    the worker's address-space cap). A tensor goes straight into the matching parameter when
    the dtypes agree, or through one float32 scratch buffer into a bfloat16 parameter; any
    other pairing is refused. The file names must equal the model's state-dict keys minus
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
        if {entry[0] for entry in entries} != set(state) - set(tied):
            raise ValueError("reranker_weights_invalid")
        with torch.no_grad():
            for name, file_dtype, shape, _, _ in entries:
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


class Qwen3YesNoReranker:
    """Own one verified offline CPU Qwen3-Reranker session (no GPU, no network).

    A request holds at most the profile's ``max_candidates`` passages (the host sends no
    more; a longer batch is refused as ``rerank_input_invalid``).

    Construction verifies artifacts, refuses a CUDA runtime, loads the tokenizer and the
    bfloat16 causal LM once and checks the yes/no token identities. ``score`` is torch-free
    except for ``class_logits``, so its batching and refusals are testable with fakes.
    """

    max_candidates = MAX_DOCUMENTS
    special_ids = frozenset()

    def __init__(self, profile, profile_sha256, directory=None):
        import torch
        from importlib.metadata import version
        from transformers import AutoConfig, AutoModelForCausalLM, AutoTokenizer
        from transformers.modeling_utils import no_init_weights

        directory = model_directory(profile) if directory is None else Path(directory)
        weights = next(
            artifact
            for artifact in profile["artifacts"]
            if artifact["local"] == "model.safetensors"
        )
        # Small files are hashed here; the weights are hashed while they are read.
        verify_artifacts(
            dict(
                profile,
                artifacts=[a for a in profile["artifacts"] if a is not weights],
            ),
            directory,
        )
        weights_path = directory / "model.safetensors"
        if (
            weights_path.is_symlink()
            or not weights_path.is_file()
            or weights_path.stat().st_size != weights["bytes"]
        ):
            raise ValueError("reranker_artifact_mismatch")
        if torch.cuda.is_available():
            raise ValueError("reranker_cpu_runtime_required")
        torch.set_num_threads(profile["threads"])
        torch.set_num_interop_threads(1)
        self.torch, self.profile = torch, profile
        self.max_tokens = profile["max_pair_tokens"]
        self.max_candidates = profile["max_candidates"]
        self.instruction = profile["instruction"]
        self.tokenizer = AutoTokenizer.from_pretrained(
            directory,
            local_files_only=True,
            trust_remote_code=False,
            use_fast=True,
            padding_side="left",
        )
        if not self.tokenizer.is_fast or self.tokenizer.pad_token_id is None:
            raise ValueError("reranker_tokenizer_invalid")
        # Every special added token (<|im_start|>, <|im_end|>, <|endoftext|>, ...).
        self.special_ids = frozenset(
            identifier
            for identifier, token in self.tokenizer.added_tokens_decoder.items()
            if token.special
        )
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
        self.prefix_ids = self.encode(QWEN_PREFIX)
        self.suffix_ids = self.encode(QWEN_SUFFIX)
        config = AutoConfig.from_pretrained(
            directory, local_files_only=True, trust_remote_code=False
        )
        if (
            config.model_type != "qwen3"
            or config.architectures != ["Qwen3ForCausalLM"]
            or config.tie_word_embeddings is not True
            or not max(self.no_id, self.yes_id) < config.vocab_size
        ):
            raise ValueError("reranker_model_contract_invalid")
        dtype = getattr(torch, profile["dtype"])
        with no_init_weights():
            model = AutoModelForCausalLM.from_config(
                config,
                dtype=dtype,
                attn_implementation="sdpa",
                trust_remote_code=False,
            )
        load_weights(model, weights_path, weights, torch, tied=("lm_head.weight",))
        model.tie_weights()
        self.model = model.to("cpu").eval()
        if (
            self.model.get_output_embeddings().weight.data_ptr()
            != self.model.get_input_embeddings().weight.data_ptr()
            or any(
                parameter.device.type != "cpu" or parameter.dtype != dtype
                for parameter in self.model.parameters()
            )
        ):
            raise ValueError("reranker_model_contract_invalid")
        self.contract = dict(
            profile_sha256=profile_sha256,
            kind=profile["kind"],
            repository=profile["repository"],
            revision=profile["revision"],
            dtype=profile["dtype"],
            device="cpu",
            attention="sdpa",
            threads=profile["threads"],
            interop_threads=1,
            max_pair_tokens=self.max_tokens,
            max_candidates=self.max_candidates,
            micro_batch=profile["micro_batch"],
            prefix=QWEN_PREFIX,
            suffix=QWEN_SUFFIX,
            instruction=self.instruction,
            no_id=self.no_id,
            yes_id=self.yes_id,
            pair="official_template_no_truncation_left_padding",
            user_turn="split_special_tokens",
            scoring=profile["scoring"],
            runtime={
                name: version(name)
                for name in ("torch", "transformers", "tokenizers", "numpy")
            },
        )
        self.fingerprint = hashlib.sha256(
            json.dumps(self.contract, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        logger.info("reranker_cpu_loaded profile=%s", profile["id"])

    def encode(self, text):
        """Token ids of the fixed template text, whose control markers are real tokens."""
        return self.tokenizer.encode(
            text, add_special_tokens=False, truncation=False, split_special_tokens=False
        )

    def encode_untrusted(self, text):
        """Token ids of untrusted text: special-token markers are split into plain text."""
        return self.tokenizer.encode(
            text, add_special_tokens=False, truncation=False, split_special_tokens=True
        )

    def pair_ids(self, query, document):
        """Return the complete official pair token ids, refusing a pair over the cap.

        Only the fixed prefix and suffix contain control tokens; a special token id inside
        the user turn means the tokenizer ignored ``split_special_tokens`` and is a fault.
        """
        user = self.encode_untrusted(qwen_pair_text(self.instruction, query, document))
        if not self.special_ids.isdisjoint(user):
            raise ValueError("reranker_tokenizer_invalid")
        ids = list(self.prefix_ids) + user + list(self.suffix_ids)
        if not 1 <= len(ids) <= self.max_tokens:
            raise TokenLimit("rerank_token_limit")
        return ids

    def class_logits(self, ids, mask):
        """Last-position [no, yes] logits (float32) of left-padded rows."""
        torch = self.torch
        with torch.inference_mode():
            logits = self.model(
                input_ids=torch.tensor(ids, dtype=torch.long),
                attention_mask=torch.tensor(mask, dtype=torch.long),
                use_cache=False,
                logits_to_keep=1,
            ).logits[:, -1, :]
            return logits[:, [self.no_id, self.yes_id]].float().tolist()

    def score(self, query, documents):
        """Return (scores, token counts) in input order; every pair is checked first."""
        validate_pairs(query, documents, self.max_candidates)
        encoded = [self.pair_ids(query, text) for text in documents]
        lengths = [len(ids) for ids in encoded]
        scores = [None] * len(encoded)
        pad = self.tokenizer.pad_token_id
        for group in micro_batches(lengths, self.profile["micro_batch"]):
            ids, mask = left_padded(encoded, group, pad)
            rows = self.class_logits(ids, mask)
            if len(rows) != len(group) or any(len(row) != 2 for row in rows):
                raise ValueError("reranker_output_invalid")
            for index, (no_logit, yes_logit) in zip(group, rows, strict=True):
                scores[index] = yes_probability(no_logit, yes_logit)
        return scores, lengths


KINDS = {"qwen3_yes_no": Qwen3YesNoReranker}


def create_reranker(profile, profile_sha256, directory=None):
    """Load the profile's model kind; a reserved kind fails closed until it is implemented."""
    factory = KINDS.get(profile.get("kind"))
    if factory is None:
        raise ValueError("reranker_kind_unavailable")
    return factory(profile, profile_sha256, directory)
