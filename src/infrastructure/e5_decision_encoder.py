"""CPU ONNX Runtime adapter of the decision layer's encoder (ADR-211 §8, multilingual E5).

Loads one pinned E5 int8 profile of ``configs/embedding-candidates.json`` after checking the
size and SHA-256 of every artifact, on the CPU execution provider only, with a small fixed
thread budget. Texts are tokenised and run one at a time without padding, cut to MAX_DECISION_TOKENS
content tokens (head + tail), mean-pooled over the attention mask and L2-normalised. Nothing here
logs a text. A text over MAX_TEXT_BYTES is cut to its first and last bytes before tokenising
(ADR-211 §8.3), never refused.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import numpy as np

from src.application.services.decision_layer import (
    HEAD_TOKENS,
    MAX_DECISION_TOKENS,
    TAIL_TOKENS,
    truncate_ids,
)

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
PROFILES = ROOT / "configs/embedding-candidates.json"
MODEL_CACHE = ROOT / "models/embedding"
MAX_TEXT_BYTES = 32768
QUERY_PREFIX = "query:"
PASSAGE_PREFIX = "passage:"
ENCODER_CODES = frozenset(
    {"artifact_mismatch", "import_failed", "load_failed", "input_invalid"}
)


class DecisionEncoderError(RuntimeError):
    """A finite encoder failure: artifact_mismatch, import_failed, load_failed, input_invalid."""

    def __init__(self, code: str):
        self.code = code if code in ENCODER_CODES else "load_failed"
        super().__init__(self.code)


def digest_file(path: Path) -> str:
    """SHA-256 of a large file, read in 1 MiB chunks."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for data in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(data)
    return digest.hexdigest()


def verify_artifacts(profile: Mapping, model_root: Path) -> dict[str, Path]:
    """Return local -> path of every pinned artifact; refuse absent or changed bytes."""
    found = {}
    try:
        for artifact in profile["artifacts"]:
            path = Path(model_root) / profile["id"] / artifact["local"]
            if (
                not path.is_file()
                or path.stat().st_size != int(artifact["bytes"])
                or digest_file(path) != artifact["sha256"]
            ):
                raise DecisionEncoderError("artifact_mismatch")
            found[artifact["local"]] = path
    except (KeyError, TypeError, ValueError, OSError):
        raise DecisionEncoderError("artifact_mismatch") from None
    if {"model.onnx", "tokenizer.json"} - set(found):
        raise DecisionEncoderError("artifact_mismatch")
    return found


def _package_version(name: str) -> str:
    try:
        return version(name)
    except PackageNotFoundError:
        return "absent"


