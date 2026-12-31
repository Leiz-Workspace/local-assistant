"""What the user's own Office file holds, so an edited copy may hold it too (ADR-202 D13).

The output checks refuse links, chart data and unlisted fields or formulas because a program
or a model could have written them. A copy of a user's file may keep exactly the ones that
file already had: ``source_parts`` lists them and ``office_output_checks`` compares. A macro,
an OLE object, a control, a template or an outside picture is never among them.
``lost_parts`` counts what of the source the copy no longer shows. Runs only in the office
worker, on the bytes of both files.
"""

import hashlib
import importlib
import posixpath
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, fields
from pathlib import Path

from src.application.services.office_plan_contract import (
    FORMULA_DENIED,
    FORMULA_DENIED_PREFIXES,
)
from src.infrastructure.office_reading import (
    CHART_DATA,
    CHART_ROOTS,
    HYPERLINK_TYPES,
    link_target,
)

R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
# Word fields that run something or read another file.
ACTIVE_FIELDS = frozenset(
    {
        "CONTROL",
        "DATABASE",
        "DDE",
        "DDEAUTO",
        "EMBED",
        "HTMLCONTROL",
        "IMPORT",
        "INCLUDE",
        "INCLUDEPICTURE",
        "INCLUDETEXT",
        "LINK",
        "MACROBUTTON",
        "PRINT",
        "RD",
    }
)
# PowerPoint click actions that start something; a jump to a slide is not one.
ACTIVE_ACTION = re.compile(r"ppaction://(?:macro|program|ole)", re.IGNORECASE)
# Element names a slide, a chart or a font table may keep when the source has them.
KEPT_ELEMENTS = frozenset(
    {
        "audioFile",
        "embedBold",
        "embedRegular",
        "embeddedFont",
        "externalData",
        "hlinkClick",
        "hlinkHover",
        "hlinkMouseOver",
        "quickTimeFile",
        "snd",
        "sndTgt",
        "videoFile",
        "wavAudioFile",
    }
)
# Functions the app never writes itself; INDIRECT may not name another workbook.
INSIDE_FUNCTIONS = frozenset({"CELL", "ENCODEURL", "INDIRECT", "INFO", "OFFSET"})
FORMULA_ELEMENTS = frozenset({"f", "formula", "formula1", "formula2", "definedName"})
TEXT_OR_ROW = re.compile(
    r'("(?:[^"]|"")*")|((?<![A-Z0-9_.])\$?[A-Z]{1,3}\$?)[0-9]+'
    r"|(?<![A-Z0-9_.$:])\$?[0-9]+:\$?[0-9]+(?![A-Z0-9_.:])"
)
FORMULA_TEXT = re.compile(r'"((?:[^"]|"")*)"')
FORMULA_CALL = re.compile(r"([A-Z_][A-Z0-9_.]*)\s*\(")
# A column of a table in this workbook: DuToan[2025], DuToan[[#Totals],[2025]].
TABLE_COLUMN = re.compile(
    r"(?<![\w.\\/])[^\W\d][\w.]*\[(?:'.|[^\[\]']|\[(?:'.|[^\[\]'])*\])*\]"
)
# Another workbook: [1]Sheet!A1, [so.xlsx]Sheet!A1, and a quoted name with a bracket. "|" is DDE.
OTHER_BOOK = re.compile(r"\[(?![@#\[])[^\[\]]*\][^\[\]]*!|\|")
OTHER_BOOK_QUOTED = re.compile(r"'(?:[^'\[]|'')*\[(?:[^']|'')*'!")
# The same written as a path (no sheet name holds these marks), as a workbook before one of
# its names (a sheet called "so.xlsx" stands before a cell), and as [so.xlsx] before a table.
OTHER_BOOK_PATH = re.compile(r"'(?:[^']|'')*[\\/](?:[^']|'')*'!")
OTHER_BOOK_NAME = re.compile(
    r"(?:'(?:[^']|'')*\.XL\w*'|[\w.]+\.XL\w*)!"
    r"(?!\$?(?:[A-Z]{1,3}\$?[0-9]|[0-9]+:|[A-Z]{1,3}:))"
)
OTHER_BOOK_TABLE = re.compile(r"\[[^\[\]]*\][^\W\d][\w.]*\[")
BOOK_ADDRESS = re.compile(r"\[[^\]]*(?:[0-9]+|\.XL\w*)\][^\[\]]*!|:/|'#")
QUOTED = re.compile(r'"([^"]*)"')
# The most slides one edit adds (an edit plan holds at most 12 operations).
ADDED_SLIDES = 12


