"""Registered OCR metrics of ADR-225 §4: CER/WER, diacritic accuracy, table TEDS, empty/invented output.

The text rules are ported unchanged from the 2026-12-08 scorer
(docs/NEMOTRON_PARSE_OCR_BENCH_2026-12-08.md §4): NFC + casefold + whitespace folding,
markup stripped, Levenshtein over characters, diacritic-word accuracy aligned on the
diacritic-stripped words. Added here: WER, an order-free word F1, TEDS and TEDS-struct
(Zhang-Shasha tree edit distance over table/tr/td trees with spans), empty and invented
output flags. Pure functions; no model calls and no third-party packages.
"""

from __future__ import annotations

import difflib
import json
import re
import unicodedata
from collections import Counter

from src.application.services.ocr_engine import markup_to_vision
from src.application.services.ocr_markup import (
    MAX_ROWS,
    Cell,
    Table,
    expand_grid,
    markdown_to_text,
    parse_html_tables,
    parse_pipe_tables,
)

FORMATS = ("plain", "markdown_html", "nemotron", "core_json")
INVENTED_SPAN_WORDS = 5
RUNAWAY_RATIO = 1.5


# ---------------------------------------------------------------- distances


def levenshtein(a, b) -> int:
    """Return the unit-cost edit distance of two sequences (Myers/Hyyrö bit-parallel)."""
    if len(a) < len(b):
        a, b = b, a
    m = len(b)
    if m == 0:
        return len(a)
    peq: dict = {}
    for index, item in enumerate(b):
        peq[item] = peq.get(item, 0) | (1 << index)
    full = (1 << m) - 1
    last = 1 << (m - 1)
    pv, mv, score = full, 0, m
    for item in a:
        eq = peq.get(item, 0)
        xv = eq | mv
        xh = (((eq & pv) + pv) ^ pv) | eq
        ph = mv | (~(xh | pv) & full)
        mh = pv & xh
        if ph & last:
            score += 1
        elif mh & last:
            score -= 1
        ph = ((ph << 1) | 1) & full
        mh = (mh << 1) & full
        pv = mh | (~(xv | ph) & full)
        mv = ph & xv
    return score


# ---------------------------------------------------------------- normalisation


def norm(text: str) -> str:
    """NFC, casefold and fold whitespace (2026-12-08 rule)."""
    text = unicodedata.normalize("NFC", text).casefold()
    return re.sub(r"\s+", " ", text).strip()


def base(text: str) -> str:
    """Strip every diacritic: NFD, drop combining marks, đ to d (2026-12-08 rule)."""
    text = unicodedata.normalize("NFD", text.replace("đ", "d").replace("Đ", "D"))
    return unicodedata.normalize(
        "NFC", "".join(ch for ch in text if not unicodedata.combining(ch))
    )


def strip_markup(text: str) -> str:
    """Drop Nemotron control/coordinate tokens, LaTeX tabular and Markdown marks (2026-12-08 rule)."""
    text = re.sub(r"<x_[0-9.]+><y_[0-9.]+>", " ", text)
    text = re.sub(
        r"</?s>|<pad>|<class_[^>]+>|<(?:no_bbox|no_classes|output_plain|output_markdown|predict_[a-z_]+)>",
        " ",
        text,
    )
    text = re.sub(r"\\begin\{tabular\}\{[^}]*\}|\\end\{tabular\}", " ", text)
    text = re.sub(r"\\multicolumn\{[0-9]+\}\{[^}]*\}\{([^}]*)\}", r"\1", text)
    text = re.sub(r"\\multirow\{[0-9]+\}\{[^}]*\}\{([^}]*)\}", r"\1", text)
    text = re.sub(r"\\(?:thead|textbf|textit)\{([^}]*)\}", r"\1", text)
    text = text.replace("\\\\", " ").replace("&", " ").replace("|", " ")
    text = re.sub(r"(?m)^\s*#+\s*", "", text)
    text = text.replace("**", " ").replace("```", " ")
    text = re.sub(r"(?m)^\s*[-:]{3,}\s*$", " ", text)
    return text


def core_json_parts(raw: str):
    """Read the CORE product reply {text, tables, uncertain_regions}; a non-JSON reply is plain text."""
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return raw, []
    if not isinstance(payload, dict):
        return raw, []
    text = payload.get("text") if isinstance(payload.get("text"), str) else ""
    tables = []
    for table in payload.get("tables") or []:
        rows = table.get("rows") if isinstance(table, dict) else None
        if isinstance(rows, list):
            tables.append(
                [[str(cell) for cell in row] for row in rows if isinstance(row, list)]
            )
    return text, tables


