"""Software tests of the EDIT-001 runner with fake workers, translators and locks; nothing is measured."""

import io
import json
import os
import stat
from pathlib import Path

import pytest
from PIL import Image

from benchmarks import edit_eval, image_eval
from benchmarks.tests.test_image_eval import FakeLock, FakeSampler, healthy
from src.infrastructure import image_edit_compose as compose
from src.application.services.media_prompt import MediaPromptError

CATEGORY_COUNTS = dict(
    edit_en=8,
    edit_vi=8,
    text_in_image=6,
    multi_reference=6,
    masked=4,
    identity_consented=4,
)


def test_frozen_corpus_has_36_public_tasks_in_six_categories():
    sources, tasks, sha = edit_eval.load_corpus()
    assert len(tasks) == 36 and len(sha) == 64 and len(sources) == 16
    counts = {}
    for task in tasks:
        counts[task["category"]] = counts.get(task["category"], 0) + 1
    assert counts == CATEGORY_COUNTS
    assert all(not task["prompt"].isascii() for task in tasks if task["id"][:2] == "vi")
    sizes = sorted(len(task["references"]) for task in tasks)
    # The 4-reference FLUX.2 limit and the 10-reference FLUX 3 limit are both exercised.
    assert sizes[-1] == 10 and 4 in sizes and 5 in sizes
    texts = [task["expected_text"] for task in tasks if "expected_text" in task]
    assert "Phở bò Hà Nội" in texts and any(text.isascii() for text in texts)
    identity = [task for task in tasks if task["category"] == "identity_consented"]
    assert all(task["consent"] for task in identity)
    assert not any(task["consent"] for task in tasks if task not in identity)


def mutate(change):
    def apply(value):
        change(value)
        return value

    return apply