@dataclass(frozen=True)
class SourceParts:
    """The links, chart workbooks, fields, formulas and element names of the source files."""

    links: frozenset = frozenset()
    places: frozenset = frozenset()
    actions: frozenset = frozenset()
    workbooks: frozenset = frozenset()
    fields: frozenset = frozenset()
    formulas: frozenset = frozenset()
    elements: frozenset = frozenset()
    chart_books: frozenset = frozenset()
    slides: int = 0

    def __or__(self, other):
        """Everything either of two sources holds."""
        merged = {
            item.name: getattr(self, item.name) | getattr(other, item.name)
            for item in fields(self)
            if item.name != "slides"
        }
        return SourceParts(slides=max(self.slides, other.slides), **merged)


NOTHING = SourceParts()


def name_of(node):
    """The element name without its namespace ("" for a comment)."""
    return node.tag.rsplit("}", 1)[-1] if isinstance(node.tag, str) else ""


def digest(raw):
    """The identity of a chart workbook: the copy must carry the same bytes."""
    return hashlib.sha256(raw).hexdigest()


def field_key(instruction):
    """One field instruction with its spacing evened out."""
    return " ".join(instruction.split())


def field_kept(instruction):
    """True for a field a copy may carry over: nothing active, and no script behind a link."""
    words = instruction.split()
    if not words or words[0].upper() in ACTIVE_FIELDS:
        return False
    return all(link_target(text) for text in QUOTED.findall(instruction))


def formula_key(formula):
    """One formula without its row numbers: a row added above moves them."""
    text = formula.strip().lstrip("=")
    pieces = [
        piece if index % 2 else "".join(piece.split()).upper()
        for index, piece in enumerate(re.split(r'("(?:[^"]|"")*")', text))
    ]
    return TEXT_OR_ROW.sub(row_mark, "".join(pieces))


def row_mark(match):
    """What ``formula_key`` keeps of one text, cell or whole-row reference."""
    if match[1]:
        return match[1]
    return f"{match[2].replace('$', '')}#" if match[2] else "#:#"


def other_book(formula):
    """True for a formula that names another workbook or a program (DDE)."""
    text = FORMULA_TEXT.sub('""', formula).upper()
    named = (OTHER_BOOK_QUOTED, OTHER_BOOK_PATH, OTHER_BOOK_NAME, OTHER_BOOK_TABLE)
    return any(pattern.search(text) for pattern in named) or bool(
        OTHER_BOOK.search(TABLE_COLUMN.sub("", text))
    )


def chart_books(root):
    """The references of one chart to another workbook, as ``formula_key`` writes them."""
    if root.tag not in CHART_ROOTS:
        return set()
    texts = [node.text or "" for node in root.iter() if name_of(node) == "f"]
    return {formula_key(text) for text in texts if other_book(text)}


def formula_kept(formula):
    """True for a formula of the user's file that reaches nothing outside the workbook."""
    if other_book(formula):
        return False
    outside = FORMULA_TEXT.sub('""', formula).upper()
    called = {name.removeprefix("_XLFN.") for name in FORMULA_CALL.findall(outside)}
    called = {name.removeprefix("_XLWS.") for name in called}
    if any(name.startswith(FORMULA_DENIED_PREFIXES) for name in called):
        return False
    texts = FORMULA_TEXT.findall(formula)
    if "INDIRECT" in called and any(BOOK_ADDRESS.search(t.upper()) for t in texts):
        return False
    denied = (called & FORMULA_DENIED) - INSIDE_FUNCTIONS
    if denied - {"HYPERLINK"}:
        return False
    return not denied or all(link_target(t) for t in texts)


def relationships(parts):
    """Every relationship of a package as (rels part, element)."""
    from src.infrastructure.office_output_checks import parse_xml

    for name, raw in parts.items():
        if name.endswith(".rels"):
            for relationship in parse_xml(raw):
                yield name, relationship


