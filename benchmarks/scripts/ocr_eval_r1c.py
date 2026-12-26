"""ADR-225 round r1c: PaddleOCR-VL-1.8 on the r1 corpus, against a fresh CORE reference (§12).

Subcommands (outputs are never overwritten):
  paddle --arm ARM --corpus DIR --out F   start the llama-server, run one PaddleOCR-VL arm, stop it
  score --corpus DIR --out F ARM.json...  score every arm and evaluate the unchanged r1 gates

The corpus and the CORE arm come from benchmarks/scripts/ocr_eval_r1.py, unchanged.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from benchmarks.ocr_eval import arms, corpus, gpu, llama_server, score
from benchmarks.scripts.ocr_eval_r1 import (
    EXIT_GPU_REFUSED,
    base_meta,
    core_client,
    write_new,
)

STORE = Path(os.environ.get("ASSISTANT_MODEL_STORE", "data/models")) / "ocr"
GGUF_DIR = STORE / "paddleocr-vl-1.8-gguf"
LAYOUT_DIR = STORE / "pp-doclayoutv4"
WORKER_PYTHON = Path.home() / ".cache/aevra-paddleocr/venv/bin/python"
WORKER = Path(__file__).resolve().parents[1] / "ocr_eval/paddle_worker.py"
ALIAS = "PaddleOCR-VL-1.8-0.9B"
MODEL_FILE = "PaddleOCR-VL-1.8-GGUF.gguf"
MMPROJ_FILE = "PaddleOCR-VL-1.8-GGUF-mmproj.gguf"
PIPELINE_ARM = "paddleocr_vl_18"
# Diagnostic only: the recogniser reads the whole page, without the layout model.
BARE_ARM = "paddleocr_vl_18_bare"
MIN_FREE_MIB = 4608
WORKER_SECONDS = 900


def server_spec(arm, port):
    """Vendor launch settings; the image token bounds are the model's own pixel bounds / 28 / 28."""
    return llama_server.ServerSpec(
        name=llama_server.NAME_PREFIX + arm.replace("_", "-"),
        model_dir=GGUF_DIR,
        model_file=MODEL_FILE,
        mmproj_file=MMPROJ_FILE,
        alias=ALIAS,
        port=port,
        ctx_size=16384,
        image_min_tokens=144,
        image_max_tokens=1280,
    )


def bare_payload(png):
    """The vendor's text task on a whole page."""
    return {**arms.ovis_payload(ALIAS, "OCR:", png), "chat_template_kwargs": {}}


def worker_env():
    """Offline environment of the vendor venv; nothing of the app or of the user's tokens."""
    return {
        "HOME": str(Path.home()),
        "PATH": "/usr/bin:/bin",
        "PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK": "True",
        "HF_HUB_OFFLINE": "1",
        "no_proxy": "127.0.0.1",
    }


def run_pipeline(args, server, run=subprocess.run):
    """Run the vendor pipeline in its venv and return its result file."""
    with tempfile.TemporaryDirectory(dir=args.out.parent) as work:
        work = Path(work)
        (work / "warmup.png").write_bytes(arms.warmup_png())
        done = run(
            [
                str(WORKER_PYTHON),
                "-I",
                str(WORKER),
                *("--corpus", str(args.corpus)),
                *("--out", str(work / "rows.json")),
                *("--work", str(work)),
                *("--layout-dir", str(LAYOUT_DIR)),
                *("--server-url", server.base_url + "/v1"),
                *("--warmup", str(work / "warmup.png")),
                *("--reps", str(args.reps)),
            ],
            env=worker_env(),
            timeout=WORKER_SECONDS,
        )
        if done.returncode:
            raise SystemExit(f"paddle worker failed: exit {done.returncode}")
        return json.loads((work / "rows.json").read_text(encoding="utf-8"))


def run_paddle(args):
    """Run one arm beside the resident CORE; refuse when the GPU has too little room."""
    manifest = corpus.load(args.corpus)
    meta = base_meta(args.arm, manifest, args.reps)
    meta["model"] = llama_server.verify_manifest(GGUF_DIR, [MODEL_FILE, MMPROJ_FILE])
    if args.arm == PIPELINE_ARM:
        meta["layout"] = llama_server.verify_manifest(
            LAYOUT_DIR, ["inference.json", "inference.pdiparams", "inference.yml"]
        )
    try:
        meta["gpu_before"] = gpu.preflight(MIN_FREE_MIB)
    except gpu.GpuUnavailable as error:
        print(f"GPU preflight refused: {error}", file=sys.stderr)
        raise SystemExit(EXIT_GPU_REFUSED) from None
    spec = server_spec(args.arm, args.port)
    meta["docker_command"] = llama_server.docker_command(spec)
    resources = {"device": "cuda"}
    with llama_server.OcrServer(spec) as server:
        poller = gpu.VramPoller(server.pids)
        poller.start()
        try:
            if args.arm == PIPELINE_ARM:
                payload = run_pipeline(args, server)
                rows = payload["results"]
                resources["warmup_s"] = payload["warmup_s"]
                resources["pipeline_load_s"] = payload["load_s"]
            else:
                with core_client(server.base_url) as client:
                    resources["warmup_s"] = arms.warmup(client, bare_payload)
                    rows = arms.http_arm(
                        manifest["cases"],
                        args.corpus,
                        client=client,
                        build=bare_payload,
                        fmt="markdown_html",
                        reps=args.reps,
                    )
        finally:
            resources.update(poller.stop())
        resources["load_s"] = server.load_s
    write_new(
        args.out,
        {"arm": args.arm, "meta": meta, "resources": resources, "results": rows},
    )


def score_round(args):
    """Score every arm; the gates of r1 apply to the pipeline arm only."""
    manifest = corpus.load(args.corpus)
    files = [json.loads(path.read_text(encoding="utf-8")) for path in args.arms]
    heads = {item["meta"]["head"] for item in files}
    truths = {item["meta"]["corpus_truth_sha256"] for item in files}
    if len(heads) != 1 or truths != {manifest["truth_sha256"]}:
        raise SystemExit("arms come from different commits or another corpus")
    report = score.evaluate(files, manifest["cases"])
    found = report["summaries"]
    if PIPELINE_ARM not in found or score.REFERENCE_ARM not in found:
        raise SystemExit("candidate or reference arm missing")
    report["gates"] = {
        PIPELINE_ARM: score.gates(found[PIPELINE_ARM], found[score.REFERENCE_ARM])
    }
    write_new(args.out, report)
    print(score.markdown(report))


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    paddle = commands.add_parser("paddle")
    paddle.add_argument("--arm", choices=(PIPELINE_ARM, BARE_ARM), required=True)
    paddle.add_argument("--reps", type=int, default=score.REGISTERED_REPS)
    paddle.add_argument("--port", type=int, default=llama_server.DEFAULT_PORT)
    scoring = commands.add_parser("score")
    scoring.add_argument("arms", type=Path, nargs="+")
    for command in (paddle, scoring):
        command.add_argument("--corpus", type=Path, required=True)
        command.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.out.exists():
        raise SystemExit(f"refusing to overwrite {args.out}")
    run_paddle(args) if args.command == "paddle" else score_round(args)


if __name__ == "__main__":
    main()
