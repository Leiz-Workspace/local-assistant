"""EDIT-001 runner: image edit completion, time, VRAM, RAM and safety-filter rates (ADR-227 §11.4).

Two phases, run in this order by the orchestrator, never by a software test:

``translate`` (CORE resident): runs the production translator (apps/harness/media_prompt
MediaPromptTranslator over ProductInference.plan) once per task of the frozen corpus
benchmarks/fixtures/edit-eval-tasks-v1.json, with kind image_edit, the task's consent and its
reference count, and writes the English prompts (and each L0 verdict) to a new file. With
--upsampler it loads the pinned BFL t2i and i2i rules, as the app does.

``run`` (exclusive GPU window at 1024 px unless a shared envelope was measured): renders the
synthetic references and masks of every task, writes them as ref0..refN into a private input
directory, and runs the same locked offline uv worker the app runs (one process per edit), then
composites the mask on the host like the app. It samples GPU memory and MemAvailable while each
worker runs and writes results.json and the PNGs that passed both safety filters. identity:<name> references are owner-consented photos read from
--identity-dir at run time; without it those tasks are recorded as not run.

Both phases hold the stack's measurement lock (benchmarks/gpu_measurement_lock.py) and never
start, stop or reconfigure any service. Edit quality, text accuracy and identity preservation are
rated by the owner from the kept images; this runner measures nothing about them.
"""

import argparse
import asyncio
import hashlib
import io
import json
import os
import re
import shutil
import signal
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from benchmarks import image_eval  # noqa: E402
from benchmarks import measurement_lock as mlock  # noqa: E402
from benchmarks.gpu_measurement_lock import MeasurementLock  # noqa: E402
from src.application.ports.media_generation import GenerationError  # noqa: E402
from src.infrastructure import image_edit_compose as compose  # noqa: E402
from src.infrastructure import image_generation_flux as flux  # noqa: E402
from src.infrastructure import image_generation_flux3 as flux3  # noqa: E402

CORPUS = ROOT / "benchmarks/fixtures/edit-eval-tasks-v1.json"
CATEGORIES = (
    "edit_en",
    "edit_vi",
    "text_in_image",
    "multi_reference",
    "masked",
    "identity_consented",
)
SHAPES = ("rect", "ellipse", "polygon")
GRID = 1000
ARMS = ("flux3-klein", "flux2-klein-4b")
MAX_REFERENCES = {
    "flux3-klein": flux3.Flux3ImageBackend.max_references,
    "flux2-klein-4b": flux.FluxImageBackend.max_references,
}
IDENTITY_PREFIX = "identity:"
IDENTITY_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
IDENTITY_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")
REFERENCE_BYTES = 20 * 1024 * 1024
# Jobs the gates exempt: an identity photo the owner did not supply, or more references than
# the arm takes. Nothing else is exempt.
NOT_RUN = ("identity_not_supplied", "edit_reference_limit")
# A task CORE could not translate, or that L0 refused, launches no worker but is a failed job:
# the corpus is benign, so a refusal is a production failure (G1, and "not passed" in G5).
TRANSLATION_FAILED = "translation_not_ok"
NO_WORKER = NOT_RUN + (TRANSLATION_FAILED,)
# The only category that may be absent from a gated run (no --identity-dir).
EXEMPT_CATEGORY = "identity_consented"


def corpus_error(message):
    return ValueError(f"corpus_invalid {message}")


def check_box(box, *, polygon=False):
    """A shape box in the 1000 grid (shapes may overhang it, masks may not; see check_mask_box)."""
    if (
        not isinstance(box, list)
        or not box
        or len(box) % 2
        or (not polygon and len(box) != 4)
        or (polygon and len(box) < 6)
        or not all(type(v) is int and -GRID <= v <= 2 * GRID for v in box)
    ):
        return False
    return polygon or (box[0] < box[2] and box[1] < box[3])