def parts_of(parts):
    """The ``SourceParts`` of one read package."""
    from src.infrastructure.office_output_checks import (
        field_instructions,
        parse_xml,
    )

    links = {
        item.attrib.get("Target", "")
        for _, item in relationships(parts)
        if item.attrib.get("Type") in HYPERLINK_TYPES
    }
    places, actions, kept_fields, formulas, elements = set(), set(), set(), set(), set()
    slides, books = 0, set()
    for name, raw in parts.items():
        if not name.endswith(".xml") or name.startswith("docProps/"):
            continue
        root = parse_xml(raw)
        books |= chart_books(root)
        for node in root.iter():
            element = name_of(node)
            if element in KEPT_ELEMENTS:
                elements.add(element)
                actions.add(node.attrib.get("action", ""))
            elif element == "hyperlink" and name.startswith("xl/"):
                places.add(node.attrib.get("location", ""))
            elif element in FORMULA_ELEMENTS and name.startswith("xl/"):
                text = (node.text or "").strip()
                if text and formula_kept(text):
                    formulas.add(formula_key(text))
            elif element == "sldId" and name == "ppt/presentation.xml":
                slides += 1
        if name.startswith("word/"):
            kept_fields |= {
                field_key(item) for item in field_instructions(root) if field_kept(item)
            }
    return SourceParts(
        links=frozenset(filter(link_target, links)),
        places=frozenset(places),
        actions=frozenset(a for a in actions if not ACTIVE_ACTION.match(a)),
        workbooks=frozenset(
            digest(raw) for name, raw in parts.items() if CHART_DATA.fullmatch(name)
        ),
        fields=frozenset(kept_fields),
        formulas=frozenset(formulas),
        elements=frozenset(elements),
        chart_books=frozenset(books),
        slides=slides,
    )


def source_parts(sources):
    """What a copy of these files may keep; a file that cannot be read allows nothing."""
    from src.infrastructure.office_output_checks import OutputRejected, read_package

    found = NOTHING
    for data in sources:
        try:
            found |= parts_of(read_package(data, chart_data=True))
        except OutputRejected:
            continue
    return found


def target_of(name, relationship):
    """The part an internal relationship names."""
    target = relationship.attrib.get("Target", "")
    if target.startswith("/"):
        return target[1:]
    base = posixpath.dirname(posixpath.dirname(name))
    return posixpath.normpath(posixpath.join(base, target))


def shown(root):
    """Every element of a part but the stand-ins an ``mc:Fallback`` repeats for old programs."""
    waiting = [root]
    while waiting:
        node = waiting.pop()
        if name_of(node) != "Fallback":
            yield node
            waiting.extend(reversed(node))


def rels_of(parts, name):
    """{id: (kind, target part or address, True for a hyperlink)} of one part."""
    from src.infrastructure.office_output_checks import parse_xml

    folder, base = posixpath.split(name)
    rels = f"{folder}/_rels/{base}.rels"
    found = {}
    for item in parse_xml(parts[rels]) if rels in parts else ():
        kind, link = item.get("Type", ""), item.get("Type") in HYPERLINK_TYPES
        target = item.get("Target", "") if link else target_of(rels, item)
        found[item.get("Id")] = kind.rsplit("/", 1)[-1], target, link
    return found


def link_of(node, rels):
    """The address one link element opens, or None; a relationship nothing uses is no link.

    A line of the contents table is no link of its own.
    """
    if name_of(node) not in ("hyperlink", "hlinkClick", "hlinkMouseOver"):
        return None
    _, target, link = rels.get(node.get(f"{{{R_NS}}}id"), ("", "", False))
    place = node.get("location") or node.get(f"{{{W_NS}}}anchor")
    if not link and (place or "").startswith("_Toc"):
        return None
    return target if link else place and "#" + place


def shown_on_sheet(parts, sheet):
    """How much of each kind one sheet shows; links as ("links", address)."""
    from src.infrastructure.office_output_checks import parse_xml

    rels, counts = rels_of(parts, sheet), Counter()
    for node in shown(parse_xml(parts[sheet])):
        counts["sparklines"] += name_of(node) == "sparkline"
        counts["backdrops"] += name_of(node) in ("legacyDrawingHF", "picture")
        if address := link_of(node, rels):
            counts["links", address] += 1
    for kind, part, _ in rels.values():
        if kind == "ctrlProp":
            counts["controls"] += 1
        elif kind in ("slicer", "timeline") and part in parts:
            # One part holds every slicer of the sheet.
            root = parse_xml(parts[part])
            counts["controls"] += sum(name_of(node) == kind for node in root)
        elif kind == "threadedComment":
            counts["threads"] += 1
        if kind != "drawing" or part not in parts:
            continue
        for node in shown(parse_xml(parts[part])):
            name = name_of(node)
            counts["charts"] += name == "chart"
            counts["pictures"] += name == "pic"
            counts["shapes"] += name in ("sp", "cxnSp")
    return counts


