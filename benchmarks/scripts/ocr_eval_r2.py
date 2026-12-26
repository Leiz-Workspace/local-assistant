"""ADR-225 round r2: build the real-page corpora and score them (§13).

  photo SOURCE OUT     56 photographs of 28 documents from MDPBench (Apache-2.0); downloads the chosen pictures
  hand PARQUET OUT     the 201 test lines of UIT-HWDB-line; needs pyarrow (the vendor venv has it)
  score PART --corpus DIR --out F ARM.json...

The arms run through ocr_eval_r1.py (CORE) and ocr_eval_r1c.py (PaddleOCR-VL), unchanged, --reps 1.
"""

import argparse
import json
import os
import urllib.request
from pathlib import Path

from benchmarks.ocr_eval import real_pages

MDPBENCH = "https://huggingface.co/datasets/Delores-Lin/MDPBench/resolve/b17f061400103313fd92094395b82e0bf9fcf386/MDPBench_img_public/"


def build_photo(source, out):
    """Download the chosen photographs once and write the corpus."""
    pages = json.loads((source / "MDPBench_public.json").read_text(encoding="utf-8"))
    items = []
    for name, blocks in real_pages.choose_photos(pages):
        path = source / name
        if not path.is_file():
            with urllib.request.urlopen(MDPBENCH + name, timeout=60) as reply:
                path.write_bytes(reply.read())
        text, tables = real_pages.page_truth(blocks)
        kind = name.split("_")[1]
        items.append((Path(name).stem, kind, path.read_bytes(), text, tables))
    return real_pages.write_corpus(out, "photo", items)


def build_hand(source, out):
    """Write one page per handwritten line."""
    import pyarrow.parquet as parquet

    items = [
        (f"line_{n:03d}", "line", row["image"]["bytes"], row["content"], [])
        for n, row in enumerate(parquet.read_table(source).to_pylist())
    ]
    return real_pages.write_corpus(out, "hand", items)


def score(args):
    """Score one part; arms of another corpus or commit are refused."""
    from benchmarks.ocr_eval import corpus, real_score

    manifest = corpus.load(args.corpus)
    files = [json.loads(p.read_text(encoding="utf-8")) for p in args.arms]
    if len({f["meta"]["head"] for f in files}) != 1 or {
        f["meta"]["corpus_truth_sha256"] for f in files
    } != {manifest["truth_sha256"]}:
        raise SystemExit("arms come from different commits or another corpus")
    group = real_pages.document_of if args.part == "photo" else str
    report = real_score.evaluate(args.part, files, manifest["cases"], group)
    with args.out.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=1)
    for name, arm in report["arms"].items():
        print(name, {k: v for k, v in arm.items() if k != "rows"})
    print(json.dumps(report["comparisons"], indent=1))


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("photo", "hand"):
        command = commands.add_parser(name)
        command.add_argument("source", type=Path)
        command.add_argument("out", type=Path)
    scoring = commands.add_parser("score")
    scoring.add_argument("part", choices=("photo", "hand"))
    scoring.add_argument("--corpus", type=Path, required=True)
    scoring.add_argument("--out", type=Path, required=True)
    scoring.add_argument("arms", type=Path, nargs="+")
    args = parser.parse_args(argv)
    if args.command == "score":
        return score(args)
    build = build_photo if args.command == "photo" else build_hand
    manifest = build(args.source, args.out)
    print(len(manifest["cases"]), "pages truth_sha256=" + manifest["truth_sha256"])


if __name__ == "__main__":
    main()
