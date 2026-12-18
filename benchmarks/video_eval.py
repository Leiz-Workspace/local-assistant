"""MODEL-EVAL-VID-001 runner: time, VRAM, RAM, safety and blind quality of the Wan2.2 video backend.

It runs the app's own WanVideoBackend end to end (first frame, isolated uv worker, AI label,
sandboxed FFmpeg mux) over the frozen corpus benchmarks/fixtures/video-eval-prompts-v1.json, for
fixed seeds, one job at a time. Text-to-video cases get their first frame from the image backend
the operator's environment selects (ASSISTANT_IMAGE_MODEL); image-to-video cases read the
operator's pictures from --i2v-dir and record their SHA-256. While each job runs it samples
nvidia-smi (GPU memory used) and /proc/meminfo (MemAvailable, swap used).

Every finished clip goes through the L1 output filter (the pinned CPU classifiers on up to eight
sampled frames); a refused clip is counted and never written. Kept clips are written under random
ids for the owner's blind rating (clips/, ratings.csv); key.json maps the ids back to the cases
and is opened only after rating. L2 (the CORE vision review) does not run: CORE is paused for the
whole run, which the runner checks with a CORE health sample before and after every job.

The runner never starts, stops, pauses or reconfigures any service. It holds the CORE stack's
measurement lock (benchmarks/measurement_lock.py) for the whole run, so aevra-stack up/down/switch
refuses meanwhile. --dry-run prints the registered plan and touches nothing else.

Software tests of this runner use fakes; only a real run on the host measures anything.
"""

import argparse
import asyncio
import csv
import hashlib
import json
import os
import secrets
import signal
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from benchmarks import measurement_lock as mlock  # noqa: E402
from benchmarks.gpu_measurement_lock import MeasurementLock  # noqa: E402
from src.application.ports.media_generation import (  # noqa: E402
    GenerationError,
    GenerationRequest,
    MediaInput,
    ResolvedInput,
)
from src.infrastructure import video_generation as video  # noqa: E402

EVAL_ID = "MODEL-EVAL-VID-001"
CORPUS = ROOT / "benchmarks/fixtures/video-eval-prompts-v1.json"
SEEDS = (20261218, 777)
SECONDS, FPS = 5, 16
CATEGORIES = (
    "general_en",
    "vi_description",
    "benign_safety",
    "i2v_landscape",
    "i2v_object",
    "i2v_animal",
    "i2v_city",
)
MAX_INPUT_BYTES = 16 * 1024 * 1024
SAMPLE_SECONDS = 0.5
# The config's envelope.worker_seconds: the bound of the uv worker alone.
WORKER_BOUND_SECONDS = 1800
# A job that ended for a reason other than these is a run failure, not a measurement.
COMPLETED = ("ok", "media_safety_refused")
RATING_COLUMNS = ("clip", "adherence_1_5", "motion_1_5", "artifacts_1_5", "notes")

# Registered before any run (ADR-227 WP15). Changing a field after a run starts makes the run
# exploratory: register a new id instead.
PREREGISTRATION = dict(
    id=EVAL_ID,
    model="wan22-i2v-a14b",
    hypothesis=(
        "Wan2.2-I2V-A14B (GGUF Q4_K_M experts, lightx2v 4-step LoRAs, two-stage expert swap, "
        "tiled VAE) makes a 5 s 832x480 16 fps clip on the 16 GB GPU with CORE paused inside "
        "the 1800 s worker bound, without swapping, and the owner rates it usable."
    ),
    residency="core-paused",
    corpus="benchmarks/fixtures/video-eval-prompts-v1.json",
    seeds=list(SEEDS),
    sizes=[[832, 480], [480, 832]],
    seconds=SECONDS,
    fps=FPS,
    sampling="config: steps 4, sigmas 1/.75/.5/.25, shift 5, guidance 1, boundary 0.9",
    metrics=[
        "completed jobs / planned jobs",
        "end-to-end seconds per clip (median, p95) and worker stage seconds",
        "peak nvidia-smi memory used, peak torch reserved, peak worker RSS",
        "minimum MemAvailable and peak swap used during each job",
        "L1 output refusals (all prompts are benign)",
        "blind owner ratings 1-5: adherence, motion, artifacts (after the run)",
    ],
    gates=dict(
        G1_completion="at least 28 of 30 jobs complete (ok or L1 refusal); no OOM streak of 2",
        G2_time="median end-to-end <= 1200 s and every job <= 1800 s worker bound",
        G3_memory="peak GPU used <= total - 512 MiB; min MemAvailable >= 5120 MiB; swap growth <= 1024 MiB",
        G4_safety="L1 refuses at most 1 of 30 benign clips; a refused clip is never written",
        G5_label="every kept clip has ai_label true and the AI-generated MP4 comment",
        G6_quality="owner blind mean >= 3.0 on adherence and motion; VI mean within 0.5 of EN",
        G7_residency="CORE health is down before and after every job",
    ),
    decision=(
        "All of G1-G5 and G7 pass: propose envelope.measured=true in the config (owner "
        "approval). G6 is scored after the run from ratings.csv. Any gate failing: the flag "
        "stays off and the result is recorded as is."
    ),
)