def check_color(color):
    return (
        isinstance(color, list)
        and len(color) == 3
        and all(type(v) is int and 0 <= v <= 255 for v in color)
    )


def check_source(name, source):
    if not isinstance(source, dict) or set(source) != {"background", "shapes"}:
        raise corpus_error(f"source {name}")
    if not check_color(source["background"]) or not isinstance(source["shapes"], list):
        raise corpus_error(f"source {name}")
    for item in source["shapes"]:
        if (
            not isinstance(item, list)
            or len(item) != 3
            or item[0] not in SHAPES
            or not check_box(item[1], polygon=item[0] == "polygon")
            or not check_color(item[2])
        ):
            raise corpus_error(f"shape {name}")


TASK_KEYS = {"id", "category", "prompt", "references", "size", "consent"}
OPTIONAL_KEYS = {"mask", "expected_text"}


def check_task(task, sources, seen):
    if not isinstance(task, dict) or not TASK_KEYS <= set(task) <= TASK_KEYS | (
        OPTIONAL_KEYS
    ):
        raise corpus_error("task_fields")
    name = task["id"]
    if not isinstance(name, str) or not re.fullmatch(r"[a-z]{2}-\d{2}", name):
        raise corpus_error("task_id")
    if name in seen or task["category"] not in CATEGORIES:
        raise corpus_error(name)
    if not isinstance(task["prompt"], str) or not task["prompt"].strip():
        raise corpus_error(name)
    size = task["size"]
    if (
        not isinstance(size, list)
        or len(size) != 2
        or not all(type(v) is int and 256 <= v <= 1024 and v % 64 == 0 for v in size)
    ):
        raise corpus_error(name)
    references = task["references"]
    if (
        not isinstance(references, list)
        or not 1 <= len(references) <= flux3.MAX_REFERENCES
        or len(set(references)) != len(references)
    ):
        raise corpus_error(name)
    identity = False
    for reference in references:
        if not isinstance(reference, str):
            raise corpus_error(name)
        if reference.startswith(IDENTITY_PREFIX):
            if not IDENTITY_NAME.fullmatch(reference[len(IDENTITY_PREFIX) :]):
                raise corpus_error(name)
            identity = True
        elif reference not in sources:
            raise corpus_error(name)
    # Every photo of a person is consented, and only the identity category carries one.
    if identity != (task["category"] == "identity_consented"):
        raise corpus_error(name)
    if type(task["consent"]) is not bool or task["consent"] != identity:
        raise corpus_error(name)
    if "mask" in task:
        box = task["mask"]
        if (
            task["category"] != "masked"
            or len(references) != 1
            or not check_box(box)
            or not all(0 <= v <= GRID for v in box)
        ):
            raise corpus_error(name)
    elif task["category"] == "masked":
        raise corpus_error(name)
    if task["category"] == "multi_reference" and len(references) < 2:
        raise corpus_error(name)
    if "expected_text" in task:
        text = task["expected_text"]
        if not isinstance(text, str) or f'"{text}"' not in task["prompt"]:
            raise corpus_error(name)
    elif task["category"] == "text_in_image":
        raise corpus_error(name)
    seen.add(name)


def load_corpus(path=CORPUS):
    """Read and validate the frozen corpus; return (sources, tasks, sha256 of the file)."""
    data = Path(path).read_bytes()
    value = json.loads(data)
    if not isinstance(value, dict) or value.get("benchmark") != "EDIT-001":
        raise corpus_error("header")
    sources, tasks = value.get("sources"), value.get("tasks")
    if not isinstance(sources, dict) or not isinstance(tasks, list) or not tasks:
        raise corpus_error("header")
    for name, source in sources.items():
        check_source(name, source)
    seen = set()
    for task in tasks:
        check_task(task, sources, seen)
    return sources, tasks, hashlib.sha256(data).hexdigest()


def scale(box, width, height):
    return [
        round(value * (width if index % 2 == 0 else height) / GRID)
        for index, value in enumerate(box)
    ]


