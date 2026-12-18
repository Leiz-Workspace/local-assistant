"""Hash the pinned LatentSync GGUF and the pinned audio.cpp build (ADR-227 WP17).

The app checks the GGUF's exact size on every job and hashes the audio.cpp build files; this tool
also hashes the 2.1 GB GGUF against configs/lipsync-model-<id>.json, so run it once after a
download, a move or a build, never during a registered measurement. It never downloads, never
builds and never follows a symlink. Prints one JSON line per part and exits 0 only when both match.

    uv run --no-sync python scripts/lipsync_model_verify.py [--models-root models] [--runtime-dir DIR]
"""

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.infrastructure import lipsync  # noqa: E402


def verify(config, models_root, runtime_dir):
    """Return the GGUF record and the build record."""
    model = lipsync.model_path(config, models_root, full=True)
    build = lipsync.runtime_bin(config, runtime_dir, full=True)
    return [
        dict(
            part="model",
            repository=config.model["repository"],
            revision=config.model["revision"],
            file=config.model["file"],
            ok=model is not None,
        ),
        dict(
            part="audio_cpp",
            repository=config.runtime["repository"],
            commit=config.runtime["commit"],
            ok=build is not None,
        ),
    ]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--model", default=lipsync.DEFAULT_MODEL, choices=lipsync.MODELS
    )
    parser.add_argument("--models-root", default=str(lipsync.MODELS_ROOT))
    parser.add_argument("--runtime-dir", default=None)
    args = parser.parse_args(argv)
    config = lipsync.load_config(
        lipsync.CONFIG_DIR / lipsync.MODELS[args.model], args.model
    )
    runtime_dir = (
        Path(args.runtime_dir)
        if args.runtime_dir
        else lipsync.runtime_root(config, os.environ)
    )
    records = verify(config, Path(args.models_root), runtime_dir)
    for record in records:
        print(json.dumps(record, ensure_ascii=False))
    return 0 if all(record["ok"] for record in records) else 1


if __name__ == "__main__":
    sys.exit(main())
