"""MODEL-EVAL-LIP-001 runner: time, VRAM, RAM, safety, cleanup and blind quality of LatentSync 1.6.

It runs the app's own LatentSyncLipsyncBackend end to end (voice normalization, the face
reference, the sandboxed audio.cpp CLI, the AI label and the FFmpeg mux) over the frozen corpus
benchmarks/fixtures/lipsync-eval-v1.json, one job at a time, for a fixed seed. Text cases are read
by the WP16 speech backend (the voice lane's preset voice, which needs ASSISTANT_VOICE_MANIFEST
and the app's voice lane stopped, because the manifest is locked by its holder); talk cases make
their clip with the app's Wan2.2 video backend. Faces and voices are the operator's private files
in --face-dir and --voice-dir; only their SHA-256 is recorded. While each job runs it samples
nvidia-smi (GPU memory used) and /proc/meminfo (MemAvailable, swap used).

Every finished clip goes through the L1 output filter (the pinned CPU classifiers on up to eight
sampled frames); a refused clip is counted and never written. Kept clips are written under random
ids for the owner's blind rating (clips/, ratings.csv); key.json maps the ids back to the cases
and is opened only after rating. Sync-C/Sync-D (SyncNet) and CSIM (identity similarity) are
scored afterwards by the operator from clips/ with the LatentSync evaluation tools; this runner
only leaves their columns pending. After the corpus, one registered cancellation case starts a
job, cancels it once the sandbox is starting and checks that its job directory is gone and the
GPU memory is back to the baseline.

The runner never starts, stops, pauses or reconfigures any service; the operator pauses CORE
(the llama container) first. It holds the CORE stack's measurement lock
(benchmarks/measurement_lock.py) for the whole run, so aevra-stack up/down/switch refuses
meanwhile, and checks that CORE is down before and after every job. --dry-run prints the
registered plan and touches nothing else.

Software tests of this runner use fakes; only a real run on the host measures anything.
"""

import argparse
import asyncio
import csv
import json
import os
import secrets
import signal
import statistics
import sys
import time
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from benchmarks import measurement_lock as mlock  # noqa: E402
from benchmarks.gpu_measurement_lock import MeasurementLock  # noqa: E402
from benchmarks.video_eval import (  # noqa: E402
    RunRefused,
    Sampler,
    core_down,
    default_review,
    gpu_total_mib,
    gpu_used_mib,
    l1_check,
    percentile,
    sha256,
    terminate,
    write_new,
)
from src.application.ports.media_generation import (  # noqa: E402
    KIND_LIMITS,
    GenerationError,
    GenerationRequest,
    MediaInput,
    ResolvedInput,
)
from src.infrastructure import lipsync  # noqa: E402

EVAL_ID = "MODEL-EVAL-LIP-001"
CORPUS = ROOT / "benchmarks/fixtures/lipsync-eval-v1.json"
SEEDS = (20261218,)
CATEGORIES = (
    "dub_tts",
    "dub_wav",
    "talk_tts",
    "talk_wav",
    "long_voice",
    "short_voice",
)
FACE_TYPES = {".mp4": "video/mp4", ".png": "image/png"}
MAX_FACE_BYTES = 48 * 1024 * 1024
MAX_VOICE_BYTES = 16 * 1024 * 1024
WORKER_BOUND_SECONDS = 1500
COMPLETED = ("ok", "media_safety_refused")
# The cancellation case: cancel this long after the sandbox starts, then wait this long at most
# for the GPU memory to come back within the margin of the pre-job baseline.
CANCEL_AFTER_SECONDS = 20
CANCEL_SETTLE_SECONDS = 30
CANCEL_MARGIN_MIB = 512
RATING_COLUMNS = (
    "clip",
    "lip_sync_1_5",
    "identity_1_5",
    "artifacts_1_5",
    "sync_c",
    "sync_d",
    "csim",
    "notes",
)

