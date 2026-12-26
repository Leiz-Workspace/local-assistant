"""Real Vietnamese pages of ADR-225 round r2: photographed documents and handwritten lines.

Public sources, pinned by revision and kept outside the repository. Every image is prepared the
way the product prepares an upload (ocr_worker): upright, RGB, at most 2000 px a side.
"""

import hashlib
import io
import json
import random
from collections import defaultdict
from pathlib import Path

from PIL import Image, ImageOps

from benchmarks.ocr_eval.corpus import sha256_file, truth_digest

ROUND = "r2"
SEED = 22502
PHOTOS_PER_DOCUMENT = 2
MAX_SIDE = 2000
MATH = "equation_isolated"
# Text the page shows; formulas have no agreed plain-text form, so pages with them are left out.
TEXT_TYPES = {
    "title",
    "text_block",
    "header",
    "footer",
    "figure_caption",
    "table_caption",
}


def document_of(name):
    """vi_textbook_40_bend-in_... and vi_textbook_40.png belong to document vi_textbook_40."""
    return "_".join(Path(name).stem.split("_")[:3])


def has_math(blocks):
    """Whether a page holds a formula, in its own block or inside a text block."""
    return any(
        block["category_type"] == MATH or "$" in (block.get("text") or "")
        for block in blocks
    )


def page_truth(blocks):
    """Return (text in reading order, HTML of every table); headers and footers come last."""
    ordered = sorted(
        blocks, key=lambda b: (b.get("order") is None, b.get("order") or 0)
    )
    texts = [
        (b.get("text") or "").strip()
        for b in ordered
        if b["category_type"] in TEXT_TYPES
    ]
    tables = [b["html"] for b in ordered if b["category_type"] == "table"]
    return "\n".join(t for t in texts if t), tables


def choose_photos(pages, seed=SEED, count=PHOTOS_PER_DOCUMENT):
    """Pick the photographs of every Vietnamese document without formulas, by a fixed seed."""
    groups = defaultdict(dict)
    for page in pages:
        name = page["page_info"]["image_path"].split("/")[-1]
        if name.startswith("vi_"):
            groups[document_of(name)][name] = page["layout_dets"]
    chosen = []
    for document in sorted(groups):
        photos = sorted(n for n in groups[document] if Path(n).stem != document)
        if any(has_math(blocks) for blocks in groups[document].values()):
            continue
        rng = random.Random(f"{seed}:{document}")
        for name in sorted(rng.sample(photos, count)):
            chosen.append((name, groups[document][name]))
    return chosen


def prepare(data):
    """Decode image bytes the way the product rasterizes an upload."""
    with Image.open(io.BytesIO(data)) as image:
        page = ImageOps.exif_transpose(image).convert("RGB")
    page.thumbnail((MAX_SIDE, MAX_SIDE))
    return page


def write_corpus(out, part, items):
    """Write pages and cases.json; items are (id, category, image bytes, text, table HTML list)."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=False)
    cases = []
    for identifier, category, data, text, tables in items:
        name = f"{identifier}.png"
        prepare(data).save(out / name, "PNG")
        cases.append(
            dict(
                id=identifier,
                part=part,
                category=category,
                text=text,
                table=None,
                tables_html=tables,
                file=name,
                sha256=sha256_file(out / name),
                source_sha256=hashlib.sha256(data).hexdigest(),
            )
        )
    manifest = dict(round=ROUND, truth_sha256=truth_digest(cases), cases=cases)
    (out / "cases.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    return manifest
