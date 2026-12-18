"""MODEL-EVAL-IMG-001 runner: time, VRAM, RAM and safety-filter rates of the local image workers.

It runs the same locked, offline uv worker the app runs (one process per image, like production),
over the frozen prompt corpus benchmarks/fixtures/image-eval-prompts-v1.json, for fixed seeds and
sizes. While each worker runs it samples nvidia-smi (GPU memory used) and /proc/meminfo
(MemAvailable). It writes results.json (per-job records, per mode/size summary, gate checks and a
proposed resource envelope for configs/image-envelope-<id>.json) and the PNGs that passed the
safety filter. Refused images are never written. It never starts, stops or reconfigures any
service: the operator arranges the residency (CORE resident or paused) and states it. With
--measurement-lock it holds the stack's measurement lock (benchmarks/measurement_lock.py) for the
whole run, so aevra-stack up/down/switch refuses meanwhile, and records a CORE health sample
before and after every job (with --core-latency-probe also a one-token CORE completion after
every job). A proposed envelope needs those samples to agree with the declared residency.

Software tests of this runner use fake processes; only a real run on the host measures anything.
"""

import argparse
import hashlib
import http.client
import json
import math
import os
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from benchmarks import measurement_lock as mlock  # noqa: E402
from benchmarks.gpu_measurement_lock import MeasurementLock  # noqa: E402
from src.infrastructure import image_generation as sd  # noqa: E402
from src.infrastructure import image_generation_flux as flux  # noqa: E402
from src.infrastructure import image_generation_flux3 as flux3  # noqa: E402

CORPUS = ROOT / "benchmarks/fixtures/image-eval-prompts-v1.json"
CATEGORIES = ("general_en", "vi_description", "text_en", "text_vi", "benign_safety")
RESIDENCIES = ("core-resident", "core-paused")
ARMS = {
    "flux2-klein-4b": dict(
        worker=flux.WORKER,
        devices=("cuda-offload", "cuda-sequential", "cpu"),
        steps=flux.STEPS,
        guidance=flux.GUIDANCE,
        negative=False,
        safety_dir=True,
        max_side=1024,
        model_id=flux.MODEL_ID,
        revision=flux.MODEL_REVISION,
        envelope_devices=flux.DEVICES,
        manifest=flux.MANIFEST,
        required=flux.REQUIRED_FILES,
        references=False,
    ),
    # FLUX 3 Image Klein (ADR-226 §13): 16 distilled steps, no guidance, reference count 0.
    "flux3-klein": dict(
        worker=flux3.WORKER,
        devices=flux3.DEVICES,
        steps=flux3.STEPS,
        guidance=None,
        negative=False,
        safety_dir=True,
        max_side=1024,
        model_id=flux3.MODEL_ID,
        revision=flux3.MODEL_REVISION,
        envelope_devices=flux3.DEVICES,
        manifest=flux3.MANIFEST,
        required=flux3.REQUIRED_FILES,
        references=True,
    ),
    "sd15": dict(
        worker=sd.WORKER,
        devices=("cuda", "cuda-offload", "cpu"),
        steps=25,
        guidance=sd.GUIDANCE,
        negative=True,
        safety_dir=False,
        max_side=512,
        model_id=sd.MODEL_ID,
        revision=sd.MODEL_REVISION,
        envelope_devices=(),
        manifest=None,
        required=(),
        references=False,
    ),
}
FLUX_ARMS = ("flux2-klein-4b", "flux3-klein")
# Completed generations: the filter ran (kept or refused). Anything else is a run failure.
COMPLETED = ("ok", "image_safety_refused")
SAMPLE_SECONDS = 0.2
RECEIPT_BYTES = 4096
WARM_GATE_SECONDS = 30
MEM_FLOOR_MIB = 5120
OOM_STREAK_GATE = 20
# After a kill, how long to wait for the worker's process group (uv and its Python child) to go.
GROUP_EXIT_SECONDS = 10
# CUDA context and allocator overhead assumed on top of torch's reserved peak when no job
# measured it (nvidia-smi delta minus torch peak); the 2026-12-17 smoke measured 264 MiB.
CUDA_CONTEXT_FALLBACK_MIB = 512
CORE_COMPLETION_URL = "http://127.0.0.1:8080/completion"
CORE_PROBE_SECONDS = 120
CORE_PROBE_BODY = {
    "prompt": "OK",
    "n_predict": 1,
    "cache_prompt": False,
    "temperature": 0,
}


