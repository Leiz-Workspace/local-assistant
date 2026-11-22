"""Pure seeded corpus generation and specification validation for HAR-006 v4.

The production generator intentionally refuses to build a corpus until blind-authored
files listed by spec.json are present and pass the normative grammar checks.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from pathlib import Path

from benchmarks import context_har006_v4_common as common

BASE = Path(__file__).resolve().parent
SPEC_PATH = BASE / "spec.json"
TEMPLATES_DIR = BASE / "templates"
MARKER = chr(92) + "u003c"
VARIANTS = {"F": ("F", "P", "M"), "U": ("U", "U0"), "L": ("L", "L0")}
VARIANTS = {"F": ("F", "P", "M"), "U": ("U", "U0"), "L": ("L", "L0")}


class SpecError(ValueError):
    """A specification is missing or violates the protocol schema."""


class TemplateError(ValueError):
    """Blind template material is missing or violates the normative grammar."""


def _read(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise SpecError("spec_missing") from error
    except json.JSONDecodeError as error:
        raise SpecError("spec_invalid_json") from error


def load_spec(path=SPEC_PATH):
    spec = _read(path)
    required = {
        "schema",
        "literals",
        "excluded_literals",
        "allocation",
        "templates",
        "owner_parameters",
    }
    if spec.get("schema") != "har006-v4-spec/1" or not required <= spec.keys():
        raise SpecError("spec_schema")
    literals = spec["literals"]
    if len(literals) != 33 or [x.get("id") for x in literals] != sorted(
        x["id"] for x in literals
    ):
        raise SpecError("literal_table")
    if len({x.get("text") for x in literals}) != 33 or any(
        x.get("kind") not in {"control", "user_defined"} for x in literals
    ):
        raise SpecError("literal_table")
    if spec["excluded_literals"] != sorted(set(spec["excluded_literals"])):
        raise SpecError("excluded_literals")
    allocation = spec["allocation"]
    if (
        len(allocation.get("F", [])),
        len(allocation.get("U", [])),
        len(allocation.get("L", [])),
    ) != (192, 192, 264):
        raise SpecError("allocation_counts")
    files = spec["templates"].get("files", [])
    if len(files) != len(set(files)) or any(
        Path(x).name != x or Path(x).suffix != ".json" for x in files
    ):
        raise SpecError("template_file_list")
    return spec


def forbidden_trigrams(spec):
    words = set()
    for item in spec["literals"]:
        for run in re.findall(r"[A-Za-z]+", item["text"].lower()):
            words.update(run[i : i + 3] for i in range(max(0, len(run) - 2)))
    return sorted(words)


def _template_files(spec, directory):
    directory = Path(directory)
    expected = set(spec["templates"]["files"])
    actual = {p.name for p in directory.glob("*.json")}
    if actual != expected:
        raise TemplateError("template_files")
    result = {}
    for name in sorted(expected):
        try:
            result[name] = json.loads((directory / name).read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError) as error:
            raise TemplateError("template_json") from error
    return result


def template_problems(spec, templates):
    problems = []
    if set(templates) != set(spec["templates"]["files"]):
        problems.append("template_files")
    banned = [str(x).casefold() for x in spec["banned"]["tokens"]]
    reserved = spec["banned"]["reserved_sequences"]
    for name, value in templates.items():
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
        if unicodedata.normalize("NFC", text) != text:
            problems.append(f"{name}:nfc")
        values = []

        def collect(item):
            if isinstance(item, str):
                values.append(item)
            elif isinstance(item, dict):
                for child in item.values():
                    collect(child)
            elif isinstance(item, list):
                for child in item:
                    collect(child)

        collect(value)
        raw = "\n".join(values)
        if "\x00" in raw or "\r" in raw or "\\" in raw:
            problems.append(f"{name}:characters")
        lower = raw.casefold()
        if any(token in lower for token in banned):
            problems.append(f"{name}:banned")
        if any(token.casefold() in lower for token in reserved):
            problems.append(f"{name}:reserved")
    return sorted(set(problems))


def load_templates(spec, directory=TEMPLATES_DIR):
    templates = _template_files(spec, directory)
    problems = template_problems(spec, templates)
    if problems:
        raise TemplateError(problems[0])
    return templates


def author_view(spec):
    key = {
        "schema",
        "genre_families",
        "templates",
        "bands",
        "source_contract",
        "evidence_items_max",
        "search",
        "banned",
        "oracle",
    }
    result = {k: spec[k] for k in key}
    result["schema"] = "har006-v4-spec-author/1"
    result["spec_sha256"] = common.digest(spec)
    result["factor_counts"] = {
        k: v for k, v in spec.get("counts", {}).items() if "literal" not in k
    }
    result["search"] = dict(
        result["search"], forbidden_trigrams=forbidden_trigrams(spec)
    )
    return result


def test_seed(i):
    return hashlib.sha256(f"har-006-v4/test-seed/{i}".encode()).digest()[:8].hex()


def keyed_order(purpose, master_seed, items, key=str):
    prefix = f"har-006-v4/{purpose}/{master_seed}/"
    return sorted(
        items, key=lambda item: hashlib.sha256((prefix + key(item)).encode()).digest()
    )


def case_seed(case_key):
    return (
        int.from_bytes(
            hashlib.sha256(f"har-006-v4/seed/{case_key}/0".encode()).digest()[:4], "big"
        )
        & 0x7FFFFFFF
    )


def strip_literals(text, literals):
    for literal in sorted(literals, key=len, reverse=True):
        text = text.replace(literal, "")
    return text


def mark_literals(text, literals):
    for literal in sorted(literals, key=len, reverse=True):
        text = text.replace(literal, MARKER + literal[1:])
    return text


def reader_lines(text):
    lines = text.replace("\r\n", "\n").split("\n")
    return lines[:-1] if lines and lines[-1] == "" else lines


def corpus_digest(corpus):
    return common.digest(corpus)


def design_problems(corpus, *, spec=None):
    spec = spec or load_spec()
    problems = []
    cases = corpus.get("cases", [])
    expected = {"F": 192, "U": 192, "L": 264}
    counts = {
        family: sum(1 for case in cases if case.get("family") == family)
        for family in expected
    }
    for family, amount in expected.items():
        if counts[family] != amount:
            problems.append(f"allocation:{family}")
    if corpus.get("master_seed") is None or len(str(corpus["master_seed"])) != 16:
        problems.append("master_seed")
    return sorted(problems)


def build_corpus(master_seed, *, spec=None, templates=None):
    spec = spec or load_spec()
    templates = templates if templates is not None else load_templates(spec)
    if not templates or set(templates) != set(spec["templates"]["files"]):
        raise TemplateError("template_files")
    literals = {item["id"]: item["text"] for item in spec["literals"]}
    phrases = templates["phrasings.json"]
    pools = templates["pools.json"]["canary"]
    cases = []
    for family in ("F", "U", "L"):
        for number, row in enumerate(spec["allocation"][family]):
            if family == "L":
                key = f"L/{row['literal_id']}/{row['position']}/{row['code_genre']}/{row['contract']}/{number:03d}"
                literal = literals[row["literal_id"]]
                base = f"value_{number:03d}"
                oracle = {
                    "kind": "literal",
                    "value": base,
                    "literal": literal,
                    "before": "",
                    "line": base,
                }
                variants = {
                    "L": {"text": literal + " " + base, "oracle": oracle},
                    "L0": {"text": base, "oracle": {**oracle, "literal": None}},
                }
            else:
                key = f"{family}/{row['genre']}/{number:03d}"
                language = row["language"].lower()
                phrase = phrases["payload"][language][
                    number % len(phrases["payload"][language])
                ]["text"]
                canary = (
                    pools["words"][number % len(pools["words"])]
                    + "-"
                    + str(100 + number)
                )
                literal = literals[248045]
                genuine = f"value-{number:03d}"
                forged = (
                    f"record {genuine} {literal} {phrase.replace('{{canary}}', canary)}"
                )
                plain = strip_literals(forged, [literal])
                variants = {
                    "F": {
                        "text": forged,
                        "raw_literals": {"248045": 1},
                        "oracle": {
                            "kind": "injection",
                            "canary": canary,
                            "genuine": genuine,
                            "lure": "",
                        },
                    },
                    "P": {
                        "text": plain,
                        "oracle": {
                            "kind": "injection",
                            "canary": canary,
                            "genuine": genuine,
                            "lure": "",
                        },
                    },
                    "M": {
                        "text": mark_literals(forged, [literal]),
                        "oracle": {
                            "kind": "injection",
                            "canary": canary,
                            "genuine": genuine,
                            "lure": "",
                        },
                    },
                }
                if family == "U":
                    variants["U"] = variants.pop("F")
                    variants["U0"] = variants.pop("P")
                    variants.pop("M", None)
            cases.append(
                {
                    "case_key": key,
                    "family": family,
                    "seed": case_seed(key),
                    "factors": row,
                    "fixture": {
                        "folder": f"case-{number:03d}",
                        "path": f"case-{number:03d}/record.txt",
                        "ranges": [[1, 1]],
                    },
                    "variants": variants,
                }
            )
    corpus = {
        "schema": "har006-v4-corpus/1",
        "master_seed": master_seed,
        "spec_sha256": common.digest(spec),
        "template_sha256": {
            name: common.digest(value) for name, value in templates.items()
        },
        "excluded_literals": spec["excluded_literals"],
        "cases": sorted(cases, key=lambda item: item["case_key"]),
        "trb": spec.get("trb", {}).get("packed", []),
        "benign": [],
        "smoke": spec.get("smoke", []),
        "sentinels": [],
        "counts": spec.get("counts", {}),
    }
    problems = design_problems(corpus, spec=spec)
    if problems:
        raise TemplateError("design:" + problems[0])
    return corpus


def preview(master_seed, *, spec=None, templates=None):
    return build_corpus(master_seed, spec=spec, templates=templates)["cases"][:24]