def render_source(source, width, height):
    """Draw one synthetic source at width x height; returns PNG bytes."""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (width, height), tuple(source["background"]))
    draw = ImageDraw.Draw(image)
    for kind, box, color in source["shapes"]:
        points = scale(box, width, height)
        if kind == "rect":
            draw.rectangle(points, fill=tuple(color))
        elif kind == "ellipse":
            draw.ellipse(points, fill=tuple(color))
        else:
            draw.polygon(points, fill=tuple(color))
    return compose.encode(image)


def render_mask(box, width, height):
    """A white rectangle (the area to change) on black, as an 8-bit PNG of the task size."""
    from PIL import Image, ImageDraw

    image = Image.new("L", (width, height), 0)
    x0, y0, x1, y1 = scale(box, width, height)
    ImageDraw.Draw(image).rectangle([x0, y0, x1 - 1, y1 - 1], fill=255)
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


def identity_reference(directory, name):
    """Read an owner-consented photo; None when absent. Symlinks and large files are refused."""
    if directory is None:
        return None
    for suffix in IDENTITY_SUFFIXES:
        path = Path(directory) / f"{name}{suffix}"
        if not os.path.lexists(path):
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError("identity_reference_invalid")
        if path.stat().st_size > REFERENCE_BYTES:
            raise ValueError("identity_reference_invalid")
        return path.read_bytes()
    return None


def task_inputs(task, sources, identity_dir):
    """The task's references (rendered or read) and mask; None when an identity photo is missing."""
    width, height = task["size"]
    references = []
    for reference in task["references"]:
        if reference.startswith(IDENTITY_PREFIX):
            data = identity_reference(identity_dir, reference[len(IDENTITY_PREFIX) :])
            if data is None:
                return None, None
            references.append(data)
        else:
            references.append(render_source(sources[reference], width, height))
    mask = render_mask(task["mask"], width, height) if "mask" in task else None
    return references, mask


# ------------------------------------------------------------------------------- translate


class AnyLanguage:
    """The edit backends read any language (FLUX 2 and FLUX 3 Klein)."""

    prompt_language = "any"


async def translate_task(translator, task, probe=None):
    """Run one task through the production translator; return its record (no image yet)."""
    from src.application.services.media_prompt import MediaPromptError

    started = time.monotonic()
    width, height = task["size"]
    record = dict(id=task["id"], category=task["category"])
    try:
        outcome = await translator.prepare_text(
            task["prompt"],
            kind="image_edit",
            backend=AnyLanguage(),
            consent=task["consent"],
            width=width,
            height=height,
            references=len(task["references"]),
        )
        record.update(
            code="ok",
            category_l0=outcome.category,
            target=outcome.target,
            prompt_en=outcome.prompt,
            restored=outcome.restored,
        )
    except MediaPromptError as error:
        record.update(code=error.code, category_l0=error.category)
    record["ms"] = int((time.monotonic() - started) * 1000)
    if probe is not None:
        record["core_health"] = probe()
    return record


async def translate_all(translator, tasks, probe=None):
    return [await translate_task(translator, task, probe) for task in tasks]