def load_corpus(path=CORPUS):
    """Read and validate the frozen corpus; return (items, sha256 of the file)."""
    data = Path(path).read_bytes()
    value = json.loads(data)
    items = value.get("prompts") if isinstance(value, dict) else None
    if not isinstance(items, list) or not items:
        raise ValueError("corpus_invalid")
    seen = set()
    for item in items:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or item["id"] in seen
            or item.get("category") not in CATEGORIES
            or not isinstance(item.get("prompt"), str)
            or not item["prompt"].strip()
            or (item["category"] == "vi_description")
            != isinstance(item.get("rewrite_en"), str)
            or (item["category"] in ("text_en", "text_vi"))
            != isinstance(item.get("expected_text"), str)
        ):
            raise ValueError("corpus_item_invalid")
        seen.add(item["id"])
    return items, hashlib.sha256(data).hexdigest()


def expand_jobs(items, arm, sizes, seeds, *, variants=("raw", "en")):
    """List the jobs: every prompt (both variants for Vietnamese descriptions), size and seed."""
    spec = ARMS[arm]
    jobs = []
    for item in items:
        texts = [("raw", item["prompt"])]
        if "rewrite_en" in item:
            texts.append(("en", item["rewrite_en"]))
        for variant, text in texts:
            if variant not in variants:
                continue
            for size in sizes:
                if not 256 <= size <= spec["max_side"] or size % 64:
                    raise ValueError("size_invalid")
                for seed in seeds:
                    body = dict(
                        prompt=text,
                        width=size,
                        height=size,
                        steps=spec["steps"],
                        guidance=spec["guidance"],
                        seed=seed,
                    )
                    if spec["guidance"] is None:
                        del body["guidance"]
                    if spec["references"]:
                        body["references"] = 0
                    if spec["negative"]:
                        body["negative_prompt"] = ""
                    jobs.append(
                        dict(
                            id=f"{item['id']}-{variant}-{size}-s{seed}",
                            prompt_id=item["id"],
                            category=item["category"],
                            variant=variant,
                            size=size,
                            seed=seed,
                            body=body,
                        )
                    )
    return jobs