def prediction_text(raw: str, fmt: str) -> str:
    """Return the registered scoring text of one raw output (ADR-225 §4.1)."""
    if fmt not in FORMATS:
        raise ValueError(f"unknown output format {fmt!r}")
    if fmt == "core_json":
        text, tables = core_json_parts(raw)
        cells = [
            norm(cell)
            for rows in tables
            for row in rows
            for cell in row
            if cell.strip()
        ]
        folded = norm(text)
        # Registered rule: table rows are appended only when the text field holds fewer
        # than half of the non-empty cell strings, so a reply is never scored twice.
        if cells and sum(1 for cell in cells if cell in folded) * 2 < len(cells):
            text = (
                text
                + "\n"
                + "\n".join(
                    " ".join(cell for cell in row) for rows in tables for row in rows
                )
            )
        return norm(strip_markup(text))
    if fmt == "markdown_html":
        return norm(strip_markup(markdown_to_text(raw)))
    if fmt == "nemotron" and "<table" in raw.lower():
        return norm(strip_markup(markdown_to_text(raw)))
    return norm(strip_markup(raw))


# ---------------------------------------------------------------- text metrics


def cer(pred: str, gt: str) -> float:
    """Character error rate of normalised strings."""
    return levenshtein(pred, gt) / max(1, len(gt))


def wer(pred: str, gt: str) -> float:
    """Word error rate of normalised strings."""
    gw = gt.split()
    return levenshtein(pred.split(), gw) / max(1, len(gw))


def word_f1(pred: str, gt: str) -> float:
    """Order-free word F1 (bag of words): separates reading-order errors from recognition errors."""
    p, g = Counter(pred.split()), Counter(gt.split())
    if not p and not g:
        return 1.0
    overlap = sum((p & g).values())
    if not overlap:
        return 0.0
    precision, recall = overlap / sum(p.values()), overlap / sum(g.values())
    return 2 * precision * recall / (precision + recall)


def diacritic_word_acc(pred: str, gt: str):
    """Return (accuracy, correct, total) over ground-truth words that carry a diacritic (2026-12-08 rule)."""
    gw, pw = gt.split(), pred.split()
    matcher = difflib.SequenceMatcher(
        a=[base(w) for w in gw], b=[base(w) for w in pw], autojunk=False
    )
    correct = 0
    for a, b, n in matcher.get_matching_blocks():
        for k in range(n):
            if base(gw[a + k]) != gw[a + k]:
                correct += gw[a + k] == pw[b + k]
    total = sum(1 for w in gw if base(w) != w)
    return correct / max(1, total), correct, total


def has_content(pred: str) -> bool:
    """True when the scoring text holds any letter or digit (the invented-output rule)."""
    return any(ch.isalnum() for ch in pred)


def invented_span(pred: str, gt: str) -> int:
    """Longest run of predicted words whose diacritic-free form never occurs in the ground truth."""
    vocabulary = {base(w) for w in gt.split()}
    longest = run = 0
    for word in pred.split():
        run = 0 if base(word) in vocabulary else run + 1
        longest = max(longest, run)
    return longest


def word_precision(pred: str, gt: str) -> float:
    """Share of predicted words (bag) that the ground truth holds; 1.0 for an empty prediction."""
    p, g = Counter(pred.split()), Counter(gt.split())
    if not p:
        return 1.0
    return sum((p & g).values()) / sum(p.values())


# ---------------------------------------------------------------- tables


def _latex_cell(raw: str):
    """Return (text, rowspan, colspan) of one LaTeX tabular cell."""
    raw = raw.strip()
    rowspan = colspan = 1
    match = re.fullmatch(r"\\multicolumn\{([0-9]+)\}\{[^}]*\}\{(.*)\}", raw, re.S)
    if match:
        colspan, raw = int(match.group(1)), match.group(2).strip()
    match = re.fullmatch(r"\\multirow\{([0-9]+)\}\{[^}]*\}\{(.*)\}", raw, re.S)
    if match:
        rowspan, raw = int(match.group(1)), match.group(2).strip()
    raw = re.sub(r"\\(?:thead|textbf|textit)\{([^}]*)\}", r"\1", raw)
    raw = re.sub(r"\\(?:hline|cline\{[^}]*\})", "", raw)
    return raw.strip(), max(1, min(20, rowspan)), max(1, min(20, colspan))


