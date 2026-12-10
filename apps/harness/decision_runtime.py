"""In-app runtime of the local decision layer (ADR-211 §10): load in the background, decide fast.

Created by the app lifespan only when ASSISTANT_DECISION_LAYER=1. ``start()`` loads the
configuration, the exemplar bank (SHA-checked), the pinned e5 encoder and the bank vectors in
one background thread; until then the state is ``loading`` and every turn takes the regex
path. Each decision runs on the runtime's own one-thread executor under DECISION_SECONDS, so
CPU inference never blocks the event loop; a timeout, an error, or a previous decision still
running gives None (fail open to the regex-only inputs). Nothing here logs a text.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from src.application.services import decision_layer
from src.application.services.decision_layer import (
    DecisionConfig,
    DecisionConfigError,
    DecisionInput,
)

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
DECISION_CONFIG = ROOT / "configs/decision/decision.json"
DEFAULT_MODEL = "e5-small-int8"
ENCODE_BATCH = 16
MEMINFO = Path("/proc/meminfo")


def mem_available() -> int:
    """MemAvailable in bytes from /proc/meminfo; 0 when it cannot be read."""
    try:
        for line in MEMINFO.read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return 0
    return 0


def default_encoder(config: DecisionConfig):
    """The pinned e5 encoder of the configuration (lazy import: flag off imports nothing)."""
    from src.infrastructure.e5_decision_encoder import E5DecisionEncoder

    return E5DecisionEncoder.from_candidates(
        config.model_id, threads=config.threads, max_tokens=config.max_tokens
    )


class DecisionRuntime:
    """State ``off|loading|ready|unavailable`` and bounded per-turn decisions."""

    def __init__(
        self,
        *,
        config_path: Path = DECISION_CONFIG,
        encoder_factory: Callable | None = None,
        memory_available: Callable[[], int] | None = None,
        root: Path = ROOT,
        decision_seconds: float = decision_layer.DECISION_SECONDS,
    ) -> None:
        self.config_path = Path(config_path)
        self.root = Path(root)
        self.encoder_factory = encoder_factory or default_encoder
        self.memory_available = memory_available or mem_available
        self.decision_seconds = float(decision_seconds)
        self.state = "off"
        self.reason: str | None = None
        self.config: DecisionConfig | None = None
        self.bank = None
        self.encoder = None
        self.warm_seconds: float | None = None
        self._group_vectors = None
        self._group_labels: tuple = ()
        self._file_vectors = None
        self._file_labels: tuple = ()
        self._cards: OrderedDict[str, np.ndarray] = OrderedDict()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._running = None
        self._closed = False

    # -- lifecycle ---------------------------------------------------------------------

    def start(self) -> None:
        """Idempotent; loads in one background thread: memory floor, config, bank (sha),
        encoder, bank vectors (batches of 16), then state = "ready"."""
        with self._lock:
            if self._thread is not None or self._closed:
                return
            self.state, self.reason = "loading", None
            self._thread = threading.Thread(
                target=self._load, name="decision-runtime-load", daemon=True
            )
            self._thread.start()

    def _fail(self, code: str) -> None:
        self.state = "unavailable"
        self.reason = (
            code if code in decision_layer.UNAVAILABLE_REASONS else "load_failed"
        )
        LOGGER.warning("decision_runtime_unavailable reason=%s", self.reason)

    def _load(self) -> None:
        started = time.monotonic()
        try:
            if self.memory_available() < decision_layer.MEMORY_FLOOR_BYTES:
                return self._fail("memory_low")
            try:
                config = decision_layer.load_config(self.config_path.read_bytes())
                bank_path = (self.root / config.bank_path).resolve()
                if self.root.resolve() not in bank_path.parents:
                    raise DecisionConfigError("config_invalid")
                bank = decision_layer.load_bank(bank_path.read_bytes())
            except OSError:
                return self._fail("config_invalid")
            except DecisionConfigError as error:
                return self._fail(error.code)
            if bank.sha256 != config.bank_sha256:
                return self._fail("bank_sha_mismatch")
            try:
                encoder = self.encoder_factory(config)
            except ImportError:
                return self._fail("import_failed")
            except Exception as error:
                code = getattr(error, "code", None)
                return self._fail(
                    code
                    if code in {"artifact_mismatch", "import_failed"}
                    else "load_failed"
                )
            texts = [item.text for item in bank.items]
            vectors = np.concatenate(
                [
                    np.asarray(
                        encoder.encode_queries(texts[i : i + ENCODE_BATCH]),
                        dtype=np.float32,
                    )
                    for i in range(0, len(texts), ENCODE_BATCH)
                ]
            )
            if vectors.shape[0] != len(texts) or not np.isfinite(vectors).all():
                return self._fail("load_failed")
            source = [i for i, item in enumerate(bank.items) if item.source]
            # Import the registry here, off the event loop: a first import inside a decision
            # (about 0.4 s on a loaded host) would exceed DECISION_SECONDS on its own.
            _create_tools()
            if self._closed:
                return None
            self.config, self.bank, self.encoder = config, bank, encoder
            self._group_vectors = vectors
            self._group_labels = tuple(item.group for item in bank.items)
            self._file_vectors = vectors[source]
            self._file_labels = tuple(bank.items[i].file for i in source)
            self._executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="decision-runtime"
            )
            self.warm_seconds = round(time.monotonic() - started, 3)
            self.state, self.reason = "ready", None
            LOGGER.info(
                "decision_runtime_ready model=%s items=%d seconds=%.3f",
                config.model_id,
                len(bank.items),
                self.warm_seconds,
            )
        except Exception:
            self._fail("load_failed")
        return None

    async def wait_ready(self, timeout: float) -> bool:
        """Wait until loading ends; True when ready (runner and tests only)."""
        deadline = time.monotonic() + float(timeout)
        while self.state == "loading" and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        return self.state == "ready"

    def close(self) -> None:
        """Stop accepting decisions; a running encode finishes in its own thread."""
        self._closed = True
        executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def status(self) -> dict:
        """The /status.decision_layer record: finite values only."""
        config = self.config
        return {
            "enabled": True,
            "state": self.state,
            "reason": self.reason,
            "model": config.model_id if config is not None else DEFAULT_MODEL,
            "bank": self.bank.sha256[:12] if self.bank is not None else None,
        }

    # -- decisions -----------------------------------------------------------------------

    def _card_vectors(self, cards) -> np.ndarray | None:
        """Unit vectors of the turn's skill cards, cached by SHA-256 (LRU, SKILL_CARD_CACHE)."""
        if not cards:
            return None
        rows, missing = [], []
        keys = []
        for name, description in cards:
            key = hashlib.sha256(f"{name}\n{description}".encode("utf-8")).hexdigest()
            keys.append(key)
            if key not in self._cards:
                missing.append((key, decision_layer.card_text(name, description)))
        if missing:
            encoded = self.encoder.encode_passages([text for _, text in missing])
            for (key, _), vector in zip(missing, encoded):
                self._cards[key] = np.asarray(vector, dtype=np.float32)
        for key in keys:
            self._cards.move_to_end(key)
            rows.append(self._cards[key])
        while len(self._cards) > decision_layer.SKILL_CARD_CACHE:
            self._cards.popitem(last=False)
        return np.stack(rows)

    def decide_sync(self, inp: DecisionInput):
        """The kNN decision of one turn (no router); runs on the runtime's own thread."""
        config = self.config
        if inp.regex.short_reply:
            return decision_layer.decide(
                inp,
                group=None,
                file=None,
                skill=None,
                bank_sha256=self.bank.sha256,
                create_tools=_create_tools(),
            )
        query = self.encoder.encode_queries([inp.text])[0]
        cards = decision_layer.skill_cards_in(inp)
        group, file, skill = decision_layer.run_heads(
            query,
            inp,
            group_vectors=self._group_vectors,
            group_labels=self._group_labels,
            file_vectors=self._file_vectors,
            file_labels=self._file_labels,
            card_vectors=self._card_vectors(cards),
            card_names=tuple(name for name, _ in cards),
            thresholds=config.thresholds,
        )
        return decision_layer.decide(
            inp,
            group=group,
            file=file,
            skill=skill,
            bank_sha256=self.bank.sha256,
            create_tools=_create_tools(),
        )

    async def decide(self, inp: DecisionInput):
        """kNN decision (no router) and its seconds; None unless ready, on timeout
        (DECISION_SECONDS) or on any error. Runs on the runtime's own one-thread executor."""
        started = time.monotonic()
        executor = self._executor
        if self.state != "ready" or executor is None or self._closed:
            return None, 0.0
        if not isinstance(inp, DecisionInput) or not inp.text.strip():
            return None, 0.0
        running = self._running
        if running is not None and not running.done():
            # A previous encode still holds the thread: never queue behind it.
            LOGGER.warning("decision_runtime_busy")
            return None, round(time.monotonic() - started, 4)
        try:
            # The thread's own future: done() follows the worker, not an event loop.
            running = executor.submit(self.decide_sync, inp)
        except RuntimeError:
            return None, 0.0
        self._running = running
        future = asyncio.wrap_future(running)
        try:
            async with asyncio.timeout(self.decision_seconds):
                decision = await asyncio.shield(future)
        except asyncio.CancelledError:
            future.add_done_callback(_retrieve)
            raise
        except TimeoutError:
            future.add_done_callback(_retrieve)
            LOGGER.warning("decision_runtime_timeout")
            return None, round(time.monotonic() - started, 4)
        except Exception as error:
            LOGGER.warning("decision_runtime_error error=%s", type(error).__name__)
            return None, round(time.monotonic() - started, 4)
        return decision, round(time.monotonic() - started, 4)


def _retrieve(future) -> None:
    """Consume the outcome of an abandoned decision so no exception goes unobserved."""
    if not future.cancelled():
        future.exception()


def _create_tools():
    from src.application.services.tool_registry import CREATE_TOOLS

    return CREATE_TOOLS


def decision_runtime(app) -> DecisionRuntime | None:
    """The app's runtime (app.state.decision_runtime), None when the flag is off."""
    state = getattr(app, "state", None)
    runtime = getattr(state, "decision_runtime", None) if state is not None else None
    return runtime if isinstance(runtime, DecisionRuntime) else None


def off_status() -> dict:
    """The /status.decision_layer record with the flag off."""
    return {
        "enabled": False,
        "state": "off",
        "reason": None,
        "model": DEFAULT_MODEL,
        "bank": None,
    }