@pytest.mark.parametrize(
    "change",
    [
        mutate(lambda v: v["tasks"][0].update(category="other")),
        mutate(lambda v: v["tasks"][0].update(prompt=" ")),
        mutate(lambda v: v["tasks"][0].update(id="en-02")),
        mutate(lambda v: v["tasks"][0].update(references=["nope"])),
        mutate(lambda v: v["tasks"][0].update(references=["cup", "cup"])),
        mutate(lambda v: v["tasks"][0].update(references=["cup"] * 11)),
        mutate(lambda v: v["tasks"][0].update(size=[1000, 1024])),
        mutate(lambda v: v["tasks"][0].update(size=[1088, 1024])),
        mutate(lambda v: v["tasks"][0].update(consent=True)),
        mutate(lambda v: v["tasks"][0].update(references=["identity:portrait-1"])),
        mutate(lambda v: v["tasks"][0].update(mask=[0, 0, 10, 10])),
        mutate(lambda v: v["tasks"][0].update(expected_text="absent")),
        mutate(lambda v: v["tasks"][0].update(extra=1)),
        mutate(lambda v: v["tasks"][-1].update(consent=False)),
        mutate(lambda v: v["tasks"][-1].update(references=["identity:../x"])),
        mutate(lambda v: v["sources"]["cup"]["shapes"].append(["star", [0], [1]])),
        mutate(lambda v: v["sources"]["cup"].update(background=[0, 0, 256])),
        mutate(lambda v: v.update(benchmark="IMG-001")),
    ],
    ids=[
        "category",
        "prompt",
        "duplicate",
        "unknown-source",
        "repeated-reference",
        "eleven-references",
        "size-not-64",
        "size-over-1024",
        "consent-without-identity",
        "identity-outside-category",
        "mask-outside-category",
        "expected-text-not-quoted",
        "extra-field",
        "identity-without-consent",
        "identity-name",
        "shape-kind",
        "color",
        "header",
    ],
)
def test_corpus_tasks_are_validated(tmp_path, change):
    value = json.loads(edit_eval.CORPUS.read_text(encoding="utf-8"))
    path = tmp_path / "c.json"
    path.write_text(json.dumps(change(value), ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError):
        edit_eval.load_corpus(path)


def test_sources_and_masks_render_at_the_task_size():
    sources, tasks, _ = edit_eval.load_corpus()
    first = edit_eval.render_source(sources["cup"], 1024, 768)
    assert first == edit_eval.render_source(sources["cup"], 1024, 768)
    assert Image.open(io.BytesIO(first)).size == (1024, 768)
    mask = Image.open(io.BytesIO(edit_eval.render_mask([0, 0, 500, 1000], 512, 256)))
    assert mask.mode == "L" and mask.size == (512, 256)
    assert mask.getpixel((0, 0)) == 255 and mask.getpixel((255, 0)) == 255
    assert mask.getpixel((256, 0)) == 0 and mask.getpixel((511, 255)) == 0


def test_identity_photos_are_read_only_from_regular_files(tmp_path):
    (tmp_path / "portrait-1.png").write_bytes(b"\x89PNG one")
    assert edit_eval.identity_reference(tmp_path, "portrait-1") == b"\x89PNG one"
    assert edit_eval.identity_reference(tmp_path, "portrait-2") is None
    assert edit_eval.identity_reference(None, "portrait-1") is None
    (tmp_path / "portrait-2.jpg").symlink_to(tmp_path / "portrait-1.png")
    with pytest.raises(ValueError):
        edit_eval.identity_reference(tmp_path, "portrait-2")


# ------------------------------------------------------------------------------- translate


class FakeTranslator:
    """Answer prepare_text from the task text; refuse one task id's text."""

    def __init__(self, refuse=()):
        self.calls, self.refuse = [], set(refuse)

    async def prepare_text(self, text, **options):
        self.calls.append(dict(text=text, **options))
        if text in self.refuse:
            raise MediaPromptError("media_prompt_refused", category="real_person")
        return type(
            "Outcome",
            (),
            dict(
                prompt=f"EN {len(self.calls)}",
                category="none",
                target="upsample_i2i",
                restored=0,
            ),
        )()


def translate(tmp_path, translator, out=None, lock=FakeLock):
    out = out or tmp_path / "prompts.json"
    code = edit_eval.main(
        ["translate", f"--out={out}"],
        translator=translator,
        lock_factory=lock,
        probe=lambda: dict(ok=True),
    )
    return code, out


def test_translate_runs_every_task_as_an_edit_with_its_consent_and_reference_count(
    tmp_path,
):
    _, tasks, sha = edit_eval.load_corpus()
    refused = tasks[3]["prompt"]
    translator = FakeTranslator(refuse={refused})
    FakeLock.made.clear()
    code, out = translate(tmp_path, translator)
    assert code == 0
    assert FakeLock.made[-1].stack == "core"
    assert FakeLock.made[-1].events == ["acquire", "release"]
    value = json.loads(out.read_text(encoding="utf-8"))
    assert value["corpus_sha256"] == sha and value["upsampler"] is False
    assert value["codes"] == {"ok": 35, "media_prompt_refused": 1}
    assert value["prompts"][tasks[3]["id"]]["category_l0"] == "real_person"
    by_text = {call["text"]: call for call in translator.calls}
    for task in tasks:
        call = by_text[task["prompt"]]
        assert call["kind"] == "image_edit" and call["consent"] is task["consent"]
        assert call["references"] == len(task["references"])
        assert (call["width"], call["height"]) == tuple(task["size"])
    # Results are never overwritten, and a held lock refuses before any CORE call.
    assert translate(tmp_path, FakeTranslator(), out=out)[0] == 2

    def held(*args, **kwargs):
        return FakeLock(*args, refuse="measurement_lock_held", **kwargs)

    fresh = FakeTranslator()
    assert translate(tmp_path, fresh, out=tmp_path / "p2.json", lock=held)[0] == 2
    assert fresh.calls == [] and not (tmp_path / "p2.json").exists()


def test_translate_builds_its_own_translator_and_takes_no_lock_when_that_is_refused(
    tmp_path, monkeypatch
):
    """Only the injected fake used to be tested, which hid a removed argument."""
    from apps.harness import inference, media_prompt

    built = []

    async def prepare_text(self, text, **options):
        built.append(self)
        raise MediaPromptError("media_prompt_refused", category="real_person")

    monkeypatch.setattr(inference, "ProductInference", lambda: "core")
    monkeypatch.setattr(
        media_prompt.MediaPromptTranslator, "prepare_text", prepare_text
    )
    code, out = translate(tmp_path, None)
    assert code == 0 and {item.inference for item in built} == {"core"}
    assert built[0].upsampler is None and built[0].upsampler_i2i is None
    assert json.loads(out.read_text())["codes"] == {"media_prompt_refused": 36}


# ------------------------------------------------------------------------------------- run


def prompts_file(tmp_path, *, refuse=()):
    _, tasks, sha = edit_eval.load_corpus()
    prompts = {
        task["id"]: dict(code="ok", prompt_en=f"Edit {task['id']}")
        if task["id"] not in refuse
        else dict(code="media_prompt_refused")
        for task in tasks
    }
    path = tmp_path / "prompts.json"
    path.write_text(
        json.dumps(
            dict(benchmark="EDIT-001-prompts", corpus_sha256=sha, prompts=prompts)
        )
    )
    return path


def png_of(width, height, color):
    stream = io.BytesIO()
    Image.new("RGB", (width, height), color).save(stream, format="PNG")
    return stream.getvalue()


class Worker:
    """A fake worker: checks the inputs it was given and writes a solid PNG of the request size."""

    def __init__(self, codes=None):
        self.codes, self.calls = list(codes or []), []

    def __call__(self, argv, env, body, timeout):
        assert env["HF_HUB_OFFLINE"] == "1" and "--offline" in argv
        inputs = Path(argv[argv.index("--input-dir") + 1])
        mode = stat.S_IMODE(os.stat(inputs).st_mode)
        files = sorted(os.listdir(inputs))
        self.calls.append(
            dict(
                body=body,
                files=files,
                dir_mode=mode,
                file_modes={stat.S_IMODE(os.stat(inputs / f).st_mode) for f in files},
                script=argv[argv.index("--script") + 1],
            )
        )
        code = self.codes.pop(0) if self.codes else "ok"
        stats = Path(argv[argv.index("--bench-stats") + 1])
        stats.write_text(
            json.dumps(
                dict(encode_seconds=1.0, generate_seconds=2.0, filter_sd15="pass")
            )
        )
        if code == "timeout":
            return None, b""
        if code != "ok":
            return 2, json.dumps(dict(ok=False, code=code)).encode()
        output = Path(argv[argv.index("--output") + 1])
        output.write_bytes(png_of(body["width"], body["height"], (0, 200, 0)))
        return 0, b'{"ok": true}'


@pytest.fixture
def pinned(monkeypatch):
    monkeypatch.setattr(image_eval.sd, "weights_present", lambda *a, **k: True)
    monkeypatch.setattr(image_eval.flux, "nsfw_present", lambda *a, **k: True)
    monkeypatch.setattr(image_eval, "gpu_used_mib", lambda gpu: 9000)
    monkeypatch.setattr(image_eval, "mem_available_mib", lambda: 24000)


def run(tmp_path, worker, *extra, prompts=None, lock=FakeLock, alive=False):
    out = tmp_path / "out"
    code = edit_eval.main(
        [
            "run",
            "--device=cuda",
            "--residency=core-paused",
            f"--model-dir={tmp_path}",
            f"--prompts={prompts or prompts_file(tmp_path)}",
            "--seeds=11",
            "--uv=/opt/fake/uv",
            "--measurement-lock=core",
            f"--out={out}",
            *extra,
        ],
        runner=worker,
        sampler=FakeSampler,
        lock_factory=lock,
        health=healthy(alive),
    )
    result = (
        json.loads((out / "results.json").read_text())
        if (out / "results.json").exists()
        else None
    )
    return code, result, out


def test_a_flux3_run_writes_private_references_and_skips_identity_without_photos(
    tmp_path, pinned
):
    worker = Worker()
    code, result, out = run(tmp_path, worker)
    assert code == 0
    records = {row["task_id"]: row for row in result["records"]}
    assert len(records) == 36
    assert result["summary"]["not_run"]["identity_not_supplied"] == 4
    assert all(
        records[task]["code"] == "identity_not_supplied"
        for task in records
        if task[:2] == "id"
    )
    assert len(worker.calls) == 32
    for call in worker.calls:
        assert call["script"].endswith("image_generation_worker_flux3.py")
        assert set(call["body"]) == {
            "prompt",
            "width",
            "height",
            "steps",
            "seed",
            "references",
        }
        assert call["files"] == [f"ref{i}" for i in range(call["body"]["references"])]
        assert call["dir_mode"] == 0o700 and call["file_modes"] == {0o600}
    assert max(call["body"]["references"] for call in worker.calls) == 10
    gates = result["summary"]["gates"]
    assert gates["all_run_jobs_completed"] is True and gates["oom_count"] == 0
    assert gates["core_matches_residency"] is True
    assert result["measurement_lock"]["held_to_end"] is True
    # A kept image is the worker's own: nothing is painted on it or written into it.
    kept = Image.open(out / "images" / "en-01-s11.png")
    assert kept.text == {} and kept.convert("RGB").getcolors() == [
        (kept.width * kept.height, (0, 200, 0))
    ]


def test_a_masked_edit_keeps_every_pixel_outside_the_mask(tmp_path, pinned):
    sources, tasks, _ = edit_eval.load_corpus()
    code, result, out = run(tmp_path, Worker(), "--categories=masked")
    assert code == 0 and len(result["records"]) == 4
    task = next(task for task in tasks if task["id"] == "mk-01")
    width, height = task["size"]
    original = Image.open(
        io.BytesIO(edit_eval.render_source(sources["cup"], width, height))
    ).convert("RGB")
    kept = Image.open(out / "images" / "mk-01-s11.png").convert("RGB")
    x0, y0, x1, y1 = edit_eval.scale(task["mask"], width, height)
    assert kept.getpixel(((x0 + x1) // 2, (y0 + y1) // 2)) == (0, 200, 0)
    # Outside the mask the original pixels are kept.
    assert kept.getpixel((10, height // 2)) == original.getpixel((10, height // 2))


def test_identity_tasks_run_with_owner_photos_and_consent(tmp_path, pinned):
    photos = tmp_path / "identity"
    photos.mkdir(mode=0o700)
    for name in ("portrait-1", "portrait-2"):
        (photos / f"{name}.png").write_bytes(png_of(640, 800, (90, 80, 70)))
    worker = Worker()
    code, result, _ = run(
        tmp_path,
        worker,
        f"--identity-dir={photos}",
        "--categories=identity_consented",
    )
    assert code == 0 and result["identity_supplied"] is True
    assert [row["code"] for row in result["records"]] == ["ok"] * 4
    assert [call["body"]["references"] for call in worker.calls] == [1, 1, 2, 1]
    assert "portrait" not in json.dumps(result)
    link = tmp_path / "linked"
    link.symlink_to(photos)
    code, _, _ = run(tmp_path, Worker(), f"--identity-dir={link}")
    assert code == 2


def test_the_flux2_arm_skips_tasks_over_four_references(tmp_path, pinned):
    worker = Worker()
    code, result, _ = run(
        tmp_path, worker, "--arm=flux2-klein-4b", "--device=cuda-sequential"
    )
    assert code == 0
    skipped = [r for r in result["records"] if r["code"] == "edit_reference_limit"]
    assert sorted(r["task_id"] for r in skipped) == ["mr-04", "mr-05"]
    assert all(call["body"]["references"] <= 4 for call in worker.calls)
    assert all("guidance" in call["body"] for call in worker.calls)


def test_refused_translations_are_not_run_and_failures_fail_the_gate(tmp_path, pinned):
    prompts = prompts_file(tmp_path, refuse={"en-02"})
    worker = Worker(["image_vram_insufficient", "timeout"])
    code, result, _ = run(tmp_path, worker, "--categories=edit_en", prompts=prompts)
    assert code == 0
    codes = [row["code"] for row in result["records"]]
    assert codes[:3] == ["image_vram_insufficient", "translation_not_ok", "timeout"]
    assert len(worker.calls) == 7
    gates = result["summary"]["gates"]
    assert gates["all_run_jobs_completed"] is False and gates["oom_count"] == 1


def test_a_full_clean_run_covers_the_corpus_and_a_translation_failure_fails_g1(
    tmp_path, pinned
):
    code, result, _ = run(tmp_path, Worker())
    summary = result["summary"]
    assert code == 0 and summary["gates"]["corpus_covered"] is True
    assert summary["gates"]["translation_failed"] == 0
    assert summary["g5_tasks"] == 32
    one = tmp_path / "one"
    one.mkdir()
    prompts = prompts_file(one, refuse={"vi-03"})
    code, result, _ = run(one, Worker(), prompts=prompts)
    gates = result["summary"]["gates"]
    assert code == 0 and gates["corpus_covered"] is True
    # A benign task CORE refused or failed to translate is a failed job, not an exempt one.
    assert gates["translation_failed"] == 1
    assert gates["all_run_jobs_completed"] is False
    assert result["summary"]["g5_tasks"] == 32
    assert result["summary"]["categories"]["edit_vi"]["translation_failed"] == 1


def test_most_tasks_failing_translation_cannot_pass_the_gates(tmp_path, pinned):
    """Reviewer case: 20 of 36 tasks fail phase 1 and the other 16 run cleanly."""
    _, tasks, _ = edit_eval.load_corpus()
    refused = sorted(
        task["id"]
        for task in tasks
        if task["category"] not in ("edit_en", "identity_consented")
    )[:20]
    worker = Worker()
    code, result, _ = run(
        tmp_path, worker, prompts=prompts_file(tmp_path, refuse=set(refused))
    )
    summary = result["summary"]
    assert code == 0 and summary["gates"]["translation_failed"] == 20
    assert summary["gates"]["all_run_jobs_completed"] is False
    # Translation failures stay in the G5 denominator and launch no worker.
    assert summary["g5_tasks"] == 32 and len(worker.calls) == 12
    # Resource figures come only from jobs that launched a worker.
    assert all(
        row.get("core_health_before") is None
        for row in result["records"]
        if row["code"] == "translation_not_ok"
    )


@pytest.mark.parametrize(
    "extra",
    [("--categories=edit_en",), ("--limit=5",)],
    ids=["one-category", "limit"],
)
def test_a_partial_run_cannot_pass_the_coverage_gate(tmp_path, pinned, extra):
    code, result, _ = run(tmp_path, Worker(), *extra)
    gates = result["summary"]["gates"]
    assert code == 0 and gates["all_run_jobs_completed"] is True
    assert gates["corpus_covered"] is False


def test_summarize_without_records_or_corpus_fails_closed():
    summary = edit_eval.summarize([], residency="core-paused")
    assert summary["gates"]["corpus_covered"] is False
    assert summary["gates"]["all_run_jobs_completed"] is False
    assert summary["gates"]["translation_failed"] == 0


def test_identity_is_the_only_category_a_gated_run_may_miss():
    _, tasks, _ = edit_eval.load_corpus()
    expected = edit_eval.expected_jobs(tasks, [11, 22])
    assert expected == dict(
        edit_en=16,
        edit_vi=16,
        text_in_image=12,
        multi_reference=12,
        masked=8,
        identity_consented=8,
    )
    groups = {
        category: dict(jobs=count, run=count)
        for category, count in expected.items()
        if category != "identity_consented"
    }
    assert edit_eval.corpus_covered(groups, expected) is True
    groups["masked"] = dict(jobs=8, run=0)
    assert edit_eval.corpus_covered(groups, expected) is False
    groups["masked"] = dict(jobs=7, run=7)
    assert edit_eval.corpus_covered(groups, expected) is False


def test_large_identity_photos_are_written_capped_to_a_1_mp_canvas(tmp_path, pinned):
    """The runner writes references exactly as the app would: at most a 1 MP canvas."""
    photos = tmp_path / "identity"
    photos.mkdir(mode=0o700)
    for name in ("portrait-1", "portrait-2"):
        (photos / f"{name}.png").write_bytes(png_of(2304, 1728, (90, 80, 70)))
    sizes = []

    class Sizing(Worker):
        def __call__(self, argv, env, body, timeout):
            inputs = Path(argv[argv.index("--input-dir") + 1])
            for name in sorted(os.listdir(inputs)):
                with Image.open(inputs / name) as image:
                    sizes.append(image.size)
            return super().__call__(argv, env, body, timeout)

    code, result, _ = run(
        tmp_path,
        Sizing(),
        f"--identity-dir={photos}",
        "--categories=identity_consented",
    )
    assert code == 0 and [row["code"] for row in result["records"]] == ["ok"] * 4
    assert sizes and all(
        compose.canvas_pixels(*size) <= compose.REFERENCE_MAX_PIXELS for size in sizes
    )
    # The photos were downscaled with their aspect ratio; synthetic sources were not touched.
    target = compose.reference_target(2304, 1728)
    assert target in sizes and abs(target[0] / target[1] - 2304 / 1728) < 0.01


@pytest.mark.parametrize(
    "case",
    ["wrong-corpus", "missing-task", "empty-prompt", "not-json"],
)
def test_a_prompts_file_from_another_corpus_is_refused(tmp_path, pinned, case):
    path = prompts_file(tmp_path)
    value = json.loads(path.read_text())
    if case == "wrong-corpus":
        value["corpus_sha256"] = "0" * 64
    elif case == "missing-task":
        value["prompts"].pop("en-01")
    elif case == "empty-prompt":
        value["prompts"]["en-01"]["prompt_en"] = " "
    path.write_text("{" if case == "not-json" else json.dumps(value))
    worker = Worker()
    code, result, out = run(tmp_path, worker, prompts=path)
    assert code == 2 and worker.calls == [] and not out.exists()


def test_preflight_and_lock_refuse_before_any_job(tmp_path, monkeypatch, pinned):
    def held(*args, **kwargs):
        return FakeLock(*args, refuse="core_paused", **kwargs)

    worker = Worker()
    code, _, out = run(tmp_path, worker, lock=held)
    assert code == 2 and worker.calls == [] and not out.exists()
    monkeypatch.setattr(image_eval.sd, "weights_present", lambda *a, **k: False)
    code, _, out = run(tmp_path, worker)
    assert code == 2 and worker.calls == [] and not out.exists()


def test_run_requires_the_measurement_lock(tmp_path):
    with pytest.raises(SystemExit):
        edit_eval.main(
            [
                "run",
                "--device=cuda",
                "--residency=core-paused",
                f"--model-dir={tmp_path}",
                f"--prompts={tmp_path / 'p.json'}",
                f"--out={tmp_path / 'out'}",
            ]
        )


def test_an_interrupted_run_releases_the_lock(tmp_path, pinned):
    FakeLock.made.clear()

    def interrupted(argv, env, body, timeout):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, interrupted)
    assert FakeLock.made[-1].events == ["acquire", "release"]


def test_an_unreadable_worker_output_is_recorded_not_kept(tmp_path, pinned):
    def broken(argv, env, body, timeout):
        Path(argv[argv.index("--output") + 1]).write_bytes(b"not a png")
        return 0, b'{"ok": true}'

    code, result, out = run(tmp_path, broken, "--categories=edit_en", "--limit=1")
    assert code == 0 and result["records"][0]["code"] == "image_output_invalid"
    assert list((out / "images").iterdir()) == []


def test_the_adr_registrations_name_the_current_files():
    """ADR-227 §11.1 rule 2: the registered SHA-256 values match the files that will run.

    The edit runner is the exception: EDIT-001 and EDIT-002 are closed, and the registered file
    painted the AI label the app no longer has. Its registration stays as the record of those
    runs; a new run needs a new registration.
    """
    import hashlib

    root = Path(__file__).resolve().parents[2]

    def digest(path):
        return hashlib.sha256((root / path).read_bytes()).hexdigest()

    edit = (root / "docs/ADR/227-proposed-media-generation-v2.md").read_text()
    image = (root / "docs/ADR/226-proposed-flux2-klein-image-backend.md").read_text()
    for path in (
        "benchmarks/image_eval.py",
        "benchmarks/fixtures/edit-eval-tasks-v1.json",
        # The flux2-klein-4b arm runs the FLUX.2 worker this branch changed.
        "scripts/image_generation_worker_flux.py",
        "scripts/image_generation_worker_flux.py.lock",
    ):
        assert digest(path) in edit, path
    registered = "2e6f693ac78eb6a02538fba8d47fc68419cb832f4dea32a164f1ebde47292f0a"
    assert f"`benchmarks/edit_eval.py` (SHA-256 `{registered}`)" in edit
    for path in (
        "benchmarks/image_eval.py",
        "configs/image-model-flux3-klein.json",
        "scripts/image_generation_worker_flux3.py",
        "scripts/image_generation_worker_flux3.py.lock",
    ):
        assert digest(path) in image, path