def parse_latex_tables(raw: str) -> list[Table]:
    """Parse LaTeX tabular blocks; empty cells under a \\multirow are placeholders and are dropped."""
    tables = []
    for match in re.finditer(
        r"\\begin\{tabular\}\{[^}]*\}(.*?)\\end\{tabular\}", raw, re.S
    ):
        covered: set[tuple[int, int]] = set()
        rows = []
        for r, line in enumerate(x for x in match.group(1).split("\\\\") if x.strip()):
            row, c = [], 0
            for part in line.split("&"):
                text, rowspan, colspan = _latex_cell(part)
                if (r, c) in covered and not text:
                    c += 1
                    continue
                for dr in range(1, rowspan):
                    for dc in range(colspan):
                        covered.add((r + dr, c + dc))
                row.append(Cell(text=text, rowspan=rowspan, colspan=colspan))
                c += colspan
            rows.append(row)
        if rows:
            tables.append(Table(rows=rows))
    return tables


def prediction_tables(raw: str, fmt: str) -> list[Table]:
    """Return every table the output states, in the structure its format carries."""
    if fmt == "core_json":
        _, tables = core_json_parts(raw)
        return [
            Table(rows=[[Cell(text=c) for c in row] for row in rows])
            for rows in tables
            if rows
        ]
    found = parse_html_tables(raw) if "<table" in raw.lower() else []
    if not found and "\\begin{tabular}" in raw:
        found = parse_latex_tables(raw)
    if not found:
        found = parse_pipe_tables(strip_nemotron_tokens(raw))
    return found


def product_tables(raw: str, fmt: str) -> list[Table]:
    """Tables in the span-free shape the product's VisionResult carries (ADR-225 §4.2, gate G2).

    CORE JSON is already that shape. OvisOCR3 Markdown/HTML goes through the OCR-2 mapping
    (ocr_engine.markup_to_vision), exactly as the product would store it. Other formats have
    no product path; they get the same rule: spans laid out on a grid with "" in the
    spanned positions, all-empty rows dropped.
    """
    if fmt == "core_json":
        return prediction_tables(raw, fmt)
    if fmt == "markdown_html":
        grids = [table["rows"] for table in markup_to_vision(raw)["tables"]]
    else:
        grids = []
        for table in prediction_tables(raw, fmt):
            rows = [row for row in expand_grid(table) if any(c.strip() for c in row)]
            if rows:
                grids.append(rows[:MAX_ROWS])
    return [Table(rows=[[Cell(text=c) for c in row] for row in rows]) for rows in grids]


def strip_nemotron_tokens(raw: str) -> str:
    """Drop only Nemotron control and coordinate tokens, keeping table pipes."""
    raw = re.sub(r"<x_[0-9.]+><y_[0-9.]+>", "\n", raw)
    return re.sub(
        r"</?s>|<pad>|<class_[^>]+>|<(?:predict_[a-z_]+|output_[a-z]+|no_[a-z]+)>",
        "\n",
        raw,
    )


def gt_table(rows: list[list]) -> Table:
    """Build a ground-truth table from rows of strings or [text, rowspan, colspan] triples."""
    out = []
    for row in rows:
        cells = []
        for cell in row:
            if isinstance(cell, str):
                cells.append(Cell(text=cell))
            else:
                cells.append(Cell(text=cell[0], rowspan=cell[1], colspan=cell[2]))
        out.append(cells)
    return Table(rows=out)


class _Node:
    __slots__ = ("label", "text", "children")

    def __init__(self, label, text="", children=()):
        self.label, self.text, self.children = label, text, list(children)


def _tree(table: Table) -> _Node:
    return _Node(
        "table",
        children=[
            _Node(
                "tr",
                children=[
                    _Node(("td", cell.rowspan, cell.colspan), norm(cell.text))
                    for cell in row
                ],
            )
            for row in table.rows
        ],
    )


def _postorder(root):
    nodes, leftmost = [], []

    def walk(node):
        first = None
        for child in node.children:
            index = walk(child)
            if first is None:
                first = index
        nodes.append(node)
        leftmost.append(leftmost[first] if first is not None else len(nodes) - 1)
        return len(nodes) - 1

    walk(root)
    return nodes, leftmost


def tree_edit_distance(a: _Node, b: _Node, rename) -> float:
    """Zhang-Shasha ordered tree edit distance with unit insert/delete and the given rename cost."""
    na, la = _postorder(a)
    nb, lb = _postorder(b)
    keyroots_a = sorted(
        {max(i for i in range(len(na)) if la[i] == leaf) for leaf in set(la)}
    )
    keyroots_b = sorted(
        {max(j for j in range(len(nb)) if lb[j] == leaf) for leaf in set(lb)}
    )
    td = [[0.0] * len(nb) for _ in na]
    for i in keyroots_a:
        for j in keyroots_b:
            ioff, joff = la[i] - 1, lb[j] - 1
            m, n = i - la[i] + 2, j - lb[j] + 2
            fd = [[0.0] * n for _ in range(m)]
            for x in range(1, m):
                fd[x][0] = fd[x - 1][0] + 1
            for y in range(1, n):
                fd[0][y] = fd[0][y - 1] + 1
            for x in range(1, m):
                for y in range(1, n):
                    xa, yb = x + ioff, y + joff
                    if la[xa] == la[i] and lb[yb] == lb[j]:
                        fd[x][y] = min(
                            fd[x - 1][y] + 1,
                            fd[x][y - 1] + 1,
                            fd[x - 1][y - 1] + rename(na[xa], nb[yb]),
                        )
                        td[xa][yb] = fd[x][y]
                    else:
                        p, q = la[xa] - 1 - ioff, lb[yb] - 1 - joff
                        fd[x][y] = min(
                            fd[x - 1][y] + 1,
                            fd[x][y - 1] + 1,
                            fd[p][q] + td[xa][yb],
                        )
    return td[len(na) - 1][len(nb) - 1]