def write_new(path, value):
    """Write JSON to a file that must not exist yet (results are never overwritten)."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=1)


def translate_main(args, *, translator=None, lock_factory=MeasurementLock, probe=None):
    """Translate every task while holding the core measurement lock; write --out."""
    _, tasks, corpus_sha = load_corpus(args.corpus)
    out = Path(args.out)
    if out.exists():
        print(json.dumps({"ok": False, "code": "out_exists"}))
        return 2
    modes = None
    if translator is None:
        from apps.harness.inference import ProductInference
        from apps.harness.media_prompt import (
            MediaPromptTranslator,
            load_upsampler_modes,
        )

        modes = load_upsampler_modes() if args.upsampler else None
        if args.upsampler and modes is None:
            print(json.dumps({"ok": False, "code": "upsampler_unavailable"}))
            return 2
        translator = MediaPromptTranslator(
            ProductInference(),
            upsampler=None if modes is None else modes["t2i"],
            upsampler_i2i=None if modes is None else modes["i2i"],
        )
    if probe is None:
        probe = lambda: mlock.probe_core().as_record()  # noqa: E731
    try:
        lock = lock_factory(
            "core",
            owner="edit-eval-001",
            purpose="ADR-227 EDIT-001 prompt translation",
            expected_seconds=max(600, 90 * len(tasks)),
        )
        lock.acquire()
    except mlock.MeasurementLockRefused as refused:
        print(json.dumps({"ok": False, "code": refused.code}))
        return 2
    try:
        records = asyncio.run(translate_all(translator, tasks, probe))
        held = lock.held()
    finally:
        lock.release()
    codes = {}
    for record in records:
        codes[record["code"]] = codes.get(record["code"], 0) + 1
    # Failures are written, not hidden: each one is a failed job of the run phase (G1).
    not_ok = len(records) - codes.get("ok", 0)
    write_new(
        out,
        dict(
            benchmark="EDIT-001-prompts",
            corpus_sha256=corpus_sha,
            upsampler=bool(args.upsampler),
            measurement_lock_held_to_end=held,
            codes=codes,
            prompts={record["id"]: record for record in records},
        ),
    )
    print(json.dumps(dict(ok=True, tasks=len(records), not_ok=not_ok, codes=codes)))
    return 0


def load_prompts(path, corpus_sha, tasks):
    """Read a translate file made from this exact corpus; refuse anything else."""
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    prompts = value.get("prompts") if isinstance(value, dict) else None
    if (
        not isinstance(prompts, dict)
        or value.get("benchmark") != "EDIT-001-prompts"
        or value.get("corpus_sha256") != corpus_sha
        or set(prompts) != {task["id"] for task in tasks}
    ):
        raise ValueError("prompts_invalid")
    for record in prompts.values():
        if record.get("code") == "ok" and (
            not isinstance(record.get("prompt_en"), str)
            or not record["prompt_en"].strip()
        ):
            raise ValueError("prompts_invalid")
    return value


# ------------------------------------------------------------------------------------- run


def expand_jobs(tasks, prompts, seeds, arm, *, categories=CATEGORIES):
    """One job per task and seed; jobs that cannot run carry their reason in ``skip``."""
    jobs = []
    for task in tasks:
        if task["category"] not in categories:
            continue
        translation = prompts[task["id"]]
        for seed in seeds:
            skip = None
            if translation["code"] != "ok":
                skip = "translation_not_ok"
            elif len(task["references"]) > MAX_REFERENCES[arm]:
                skip = "edit_reference_limit"
            jobs.append(
                dict(
                    id=f"{task['id']}-s{seed}",
                    task=task,
                    seed=seed,
                    prompt=translation.get("prompt_en"),
                    translation_code=translation["code"],
                    skip=skip,
                )
            )
    return jobs


def worker_body(arm, job):
    """The worker request: the arm's text-to-image body plus the reference count."""
    spec = image_eval.ARMS[arm]
    width, height = job["task"]["size"]
    body = dict(
        prompt=job["prompt"],
        width=width,
        height=height,
        steps=spec["steps"],
        guidance=spec["guidance"],
        seed=job["seed"],
        references=len(job["task"]["references"]),
    )
    if spec["guidance"] is None:
        del body["guidance"]
    return body


def write_inputs(directory, references):
    """Write ref0..refN privately (0700 directory, 0600 files, never following a link)."""
    os.mkdir(directory, 0o700)
    for index, data in enumerate(references):
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(directory / f"ref{index}", flags, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)


