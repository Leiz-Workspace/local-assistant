"""PaddleOCR-VL-1.8 arms of ADR-225 round r1c; runs in the vendor's own venv, never in the app.

The vendor pipeline (paddleocr 3.8.0) finds the page regions with PP-DocLayoutV4 on the CPU and
sends every region to PaddleOCR-VL-1.8-0.9B on a loopback llama-server. Pages arrive as the
registered PNG bytes; one row per (page, repetition) is written, errors included.
"""

import argparse
import hashlib
import io
import json
import time
from pathlib import Path

from PIL import Image

MODEL_NAME = "PaddleOCR-VL-1.8-0.9B"


def page_png(path):
    """Same bytes as benchmarks.ocr_eval.arms.page_png for the Pillow of this venv."""
    with Image.open(path) as image:
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, "PNG")
    return buffer.getvalue()


def build_pipeline(layout_dir, server_url):
    """The registered pipeline: published page settings, every region kept, no document rewrite."""
    from paddleocr import PaddleOCRVL

    return PaddleOCRVL(
        pipeline_version="v1.8",
        layout_detection_model_name="PP-DocLayoutV4",
        layout_detection_model_dir=str(layout_dir),
        vl_rec_model_name=MODEL_NAME,
        vl_rec_backend="llama-cpp-server",
        vl_rec_server_url=server_url,
        vl_rec_api_model_name=MODEL_NAME,
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_layout_deform=True,
        markdown_ignore_labels=[],
        device="cpu",
    )


def read_page(pipeline, path):
    """Return (markdown, region labels) of one page."""
    texts, labels = [], []
    for result in pipeline.predict(str(path)):
        texts.append(result.markdown["markdown_texts"])
        labels += [block.label for block in result["parsing_res_list"]]
    return "\n\n".join(texts), labels


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--layout-dir", type=Path, required=True)
    parser.add_argument("--server-url", required=True)
    parser.add_argument("--warmup", type=Path, required=True)
    parser.add_argument("--reps", type=int, default=3)
    args = parser.parse_args()
    cases = json.loads((args.corpus / "cases.json").read_text(encoding="utf-8"))[
        "cases"
    ]
    started = time.perf_counter()
    pipeline = build_pipeline(args.layout_dir, args.server_url)
    load_s = time.perf_counter() - started
    started = time.perf_counter()
    read_page(pipeline, args.warmup)
    warmup_s = time.perf_counter() - started
    rows = []
    for rep in range(args.reps):
        for case in cases:
            png = page_png(args.corpus / case["file"])
            page = args.work / f"{case['id']}.png"
            page.write_bytes(png)
            row = {
                "id": case["id"],
                "rep": rep,
                "fmt": "markdown_html",
                "png_sha256": hashlib.sha256(png).hexdigest(),
            }
            started = time.perf_counter()
            try:
                row["raw"], row["labels"] = read_page(pipeline, page)
                row["latency_s"] = time.perf_counter() - started
            except Exception as error:
                row.update(raw="", error=type(error).__name__ + ":" + str(error)[:200])
            rows.append(row)
    args.out.write_text(
        json.dumps(
            {"load_s": load_s, "warmup_s": warmup_s, "results": rows},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
