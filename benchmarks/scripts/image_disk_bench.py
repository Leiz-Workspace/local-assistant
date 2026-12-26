"""Time the live FLUX.2 worker with its weights on two disks (ADR-226 §15.2).

Each disk runs cold (page cache of the weights dropped with posix_fadvise) and then again at
once; the second round reverses the disk order. Every run uses one prompt, seed and size.
Usage: image_disk_bench.py --first DIR --second DIR --output DIR
"""

import argparse
import json
import os
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BODY = json.dumps(
    dict(
        prompt="Ruộng bậc thang mùa lúa chín lúc bình minh, sương mỏng",
        width=1024,
        height=1024,
        steps=4,
        guidance=1.0,
        seed=20261226,
    )
)
STATS = (
    "code",
    "text_load_seconds",
    "encode_seconds",
    "image_load_seconds",
    "generate_seconds",
    "safety_seconds",
    "peak_cuda_reserved_mib",
)


def weights(directory):
    """Return the safetensors files of one snapshot."""
    return sorted(str(path) for path in Path(directory).rglob("*.safetensors"))


def evict(directories):
    """Drop the clean page cache of every weight file; needs no root."""
    for directory in directories:
        for path in weights(directory):
            descriptor = os.open(path, os.O_RDONLY)
            os.posix_fadvise(descriptor, 0, 0, os.POSIX_FADV_DONTNEED)
            os.close(descriptor)


def cached_gb(directory):
    """Return how much of the weights is in the page cache, from fincore."""
    listing = subprocess.run(
        ["fincore", "-b", "-n", "-o", "RES", *weights(directory)],
        capture_output=True,
        text=True,
    ).stdout
    return round(sum(map(int, listing.split())) / 1e9, 2)


def run(name, directory, kind, number, output, models):
    """Run one worker process and return its row."""
    stem = output / f"{number:02d}-{name}-{kind}"
    row = dict(n=number, disk=name, kind=kind, cached_before_gb=cached_gb(directory))
    started = time.monotonic()
    result = subprocess.run(
        [
            "uv",
            "run",
            "--offline",
            "--frozen",
            "--script",
            str(ROOT / "scripts/image_generation_worker_flux.py"),
            "--model-dir",
            str(directory),
            "--safety-dir",
            str(models / "stable-diffusion-v1-5"),
            "--nsfw-dir",
            str(models / "falconsai-nsfw-image-detection"),
            "--output",
            f"{stem}.png",
            "--device",
            "cuda-sequential",
            "--bench-stats",
            f"{stem}.json",
        ],
        input=BODY,
        capture_output=True,
        text=True,
        timeout=400,
    )
    row["wall"] = round(time.monotonic() - started, 1)
    stats = Path(f"{stem}.json")
    values = json.loads(stats.read_text()) if stats.exists() else {}
    row.update({key: values.get(key) for key in STATS}, rc=result.returncode)
    return row


def main():
    """Run cold and repeat on both disks, twice, the second time in reverse order."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--first", type=Path, required=True)
    parser.add_argument("--second", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--models", type=Path, default=ROOT / "models/image")
    args = parser.parse_args()
    args.output.mkdir(parents=True)
    disks = [("first", args.first), ("second", args.second)]
    number = 0
    for order in (disks, disks[::-1]):
        for name, directory in order:
            for kind in ("cold", "repeat"):
                number += 1
                if kind == "cold":
                    evict((args.first, args.second))
                row = run(name, directory, kind, number, args.output, args.models)
                with open(args.output / "rows.jsonl", "a", encoding="utf-8") as stream:
                    stream.write(json.dumps(row) + "\n")
                print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main()