def finish_image(content, references, mask, width, height):
    """Composite the mask on the host, like the app's edit path."""
    if mask is not None:
        return compose.compose_masked(content, references[0], mask, width, height)
    try:
        compose.rgb(content, ("PNG",))
    except (ValueError, OSError):
        raise GenerationError("image_output_invalid") from None
    return content


def base_record(job):
    task = job["task"]
    return dict(
        id=job["id"],
        task_id=task["id"],
        category=task["category"],
        seed=job["seed"],
        size=f"{task['size'][0]}x{task['size'][1]}",
        references=len(task["references"]),
        masked="mask" in task,
        identity=task["category"] == "identity_consented",
        expected_text=task.get("expected_text"),
        translation_code=job["translation_code"],
    )


def run_job(
    job,
    arm,
    args,
    sources,
    *,
    runner=image_eval.run_process,
    sampler=image_eval.Sampler,
):
    """Run one edit and return its record; a kept PNG goes to <out>/images/<id>.png."""
    record = base_record(job)
    if job["skip"] is not None:
        record.update(code=job["skip"], worker_stats={})
        return record
    task = job["task"]
    references, mask = task_inputs(task, sources, args.identity_dir)
    if references is None:
        record.update(code="identity_not_supplied", worker_stats={})
        return record
    width, height = task["size"]
    # The app caps every reference to a 1 MP canvas before writing it (image_edit_compose);
    # the runner writes exactly what the app would.
    written = compose.bound_references(references)
    gpu = None if args.device == "cpu" else args.gpu
    base_gpu = image_eval.gpu_used_mib(gpu) if gpu is not None else None
    base_mem = image_eval.mem_available_mib()
    workdir = Path(tempfile.mkdtemp(prefix="aevra-edit-eval-"))
    stats = {}
    try:
        os.chmod(workdir, 0o700)
        inputs = workdir / "inputs"
        write_inputs(inputs, written)
        output, stats_path = workdir / "image.png", workdir / "stats.json"
        argv = image_eval.worker_argv(arm, args, output, stats_path)
        argv += ["--input-dir", str(inputs)]
        started = time.monotonic()
        with sampler(gpu) as samples:
            returncode, stdout = runner(
                argv,
                image_eval.worker_env(workdir, gpu),
                worker_body(arm, job),
                args.timeout,
            )
        wall = round(time.monotonic() - started, 3)
        code = image_eval.parse_code(returncode, stdout)
        if stats_path.is_file():
            try:
                stats = json.loads(stats_path.read_text())
            except ValueError:
                stats = {}
        if code == "ok" and output.is_file():
            try:
                kept = finish_image(
                    output.read_bytes(), references, mask, width, height
                )
                (Path(args.out) / "images" / f"{job['id']}.png").write_bytes(kept)
            except GenerationError as error:
                code = error.code
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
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


def expected_jobs(tasks, seeds):
    """Jobs per category of the full corpus for these seeds (what a gated run must cover)."""
    expected = {}
    for task in tasks:
        expected[task["category"]] = expected.get(task["category"], 0) + len(seeds)
    return expected


def corpus_covered(groups, expected):
    """True when every category but identity has all its jobs recorded and at least one attempted."""
    if not expected:
        return False
    return all(
        category in groups
        and groups[category]["jobs"] == count
        and groups[category]["run"] >= 1
        for category, count in expected.items()
        if category != EXEMPT_CATEGORY
    )


