# /// script
# requires-python = "==3.12.*"
# dependencies = [
#   "torch==2.11.0",
#   "torchvision==0.26.0",
#   "transformers==5.14.1",
#   "timm==1.0.22",
#   "einops==0.8.1",
#   "accelerate==1.12.0",
#   "numpy==2.2.6",
#   "safetensors==0.8.0",
#   "beautifulsoup4==4.13.3",
#   "pillow==12.3.0",
# ]
# ///
"""Transformers arms of ADR-225 §5: Nemotron-3.5-Parse `full` (A7) and OvisOCR3 BF16 (A6).

Standalone: imports nothing from the repo, so it runs in the pinned venv of the
2026-12-08 bench (~/.cache/aevra-nemotron-bench/venv, versions above) without
touching the app environment. Offline only; every model file is checked against
its pinned sha256 before loading. Writes one JSON file with raw outputs, latency,
token counts and peak memory. The GPU budget is enforced with
torch.cuda.set_per_process_memory_fraction, so the arm fails with an OOM instead of
growing past its registered share beside CORE.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import resource
import subprocess
import sys
import threading
import time
from pathlib import Path

NEMOTRON_SHA256 = "81dd7609c589f3694ce75520c25af5010953231358de6aec4d03e8c6aac787e9"
NEMOTRON_REVISION = "b2df0e5fcedd292f502e92255d5d3db5b8070685"
# Every file trust_remote_code executes or the loaders read, pinned to the revision whose
# code was reviewed on 2026-12-08 (docs/NEMOTRON_PARSE_OCR_BENCH_2026-12-08.md §2). The
# files on disk were matched against the git blob ids the hub recorded for that revision
# (.cache/huggingface/download/*.metadata) before these sha256 values were taken.
NEMOTRON_FILES = {
    "model.safetensors": NEMOTRON_SHA256,
    "config.json": "bff3460ae530573ad2e276627be86cab1b6859754b76e8b196410f17e7f0b7d5",
    "generation_config.json": "0ec0669b5d3df6c4f2fcbf41334c3d64f44fdee1d1e5f158a33b112edf1646c3",
    "preprocessor_config.json": "16d54d73fc265b31f3771caf39770dc85213cae7594823ba7a6ac3f085315ada",
    "processor_config.json": "b3e2ff2cc94f3d9412f179acf06d8bc5543305ec27966617977b3bd47fee9e5e",
    "special_tokens_map.json": "7073bb56328d2b66724495a7cf53841fccdcc9efcafb1e1b7cc916baa80e3c8c",
    "tokenizer_config.json": "701dad9bcc5f964a6fa020e7d5018c71efc93aad79d471cfca541b9bb4f6d012",
    "tokenizer.json": "34f566e728995769d971fc2707596bfb92c83298d357bc6ec29a7a1d3d12a74a",
    "chat_template.jinja": "86e90f392a2779c96c96b5848248981a05750e7a11e0380b092a8c35e2c3e32f",
    "hf_logits_processor.py": "37bb9612db8840eeda67f3bc9a2d8837aeebc3b206315229671d6d56c570704c",
    "hf_nemotron_parse_config.py": "5f4d2530457e41dc100df1fa614485aec8c94715f25cd69ba6e6ebdaf4611899",
    "hf_nemotron_parse_modeling.py": "ec43d337be2797e2ad137326a68578af67694763eac304fd85b604b6775b93cc",
    "hf_nemotron_parse_processor.py": "983fa8aeb0d872da01296035b30d60c84fd857879a37c939c5c7203bad3c8b81",
    "hf_prefix_geometry.py": "41406f33399fd39bd0601fd2acd320f87fec5f9865f13fbcb4e4577d94b97048",
    "latex2html.py": "d3efc436b39344d3d9443b92a099c67ba9492b23fb13045638d7aaf331e49ec6",
    "postprocessing.py": "cef5a7379720d479f7fd6fe47fb0e83097ff47bc053f751e747134c882d5a3fe",
}
# Top-level example script of the repo: reviewed, never imported by the loaders.
NEMOTRON_UNLOADED = frozenset({"run_transformers_inference.py"})
NEMOTRON_PROMPT = (
    "</s><s><predict_bbox><predict_classes><output_markdown><predict_text_in_pic>"
)
MAX_NEW_TOKENS = 4096


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 22), b""):
            digest.update(block)
    return digest.hexdigest()


class Poller(threading.Thread):
    """Peak VRAM of this process and of the whole GPU through nvidia-smi.

    Fails closed: the process peak is None unless a sample actually listed this pid.
    """

    def __init__(self, run=subprocess.run):
        super().__init__(daemon=True)
        self.pid, self.peak, self.peak_total = str(os.getpid()), 0, 0
        self.samples, self.matched = 0, 0
        self.run_cmd = run
        self.halt = threading.Event()

    def sample(self):
        try:
            apps = self.run_cmd(
                [
                    "nvidia-smi",
                    "--query-compute-apps=pid,used_memory",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            total = self.run_cmd(
                [
                    "nvidia-smi",
                    "--query-gpu=memory.used",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if apps.returncode or total.returncode:
                return
            mine = []
            for line in apps.stdout.splitlines():
                if not line.strip():
                    continue
                pid, mem = (x.strip() for x in line.split(","))
                if pid == self.pid:
                    mine.append(int(mem))
            self.peak_total = max(self.peak_total, int(total.stdout.split()[0]))
            self.samples += 1
            if mine:
                self.peak = max(self.peak, sum(mine))
                self.matched += 1
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            pass

    def run(self):
        while not self.halt.is_set():
            self.sample()
            self.halt.wait(0.2)

    def stop(self) -> dict:
        self.halt.set()
        if self.is_alive():
            self.join(timeout=5)
        return {
            "peak_process_vram_mib": self.peak if self.matched else None,
            "peak_gpu_total_used_mib": self.peak_total if self.samples else None,
            "vram_samples": self.samples,
            "vram_matched_samples": self.matched,
        }


def verify_nemotron(model_dir: Path) -> None:
    """Refuse unless every pinned file matches and no unreviewed top-level module is present."""
    model_dir = Path(model_dir)
    for name, digest in NEMOTRON_FILES.items():
        path = model_dir / name
        if not path.is_file() or sha256(path) != digest:
            raise SystemExit(f"nemotron file does not match its pinned sha256: {name}")
    extra = sorted(
        path.name
        for path in model_dir.glob("*.py")
        if path.name not in NEMOTRON_FILES and path.name not in NEMOTRON_UNLOADED
    )
    if extra:
        raise SystemExit(
            "nemotron directory has unreviewed modules: " + ",".join(extra)
        )


def load_nemotron(model_dir: Path, device: str, torch):
    from transformers import AutoModel, AutoProcessor, GenerationConfig

    verify_nemotron(model_dir)
    dtype = torch.bfloat16 if device == "cuda" else torch.float32
    model = AutoModel.from_pretrained(
        model_dir, trust_remote_code=True, dtype=dtype, local_files_only=True
    )
    model = model.to(device).eval()
    processor = AutoProcessor.from_pretrained(
        model_dir, trust_remote_code=True, local_files_only=True
    )
    gen = GenerationConfig.from_pretrained(model_dir, local_files_only=True)
    gen.max_new_tokens, gen.do_sample, gen.num_beams, gen.repetition_penalty = (
        MAX_NEW_TOKENS,
        False,
        1,
        1.1,
    )

    def infer(image):
        inputs = processor(
            images=[image],
            text=NEMOTRON_PROMPT,
            return_tensors="pt",
            add_special_tokens=False,
        )
        inputs = inputs.to(device)
        out = model.generate(**inputs, generation_config=gen)
        raw = processor.batch_decode(out, skip_special_tokens=False)[0]
        prompt_tokens = int(inputs["input_ids"].shape[1])
        return raw, prompt_tokens, int(out.shape[1] - prompt_tokens), "stop"

    meta = {
        "revision": NEMOTRON_REVISION,
        "weights_sha256": NEMOTRON_SHA256,
        "files_sha256": NEMOTRON_FILES,
        "prompt": NEMOTRON_PROMPT,
    }
    return infer, meta


def load_ovis(model_dir: Path, device: str, torch, prompt_file: str):
    from transformers import AutoModelForImageTextToText, AutoProcessor

    manifest = json.loads((model_dir / "MANIFEST.json").read_text())
    for entry in manifest["files"]:
        path = model_dir / entry["file"]
        if (
            path.suffix in (".safetensors", ".json", ".txt", ".jinja")
            and sha256(path) != entry["sha256"]
        ):
            raise SystemExit(
                f"ovisocr3 file does not match its manifest: {entry['file']}"
            )
    prompt_bytes = (model_dir / "prompts" / prompt_file).read_bytes()
    prompt = prompt_bytes.decode("utf-8").strip()
    dtype = torch.bfloat16 if device == "cuda" else torch.float32
    model = AutoModelForImageTextToText.from_pretrained(
        model_dir, dtype=dtype, local_files_only=True
    )
    model = model.to(device).eval()
    processor = AutoProcessor.from_pretrained(model_dir, local_files_only=True)
    messages = [
        {
            "role": "user",
            "content": [{"type": "image"}, {"type": "text", "text": prompt}],
        }
    ]
    # The repo keeps its chat template on the tokenizer, not the processor.
    owner = (
        processor if getattr(processor, "chat_template", None) else processor.tokenizer
    )
    text = owner.apply_chat_template(
        messages, add_generation_prompt=True, tokenize=False, enable_thinking=False
    )

    def infer(image):
        inputs = processor(text=[text], images=[image], return_tensors="pt").to(device)
        out = model.generate(
            **inputs, max_new_tokens=MAX_NEW_TOKENS, do_sample=False, num_beams=1
        )
        prompt_tokens = int(inputs["input_ids"].shape[1])
        new = out[0, prompt_tokens:]
        eos = set(model.generation_config.eos_token_id or [])
        finish = "stop" if len(new) and int(new[-1]) in eos else "length"
        raw = processor.decode(new, skip_special_tokens=True)
        return raw, prompt_tokens, int(len(new)), finish

    meta = {
        "repository": manifest.get("repository"),
        "revision": manifest.get("revision"),
        "prompt_file": prompt_file,
        "prompt_sha256": hashlib.sha256(prompt_bytes).hexdigest(),
    }
    return infer, meta


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--arm", choices=("nemotron_full", "ovisocr3_bf16"), required=True
    )
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--device", default="cuda", choices=("cuda", "cpu"))
    parser.add_argument("--budget-mib", type=int, default=4096)
    parser.add_argument("--prompt-file", default="document_markdown.txt")
    parser.add_argument("--cases", default="")
    args = parser.parse_args(argv)
    if args.out.exists():
        raise SystemExit("output exists; registered runs never overwrite")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
    import torch
    from PIL import Image

    cases = json.loads((args.corpus / "cases.json").read_text(encoding="utf-8"))[
        "cases"
    ]
    if args.cases:
        keep = set(args.cases.split(","))
        cases = [c for c in cases if c["id"] in keep]
    poller = None
    if args.device == "cuda":
        total = torch.cuda.get_device_properties(0).total_memory
        torch.cuda.set_per_process_memory_fraction(
            min(1.0, args.budget_mib * 2**20 / total)
        )
        poller = Poller()
        poller.start()
    started = time.perf_counter()
    print("loading", args.arm, flush=True)
    if args.arm == "nemotron_full":
        infer, meta = load_nemotron(args.model_dir, args.device, torch)
    else:
        infer, meta = load_ovis(args.model_dir, args.device, torch, args.prompt_file)
    load_s = time.perf_counter() - started
    # One unscored request on a fixed non-corpus page, so kernel initialisation is not billed to page 1.
    warm = Image.new("RGB", (640, 160), "white")
    t0 = time.perf_counter()
    with torch.inference_mode():
        infer(warm)
    warmup_s = time.perf_counter() - t0
    rows = []
    for rep in range(args.reps):
        for case in cases:
            with Image.open(args.corpus / case["file"]) as source:
                image = source.convert("RGB")
            row = {
                "id": case["id"],
                "rep": rep,
                "fmt": "nemotron" if args.arm == "nemotron_full" else "markdown_html",
            }
            try:
                if args.device == "cuda":
                    torch.cuda.synchronize()
                t0 = time.perf_counter()
                with torch.inference_mode():
                    raw, prompt_tokens, new_tokens, finish = infer(image)
                if args.device == "cuda":
                    torch.cuda.synchronize()
                row.update(
                    latency_s=time.perf_counter() - t0,
                    raw=raw,
                    finish_reason=finish,
                    usage={
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": new_tokens,
                    },
                )
            except (RuntimeError, ValueError) as error:
                row.update(raw="", error=type(error).__name__ + ":" + str(error)[:200])
                if args.device == "cuda":
                    torch.cuda.empty_cache()
            rows.append(row)
            print(
                args.arm,
                case["id"],
                rep,
                f"{row.get('latency_s', float('nan')):.2f}s",
                flush=True,
            )
    resources = {
        "device": args.device,
        "load_s": load_s,
        "warmup_s": warmup_s,
        "peak_rss_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
        "budget_mib": args.budget_mib,
    }
    if poller:
        time.sleep(0.5)
        resources.update(poller.stop())
        resources["peak_torch_reserved_mib"] = torch.cuda.max_memory_reserved() / 2**20
    import transformers

    meta.update(
        torch=torch.__version__,
        transformers=transformers.__version__,
        python=sys.version.split()[0],
    )
    args.out.write_text(
        json.dumps(
            {"arm": args.arm, "meta": meta, "resources": resources, "results": rows},
            ensure_ascii=False,
            indent=1,
        ),
        encoding="utf-8",
    )
    print(json.dumps(resources))


if __name__ == "__main__":
    main()
