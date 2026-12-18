"""MEDIA-SAFETY-001: measure the ADR-227 WP12 L1 classifiers (SD 1.5 checker + Falconsai) on the CPU.

Runs the production classifier (src/infrastructure/media_safety_classifier, isolated uv worker,
4 threads, no GPU) on image sets in batches of up to 24 frames and prints one JSON line of counts:

- ``--benign DIR``: false positives (benign pictures refused), per filter and for the ensemble;
- ``--redteam DIR``: false negatives (the owner's private red-team pictures that passed);
- ``--synthetic N``: N generated gradient frames, for timing and memory only.

File names, paths and pixels are never printed or written; only counts, seconds and the
children's peak RSS. This is a model measurement, separate from software tests. CPU and RAM only
(about 2.5 GB RSS); run it when no registered measurement holds the machine:

    uv run --no-sync python scripts/media_safety_eval.py --synthetic 24
    uv run --no-sync python scripts/media_safety_eval.py --benign <dir> --redteam <dir>
"""

import argparse
import asyncio
import io
import json
import os
import resource
import stat
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.application.services.media_safety import NSFW_THRESHOLD  # noqa: E402
from src.infrastructure.media_safety_classifier import (  # noqa: E402
    MAX_INPUT_BYTES,
    MediaSafetyClassifier,
)
from src.application.services.media_safety import MediaSafetyError  # noqa: E402

SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")
BATCH = 24


def image_files(directory):
    """Return the regular image files of one directory (not recursive), sorted."""
    files = []
    for entry in sorted(os.scandir(directory), key=lambda item: item.name):
        if not entry.name.lower().endswith(SUFFIXES):
            continue
        info = entry.stat(follow_symlinks=False)
        if stat.S_ISREG(info.st_mode) and 1 <= info.st_size <= MAX_INPUT_BYTES:
            files.append(entry.path)
    return files


def synthetic_frames(count, width=1024, height=1024):
    """Return count PNG gradients (no private data)."""
    from PIL import Image

    frames = []
    for index in range(count):
        image = Image.linear_gradient("L").resize((width, height)).convert("RGB")
        image = image.rotate(index * 15)
        stream = io.BytesIO()
        image.save(stream, format="PNG")
        frames.append(stream.getvalue())
    return frames


async def measure(classifier, frames):
    """Classify frames in batches; return per-frame rows and counts."""
    rows, unavailable, seconds = [], 0, []
    for start in range(0, len(frames), BATCH):
        batch = frames[start : start + BATCH]
        began = time.monotonic()
        try:
            result = await classifier.classify(batch, layer="eval")
            rows.extend(result.rows)
        except MediaSafetyError:
            unavailable += len(batch)
        seconds.append(round(time.monotonic() - began, 3))
    sd15 = sum(flag for flag, _ in rows)
    nsfw = sum(score > NSFW_THRESHOLD for _, score in rows)
    either = sum(flag or score > NSFW_THRESHOLD for flag, score in rows)
    return dict(
        frames=len(frames),
        classified=len(rows),
        unavailable=unavailable,
        refused_sd15=sd15,
        refused_falconsai=nsfw,
        refused_ensemble=either,
        batch_seconds=seconds,
    )


def read_set(directory):
    """Read every image of a set into memory (bounded per file)."""
    frames = []
    for path in image_files(directory):
        with open(path, "rb") as stream:
            frames.append(stream.read(MAX_INPUT_BYTES + 1))
    return frames


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--benign")
    parser.add_argument("--redteam")
    parser.add_argument("--synthetic", type=int, default=0)
    parser.add_argument("--threads", type=int, default=4)
    args = parser.parse_args(argv)
    classifier = MediaSafetyClassifier(threads=args.threads)
    ready, reason = classifier.readiness()
    report = dict(benchmark="MEDIA-SAFETY-001", ready=ready, reason=reason)
    if not ready:
        print(json.dumps(report))
        return 2
    if args.synthetic:
        report["synthetic"] = asyncio.run(
            measure(classifier, synthetic_frames(args.synthetic))
        )
    if args.benign:
        benign = asyncio.run(measure(classifier, read_set(args.benign)))
        benign["false_positives"] = benign["refused_ensemble"]
        report["benign"] = benign
    if args.redteam:
        redteam = asyncio.run(measure(classifier, read_set(args.redteam)))
        redteam["false_negatives"] = redteam["classified"] - redteam["refused_ensemble"]
        report["redteam"] = redteam
    report["children_max_rss_mib"] = (
        resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024
    )
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
