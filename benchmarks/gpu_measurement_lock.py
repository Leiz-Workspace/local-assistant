"""Measurement lock that also refuses while CORE is paused for an exclusive GPU job (ADR-228).

benchmarks/measurement_lock.py is a registered file of the ADR-222 §11 r2 measurement and stays
byte-identical, so the ADR-228 check lives in this subclass. Live runners take this lock.

The guard's pause record is checked before the lock is taken and again after it exists. The
guard writes the record under the same flock the lock is created under and refuses to pause
while a live lock exists, so a pause either is seen by the second check or is refused.
"""

from __future__ import annotations

import os
from pathlib import Path

from benchmarks import measurement_lock
from benchmarks.measurement_lock import MeasurementLockRefused

# Must equal scripts/aevra_stack.py GPU_STATE_NAME; a test pins them together.
GPU_STATE_NAME = "aevra-gpu-state.json"


def core_paused(runtime_dir) -> bool:
    """Whether the guard's CORE pause record exists, readable or not; the guard decides on resume."""
    if not runtime_dir or not Path(runtime_dir).is_absolute():
        return False
    return os.path.lexists(Path(runtime_dir) / GPU_STATE_NAME)


class MeasurementLock(measurement_lock.MeasurementLock):
    """The #245 measurement lock; acquire() also refuses core_paused while the pause record exists."""

    def acquire(self):
        """Take the lock; raise MeasurementLockRefused("core_paused") and hold nothing while paused."""
        if core_paused(self.runtime_dir):
            raise MeasurementLockRefused("core_paused")
        record = super().acquire()
        if core_paused(self.runtime_dir):
            self.release()
            raise MeasurementLockRefused("core_paused")
        return record
