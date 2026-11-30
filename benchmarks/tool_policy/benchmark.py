"""Command-line offline TPE-2 replay; no network or inference services."""

import argparse
import json
from pathlib import Path

from .corpus import corpus, metadata
from .runner import run
from .scorer import score


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = {"metadata": metadata(), "records": score(run(corpus()))}
    rendered = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