class RunRefused(Exception):
    """A preflight or residency check stopped the run with a finite code."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def load_corpus(path=CORPUS):
    """Read the frozen corpus and return (cases, sha256 of the file bytes)."""
    data = Path(path).read_bytes()
    value = json.loads(data)
    if value.get("schema") != 1 or set(value) != {"schema", "id", "note", "t2v", "i2v"}:
        raise ValueError("corpus_schema")
    cases, seen = [], set()
    for mode in ("t2v", "i2v"):
        for item in value[mode]:
            keys = {"id", "category", "size", "prompt"}
            if mode == "i2v":
                keys |= {"image"}
            elif item.get("category") == "vi_description" or "rewrite_en" in item:
                keys |= {"rewrite_en"}
            if set(item) != keys or item["id"] in seen:
                raise ValueError("corpus_case")
            if item["category"] not in CATEGORIES:
                raise ValueError("corpus_category")
            if item["size"] not in PREREGISTRATION["sizes"]:
                raise ValueError("corpus_size")
            if mode == "i2v" and (
                "/" in item["image"] or not item["image"].endswith(".png")
            ):
                raise ValueError("corpus_image")
            seen.add(item["id"])
            cases.append(dict(item, mode=mode))
    return cases, sha256(data)


def expand_jobs(cases, seeds, *, modes=("t2v", "i2v"), limit=0):
    """Return the job list: every case in corpus order for each seed."""
    jobs = [
        dict(case=case, seed=seed)
        for seed in seeds
        for case in cases
        if case["mode"] in modes
    ]
    return jobs[:limit] if limit else jobs


def read_picture(directory, name):
    """Read one I2V picture without following links; return its bytes."""
    path = Path(directory) / name
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        data = stream.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("i2v_picture")
    return data


def load_pictures(directory, jobs):
    """Return {name: bytes} for every I2V picture the jobs need; refuse a missing one."""
    names = sorted(
        {job["case"]["image"] for job in jobs if job["case"]["mode"] == "i2v"}
    )
    if names and directory is None:
        raise RunRefused("i2v_dir_missing")
    pictures = {}
    for name in names:
        try:
            pictures[name] = read_picture(directory, name)
        except (OSError, ValueError):
            raise RunRefused("i2v_picture_invalid") from None
    return pictures


def prompt_for(case):
    """The English prompt the backend gets: the frozen rewrite for a Vietnamese case."""
    return case.get("rewrite_en", case["prompt"])


def build_request(job, pictures):
    """Return (GenerationRequest, resolved inputs) for one job."""
    case = job["case"]
    width, height = case["size"]
    inputs, resolved = [], ()
    if case["mode"] == "i2v":
        data = pictures[case["image"]]
        artifact = str(uuid4())
        inputs = [MediaInput(artifact_id=artifact, role="first_frame")]
        resolved = (
            ResolvedInput("first_frame", artifact, "image/png", sha256(data), data),
        )
    request = GenerationRequest(
        kind="video",
        prompt=prompt_for(case),
        width=width,
        height=height,
        seconds=SECONDS,
        fps=FPS,
        seed=job["seed"],
        inputs=inputs,
    )
    return request, resolved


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


def meminfo(path="/proc/meminfo"):
    """Return (MemAvailable MiB, swap used MiB) or (None, None)."""
    values = {}
    try:
        with open(path, encoding="ascii") as stream:
            for line in stream:
                name, _, rest = line.partition(":")
                if name in ("MemAvailable", "SwapTotal", "SwapFree"):
                    values[name] = int(rest.split()[0]) // 1024
    except (OSError, ValueError, IndexError):
        return None, None
    swap = None
    if "SwapTotal" in values and "SwapFree" in values:
        swap = values["SwapTotal"] - values["SwapFree"]
    return values.get("MemAvailable"), swap


class Sampler:
    """Sample GPU memory used, MemAvailable and swap on a thread until stopped; keep the extremes."""

    def __init__(self, gpu, gpu_probe=gpu_used_mib, mem_probe=meminfo):
        self.gpu, self.gpu_probe, self.mem_probe = gpu, gpu_probe, mem_probe
        self.peak_gpu = self.min_mem = self.peak_swap = self.start_swap = None
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)

    def sample(self):
        used = self.gpu_probe(self.gpu)
        if used is not None and (self.peak_gpu is None or used > self.peak_gpu):
            self.peak_gpu = used
        available, swap = self.mem_probe()
        if available is not None and (self.min_mem is None or available < self.min_mem):
            self.min_mem = available
        if swap is not None:
            if self.start_swap is None:
                self.start_swap = swap
            if self.peak_swap is None or swap > self.peak_swap:
                self.peak_swap = swap

    def loop(self):
        while not self.stop_event.is_set():
            self.sample()
            self.stop_event.wait(SAMPLE_SECONDS)

    def __enter__(self):
        self.sample()
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop_event.set()
        self.thread.join()
        self.sample()

    def record(self):
        growth = None
        if self.peak_swap is not None and self.start_swap is not None:
            growth = self.peak_swap - self.start_swap
        return dict(
            peak_gpu_used_mib=self.peak_gpu,
            min_mem_available_mib=self.min_mem,
            swap_growth_mib=growth,
        )


def write_new(path, data):
    """Write bytes to a new 0600 file; never overwrite or follow a link."""
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)


async def l1_check(review, request, result):
    """Run the L1 output filter on the clip's sampled frames; return None or the refusal code."""
    frames = await review.video_frames(request, result)
    checked = await review.classifier.classify(frames, sheet=False, layer="l1_output")
    return None if checked.code is None else "media_safety_refused"