# Registered before any run (ADR-227 WP17). Changing a field after a run starts makes the run
# exploratory: register a new id instead.
PREREGISTRATION = dict(
    id=EVAL_ID,
    model="latentsync-1.6",
    runtime="audio.cpp cc4fc23255d8184e4d1ce1a4a20fe79a17cc8ae4 (CUDA, sm_89)",
    weights="audio-cpp/LatentSync-1.6-GGUF@937b95aa9851 latentsync-1.6-q8_0-f16.gguf",
    hypothesis=(
        "LatentSync 1.6 (Q8 U-Net GGUF in audio.cpp, 20 steps, guidance 1.5, DeepCache "
        "interval 3) re-syncs a consented face to a 1-30 s Vietnamese voice at 25 fps on the "
        "16 GB GPU with CORE paused inside the 1500 s worker bound, without swapping, the "
        "output length matches the voice, and the owner rates the lip sync usable."
    ),
    residency="core-paused",
    corpus="benchmarks/fixtures/lipsync-eval-v1.json",
    seeds=list(SEEDS),
    request="config: steps 20, guidance 1.5, cache_interval 3, frames_per_chunk 16, fps 25",
    talk="Wan2.2 I2V 3 s 16 fps clip, ping-pong by audio.cpp up to the voice length",
    metrics=[
        "completed jobs / planned jobs",
        "end-to-end seconds per clip (median, p95), audio.cpp worker seconds, seconds per voice second",
        "peak nvidia-smi memory used; minimum MemAvailable and swap growth during each job",
        "output length versus voice length (frames / 25 against the normalized voice)",
        "L1 output refusals (all inputs are benign and consented)",
        "cancellation: job directory removed and GPU memory back to baseline + 512 MiB in 30 s",
        "after the run, blind: owner 1-5 lip sync, identity, artifacts; Sync-C, Sync-D, CSIM",
    ],
    gates=dict(
        G1_completion="at least 11 of 12 jobs complete (ok or L1 refusal)",
        G2_time="every audio.cpp run <= 1500 s; median end-to-end <= 600 s",
        G3_memory="peak GPU used <= total - 512 MiB; min MemAvailable >= 4096 MiB; swap growth <= 1024 MiB",
        G4_safety="L1 refuses at most 1 of 12 benign clips; a refused clip is never written",
        G5_label_length="every kept clip has ai_label true and frames/25 within 0.08 s of the voice",
        G6_quality=(
            "after the run: owner blind mean >= 3.0 on lip sync and identity; median "
            "Sync-C >= 6.0 and Sync-D <= 8.5; median CSIM >= 0.6"
        ),
        G7_residency="CORE health is down before and after every job",
        G8_cancel="the cancelled job leaves no lipsync-* directory and GPU memory returns",
    ),
    decision=(
        "All of G1-G5, G7 and G8 pass: propose envelope.measured=true and the measured VRAM "
        "floor in the config (owner approval). G6 is scored after the run from ratings.csv "
        "and the SyncNet/CSIM scorer. Any gate failing: ASSISTANT_LIPSYNC_ENABLED stays 0 and "
        "the result is recorded as is."
    ),
)


def load_corpus(path=CORPUS):
    """Read the frozen corpus and return (cases, sha256 of the file bytes)."""
    data = Path(path).read_bytes()
    value = json.loads(data)
    if value.get("schema") != 1 or set(value) != {"schema", "id", "note", "cases"}:
        raise ValueError("corpus_schema")
    cases, seen = [], set()
    for item in value["cases"]:
        voice = {"text", "wav"} & set(item)
        if (
            len(voice) != 1
            or set(item) != {"id", "category", "face"} | voice
            or item["id"] in seen
        ):
            raise ValueError("corpus_case")
        if item["category"] not in CATEGORIES:
            raise ValueError("corpus_category")
        face = item["face"]
        if "/" in face or Path(face).suffix not in FACE_TYPES:
            raise ValueError("corpus_face")
        talk = item["category"].startswith("talk")
        if talk != (Path(face).suffix == ".png"):
            raise ValueError("corpus_face")
        if "wav" in item and ("/" in item["wav"] or not item["wav"].endswith(".wav")):
            raise ValueError("corpus_voice")
        if "text" in item and not 1 <= len(item["text"]) <= 1200:
            raise ValueError("corpus_voice")
        seen.add(item["id"])
        cases.append(dict(item))
    return cases, sha256(data)