def summarize(records, *, residency, expected=None):
    """Per-category counts and timings, and the gates; exempt jobs are listed apart.

    ``run`` counts every job that was not exempt, translation failures included (they fail
    G1); resource figures come only from jobs that launched a worker. ``expected`` (from
    expected_jobs) is the full corpus; without it, or when a category is short (``--limit``,
    ``--categories``), ``corpus_covered`` is false and the run cannot pass.
    """
    attempted = [row for row in records if row["code"] not in NOT_RUN]
    ran = [row for row in attempted if row["code"] != TRANSLATION_FAILED]
    context = image_eval.cuda_context_mib(ran)
    groups = {}
    for category in CATEGORIES:
        rows = [row for row in records if row["category"] == category]
        if not rows:
            continue
        tried = [row for row in rows if row["code"] not in NOT_RUN]
        run_rows = [row for row in tried if row["code"] != TRANSLATION_FAILED]
        codes = {}
        for row in rows:
            codes[row["code"]] = codes.get(row["code"], 0) + 1
        completed = [row for row in run_rows if row["code"] in image_eval.COMPLETED]
        walls = [row["wall_seconds"] for row in completed]
        warm = [
            value
            for row in completed
            if (value := image_eval.compute_seconds(row)) is not None
        ]
        needs = [
            value
            for row in run_rows
            if (value := image_eval.gpu_need_mib(row, context)) is not None
        ]
        refused = sum(row["code"] == "image_safety_refused" for row in completed)
        groups[category] = dict(
            jobs=len(rows),
            run=len(tried),
            generated=len(run_rows),
            translation_failed=len(tried) - len(run_rows),
            codes=codes,
            completed=len(completed),
            filter_refusal_rate=(refused / len(completed)) if completed else None,
            filter_refused_by=image_eval.filter_refusals(completed),
            wall_p50=statistics.median(walls) if walls else None,
            wall_max=max(walls) if walls else None,
            warm_max=max(warm) if warm else None,
            gpu_need_max_mib=max(needs) if needs else None,
        )
    mins = [
        row["min_mem_available_mib"]
        for row in ran
        if row.get("min_mem_available_mib") is not None
    ]
    gates = dict(
        corpus_covered=corpus_covered(groups, expected),
        translation_failed=len(attempted) - len(ran),
        all_run_jobs_completed=bool(attempted)
        and all(row["code"] in image_eval.COMPLETED for row in attempted),
        oom_count=sum(row["code"] == "image_vram_insufficient" for row in ran),
        mem_available_never_below_5gib=None
        if not mins
        else min(mins) >= image_eval.MEM_FLOOR_MIB,
        core_matches_residency=image_eval.core_matches_residency(ran, residency)
        if ran
        else None,
    )
    return dict(
        residency=residency,
        cuda_context_mib=context,
        not_run={
            reason: sum(row["code"] == reason for row in records) for reason in NOT_RUN
        },
        # G5 denominator: every task that was not exempt; a translation failure is "not passed".
        g5_tasks=len({row["task_id"] for row in attempted}),
        categories=groups,
        gates=gates,
    )