def shown_on_page(parts, name):
    """The same for a slide or a Word part, with its text pieces."""
    from src.infrastructure.office_output_checks import field_instructions, parse_xml

    rels, counts, words = rels_of(parts, name), Counter(), set()
    root = parse_xml(parts[name])
    for node in shown(root):
        kind = name_of(node)
        counts["charts"] += kind == "chart"
        counts["pictures"] += kind in ("pic", "imagedata")
        if address := link_of(node, rels):
            counts["links", address] += 1
        elif kind == "t" and (node.text or "").strip():
            words.add(node.text.strip())
    for item in map(field_key, field_instructions(root)):
        # A line of the contents table is no link of its own.
        if item.upper().startswith("HYPERLINK ") and "_Toc" not in item:
            counts["links", item] += 1
    return counts, words


def sheets_of(parts):
    """{sheet name: worksheet part} of a workbook."""
    from src.infrastructure.office_output_checks import parse_xml

    rels = "xl/_rels/workbook.xml.rels"
    targets = {
        item.attrib.get("Id"): target_of(rels, item) for item in parse_xml(parts[rels])
    }
    found = {}
    for node in parse_xml(parts["xl/workbook.xml"]).iter():
        if name_of(node) == "sheet":
            part = targets.get(node.attrib.get(f"{{{R_NS}}}id"))
            if part in parts:
                found[node.attrib.get("name")] = part
    return found


def pages_of(parts, suffix):
    """{identity: part} of the slides, or of the Word body with its headers and notes."""
    from src.infrastructure.office_output_checks import parse_xml

    if suffix == "docx":
        body = "word/document.xml"
        beside = ("header", "footer", "footnotes", "endnotes")
        rels = rels_of(parts, body).values()
        names = [body, *(part for kind, part, _ in rels if kind in beside)]
        return {name: name for name in names if name in parts}
    deck = "ppt/presentation.xml"
    rels = rels_of(parts, deck)
    return {
        node.get("id"): rels[key][1]
        for node in parse_xml(parts[deck]).iter()
        if name_of(node) == "sldId" and (key := node.get(f"{{{R_NS}}}id")) in rels
    }


def renamed_sheets(before, after):
    """{old name: new name} of the sheets that only changed their name.

    Sheets without a partner of their name are paired in the order of the workbook, when
    as many worksheets (or chart sheets) went as came.
    """
    pairs = {}
    for folder in {part.rsplit("/", 1)[0] for part in before.values()}:
        gone, new = (
            [n for n in one if n not in other and one[n].startswith(folder + "/")]
            for one, other in ((before, after), (after, before))
        )
        if len(gone) == len(new):
            pairs |= dict(zip(gone, new))
    return pairs


def own_themes(parts, suffix):
    """The theme parts of a file, without the one every file of a new program starts with."""
    package = importlib.import_module(suffix)
    start = Path(package.__file__).parent / "templates" / f"default.{suffix}"
    with zipfile.ZipFile(start) as blank:
        known = {blank.read(name) for name in blank.namelist() if "/theme/" in name}
    return {raw for name, raw in parts.items() if "/theme/theme" in name} - known


def lost_parts(data, source, suffix, copy=False):
    """{"lost_<kind>": count} of what the source shows and its copy does not.

    Unless the caller says it is a ``copy``, a file that shares neither the theme of the
    source nor half of its text is a new file. A sheet or slide missing from the copy was
    deleted on purpose and is not counted, but a sheet that is one chart counts as that chart.
    """
    from src.infrastructure.office_output_checks import OutputRejected, read_package

    lost = Counter()
    try:
        before = read_package(source, chart_data=True)
        after = read_package(data, chart_data=True)
        if suffix == "xlsx":
            sheets, names = sheets_of(before), sheets_of(after)
            renamed = renamed_sheets(sheets, names)
            names |= {old: names[new] for old, new in renamed.items()}
            old, new = (
                {name: shown_on_sheet(parts, part) for name, part in found.items()}
                for parts, found in ((before, sheets), (after, names))
            )
            for name, part in sheets.items():
                if part.startswith("xl/chartsheets/") and name not in new:
                    lost["charts"] += old[name]["charts"]
        else:
            read = [
                {
                    key: shown_on_page(p, part)
                    for key, part in pages_of(p, suffix).items()
                }
                for p in (before, after)
            ]
            old, new = ({key: page[0] for key, page in file.items()} for file in read)
            words, kept = (
                set().union(*(page[1] for page in file.values())) for file in read
            )
            if not copy and len(words & kept) * 2 < len(words):
                if not own_themes(before, suffix) & own_themes(after, suffix):
                    return {}
        if not old.keys() & new.keys():
            return {}
        for name in old.keys() & new.keys():
            for kind, count in (old[name] - new[name]).items():
                lost[kind if isinstance(kind, str) else kind[0]] += count
    except (OutputRejected, KeyError):
        return {}
    return {f"lost_{kind}": count for kind, count in lost.items()}