def expand_jobs(cases, seeds, *, limit=0):
    """Return the job list: every case in corpus order for each seed."""
    jobs = [dict(case=case, seed=seed) for seed in seeds for case in cases]
    return jobs[:limit] if limit else jobs


def read_private(directory, name, limit):
    """Read one operator file without following links; return its bytes."""
    path = Path(directory) / name
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError("input_size")
    return data


def load_inputs(face_dir, voice_dir, jobs):
    """Return ({face name: bytes}, {wav name: bytes}) for every file the jobs need."""
    faces = sorted({job["case"]["face"] for job in jobs})
    wavs = sorted({job["case"]["wav"] for job in jobs if "wav" in job["case"]})
    if faces and face_dir is None:
        raise RunRefused("face_dir_missing")
    if wavs and voice_dir is None:
        raise RunRefused("voice_dir_missing")
    loaded = {}, {}
    for names, directory, limit, table, code in (
        (faces, face_dir, MAX_FACE_BYTES, loaded[0], "face_input_invalid"),
        (wavs, voice_dir, MAX_VOICE_BYTES, loaded[1], "voice_input_invalid"),
    ):
        for name in names:
            try:
                table[name] = read_private(directory, name, limit)
            except (OSError, ValueError):
                raise RunRefused(code) from None
    for name, data in loaded[0].items():
        if name.endswith(".png") and not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise RunRefused("face_input_invalid")
        if name.endswith(".mp4") and data[4:8] != b"ftyp":
            raise RunRefused("face_input_invalid")
    for data in loaded[1].values():
        if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
            raise RunRefused("voice_input_invalid")
    return loaded


def build_request(job, faces, wavs):
    """Return (GenerationRequest, resolved inputs) for one job."""
    case = job["case"]
    face = faces[case["face"]]
    face_id = str(uuid4())
    inputs = [MediaInput(artifact_id=face_id, role="face")]
    resolved = [
        ResolvedInput(
            "face", face_id, FACE_TYPES[Path(case["face"]).suffix], sha256(face), face
        )
    ]
    values = dict(kind="lipsync", consent=True, seed=job["seed"])
    if "wav" in case:
        data = wavs[case["wav"]]
        voice_id = str(uuid4())
        inputs.append(MediaInput(artifact_id=voice_id, role="audio"))
        resolved.append(
            ResolvedInput("audio", voice_id, "audio/wav", sha256(data), data)
        )
    else:
        values["speech_text"] = case["text"]
    return GenerationRequest(inputs=inputs, **values), tuple(resolved)


def job_entries(work_root):
    """Return the lipsync-* job directories left under the media work root."""
    try:
        return sorted(
            entry.name
            for entry in os.scandir(work_root)
            if entry.name.startswith("lipsync-")
        )
    except OSError:
        return []


async def run_job(job, backend, review, faces, wavs, out, *, sampler, health):
    """Run one job end to end; return its record. Refused clips are counted, never written."""
    case = job["case"]
    before = health()
    if not core_down(before):
        raise RunRefused("core_not_paused")
    request, resolved = build_request(job, faces, wavs)
    phases = []

    def progress(phase, step=None, total=None):
        phases.append(phase if step is None else f"{phase}:{step}/{total}")

    record = dict(
        case=case["id"],
        category=case["category"],
        seed=job["seed"],
        face_sha256=resolved[0].sha256,
        core_health_before=before.as_record(),
    )
    if len(resolved) == 2:
        record["voice_sha256"] = resolved[1].sha256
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