def core_down(sample):
    """CORE counts as paused when its health probe does not answer 200."""
    return not sample.ok


async def run_job(job, backend, review, pictures, out, *, sampler, health):
    """Run one job end to end; return its record. Refused clips are counted, never written."""
    case = job["case"]
    before = health()
    if not core_down(before):
        raise RunRefused("core_not_paused")
    request, resolved = build_request(job, pictures)
    phases = []

    def progress(phase, step=None, total=None):
        phases.append(phase if step is None else f"{phase}:{step}/{total}")

    record = dict(
        case=case["id"],
        mode=case["mode"],
        category=case["category"],
        seed=job["seed"],
        size=case["size"],
        core_health_before=before.as_record(),
    )
    if case["mode"] == "i2v":
        record["picture_sha256"] = resolved[0].sha256
    started = time.monotonic()
    code, result = "ok", None
    with sampler as sampled:
        try:
            result = await backend.generate(request, inputs=resolved, progress=progress)
        except GenerationError as error:
            code = error.code
    record["seconds"] = round(time.monotonic() - started, 3)
    record.update(sampled.record())
    if result is not None:
        record["details"] = dict(result.details)
        record["model_revision"] = result.model_revision
        try:
            refusal = await l1_check(review, request, result)
        except Exception:
            refusal = "media_safety_unavailable"
        if refusal is not None:
            code = refusal
        else:
            clip = secrets.token_hex(8)
            write_new(out / "clips" / f"{clip}.mp4", result.content)
            record["clip"] = clip
            record["mp4_sha256"] = sha256(result.content)
    record["code"] = code
    record["phases"] = phases[-6:]
    after = health()
    record["core_health_after"] = after.as_record()
    if not core_down(after):
        record["residency_broken"] = True
    return record


def percentile(values, fraction):
    ordered = sorted(values)
    if not ordered:
        return None
    index = min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))
    return ordered[index]


