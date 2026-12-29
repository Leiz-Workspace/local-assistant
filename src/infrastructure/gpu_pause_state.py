"""Read the guard's CORE pause state so the app fails fast while llama is paused (ADR-228).

``stacks/bin/aevra-stack llama-pause`` writes ``$XDG_RUNTIME_DIR/aevra-gpu-state.json`` before it
stops the llama container and ``llama-resume`` removes it once llama is healthy again. The app
reads it only while a feature that needs the whole card is switched on (``SWITCHES``); a file it
cannot trust reads as paused, so a broken record never sends chat to a stopped CORE.
"""

import json
import logging
import math
import os
import stat
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from src.application.services import switches

LOGGER = logging.getLogger(__name__)
# The features whose jobs pause CORE to use the whole card. The guard applies the same rule.
SWITCHES = (
    "ASSISTANT_VIDEO_GENERATION_ENABLED",
    "ASSISTANT_MUSIC_GENERATION_ENABLED",
)
# Must equal scripts/aevra_stack.py GPU_STATE_NAME and GPU_STATE_MAX_BYTES; a test pins them.
STATE_NAME = "aevra-gpu-state.json"
MAX_BYTES = 4096
STATES = frozenset({"pausing", "paused", "resuming", "failed"})
STACKS = frozenset({"core", "unrestricted"})
MAX_RETRY_SECONDS = 2700
UNKNOWN_RETRY_SECONDS = 30


def unique_object(pairs):
    """Build a JSON object, refusing a duplicated key instead of keeping the last one."""
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate_key")
        value[key] = item
    return value


def exclusive_jobs_enabled(environ=None):
    """Exclusive GPU jobs are on when video or music is on, each only for exactly "1"."""
    return any(switches.enabled(name, environ) for name in SWITCHES)


@dataclass(frozen=True)
class HostPause:
    """One pause record reduced to what the app needs: no job inputs, labels only."""

    state: str
    job: str | None
    retry_after: int | None


def retry_seconds(record, now):
    """Whole seconds until the record's expected_end, bounded; the default when unknown or past."""
    try:
        end = datetime.fromisoformat(str(record.get("expected_end")))
    except ValueError:
        return UNKNOWN_RETRY_SECONDS
    if end.tzinfo is None:
        return UNKNOWN_RETRY_SECONDS
    remaining = end.timestamp() - now
    if remaining <= 0:
        return UNKNOWN_RETRY_SECONDS
    return min(MAX_RETRY_SECONDS, max(1, math.ceil(remaining)))


class HostPauseState:
    """Callable probe: None while CORE serves, a HostPause while the guard reports it paused."""

    def __init__(self, path, stack, *, clock=time.time):
        self.path, self.stack, self.clock = Path(path), stack, clock
        self.last = "absent"

    @classmethod
    def from_environ(cls, stack, environ=None):
        """Build the probe for ``$XDG_RUNTIME_DIR``; None when the runtime dir is unusable."""
        environ = os.environ if environ is None else environ
        runtime = environ.get("XDG_RUNTIME_DIR", "")
        if not runtime or not os.path.isabs(runtime) or stack not in STACKS:
            LOGGER.warning("gpu_host_state_unavailable reason=runtime_dir")
            return None
        return cls(Path(runtime) / STATE_NAME, stack)

    def read(self):
        """Return ("absent"|"invalid"|"valid", record or None) without following links."""
        try:
            descriptor = os.open(
                self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            )
        except FileNotFoundError:
            return "absent", None
        except OSError:
            return "invalid", None
        try:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_size > MAX_BYTES
            ):
                return "invalid", None
            data = os.read(descriptor, MAX_BYTES + 1)
        except OSError:
            return "invalid", None
        finally:
            os.close(descriptor)
        if len(data) > MAX_BYTES:
            return "invalid", None
        try:
            record = json.loads(data, object_pairs_hook=unique_object)
        except (ValueError, RecursionError):
            return "invalid", None
        if (
            not isinstance(record, dict)
            or record.get("state") not in STATES
            or record.get("stack") not in STACKS
        ):
            return "invalid", None
        return "valid", record

    def note(self, state):
        """Log a change of the observed host state once, not on every request."""
        if state != self.last:
            log = LOGGER.warning if state == "invalid" else LOGGER.info
            log("gpu_host_state_changed from=%s to=%s", self.last, state)
            self.last = state

    def __call__(self):
        kind, record = self.read()
        if kind == "absent":
            self.note("absent")
            return None
        if kind == "invalid":
            self.note("invalid")
            return HostPause("invalid", None, UNKNOWN_RETRY_SECONDS)
        if record["stack"] != self.stack:
            # Another stack's record: this app's CORE was not paused by it.
            self.note("other_stack")
            return None
        self.note(record["state"])
        job = record.get("job")
        return HostPause(
            record["state"],
            job if isinstance(job, str) else None,
            None
            if record["state"] == "failed"
            else retry_seconds(record, self.clock()),
        )