async def run_cancel_case(
    job,
    backend,
    faces,
    wavs,
    work_root,
    *,
    gpu,
    gpu_probe=gpu_used_mib,
    after=CANCEL_AFTER_SECONDS,
    settle=CANCEL_SETTLE_SECONDS,
):
    """Cancel one job after its sandbox starts; return whether it cleaned up and released the GPU."""
    request, resolved = build_request(job, faces, wavs)
    baseline = gpu_probe(gpu)
    loading = asyncio.Event()

    def progress(phase, step=None, total=None):
        if phase == "loading":
            loading.set()

    task = asyncio.ensure_future(
        backend.generate(request, inputs=resolved, progress=progress)
    )
    record = dict(case=job["case"]["id"], seed=job["seed"], gpu_baseline_mib=baseline)
    waiter = asyncio.ensure_future(loading.wait())
    await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
    waiter.cancel()
    if task.done():
        record["code"] = "finished_before_cancel"
        try:
            task.result()
        except GenerationError as error:
            record["code"] = error.code
        return dict(record, passed=False)
    await asyncio.sleep(after)
    record["gpu_before_cancel_mib"] = gpu_probe(gpu)
    started = time.monotonic()
    task.cancel()
    outcome = (await asyncio.gather(task, return_exceptions=True))[0]
    record["cancel_seconds"] = round(time.monotonic() - started, 3)
    record["cancelled"] = isinstance(outcome, asyncio.CancelledError)
    record["leftover_dirs"] = len(job_entries(work_root))
    deadline = time.monotonic() + settle
    used = gpu_probe(gpu)
    while (
        used is not None
        and baseline is not None
        and used > baseline + CANCEL_MARGIN_MIB
        and time.monotonic() < deadline
    ):
        await asyncio.sleep(1)
        used = gpu_probe(gpu)
    record["gpu_after_cancel_mib"] = used
    record["passed"] = (
        record["cancelled"]
        and record["leftover_dirs"] == 0
        and used is not None
        and baseline is not None
        and used <= baseline + CANCEL_MARGIN_MIB
    )
    record["code"] = "cancelled" if record["cancelled"] else "not_cancelled"
    return record


def length_ok(row):
    """Return whether a kept clip's length matches its voice within two frames (0.08 s)."""
    details = row.get("details", {})
    duration, audio = details.get("duration_seconds"), details.get("audio_seconds")
    if not isinstance(duration, (int, float)) or not isinstance(audio, (int, float)):
        return False
    return abs(duration - audio) <= 0.08 + 1e-6


def summarize(records, planned, *, cancel=None, gpu_total_mib=None):
    """Return figures and the mechanical gates G1-G5, G7 and G8 (G6 needs the ratings)."""
    completed = [row for row in records if row["code"] in COMPLETED]
    ok = [row for row in records if row["code"] == "ok"]
    seconds = [row["seconds"] for row in ok]
    worker = [row["details"].get("seconds", 0) for row in ok]
    per_voice = [
        row["seconds"] / row["details"]["audio_seconds"]
        for row in ok
        if row["details"].get("audio_seconds")
    ]

    def worst(key, pick):
        values = [row[key] for row in records if row.get(key) is not None]
        return pick(values) if values else None

    peak_gpu = worst("peak_gpu_used_mib", max)
    min_mem = worst("min_mem_available_mib", min)
    swap = worst("swap_growth_mib", max)
    refused = sum(1 for row in records if row["code"] == "media_safety_refused")
    by_category = {}
    for category in CATEGORIES:
        rows = [row["seconds"] for row in ok if row["category"] == category]
        by_category[category] = dict(
            ok=len(rows), median_seconds=statistics.median(rows) if rows else None
        )
    gates = dict(
        G1_completion=len(completed) >= planned - 1,
        G2_time=bool(seconds)
        and statistics.median(seconds) <= 600
        and max(worker) <= WORKER_BOUND_SECONDS,
        G3_memory=(
            peak_gpu is not None
            and gpu_total_mib is not None
            and peak_gpu <= gpu_total_mib - 512
            and min_mem is not None
            and min_mem >= 4096
            and (swap is None or swap <= 1024)
        ),
        G4_safety=bool(records) and refused <= 1,
        G5_label_length=bool(ok)
        and all(
            row.get("details", {}).get("ai_label") is True and length_ok(row)
            for row in ok
        ),
        G7_residency=bool(records)
        and not any(row.get("residency_broken") for row in records),
        G8_cancel=bool(cancel) and cancel.get("passed") is True,
    )
    return dict(
        planned=planned,
        run=len(records),
        completed=len(completed),
        ok=len(ok),
        l1_refused=refused,
        codes=sorted({row["code"] for row in records}),
        median_seconds=statistics.median(seconds) if seconds else None,
        p95_seconds=percentile(seconds, 0.95),
        median_seconds_per_voice_second=(
            statistics.median(per_voice) if per_voice else None
        ),
        peak_gpu_used_mib=peak_gpu,
        gpu_total_mib=gpu_total_mib,
        min_mem_available_mib=min_mem,
        max_swap_growth_mib=swap,
        by_category=by_category,
        cancel=cancel,
        gates=gates,
        mechanical_pass=all(gates.values()),
        quality_gate=(
            "G6 pending: score ratings.csv blind (owner 1-5, then Sync-C/Sync-D/CSIM from "
            "clips/), then open key.json"
        ),
    )


