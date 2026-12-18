"""Hash every file of the pinned video model against configs/video-model-<id>.json (ADR-227 WP15).

The app checks exact sizes of the weights and the SHA-256 of the small files on every job; this
tool also hashes the weights (about 32 GB of reads for wan22-i2v-a14b), so run it once after a
download or a move, never during a registered measurement. It never downloads and never follows
a symlink. Prints one JSON line per component and exits 0 only when every file matches.

    uv run --no-sync python scripts/video_model_verify.py [--model wan22-i2v-a14b] [--models-root models]
"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.infrastructure import video_generation as video  # noqa: E402


def verify(config, models_root, hasher=video.file_matches):
    """Return one record per component: its directory label, file count and mismatching files."""
    records = []
    for name in video.COMPONENTS:
        component = config.components[name]
        directory = video.component_dir(models_root, component["dir"])
        bad = []
        if directory is not None:
            for relative, entry in sorted(component["files"].items()):
                try:
                    ok = hasher(
                        directory / relative, entry["bytes"], entry["sha256"], True
                    )
                except (OSError, ValueError):
                    ok = False
                if not ok:
                    bad.append(relative)
        records.append(
            dict(
                component=name,
                repository=component["repository"],
                revision=component["revision"],
                found=directory is not None,
                files=len(component["files"]),
                mismatched=bad,
                ok=directory is not None and not bad,
            )
        )
    return records


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default=video.DEFAULT_MODEL, choices=video.MODELS)
    parser.add_argument("--models-root", default=str(video.MODELS_ROOT))
    args = parser.parse_args(argv)
    config = video.load_config(video.CONFIG_DIR / video.MODELS[args.model], args.model)
    records = verify(config, Path(args.models_root))
    for record in records:
        print(json.dumps(record, ensure_ascii=False))
    return 0 if all(record["ok"] for record in records) else 1


if __name__ == "__main__":
    sys.exit(main())