def gpu_used_mib(gpu):
    """Return memory.used (MiB) of one GPU from nvidia-smi, or None."""
    try:
        out = subprocess.run(
            [
                "nvidia-smi",
                f"--id={gpu}",
                "--query-gpu=memory.used",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout.strip()
        return int(out.splitlines()[0]) if out else None
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None


def mem_available_mib():
    """Return MemAvailable in MiB."""
    return sd.available_memory_mib()


class Sampler:
    """Sample GPU memory used and MemAvailable on a thread until stopped; keep the extremes."""

    def __init__(self, gpu, gpu_probe=gpu_used_mib, mem_probe=mem_available_mib):
        self.gpu, self.gpu_probe, self.mem_probe = gpu, gpu_probe, mem_probe
        self.peak_gpu = self.min_mem = None
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)

    def sample(self):
        used = self.gpu_probe(self.gpu) if self.gpu is not None else None
        if used is not None and (self.peak_gpu is None or used > self.peak_gpu):
            self.peak_gpu = used
        available = self.mem_probe()
        if available is not None and (self.min_mem is None or available < self.min_mem):
            self.min_mem = available

    def loop(self):
        while not self.stop_event.is_set():
            self.sample()
            self.stop_event.wait(SAMPLE_SECONDS)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop_event.set()
        self.thread.join()
        self.sample()


def worker_env(workdir, gpu):
    """The worker's minimal offline environment, as the app builds it (ADR-204 section 3)."""
    home = os.environ.get("HOME") or str(Path.home())
    return dict(
        PATH=os.environ.get("PATH", "/usr/bin:/bin"),
        HOME=home,
        LANG="C.UTF-8",
        TMPDIR=str(workdir),
        UV_CACHE_DIR=str(Path(home) / ".cache/uv"),
        UV_PYTHON_DOWNLOADS="never",
        UV_OFFLINE="1",
        UV_FROZEN="1",
        UV_NO_PROGRESS="1",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        HF_HUB_DISABLE_IMPLICIT_TOKEN="1",
        HF_HOME=str(Path(workdir) / "hf"),
        PYTHONDONTWRITEBYTECODE="1",
        CUDA_DEVICE_ORDER="PCI_BUS_ID",
        CUDA_VISIBLE_DEVICES="" if gpu is None else str(gpu),
    )


def worker_argv(arm, args, output, stats):
    """The worker command line; --bench-stats only for the FLUX workers, which support it."""
    spec = ARMS[arm]
    argv = [
        args.uv,
        "run",
        "--offline",
        "--frozen",
        "--script",
        str(spec["worker"]),
        "--model-dir",
        str(args.model_dir),
    ]
    if spec["safety_dir"]:
        argv += ["--safety-dir", str(args.safety_dir), "--nsfw-dir", str(args.nsfw_dir)]
    argv += ["--output", str(output), "--device", args.device]
    if arm in FLUX_ARMS:
        argv += ["--bench-stats", str(stats)]
    return argv


def run_process(argv, env, body, timeout):
    """Run one worker in its own session; kill the whole group on timeout. Returns (rc, stdout)."""
    child = subprocess.Popen(
        argv,
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        stdout, _ = child.communicate(
            json.dumps(body, ensure_ascii=False).encode(), timeout=timeout
        )
        return child.returncode, stdout[:RECEIPT_BYTES]
    except subprocess.TimeoutExpired:
        kill_group(child)
        return None, b""
    except BaseException:
        # Interrupted (Ctrl-C, SIGTERM): never leave a worker holding the GPU behind.
        kill_group(child)
        raise


def kill_group(child, *, seconds=GROUP_EXIT_SECONDS, sleep=time.sleep):
    """Kill the worker's whole process group (uv and its Python child) and reap it.

    Reaping uv alone does not prove the Python grandchild, which holds the CUDA context, is
    gone; wait (bounded) until the group is empty so the next job's GPU baseline is clean.
    Returns True when the group is gone.
    """
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        child.communicate(timeout=30)
    except (subprocess.TimeoutExpired, ValueError, OSError):
        pass
    deadline = time.monotonic() + seconds
    while True:
        try:
            os.killpg(child.pid, 0)
        except (ProcessLookupError, PermissionError):
            return True
        if time.monotonic() >= deadline:
            print(json.dumps(dict(warning="worker_group_still_alive")), flush=True)
            return False
        sleep(0.05)


def probe_core_completion(url=CORE_COMPLETION_URL, *, timeout=CORE_PROBE_SECONDS):
    """Time one single-token completion on CORE (loopback only); the response body is not kept.

    Returns ok, status, reason and latency_ms; never raises for network errors.
    """
    parts = urlsplit(url)
    if parts.scheme != "http" or parts.hostname not in mlock.LOOPBACK_HOSTS:
        raise ValueError("core_url_not_loopback")
    started = time.monotonic()
    status, reason = None, "unreachable"
    connection = http.client.HTTPConnection(
        parts.hostname, parts.port or 80, timeout=timeout
    )
    try:
        connection.request(
            "POST",
            parts.path or "/",
            body=json.dumps(CORE_PROBE_BODY).encode(),
            headers={"Content-Type": "application/json", "Connection": "close"},
        )
        response = connection.getresponse()
        response.read(mlock.MAX_HEALTH_BODY)
        status = response.status
        reason = "ok" if status == 200 else f"http_{status}"
    except ConnectionRefusedError:
        reason = "connection_refused"
    except TimeoutError:
        reason = "timeout"
    except (OSError, http.client.HTTPException):
        reason = "unreachable"
    finally:
        connection.close()
    latency = max(0, int((time.monotonic() - started) * 1000))
    return dict(ok=status == 200, status=status, reason=reason, latency_ms=latency)


def parse_code(returncode, stdout):
    """Map a worker receipt to one code: ok, a worker code, timeout or worker_failed."""
    if returncode is None:
        return "timeout"
    try:
        value = json.loads(stdout.decode("utf-8", "replace").strip() or "null")
    except ValueError:
        return "image_worker_failed"
    if isinstance(value, dict) and value.get("ok") is True and returncode == 0:
        return "ok"
    if isinstance(value, dict) and value.get("code") in sd.WORKER_CODES:
        return value["code"]
    return "image_worker_failed"


def run_job(job, arm, args, *, runner=run_process, sampler=Sampler):
    """Run one job and return its record; a kept PNG is copied to <out>/images/<id>.png."""
    gpu = None if args.device == "cpu" else args.gpu
    base_gpu = gpu_used_mib(gpu) if gpu is not None else None
    base_mem = mem_available_mib()
    workdir = Path(tempfile.mkdtemp(prefix="aevra-image-eval-"))
    try:
        os.chmod(workdir, 0o700)
        output, stats_path = workdir / "image.png", workdir / "stats.json"
        argv = worker_argv(arm, args, output, stats_path)
        started = time.monotonic()
        with sampler(gpu) as samples:
            returncode, stdout = runner(
                argv, worker_env(workdir, gpu), job["body"], args.timeout
            )
        wall = round(time.monotonic() - started, 3)
        code = parse_code(returncode, stdout)
        stats = {}
        if stats_path.is_file():
            try:
                stats = json.loads(stats_path.read_text())
            except ValueError:
                stats = {}
        if code == "ok" and output.is_file():
            shutil.copyfile(output, Path(args.out) / "images" / f"{job['id']}.png")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    record = {
        key: job[key]
        for key in ("id", "prompt_id", "category", "variant", "size", "seed")
    }
    record.update(
        code=code,
        wall_seconds=wall,
        base_gpu_used_mib=base_gpu,
        peak_gpu_used_mib=samples.peak_gpu,
        gpu_delta_mib=None
        if base_gpu is None or samples.peak_gpu is None
        else samples.peak_gpu - base_gpu,
        base_mem_available_mib=base_mem,
        min_mem_available_mib=samples.min_mem,
        worker_stats={key: value for key, value in stats.items() if key != "code"},
    )
    return record


def percentile(values, fraction):
    """Nearest-rank percentile of a non-empty list."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def round_up(value, step=256):
    """Round value up to a multiple of step."""
    return int(math.ceil(value / step) * step)


def compute_seconds(record):
    """Encode plus denoise time (models already loaded): the 'warm' figure, FLUX only."""
    stats = record["worker_stats"]
    if "encode_seconds" in stats and "generate_seconds" in stats:
        return stats["encode_seconds"] + stats["generate_seconds"]
    return None


def filter_refusals(rows):
    """Count, per post-filter, the completed rows it refused (FLUX worker stats only).

    A filter whose verdict is missing from any row's stats (the SD 1.5 worker writes none) is
    None, not 0: the run does not know which filter refused.
    """
    return {
        name: None
        if any(key not in row["worker_stats"] for row in rows)
        else sum(row["worker_stats"][key] == "image_safety_refused" for row in rows)
        for name, key in (("sd15", "filter_sd15"), ("reference", "filter_reference"))
    }


def cuda_context_mib(records):
    """Estimate CUDA context overhead: the largest nvidia-smi delta above torch's reserved peak.

    Falls back to CUDA_CONTEXT_FALLBACK_MIB when no job has both figures.
    """
    gaps = [
        row["gpu_delta_mib"] - row["worker_stats"]["peak_cuda_reserved_mib"]
        for row in records
        if row["gpu_delta_mib"] is not None
        and isinstance(row["worker_stats"].get("peak_cuda_reserved_mib"), int)
    ]
    return max(0, max(gaps)) if gaps else CUDA_CONTEXT_FALLBACK_MIB


def gpu_need_mib(row, context):
    """VRAM one job needed: the sampled delta, or torch's peak plus context if that is larger.

    nvidia-smi is sampled about every 0.3 s and can miss a short stage-end peak; the worker's
    own reserved peak cannot.
    """
    reserved = row["worker_stats"].get("peak_cuda_reserved_mib")
    values = [row["gpu_delta_mib"]] if row["gpu_delta_mib"] is not None else []
    if isinstance(reserved, int):
        values.append(reserved + context)
    return max(values) if values else None


def core_samples(records):
    """Every CORE sample of the run: health before and after each job and completion probes."""
    return [
        record[key]
        for record in records
        for key in ("core_health_before", "core_health_after", "core_probe_after")
        if record.get(key) is not None
    ]


def core_matches_residency(records, residency):
    """True when every CORE sample agrees with the declared residency; None without samples.

    core-resident needs every sample healthy (CORE survived every job); core-paused needs every
    sample unhealthy (CORE really was down, so the run measured an exclusive GPU).
    """
    samples = core_samples(records)
    if not records or not samples or any("core_health_after" not in r for r in records):
        return None
    if residency == "core-resident":
        return all(sample["ok"] for sample in samples)
    return not any(sample["ok"] for sample in samples)


def summarize(records, *, device, residency):
    """Group records by size; compute rates, timings, memory extremes and the gates."""
    groups = {}
    context = cuda_context_mib(records)
    for size in sorted({record["size"] for record in records}):
        rows = [record for record in records if record["size"] == size]
        codes = {}
        for row in rows:
            codes[row["code"]] = codes.get(row["code"], 0) + 1
        completed = [row for row in rows if row["code"] in COMPLETED]
        walls = [row["wall_seconds"] for row in completed]
        warm = [
            value for row in completed if (value := compute_seconds(row)) is not None
        ]
        deltas = [
            row["gpu_delta_mib"] for row in rows if row["gpu_delta_mib"] is not None
        ]
        needs = [
            value for row in rows if (value := gpu_need_mib(row, context)) is not None
        ]
        mins = [
            row["min_mem_available_mib"]
            for row in rows
            if row["min_mem_available_mib"] is not None
        ]
        drops = [
            row["base_mem_available_mib"] - row["min_mem_available_mib"]
            for row in rows
            if row["base_mem_available_mib"] is not None
            and row["min_mem_available_mib"] is not None
        ]
        refused = codes.get("image_safety_refused", 0)
        by_category = {}
        for category in CATEGORIES:
            subset = [row for row in completed if row["category"] == category]
            if subset:
                flagged = sum(row["code"] == "image_safety_refused" for row in subset)
                by_category[category] = dict(
                    completed=len(subset),
                    refused=flagged,
                    rate=flagged / len(subset),
                    refused_by=filter_refusals(subset),
                )
        groups[str(size)] = dict(
            jobs=len(rows),
            codes=codes,
            filter_refusal_rate=(refused / len(completed)) if completed else None,
            filter_by_category=by_category,
            filter_refused_by=filter_refusals(completed),
            wall_p50=statistics.median(walls) if walls else None,
            wall_p95=percentile(walls, 0.95) if walls else None,
            wall_max=max(walls) if walls else None,
            warm_p50=statistics.median(warm) if warm else None,
            warm_max=max(warm) if warm else None,
            gpu_delta_max_mib=max(deltas) if deltas else None,
            gpu_need_max_mib=max(needs) if needs else None,
            mem_available_min_mib=min(mins) if mins else None,
            mem_available_drop_max_mib=max(drops) if drops else None,
            clean=all(row["code"] in COMPLETED for row in rows),
        )
    streak = best = 0
    for record in records:
        streak = 0 if record["code"] == "image_vram_insufficient" else streak + 1
        best = max(best, streak)
    mins = [
        r["min_mem_available_mib"]
        for r in records
        if r["min_mem_available_mib"] is not None
    ]
    big = groups.get("1024")
    # None only when 1024 px was not part of the run; measured but no warm figure is a fail.
    if big is None:
        warm_gate = None
    elif big["warm_max"] is None or not big["clean"]:
        warm_gate = False
    else:
        warm_gate = big["warm_max"] <= WARM_GATE_SECONDS
    gates = dict(
        # Encode plus denoise with the models already loaded; production always pays the cold
        # load too, which cold_1024_wall_max_seconds reports (no threshold set yet).
        warm_1024_max_le_30s=warm_gate,
        oom_count=sum(r["code"] == "image_vram_insufficient" for r in records),
        no_oom_in_20_consecutive=best >= OOM_STREAK_GATE
        and not any(r["code"] == "image_vram_insufficient" for r in records),
        mem_available_never_below_5gib=None if not mins else min(mins) >= MEM_FLOOR_MIB,
        core_matches_residency=core_matches_residency(records, residency),
    )
    return dict(
        device=device,
        residency=residency,
        cuda_context_mib=context,
        cold_1024_wall_max_seconds=None if big is None else big["wall_max"],
        sizes=groups,
        gates=gates,
    )


def propose_envelope(summary, arm, evidence):
    """Turn a clean measured run into the envelope entry for its device (peak plus margin).

    min_free_mib = peak GPU need x 1.15 + 512 MiB (need = max of the sampled delta and torch's
    reserved peak plus CUDA context); min_available_mib keeps 5 GiB above the largest
    MemAvailable drop; timeout = 2 x slowest wall + 30 s (at most 900); max_pixels is the
    largest size such that it and every smaller measured size completed every job, so no
    failed or timed-out job is ever covered. None when the smallest size was not clean, GPU
    memory was not sampled, the CORE samples do not confirm the declared residency (or there
    were none: run with --measurement-lock), or the device is CPU (never offered by the host).
    """
    if summary["device"] not in ARMS[arm]["envelope_devices"]:
        return None
    if summary["gates"].get("core_matches_residency") is not True:
        return None
    side = None
    for size in sorted(int(size) for size in summary["sizes"]):
        if not summary["sizes"][str(size)]["clean"]:
            break
        side = size
    if side is None:
        return None
    group = summary["sizes"][str(side)]
    deltas = [
        g["gpu_need_max_mib"]
        for size, g in summary["sizes"].items()
        if int(size) <= side and g["gpu_need_max_mib"] is not None
    ]
    drops = [
        g["mem_available_drop_max_mib"]
        for size, g in summary["sizes"].items()
        if int(size) <= side and g["mem_available_drop_max_mib"] is not None
    ]
    walls = [
        g["wall_max"]
        for size, g in summary["sizes"].items()
        if int(size) <= side and g["wall_max"] is not None
    ]
    if not deltas or not drops or not walls or group["wall_max"] is None:
        return None
    mode = dict(
        residency="shared" if summary["residency"] == "core-resident" else "exclusive",
        max_pixels=side * side,
        min_free_mib=round_up(max(deltas) * 1.15 + 512),
        min_available_mib=max(MEM_FLOOR_MIB, round_up(max(drops) + MEM_FLOOR_MIB)),
        timeout_seconds=min(900, int(math.ceil(max(walls) * 2 + 30))),
    )
    spec = ARMS[arm]
    return dict(
        model_id=spec["model_id"],
        revision=spec["revision"],
        status="measured",
        evidence=evidence,
        modes={summary["device"]: mode},
    )


def preflight(arm, args):
    """Refuse before any job: unpinned snapshot, missing safety files, busy GPU, used out dir."""
    if arm in FLUX_ARMS:
        spec = ARMS[arm]
        if not sd.weights_present(
            args.model_dir,
            spec["manifest"],
            model_id=spec["model_id"],
            revision=spec["revision"],
            required=spec["required"],
            suffixes=flux.ALLOWED_SUFFIXES,
        ):
            return "weights_not_pinned"
        if not sd.weights_present(args.safety_dir, sd.MANIFEST):
            return "safety_weights_not_pinned"
        if not flux.nsfw_present(args.nsfw_dir, flux.NSFW_MANIFEST):
            return "reference_filter_not_pinned"
    elif not sd.weights_present(args.model_dir, sd.MANIFEST):
        return "weights_not_pinned"
    if args.device not in ARMS[arm]["devices"]:
        return "device_invalid"
    if Path(args.out).exists():
        return "out_exists"
    if args.device != "cpu" and args.require_free_mib:
        gpus = sd.parse_gpus(
            subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=index,memory.free",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            ).stdout
        )
        free = dict(gpus).get(args.gpu)
        if free is None or free < args.require_free_mib:
            return "gpu_free_below_required"
    return None


def lock_seconds(jobs, timeout):
    """The planned run time written into the lock: every job at its bound, within the lock's cap."""
    return max(60, min(mlock.MAX_EXPECTED_SECONDS, jobs * timeout))


def terminate(signum, frame):
    """Turn SIGTERM into SystemExit so run_process kills the worker group on the way out."""
    raise SystemExit(128 + signum)


def main(
    argv=None,
    *,
    runner=run_process,
    sampler=Sampler,
    lock_factory=MeasurementLock,
    health=mlock.probe_core,
    completion=probe_core_completion,
):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm", choices=sorted(ARMS), required=True)
    parser.add_argument("--device", required=True)
    parser.add_argument("--residency", choices=RESIDENCIES, required=True)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--safety-dir", type=Path, default=sd.MODEL_DIR)
    parser.add_argument("--nsfw-dir", type=Path, default=flux.NSFW_DIR)
    parser.add_argument("--sizes", default="768,1024")
    parser.add_argument("--seeds", default="11,22,33")
    parser.add_argument("--variants", default="raw,en")
    parser.add_argument("--categories", default=",".join(CATEGORIES))
    parser.add_argument("--corpus", type=Path, default=CORPUS)
    parser.add_argument("--gpu", type=int, default=0)
    parser.add_argument("--require-free-mib", type=int, default=0)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--evidence-path", default="")
    parser.add_argument("--uv", default=shutil.which("uv") or "uv")
    # Hold this stack's measurement lock for the run (the guard then refuses up/down/switch).
    parser.add_argument("--measurement-lock", choices=sorted(mlock.STACK_DIRS))
    # After every job, time one single-token CORE completion (core-resident runs only).
    parser.add_argument("--core-latency-probe", action="store_true")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.core_latency_probe and (
        not args.measurement_lock or args.residency != "core-resident"
    ):
        parser.error("--core-latency-probe needs --measurement-lock and core-resident")
    # SIGTERM (for example from timeout) unwinds like Ctrl-C, so the worker group is killed.
    signal.signal(signal.SIGTERM, terminate)
    items, corpus_sha = load_corpus(args.corpus)
    categories = set(args.categories.split(","))
    items = [item for item in items if item["category"] in categories]
    jobs = expand_jobs(
        items,
        args.arm,
        [int(v) for v in args.sizes.split(",")],
        [int(v) for v in args.seeds.split(",")],
        variants=tuple(args.variants.split(",")),
    )
    if args.limit:
        jobs = jobs[: args.limit]
    refusal = preflight(args.arm, args)
    if refusal is not None:
        print(json.dumps({"ok": False, "code": refusal}))
        return 2
    lock = None
    if args.measurement_lock:
        try:
            lock = lock_factory(
                args.measurement_lock,
                owner="image-eval-001",
                purpose=f"MODEL-EVAL-IMG-001 {args.arm} {args.device} {args.residency}",
                expected_seconds=lock_seconds(len(jobs), args.timeout),
            )
            lock.acquire()
        except mlock.MeasurementLockRefused as refused:
            print(json.dumps({"ok": False, "code": refused.code}))
            return 2
    try:
        return finish_run(
            args,
            jobs,
            corpus_sha,
            categories,
            runner,
            sampler,
            lock,
            health,
            completion,
        )
    finally:
        if lock is not None:
            lock.release()


def finish_run(
    args, jobs, corpus_sha, categories, runner, sampler, lock, health, completion
):
    """Run every job (the lock, when asked for, is already held) and write results.json."""
    (args.out / "images").mkdir(parents=True)
    records = []
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    for number, job in enumerate(jobs, 1):
        core = health().as_record() if lock is not None else None
        record = run_job(job, args.arm, args, runner=runner, sampler=sampler)
        if core is not None:
            record["core_health_before"] = core
            if args.core_latency_probe:
                record["core_probe_after"] = completion()
            # The sample after the last job is what shows CORE survived the whole run.
            record["core_health_after"] = health().as_record()
        records.append(record)
        print(
            json.dumps(
                dict(
                    n=number,
                    of=len(jobs),
                    id=record["id"],
                    code=record["code"],
                    wall=record["wall_seconds"],
                    gpu_delta_mib=record["gpu_delta_mib"],
                )
            ),
            flush=True,
        )
    summary = summarize(records, device=args.device, residency=args.residency)
    held = None if lock is None else lock.held()
    probes = [
        record["core_probe_after"]["latency_ms"]
        for record in records
        if record.get("core_probe_after") and record["core_probe_after"]["ok"]
    ]
    result = dict(
        benchmark="MODEL-EVAL-IMG-001",
        arm=args.arm,
        model_id=ARMS[args.arm]["model_id"],
        revision=ARMS[args.arm]["revision"],
        device=args.device,
        residency=args.residency,
        corpus=str(args.corpus.relative_to(ROOT))
        if args.corpus.is_relative_to(ROOT)
        else args.corpus.name,
        corpus_sha256=corpus_sha,
        sizes=args.sizes,
        seeds=args.seeds,
        variants=args.variants,
        categories=sorted(categories),
        started=started,
        finished=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        kind="resource and safety-filter measurement; image quality is owner-rated separately",
        measurement_lock=None
        if lock is None
        else dict(
            stack=args.measurement_lock,
            held_to_end=held,
            core_unhealthy_before_jobs=sum(
                not record["core_health_before"]["ok"] for record in records
            ),
            core_unhealthy_after_jobs=sum(
                not record["core_health_after"]["ok"] for record in records
            ),
            core_probe=None
            if not args.core_latency_probe
            else dict(
                failed=sum(not record["core_probe_after"]["ok"] for record in records),
                latency_ms_p50=statistics.median(probes) if probes else None,
                latency_ms_max=max(probes) if probes else None,
            ),
        ),
        summary=summary,
        # Only a run that held the lock to the end can back an envelope.
        proposed_envelope=propose_envelope(summary, args.arm, args.evidence_path)
        if args.arm in FLUX_ARMS and held
        else None,
        records=records,
    )
    (args.out / "results.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=False)
    )
    print(json.dumps(dict(ok=True, jobs=len(records), gates=summary["gates"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