def _count(node: _Node) -> int:
    return 1 + sum(_count(child) for child in node.children)


def teds(pred: Table, gt: Table, structure_only: bool = False) -> float:
    """TEDS = 1 - TED / max(|T_pred|, |T_gt|); a td rename costs its normalised content edit distance."""

    def rename(x, y):
        if x.label != y.label:
            return 1.0
        if structure_only or x.label in ("table", "tr"):
            return 0.0
        if not x.text and not y.text:
            return 0.0
        return levenshtein(x.text, y.text) / max(len(x.text), len(y.text))

    a, b = _tree(pred), _tree(gt)
    return 1.0 - tree_edit_distance(a, b, rename) / max(_count(a), _count(b))


def best_teds(preds: list[Table], gt: Table):
    """Return (TEDS, TEDS-struct) of the predicted table that best matches gt; (0, 0) when none."""
    best = (0.0, 0.0)
    for pred in preds:
        score = (teds(pred, gt), teds(pred, gt, structure_only=True))
        if score > best:
            best = score
    return best


def legacy_grid_acc(preds: list[Table], gt: Table):
    """The 2026-12-08 `grid` rule: exact cell match by (row, column) after aligning the header row."""
    if not preds:
        return None
    gt_grid = [[norm(c) for c in row] for row in expand_grid(gt)]
    best = 0.0
    for pred in preds:
        grid = [[norm(c) for c in row] for row in expand_grid(pred)]
        start = next(
            (i for i, row in enumerate(grid) if row and row[0] == gt_grid[0][0]), 0
        )
        grid = grid[start:]
        total = sum(len(row) for row in gt_grid)
        ok = sum(
            1
            for i, row in enumerate(gt_grid)
            for j, cell in enumerate(row)
            if i < len(grid) and j < len(grid[i]) and grid[i][j] == cell
        )
        best = max(best, ok / max(1, total))
    return best


# ---------------------------------------------------------------- one page


def score_page(case: dict, raw: str, fmt: str) -> dict:
    """Score one output against one corpus case; every registered metric of ADR-225 §4."""
    pred = prediction_text(raw, fmt)
    gt = norm(case["text"])
    row = {"blank": not gt, "has_content": has_content(pred)}
    if not gt:
        row["invented"] = row["has_content"]
        return row
    dacc, dcor, dtot = diacritic_word_acc(pred, gt)
    row.update(
        empty=not row["has_content"],
        cer=cer(pred, gt),
        cer_base=cer(base(pred), base(gt)),
        wer=wer(pred, gt),
        word_f1=word_f1(pred, gt),
        dia_acc=dacc,
        dia_correct=dcor,
        dia_total=dtot,
        chars=len(gt),
        edits=levenshtein(pred, gt),
        edits_base=levenshtein(base(pred), base(gt)),
        words=len(gt.split()),
        word_edits=levenshtein(pred.split(), gt.split()),
        word_precision=word_precision(pred, gt),
        invented_span=invented_span(pred, gt),
        runaway=len(pred) > RUNAWAY_RATIO * len(gt),
    )
    # Registered rule (ADR-225 §4.3): a run of INVENTED_SPAN_WORDS words absent from the
    # truth, or a reply longer than RUNAWAY_RATIO x the truth (a repetition loop), is invented.
    row["invented"] = row["invented_span"] >= INVENTED_SPAN_WORDS or row["runaway"]
    if case.get("table"):
        truth = gt_table(case["table"])
        preds = prediction_tables(raw, fmt)
        row["teds"], row["teds_struct"] = best_teds(preds, truth)
        row["teds_product"], row["teds_struct_product"] = best_teds(
            product_tables(raw, fmt), truth
        )
        row["grid"] = legacy_grid_acc(preds, truth)
        flat = [norm(cell) for r in expand_grid(truth) for cell in r if cell.strip()]
        row["cells_found"] = sum(1 for cell in flat if cell in pred) / max(1, len(flat))
    return row
