"""ADR-225 MODEL-EVAL-006 round r1 runner: corpus, arms, scoring (registered in ADR-225 §5-§8).

Subcommands:
  corpus OUT_DIR                       build the deterministic synthetic corpus
  run --arm ARM --corpus DIR --out F   run one app-environment arm (Tesseract, CORE, OvisOCR3 GGUF)
  hf --arm ARM --corpus DIR --out F    run one Transformers arm in the pinned external venv
  score --corpus DIR --out F ARM.json…  score arm outputs and evaluate the gates

Outputs are never overwritten. GPU arms refuse to start unless the GPU preflight passes
(ADR-225 §6); a refusal exits with code 3 and leaves the arm to the orchestrator's window.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

from benchmarks.ocr_eval import arms, corpus, gpu, llama_server, score

ROOT = Path(__file__).resolve().parents[2]
MODELS = Path("/home/korosaki-ryukai/Workspace/Server/ai/models/candidates/ocr")
OVIS_GGUF = MODELS / "ovisocr3-gguf"
OVIS_HF = MODELS / "ovisocr3"
NEMOTRON_DIR = Path.home() / ".cache/aevra-nemotron-bench/model"
HF_PYTHON = Path.home() / ".cache/aevra-nemotron-bench/venv/bin/python"
GGUF_ARMS = {
    "ovisocr3_q8": ("OvisOCR3.Q8_0.gguf", "ovisocr3-q8"),
    "ovisocr3_q6": ("OvisOCR3.Q6_K.gguf", "ovisocr3-q6"),
}
MMPROJ = "OvisOCR3.mmproj-bf16.gguf"
APP_ARMS = ("tesseract_vie_eng", "core_vlm_product", "core_vlm_legacy", *GGUF_ARMS)
HF_ARMS = ("nemotron_full", "ovisocr3_bf16")
EXIT_GPU_REFUSED = 3


def git_head() -> str:
    result = subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True
    )
    return result.stdout.strip() or "unknown"


def base_meta(arm: str, manifest: dict, reps: int) -> dict:
    return {
        "arm": arm,
        "round": manifest["round"],
        "head": git_head(),
        "started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "corpus_truth_sha256": manifest["truth_sha256"],
        "reps": reps,
    }


def write_new(path: Path, payload: dict):
    path = Path(path)
    if path.exists():
        raise SystemExit(f"refusing to overwrite {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


def core_client(url: str):
    return httpx.Client(
        base_url=url,
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(300, connect=2),
    )


def check_alias(client, alias: str):
    models = client.get("/v1/models").json()
    ids = [item.get("id") for item in models.get("data", []) if isinstance(item, dict)]
    if alias not in ids:
        raise SystemExit(f"alias {alias} not served")


def run_app_arm(args, manifest) -> dict:
    cases = manifest["cases"]
    if args.cases:
        keep = set(args.cases.split(","))
        cases = [c for c in cases if c["id"] in keep]
    meta = base_meta(args.arm, manifest, args.reps)
    resources = {}
    if args.arm == "tesseract_vie_eng":
        meta["engine"] = arms.tesseract_version()
        with tempfile.TemporaryDirectory(dir=args.out.parent) as work:
            rows = arms.tesseract_arm(cases, args.corpus, workdir=work, reps=args.reps)
        resources["device"] = "cpu"
    elif args.arm.startswith("core_vlm"):
        build = (
            arms.core_product_payload
            if args.arm == "core_vlm_product"
            else arms.core_legacy_payload
        )
        fmt = "core_json" if args.arm == "core_vlm_product" else "plain"
        with core_client(args.core_url) as client:
            check_alias(client, arms.CORE_ALIAS)
            meta["model"] = arms.CORE_ALIAS
            rows = arms.http_arm(
                cases,
                args.corpus,
                client=client,
                build=build,
                fmt=fmt,
                reps=args.reps,
                idle_seconds=args.idle_seconds,
            )
        resources["device"] = "cuda (CORE already resident; no extra VRAM)"
    else:
        model_file, alias = GGUF_ARMS[args.arm]
        meta["model"] = llama_server.verify_manifest(OVIS_GGUF, [model_file, MMPROJ])
        prompt, prompt_sha = arms.read_prompt(OVIS_HF)
        meta.update(
            prompt_file=arms.OVIS_PROMPT_FILE,
            prompt_sha256=prompt_sha,
            image=llama_server.IMAGE,
        )
        try:
            meta["gpu_before"] = gpu.preflight(args.min_free_mib)
        except gpu.GpuUnavailable as error:
            print(
                f"GPU preflight refused: {error}. Leave {args.arm} for the orchestrator window.",
                file=sys.stderr,
            )
            raise SystemExit(EXIT_GPU_REFUSED) from None
        spec = llama_server.ServerSpec(
            name=llama_server.NAME_PREFIX + args.arm.replace("_", "-"),
            model_dir=OVIS_GGUF,
            model_file=model_file,
            mmproj_file=MMPROJ,
            alias=alias,
            port=args.port,
        )
        meta["docker_command"] = llama_server.docker_command(spec)
        with llama_server.OcrServer(spec) as server:
            poller = gpu.VramPoller(server.pids)
            poller.start()
            try:
                with core_client(server.base_url) as client:
                    resources["warmup_s"] = arms.warmup(
                        client, lambda png: arms.ovis_payload(alias, prompt, png)
                    )
                    rows = arms.http_arm(
                        cases,
                        args.corpus,
                        client=client,
                        build=lambda png: arms.ovis_payload(alias, prompt, png),
                        fmt="markdown_html",
                        reps=args.reps,
                    )
            finally:
                resources.update(poller.stop())
            resources.update(device="cuda", load_s=server.load_s)
        time.sleep(2)
        resources["gpu_after"] = gpu.memory()
    return {"arm": args.arm, "meta": meta, "resources": resources, "results": rows}


def run_hf_arm(args, manifest):
    if args.device == "cuda":
        try:
            gpu.preflight(args.min_free_mib)
        except gpu.GpuUnavailable as error:
            print(
                f"GPU preflight refused: {error}. Leave {args.arm} for the orchestrator window.",
                file=sys.stderr,
            )
            raise SystemExit(EXIT_GPU_REFUSED) from None
    model_dir = NEMOTRON_DIR if args.arm == "nemotron_full" else OVIS_HF
    command = [
        str(args.python),
        "-I",
        str(Path(__file__).resolve().parents[1] / "ocr_eval/hf_worker.py"),
        "--arm",
        args.arm,
        "--model-dir",
        str(model_dir),
        "--corpus",
        str(args.corpus),
        "--out",
        str(args.out),
        "--reps",
        str(args.reps),
        "--device",
        args.device,
        "--budget-mib",
        str(gpu.ARM_BUDGET_MIB),
    ]
    if args.cases:
        command += ["--cases", args.cases]
    env = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "PATH": "/usr/bin:/bin"}
    env["HF_MODULES_CACHE"] = str(
        Path.home() / ".cache/aevra-nemotron-bench/hf_modules"
    )
    env["HOME"] = str(Path.home())
    result = subprocess.run(command, env=env)
    if result.returncode:
        raise SystemExit(result.returncode)
    payload = json.loads(args.out.read_text(encoding="utf-8"))
    payload["meta"].update(base_meta(args.arm, manifest, args.reps))
    args.out.write_text(
        json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p_corpus = sub.add_parser("corpus")
    p_corpus.add_argument("out", type=Path)
    for name, choices in (("run", APP_ARMS), ("hf", HF_ARMS)):
        p = sub.add_parser(name)
        p.add_argument("--arm", choices=choices, required=True)
        p.add_argument("--corpus", type=Path, required=True)
        p.add_argument("--out", type=Path, required=True)
        p.add_argument("--reps", type=int, default=3)
        p.add_argument("--cases", default="")
        p.add_argument("--min-free-mib", type=int, default=gpu.MIN_FREE_MIB)
        if name == "run":
            p.add_argument("--core-url", default=arms.CORE_URL)
            p.add_argument("--idle-seconds", type=float, default=120.0)
            p.add_argument("--port", type=int, default=llama_server.DEFAULT_PORT)
        else:
            p.add_argument("--python", type=Path, default=HF_PYTHON)
            p.add_argument("--device", choices=("cuda", "cpu"), default="cuda")
    p_score = sub.add_parser("score")
    p_score.add_argument("--corpus", type=Path, required=True)
    p_score.add_argument("--out", type=Path, required=True)
    p_score.add_argument("outputs", type=Path, nargs="+")
    args = parser.parse_args(argv)

    if args.command == "corpus":
        manifest = corpus.build(args.out)
        print(f"{len(manifest['cases'])} pages truth_sha256={manifest['truth_sha256']}")
        return
    manifest = corpus.load(args.corpus)
    if args.command == "run":
        if args.out.exists():
            raise SystemExit(f"refusing to overwrite {args.out}")
        write_new(args.out, run_app_arm(args, manifest))
    elif args.command == "hf":
        if args.out.exists():
            raise SystemExit(f"refusing to overwrite {args.out}")
        run_hf_arm(args, manifest)
    else:
        files = [json.loads(path.read_text(encoding="utf-8")) for path in args.outputs]
        for f in files:
            if f["meta"].get("corpus_truth_sha256") != manifest["truth_sha256"]:
                raise SystemExit(f"arm {f['arm']} was run on a different corpus")
        report = score.evaluate(files, manifest["cases"])
        write_new(args.out, report)
        print(score.markdown(report))


if __name__ == "__main__":
    main()