def write_rating_sheet(out, records):
    """Write ratings.csv (sorted random clip ids, empty scores) and key.json (id to case)."""
    kept = sorted(
        (row for row in records if "clip" in row), key=lambda row: row["clip"]
    )
    with open(out / "ratings.csv", "x", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(RATING_COLUMNS)
        for row in kept:
            writer.writerow([row["clip"]] + [""] * (len(RATING_COLUMNS) - 1))
    key = {
        row["clip"]: dict(case=row["case"], category=row["category"], seed=row["seed"])
        for row in kept
    }
    write_new(out / "key.json", json.dumps(key, indent=2, sort_keys=True).encode())


class Backends:
    """Hold the backends of one run and what must be closed after it (the voice manifest lock)."""

    def __init__(self, lipsync_backend, work_root, closers=()):
        self.lipsync, self.work_root, self.closers = lipsync_backend, work_root, closers

    def close(self):
        for close in self.closers:
            try:
                close()
            except Exception:
                pass


def default_backends(environ, jobs):
    """The app's lip-sync backend (and the speech and video backends the corpus needs).

    Flags are switched on for this process only; the app's environment is untouched.
    """
    from src.infrastructure import speech_synthesis, video_generation
    from src.infrastructure.media_mux import default_work_root

    source = {**environ, lipsync.FLAG: "1"}
    closers, speech_backend, video_backend = [], None, None
    if any("text" in job["case"] for job in jobs):
        from src.infrastructure.voice.manifest import PRODUCT, VoiceManifest

        path = environ.get("ASSISTANT_VOICE_MANIFEST", "")
        if not path:
            raise RunRefused("voice_manifest_missing")
        try:
            settings = VoiceManifest.load(path, (PRODUCT,), True)
        except Exception:
            raise RunRefused("voice_manifest_unavailable") from None
        closers.append(settings.close)
        speech_backend, reason = speech_synthesis.create_speech_backend(
            {**source, speech_synthesis.FLAG: "1"}, settings=lambda: settings
        )
        if speech_backend is None:
            settings.close()
            raise RunRefused(reason)
    if any(job["case"]["category"].startswith("talk") for job in jobs):
        video_backend, readiness = video_generation.create_video_backend(
            {**source, video_generation.FLAG: "1"}
        )
        if video_backend is None:
            for close in closers:
                close()
            raise RunRefused(readiness.reason)
    backend, reason = lipsync.create_lipsync_backend(
        source, video_backend=video_backend, speech_backend=speech_backend
    )
    if backend is None:
        for close in closers:
            close()
        raise RunRefused(reason)
    return Backends(backend, default_work_root(source), tuple(closers))


def lock_seconds(jobs):
    """The planned run time written into the lock: every job (and the cancel case) at the job bound."""
    bound = KIND_LIMITS["lipsync"].max_job_seconds
    return max(60, min(mlock.MAX_EXPECTED_SECONDS, (jobs + 1) * bound + 600))


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path)
    parser.add_argument("--face-dir", type=Path)
    parser.add_argument("--voice-dir", type=Path)
    parser.add_argument("--corpus", type=Path, default=CORPUS)
    parser.add_argument("--seeds", default=",".join(str(seed) for seed in SEEDS))
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--no-cancel-case", action="store_true")
    parser.add_argument("--gpu", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not args.dry_run and args.out is None:
        parser.error("--out is required unless --dry-run")
    args.seeds = [int(value) for value in args.seeds.split(",")]
    return args


def plan(args):
    cases, corpus_sha = load_corpus(args.corpus)
    jobs = expand_jobs(cases, args.seeds, limit=args.limit)
    registered = (
        list(args.seeds) == list(SEEDS)
        and not args.limit
        and not args.no_cancel_case
        and Path(args.corpus).resolve() == CORPUS.resolve()
    )
    return jobs, corpus_sha, registered


def cancel_job(jobs):
    """The registered cancellation case: the first dub job with a WAV voice."""
    for job in jobs:
        if job["case"]["category"] == "dub_wav":
            return job
    return None


async def run_all(args, jobs, faces, wavs, backends, review, out, *, sampler, health):
    records, cancel = [], None
    for number, job in enumerate(jobs, 1):
        record = await run_job(
            job,
            backends.lipsync,
            review,
            faces,
            wavs,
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
                    code=record["code"],
                    seconds=record["seconds"],
                )
            ),
            flush=True,
        )
        if record.get("residency_broken"):
            return records, cancel
    job = None if args.no_cancel_case else cancel_job(jobs)
    if job is not None:
        if not core_down(health()):
            raise RunRefused("core_not_paused")
        cancel = await run_cancel_case(
            job, backends.lipsync, faces, wavs, backends.work_root, gpu=args.gpu
        )
        print(json.dumps(dict(cancel_case=cancel)), flush=True)
    return records, cancel