def bounded_parts(text: str, limit: int = MAX_TEXT_BYTES) -> tuple[str, str | None]:
    """``(text, None)`` within ``limit`` UTF-8 bytes, else its first and last limit / 2
    bytes as two strings (a character cut at either edge is dropped)."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text, None
    half = limit // 2
    return (
        data[:half].decode("utf-8", "ignore"),
        data[len(data) - half :].decode("utf-8", "ignore"),
    )


def mean_normalize(hidden, mask, dimension: int) -> np.ndarray:
    """Pool only attended tokens and reject invalid vectors before unit normalisation."""
    if (
        hidden.ndim != 3
        or hidden.shape[:2] != mask.shape
        or hidden.shape[2] != dimension
        or not np.isfinite(hidden).all()
        or np.any(mask.sum(axis=1) <= 0)
    ):
        raise DecisionEncoderError("load_failed")
    pooled = (hidden * mask[..., None]).sum(axis=1) / mask.sum(axis=1)[:, None]
    norms = np.linalg.norm(pooled, axis=1, keepdims=True)
    if not np.isfinite(norms).all() or np.any(norms < 1e-12):
        raise DecisionEncoderError("load_failed")
    return (pooled / norms).astype(np.float32)


class E5DecisionEncoder:
    """Implements ports.decision_encoder.DecisionEncoder over one verified CPU session."""

    def __init__(
        self,
        profile: Mapping,
        *,
        model_root: Path = MODEL_CACHE,
        threads: int = 2,
        max_tokens: int = MAX_DECISION_TOKENS,
    ) -> None:
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError:
            raise DecisionEncoderError("import_failed") from None
        paths = verify_artifacts(profile, model_root)
        try:
            self.tokenizer = Tokenizer.from_file(str(paths["tokenizer.json"]))
            self.tokenizer.no_truncation()
            self.tokenizer.no_padding()
            options = ort.SessionOptions()
            options.intra_op_num_threads = int(threads)
            options.inter_op_num_threads = 1
            options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            self.session = ort.InferenceSession(
                str(paths["model.onnx"]), options, providers=["CPUExecutionProvider"]
            )
            providers = self.session.get_providers()
            self.input_names = tuple(item.name for item in self.session.get_inputs())
            bos = self.tokenizer.token_to_id("<s>")
            eos = self.tokenizer.token_to_id("</s>")
            pad = self.tokenizer.token_to_id("<pad>")
        except DecisionEncoderError:
            raise
        except Exception:
            raise DecisionEncoderError("load_failed") from None
        if providers != ["CPUExecutionProvider"] or None in (bos, eos, pad):
            raise DecisionEncoderError("load_failed")
        self.bos, self.eos, self.pad = int(bos), int(eos), int(pad)
        self.profile = dict(profile)
        self.model_id = str(profile["id"])
        self.dimension = int(profile["dimension"])
        self.max_tokens = int(max_tokens)
        self.threads = int(threads)
        self.prefix_ids = {
            QUERY_PREFIX: self._content_ids(QUERY_PREFIX),
            PASSAGE_PREFIX: self._content_ids(PASSAGE_PREFIX),
        }
        contract = dict(
            profile=self.profile,
            max_tokens=self.max_tokens,
            head_tokens=HEAD_TOKENS,
            tail_tokens=TAIL_TOKENS,
            prefixes=[QUERY_PREFIX, PASSAGE_PREFIX],
            pooling="attention_mask_mean",
            normalization="l2",
            max_text_bytes=MAX_TEXT_BYTES,
            # v3: a text over MAX_TEXT_BYTES is cut to head and tail bytes, not refused;
            # vectors of shorter texts are byte-identical to v2.
            version="e5-decision-v3-bounded",
            runtime={
                name: _package_version(name)
                for name in ("onnxruntime", "tokenizers", "numpy")
            },
        )
        self.fingerprint = hashlib.sha256(
            json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        LOGGER.info("decision_encoder_loaded model=%s", self.model_id)

    @classmethod
    def from_candidates(
        cls,
        model_id: str = "e5-small-int8",
        *,
        root: Path = ROOT,
        threads: int = 2,
        max_tokens: int = MAX_DECISION_TOKENS,
        model_root: Path | None = None,
    ) -> "E5DecisionEncoder":
        """Load a pinned profile by id from configs/embedding-candidates.json."""
        try:
            candidates = json.loads(
                (Path(root) / "configs/embedding-candidates.json").read_text(
                    encoding="utf-8"
                )
            )["candidates"]
            profile = next(item for item in candidates if item["id"] == model_id)
        except (OSError, ValueError, KeyError, StopIteration):
            raise DecisionEncoderError("artifact_mismatch") from None
        return cls(
            profile,
            model_root=Path(model_root)
            if model_root is not None
            else Path(root) / "models/embedding",
            threads=threads,
            max_tokens=max_tokens,
        )

    def _content_ids(self, text: str) -> list[int]:
        return list(self.tokenizer.encode(text, add_special_tokens=False).ids)

    def token_ids(self, text: str, prefix: str) -> list[int]:
        """<s> prefix content </s>, the content cut to max_tokens (head and tail).

        A text over MAX_TEXT_BYTES is not refused (ADR-211 §8.3): its first and last
        MAX_TEXT_BYTES / 2 bytes are tokenised apart and the head ids are taken from the
        first part, the tail ids from the last, so the tokenizer never sees more than
        MAX_TEXT_BYTES and a long paste still keeps its opening and its request at the end.
        """
        if not isinstance(text, str) or not text.strip():
            raise DecisionEncoderError("input_invalid")
        head, tail = bounded_parts(text)
        if tail is None:
            content = truncate_ids(self._content_ids(text), self.max_tokens)
        else:
            first = self.max_tokens * HEAD_TOKENS // (HEAD_TOKENS + TAIL_TOKENS)
            last = self.max_tokens - first
            tail_ids = self._content_ids(tail)
            content = self._content_ids(head)[:first] + (
                tail_ids[len(tail_ids) - last :] if last else []
            )
        return [self.bos, *self.prefix_ids[prefix], *content, self.eos]

    def _encode(self, texts: Sequence[str], prefix: str) -> np.ndarray:
        # One text per session run, never padded: the int8 model quantizes activations
        # per tensor, so a padded batch moves every vector of the batch (cosine about
        # 0.995 to the unpadded one). Unpadded runs make a vector depend on its text only,
        # so bank, calibration and turn vectors agree exactly.
        if isinstance(texts, str) or not len(texts):
            raise DecisionEncoderError("input_invalid")
        encoded = [self.token_ids(text, prefix) for text in texts]
        outputs = []
        for item in encoded:
            ids = np.asarray([item], dtype=np.int64)
            mask = np.ones_like(ids)
            available = dict(
                input_ids=ids, attention_mask=mask, token_type_ids=np.zeros_like(ids)
            )
            try:
                feeds = {name: available[name] for name in self.input_names}
                hidden = self.session.run(None, feeds)[0]
            except Exception:
                raise DecisionEncoderError("load_failed") from None
            outputs.append(mean_normalize(np.asarray(hidden), mask, self.dimension))
        return np.concatenate(outputs)

    def encode_queries(self, texts: Sequence[str]) -> np.ndarray:
        """Unit float32 vectors of the user messages ("query: " prefix)."""
        return self._encode(texts, QUERY_PREFIX)

    def encode_passages(self, texts: Sequence[str]) -> np.ndarray:
        """Unit float32 vectors of skill cards ("passage: " prefix)."""
        return self._encode(texts, PASSAGE_PREFIX)