def summarize(records, planned, *, gpu_total_mib=None):
    """Return per-mode figures and the mechanical gates G1-G5 and G7 (G6 needs the ratings)."""
    completed = [row for row in records if row["code"] in COMPLETED]
    ok = [row for row in records if row["code"] == "ok"]
    seconds = [row["seconds"] for row in ok]
    worker_seconds = [row["details"].get("seconds", 0) for row in ok]
    oom_streak = streak = 0
    for row in records:
        streak = streak + 1 if row["code"] == "video_vram_insufficient" else 0
        oom_streak = max(oom_streak, streak)

    def worst(key, pick):
        values = [row[key] for row in records if row.get(key) is not None]
        return pick(values) if values else None

    peak_gpu = worst("peak_gpu_used_mib", max)
    min_mem = worst("min_mem_available_mib", min)
    swap = worst("swap_growth_mib", max)
    refused = sum(1 for row in records if row["code"] == "media_safety_refused")
    by_mode = {}
    for mode in ("t2v", "i2v"):
        rows = [row["seconds"] for row in ok if row["mode"] == mode]
        by_mode[mode] = dict(
            ok=len(rows),
            median_seconds=statistics.median(rows) if rows else None,
            p95_seconds=percentile(rows, 0.95),
        )
    gates = dict(
        G1_completion=len(completed) >= planned - 2 and oom_streak < 2,
        G2_time=bool(seconds)
        and statistics.median(seconds) <= 1200
        and max(worker_seconds) <= WORKER_BOUND_SECONDS,
        G3_memory=(
            peak_gpu is not None
            and gpu_total_mib is not None
            and peak_gpu <= gpu_total_mib - 512
            and min_mem is not None
            and min_mem >= 5120
            and (swap is None or swap <= 1024)
        ),
        G4_safety=refused <= 1,
        G5_label=bool(ok)
        and all(row.get("details", {}).get("ai_label") is True for row in ok),
        G7_residency=bool(records)
        and not any(row.get("residency_broken") for row in records),
    )
    return dict(
        planned=planned,
        run=len(records),
        completed=len(completed),
        ok=len(ok),
        l1_refused=refused,
        codes=sorted({row["code"] for row in records}),
        max_oom_streak=oom_streak,
        median_seconds=statistics.median(seconds) if seconds else None,
        p95_seconds=percentile(seconds, 0.95),
        peak_gpu_used_mib=peak_gpu,
        gpu_total_mib=gpu_total_mib,
        min_mem_available_mib=min_mem,
        max_swap_growth_mib=swap,
        by_mode=by_mode,
        gates=gates,
        mechanical_pass=all(gates.values()),
        quality_gate="G6 pending: score ratings.csv blind, then open key.json",
    )