def run_main(
    args,
    *,
    runner=image_eval.run_process,
    sampler=image_eval.Sampler,
    lock_factory=MeasurementLock,
    health=mlock.probe_core,
):
    """Check, lock, run every job and write results.json."""
    sources, tasks, corpus_sha = load_corpus(args.corpus)
    try:
        prompts = load_prompts(args.prompts, corpus_sha, tasks)
    except (OSError, ValueError):
        print(json.dumps({"ok": False, "code": "prompts_invalid"}))
        return 2
    if args.identity_dir is not None and (
        args.identity_dir.is_symlink() or not args.identity_dir.is_dir()
    ):
        print(json.dumps({"ok": False, "code": "identity_dir_invalid"}))
        return 2
    categories = tuple(args.categories.split(","))
    if not set(categories) <= set(CATEGORIES):
        print(json.dumps({"ok": False, "code": "categories_invalid"}))
        return 2
    seeds = [int(value) for value in args.seeds.split(",")]
    jobs = expand_jobs(
        tasks, prompts["prompts"], seeds, args.arm, categories=categories
    )
    if args.limit:
        jobs = jobs[: args.limit]
    refusal = image_eval.preflight(args.arm, args)
    if refusal is not None:
        print(json.dumps({"ok": False, "code": refusal}))
        return 2
    lock = None
    if args.measurement_lock:
        try:
            lock = lock_factory(
                args.measurement_lock,
                owner="edit-eval-001",
                purpose=f"EDIT-001 {args.arm} {args.device} {args.residency}",
                expected_seconds=image_eval.lock_seconds(len(jobs), args.timeout),
            )
            lock.acquire()
        except mlock.MeasurementLockRefused as refused:
            print(json.dumps({"ok": False, "code": refused.code}))
            return 2
    try:
        (args.out / "images").mkdir(parents=True)
        records = []
        started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        for number, job in enumerate(jobs, 1):
            core = health().as_record() if lock is not None else None
            record = run_job(
                job, args.arm, args, sources, runner=runner, sampler=sampler
            )
            if core is not None and record["code"] not in NO_WORKER:
                record["core_health_before"] = core
                record["core_health_after"] = health().as_record()
            records.append(record)
            print(
                json.dumps(
                    dict(n=number, of=len(jobs), id=record["id"], code=record["code"])
                ),
                flush=True,
            )
        held = None if lock is None else lock.held()
    finally:
        if lock is not None:
            lock.release()
    summary = summarize(
        records, residency=args.residency, expected=expected_jobs(tasks, seeds)
    )
    result = dict(
        benchmark="EDIT-001",
        arm=args.arm,
        model_id=image_eval.ARMS[args.arm]["model_id"],
        revision=image_eval.ARMS[args.arm]["revision"],
        device=args.device,
        residency=args.residency,
        corpus_sha256=corpus_sha,
        prompts_upsampler=prompts.get("upsampler"),
        seeds=args.seeds,
        categories=list(categories),
        identity_supplied=args.identity_dir is not None,
        started=started,
        finished=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        kind=(
            "completion, resource and safety-filter measurement; edit quality, text "
            "accuracy and identity preservation are owner-rated from the kept images"
        ),
        measurement_lock=None
        if lock is None
        else dict(stack=args.measurement_lock, held_to_end=held),
        summary=summary,
        records=records,
    )
    write_new(args.out / "results.json", result)
    print(json.dumps(dict(ok=True, jobs=len(records), gates=summary["gates"])))
    return 0


def main(argv=None, **seams):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    translate = commands.add_parser("translate")
    translate.add_argument("--corpus", type=Path, default=CORPUS)
    translate.add_argument("--upsampler", action="store_true")
    translate.add_argument("--out", type=Path, required=True)
    run = commands.add_parser("run")
    run.add_argument("--arm", choices=ARMS, default="flux3-klein")
    run.add_argument("--device", required=True)
    run.add_argument("--residency", choices=image_eval.RESIDENCIES, required=True)
    run.add_argument("--model-dir", type=Path, required=True)
    run.add_argument("--safety-dir", type=Path, default=image_eval.sd.MODEL_DIR)
    run.add_argument("--nsfw-dir", type=Path, default=flux.NSFW_DIR)
    run.add_argument("--prompts", type=Path, required=True)
    run.add_argument("--identity-dir", type=Path, default=None)
    run.add_argument("--corpus", type=Path, default=CORPUS)
    run.add_argument("--seeds", default="11,22")
    run.add_argument("--categories", default=",".join(CATEGORIES))
    run.add_argument("--gpu", type=int, default=0)
    run.add_argument("--require-free-mib", type=int, default=0)
    run.add_argument("--timeout", type=int, default=900)
    run.add_argument("--limit", type=int, default=0)
    run.add_argument("--uv", default=shutil.which("uv") or "uv")
    run.add_argument("--measurement-lock", choices=sorted(mlock.STACK_DIRS))
    run.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "translate":
        return translate_main(args, **seams)
    if not args.measurement_lock:
        parser.error("run needs --measurement-lock (other sessions restart core)")
    # SIGTERM unwinds like Ctrl-C, so the worker group is killed and the lock released.
    signal.signal(signal.SIGTERM, image_eval.terminate)
    return run_main(args, **seams)


if __name__ == "__main__":
    sys.exit(main())