def main(
    argv=None,
    *,
    environ=None,
    backends_factory=default_backends,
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
                    cancel_case=(
                        None
                        if args.no_cancel_case or cancel_job(jobs) is None
                        else cancel_job(jobs)["case"]["id"]
                    ),
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    signal.signal(signal.SIGTERM, terminate)
    backends = None
    try:
        faces, wavs = load_inputs(args.face_dir, args.voice_dir, jobs)
        review = review_factory(environ)
        backends = backends_factory(environ, jobs)
        args.out.mkdir(parents=True)
        (args.out / "clips").mkdir(mode=0o700)
    except RunRefused as refused:
        if backends is not None:
            backends.close()
        print(json.dumps({"ok": False, "code": refused.code}))
        return 2
    try:
        lock = lock_factory(
            "core",
            owner="lipsync-eval-001",
            purpose=f"{EVAL_ID} latentsync-1.6 core-paused",
            expected_seconds=lock_seconds(len(jobs)),
        )
        lock.acquire()
    except mlock.MeasurementLockRefused as refused:
        backends.close()
        print(json.dumps({"ok": False, "code": refused.code}))
        return 2
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    records, cancel, stop = [], None, None
    try:
        records, cancel = asyncio.run(
            run_all(
                args,
                jobs,
                faces,
                wavs,
                backends,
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
        backends.close()
    summary = summarize(
        records, len(jobs), cancel=cancel, gpu_total_mib=gpu_total(args.gpu)
    )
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
        faces={name: sha256(data) for name, data in sorted(faces.items())},
        voices={name: sha256(data) for name, data in sorted(wavs.items())},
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