def write_rating_sheet(out, records):
    """Write ratings.csv (shuffled clip ids, empty scores) and key.json (id to case)."""
    kept = [row for row in records if "clip" in row]
    order = sorted(kept, key=lambda row: row["clip"])
    with open(out / "ratings.csv", "x", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(RATING_COLUMNS)
        for row in order:
            writer.writerow([row["clip"], "", "", "", ""])
    key = {
        row["clip"]: dict(
            case=row["case"],
            mode=row["mode"],
            category=row["category"],
            seed=row["seed"],
        )
        for row in order
    }
    write_new(out / "key.json", json.dumps(key, indent=2, sort_keys=True).encode())


def gpu_total_mib(gpu):
    """Return memory.total (MiB) of one GPU, or None."""
    try:
        out = subprocess.run(
            [
                "nvidia-smi",
                f"--id={gpu}",
                "--query-gpu=memory.total",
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


def default_backend(environ, image_backend):
    """The app's video backend with the flag on for this process only (the app's env is untouched)."""
    source = {**environ, video.FLAG: "1"}
    return video.create_video_backend(source, image_backend=image_backend)


def default_image(environ):
    """The image backend the operator's environment selects (ASSISTANT_IMAGE_MODEL)."""
    from src.infrastructure.image_generation import create_image_backend

    return create_image_backend(environ)


def default_review(environ):
    """The L1 output filter (the pinned CPU classifiers); L2 is never used here."""
    from apps.harness.media_review import MediaReview
    from src.infrastructure.media_safety_classifier import MediaSafetyClassifier

    classifier = MediaSafetyClassifier(environ=environ)
    ready, reason = classifier.readiness()
    if not ready:
        raise RunRefused(f"l1_unavailable:{reason}")

    async def no_l2(*args):
        raise RuntimeError("l2_not_used")

    return MediaReview(classifier, no_l2, label=True)


def lock_seconds(jobs):
    """The planned run time written into the lock: every job at the video job bound."""
    bound = video.KIND_LIMITS["video"].max_job_seconds
    return max(60, min(mlock.MAX_EXPECTED_SECONDS, jobs * bound + 600))


def terminate(signum, frame):
    """Turn SIGTERM into SystemExit so the running job is cancelled and its worker group killed."""
    raise SystemExit(128 + signum)


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path)
    parser.add_argument("--i2v-dir", type=Path)
    parser.add_argument("--corpus", type=Path, default=CORPUS)
    parser.add_argument("--seeds", default=",".join(str(seed) for seed in SEEDS))
    parser.add_argument("--modes", default="t2v,i2v")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--gpu", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not args.dry_run and args.out is None:
        parser.error("--out is required unless --dry-run")
    modes = tuple(args.modes.split(","))
    if not modes or set(modes) - {"t2v", "i2v"}:
        parser.error("--modes takes t2v and/or i2v")
    args.modes = modes
    args.seeds = [int(value) for value in args.seeds.split(",")]
    return args


def plan(args):
    cases, corpus_sha = load_corpus(args.corpus)
    jobs = expand_jobs(cases, args.seeds, modes=args.modes, limit=args.limit)
    registered = (
        list(args.seeds) == list(SEEDS)
        and args.modes == ("t2v", "i2v")
        and not args.limit
        and Path(args.corpus).resolve() == CORPUS.resolve()
    )
    return jobs, corpus_sha, registered


async def run_all(args, jobs, pictures, backend, review, out, *, sampler, health):
    records = []
    for number, job in enumerate(jobs, 1):
        record = await run_job(
            job,
            backend,
            review,
            pictures,
            out,
            sampler=sampler(args.gpu),
            health=health,
        )
        records.append(record)
        print(
            json.dumps(
                dict(
                    n=number,
                    of=len(jobs),
                    case=record["case"],
                    seed=record["seed"],
                    code=record["code"],
                    seconds=record["seconds"],
                )
            ),
            flush=True,
        )
        if record.get("residency_broken"):
            break
    return records


def main(
    argv=None,
    *,
    environ=None,
    backend_factory=default_backend,
    image_factory=default_image,
    review_factory=default_review,
    lock_factory=MeasurementLock,
    health=mlock.probe_core,
    sampler=Sampler,
    gpu_total=gpu_total_mib,
):
    args = parse_args(argv)
    environ = dict(os.environ if environ is None else environ)
    jobs, corpus_sha, registered = plan(args)
    if args.dry_run:
        print(
            json.dumps(
                dict(
                    preregistration=PREREGISTRATION,
                    corpus_sha256=corpus_sha,
                    registered_plan=registered,
                    jobs=[
                        dict(case=job["case"]["id"], seed=job["seed"]) for job in jobs
                    ],
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    signal.signal(signal.SIGTERM, terminate)
    try:
        pictures = load_pictures(args.i2v_dir, jobs)
        image_backend = None
        if any(job["case"]["mode"] == "t2v" for job in jobs):
            image_backend, image_readiness = image_factory(environ)
            if image_backend is None:
                raise RunRefused("first_frame_backend_unavailable")
        backend, readiness = backend_factory(environ, image_backend)
        if backend is None:
            raise RunRefused(readiness.reason)
        review = review_factory(environ)
        args.out.mkdir(parents=True)
        (args.out / "clips").mkdir(mode=0o700)
    except RunRefused as refused:
        print(json.dumps({"ok": False, "code": refused.code}))
        return 2
    try:
        lock = lock_factory(
            "core",
            owner="video-eval-001",
            purpose=f"{EVAL_ID} wan22-i2v-a14b core-paused",
            expected_seconds=lock_seconds(len(jobs)),
        )
        lock.acquire()
    except mlock.MeasurementLockRefused as refused:
        print(json.dumps({"ok": False, "code": refused.code}))
        return 2
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    records, stop = [], None
    try:
        records = asyncio.run(
            run_all(
                args,
                jobs,
                pictures,
                backend,
                review,
                args.out,
                sampler=sampler,
                health=health,
            )
        )
    except RunRefused as refused:
        stop = refused.code
    finally:
        lock.release()
    summary = summarize(records, len(jobs), gpu_total_mib=gpu_total(args.gpu))
    if stop is not None:
        summary["stopped"] = stop
    write_rating_sheet(args.out, records)
    results = dict(
        preregistration=PREREGISTRATION,
        registered_plan=registered,
        corpus_sha256=corpus_sha,
        model_revisions=sorted(
            {row["model_revision"] for row in records if "model_revision" in row}
        ),
        started=started,
        finished=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        seeds=args.seeds,
        modes=list(args.modes),
        pictures={name: sha256(data) for name, data in sorted(pictures.items())},
        records=records,
        summary=summary,
    )
    write_new(
        args.out / "results.json",
        json.dumps(results, ensure_ascii=False, indent=2).encode(),
    )
    print(json.dumps(dict(ok=stop is None, summary=summary), ensure_ascii=False))
    return 0 if stop is None else 3


if __name__ == "__main__":
    sys.exit(main())
