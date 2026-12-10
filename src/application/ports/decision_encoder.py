"""Port of the local decision layer's sentence encoder (ADR-211 §3, §8)."""

from typing import Protocol, Sequence

import numpy as np


class DecisionEncoder(Protocol):
    """Encode short texts into L2-normalised float32 vectors on CPU (ADR-211 §8)."""

    # e.g. "e5-small-int8"
    model_id: str
    # sha256 hex of profile + runtime + preprocessing
    fingerprint: str
    # 384 for e5-small
    dimension: int

    def encode_queries(self, texts: Sequence[str]) -> np.ndarray:
        """Return shape (len(texts), dimension), float32, unit norm; prefix "query: "."""
        ...

    def encode_passages(self, texts: Sequence[str]) -> np.ndarray:
        """Same as encode_queries with the prefix "passage: " (skill cards only)."""
        ...
