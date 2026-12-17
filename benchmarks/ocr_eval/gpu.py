"""GPU preflight and VRAM polling for the ADR-225 GPU arms (nvidia-smi only, read-only)."""

from __future__ import annotations

import subprocess
import threading

# ADR-225 §6: a GPU arm may start beside CORE only with this much free memory, and its
# own registered budget must stay at or below ARM_BUDGET_MIB; otherwise it waits for
# the orchestrator's exclusive window.
MIN_FREE_MIB = 6144
ARM_BUDGET_MIB = 4096


class GpuUnavailable(RuntimeError):
    """The preflight refused the GPU arm; the message names the measured reason."""


def _smi(args, run=subprocess.run):
    result = run(
        ["nvidia-smi", *args, "--format=csv,noheader,nounits"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode:
        raise GpuUnavailable("nvidia-smi failed")
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def memory(run=subprocess.run) -> dict:
    """Return used/free/total MiB of GPU 0."""
    used, free, total = (
        int(x)
        for x in _smi(["--query-gpu=memory.used,memory.free,memory.total"], run)[
            0
        ].split(",")
    )
    return {"used_mib": used, "free_mib": free, "total_mib": total}


def compute_apps(run=subprocess.run) -> dict[int, int]:
    """Return {pid: used MiB} of every compute process nvidia-smi reports."""
    apps = {}
    for line in _smi(["--query-compute-apps=pid,used_memory"], run):
        pid, mib = (x.strip() for x in line.split(","))
        if pid.isdigit() and mib.isdigit():
            apps[int(pid)] = int(mib)
    return apps


def preflight(min_free_mib: int = MIN_FREE_MIB, run=subprocess.run) -> dict:
    """Refuse unless at least min_free_mib is free right now; return the snapshot."""
    snapshot = memory(run)
    snapshot["apps"] = compute_apps(run)
    if snapshot["free_mib"] < min_free_mib:
        raise GpuUnavailable(
            f"gpu_free_below_gate free_mib={snapshot['free_mib']} gate_mib={min_free_mib}"
        )
    return snapshot


class VramPoller(threading.Thread):
    """Poll nvidia-smi every interval; track the peak MiB of the given pids and of the whole GPU."""

    def __init__(self, pids, interval: float = 0.2, run=subprocess.run):
        super().__init__(daemon=True)
        self.pids = pids
        self.interval, self.run_cmd = interval, run
        self.peak_process_mib = 0
        self.peak_total_mib = 0
        self.samples = 0
        self._halt = threading.Event()

    def run(self):
        while not self._halt.is_set():
            self.sample()
            self._halt.wait(self.interval)

    def sample(self):
        try:
            wanted = set(self.pids())
            apps = compute_apps(self.run_cmd)
            mine = sum(mib for pid, mib in apps.items() if pid in wanted)
            self.peak_process_mib = max(self.peak_process_mib, mine)
            self.peak_total_mib = max(
                self.peak_total_mib, memory(self.run_cmd)["used_mib"]
            )
            self.samples += 1
        except (GpuUnavailable, OSError, ValueError, subprocess.SubprocessError):
            pass

    def stop(self):
        self._halt.set()
        if self.is_alive():
            self.join(timeout=5)
        self.sample()
        return {
            "peak_process_vram_mib": self.peak_process_mib,
            "peak_gpu_total_used_mib": self.peak_total_mib,
            "vram_samples": self.samples,
        }
