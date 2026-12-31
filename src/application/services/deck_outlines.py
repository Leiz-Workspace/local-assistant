"""What the slides of a deck say for each kind of work: the outlines of the library (ADR-242).

A look (``deck_design``) says how a deck is drawn; an outline says which slides a quarterly
report or a thesis defence has, in what order, and what only the user can fill in. The planner
still writes the deck and leaves out what does not suit the request. Pure functions: no I/O
after the files are read.
"""

import copy
import functools
import json
import logging
import re
from pathlib import Path

from src.application.services import editions
from src.application.services.file_claim_guard import fold

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[3] / "configs/deck_outlines"
KEYS = {"id", "name", "group", "use", "editions", "slides"}
SLIDE_KEYS = {"title", "form", "say", "own"}
FEWEST, MOST = 5, 16
OPEN = "……"
# How the planner writes a slide so that the host draws it in this form (see deck_forms).
FORMS = {
    "title": "title layout",
    "bullets": "bullets, 3-5 full points",
    "cards": "bullets, 3-5 points, each “Tên ngắn: một câu giải thích”",
    "steps": "bullets, 3-6 points, each “Bước 1: việc làm”, or a time, a month or a year "
    "before the colon",
    "numbers": "bullets, 2-4 points, each “Tên: con số” and nothing more",
    "quote": "bullets with one point, a sentence between “ and ”",
    "two_column": "two_column, 3-4 points on each side",
    "table": "table, the first row the names of the columns",
    "chart": "chart",
}
# A slide of a known kind of deck never needs the eight points a plain one may have.
MOST_POINTS = 6
NOTE = (
    "\n\nHost note: this kind of deck is built as listed below. Keep the order, and write every "
    "slide in the layout and the form its line names. The titles are of the user's own subject, "
    "not these names. Leave out a slide that does not suit the request, and add what the user "
    "asks for beside the list.{count}\n"
    "Lines with a star hold what only the user knows: use what they gave. For what they did not "
    "give write its label and “……”, such as “Doanh thu: ……”, at most four on a slide. Lines "
    "marked “(trống)” are not known at all: write only their labels, each with “……”, and for a "
    "chart or a table its names with “……” in the other cells. Never guess a figure, a name, a "
    "date or what somebody said. The other slides are written in full with what is generally "
    "true and useful, never with “……”. Put the number of the line a slide follows in its "
    "“part”, and 0 when it follows none.\n\nThe slides of “{name}”:\n{slides}"
)


PART = "part"
# A longer text before a colon is a sentence, not the name of what follows.
LONGEST_LABEL = 45
# Rows and points that are open as a whole; more of them say nothing.
MOST_OPEN = 3
ZERO = re.compile(r"\s*0(?:[.,]0+)?\s*%?\s*")
LABEL = re.compile(r"^\s*([^:]+?)\s*(?::\s+|\s[–-]\s)(.+)$", re.DOTALL)
# The first column of such a table holds names, which are as unknown as the rest.
NAMES = re.compile(
    r"(?<!\w)(?:họ tên|họ và tên|tên|người|thành viên|khách)(?!\w)", re.I
)


class OutlineError(ValueError):
    """An outline that does not follow the format."""


def require(condition, message):
    """Raise when an outline breaks a rule of the format."""
    if not condition:
        raise OutlineError(message)


def check_outline(outline, source="outline"):
    """Check the keys, the forms and the texts of one outline."""
    where = f"{source}:{outline.get('id')}"
    require(set(outline) == KEYS, f"{where}: keys")
    for key in ("id", "name", "group", "use"):
        require(
            isinstance(outline[key], str) and outline[key].strip(), f"{where}: {key}"
        )
    require(editions.sound(outline["editions"]), f"{where}: editions")
    slides = outline["slides"]
    require(type(slides) is list and FEWEST <= len(slides) <= MOST, f"{where}: slides")
    for slide in slides:
        require({"title", "form", "say"} <= set(slide) <= SLIDE_KEYS, f"{where}: slide")
        require(slide["form"] in FORMS, f"{where}: form {slide['form']}")
        for key in ("title", "say"):
            text = slide[key]
            fits = isinstance(text, str) and 0 < len(text.strip()) <= 160
            require(fits, f"{where}: {key}")
        require(slide.get("own", True) is True, f"{where}: own")
    require(slides[0]["form"] == "title", f"{where}: the first slide is no title")
    return outline


@functools.lru_cache(maxsize=2)
def library(root=ROOT):
    """Load and check every outline once; the order is that of the files."""
    outlines = {}
    for path in sorted(Path(root).glob("*.json")):
        for outline in json.loads(path.read_text(encoding="utf-8"))["outlines"]:
            check_outline(outline, path.name)
            require(outline["id"] not in outlines, f"duplicate {outline['id']}")
            outlines[outline["id"]] = outline
    LOGGER.info("deck_outlines_loaded count=%d", len(outlines))
    return outlines


def line(number, slide, empty=()):
    """One slide of an outline as the planner reads it."""
    star = "* " if slide.get("own") else ""
    open_mark = "(trống) " if number in empty else ""
    form = FORMS[slide["form"]]
    if number in empty and slide["form"] == "chart":
        form = FORMS["table"]
    return f"{number}. {star}{open_mark}{slide['title']}: {slide['say']} [{form}]"


def note(outline, count=None, empty=()):
    """What the planner is told about the slides of this kind of deck.

    ``empty``: the numbers of the slides the user gave nothing for.
    """
    exact = (
        f" The user wants exactly {count} slides: join or leave out the least important ones."
        if count and count != len(outline["slides"])
        else ""
    )
    lines = (
        line(number, slide, empty) for number, slide in enumerate(outline["slides"], 1)
    )
    return NOTE.format(count=exact, name=outline["name"], slides="\n".join(lines))


def own_slides(outline):
    """The slides that hold what only the user knows, by number; a cover is always written."""
    return {
        number: slide
        for number, slide in enumerate(outline["slides"], 1)
        if slide.get("own") and slide["form"] != "title"
    }


MOST_ON_A_SIDE = 5
LONG_REQUEST = 600
MANY_POINTS = re.compile(
    r"\b(?:[7-9]|[1-9]\d)\s+(?:y|gach|diem|dong|muc|tieu chi|buoc|cau|bullets?|points?)\b"
)


def readable(schema, request):
    """The schema of a plan with few enough points on a slide to be read from a chair.

    Measured 2026-12-29: a deck for children of ten had four slides of sixteen points each. A
    user who gives a long text, or asks for more points, keeps the room of the format.
    """
    if len(request) > LONG_REQUEST or MANY_POINTS.search(fold(request)):
        return schema
    schema = copy.deepcopy(schema)
    for layout in schema["properties"]["slides"]["items"]["anyOf"]:
        for key, most in (
            ("bullets", MOST_POINTS),
            ("left", MOST_ON_A_SIDE),
            ("right", MOST_ON_A_SIDE),
        ):
            if key in layout["properties"]:
                layout["properties"][key] = {
                    **layout["properties"][key],
                    "maxItems": most,
                }
    return schema


def shorter(schema, outline):
    """The schema of a plan that follows an outline.

    Each slide has fewer points and names the line it follows, so the host knows which slides
    the user gave nothing for.
    """
    schema = copy.deepcopy(schema)
    part = {"type": "integer", "minimum": 0, "maximum": len(outline["slides"])}
    for layout in schema["properties"]["slides"]["items"]["anyOf"]:
        if "bullets" in layout["properties"]:
            layout["properties"]["bullets"]["maxItems"] = MOST_POINTS
        layout["properties"] = {PART: part, **layout["properties"]}
        layout["required"] = [PART, *layout["required"]]
    return schema


def labels(say):
    """What a line of an outline asks for, as open labels: "tên, vai trò" is two.

    A sentence about the slide is no list of labels: its points stay bare.
    """
    names = [name.strip() for name in re.split(r",| và ", say) if name.strip()]
    if len(names) < 2 or any(len(name.split()) > 4 for name in names):
        return [OPEN] * MOST_OPEN
    return [f"{name[0].upper()}{name[1:]}: {OPEN}" for name in names[:4]]


def opened_points(points, say, known):
    """The points of a slide nobody gave the facts of: their names stay, the rest is open."""
    kept = []
    for point in points:
        found = LABEL.match(point)
        if known(point):
            kept.append(point)
        elif found and len(found[1]) <= LONGEST_LABEL:
            text = found[2] if known(found[2]) else OPEN
            kept.append(f"{found[1]}: {text}")
        elif point.rstrip().endswith(":") and len(point) <= LONGEST_LABEL:
            kept.append(f"{point.rstrip()} {OPEN}")
    kept = [point for point in dict.fromkeys(kept) if point.strip(" .…")]
    if len(kept) == 1 < len(points) and kept[0].endswith(OPEN):
        # Five made up products left one lonely "Đồ ăn nhẹ: ……" on a slide (2026-12-30).
        kept += [name for name in labels(say) if name != OPEN and name not in kept]
    return kept or labels(say)


def opened_table(table, known):
    """A table with its titles and row names; a cell nobody gave is left open."""
    head, *body = table
    first = 0 if NAMES.search(str(head[0])) else 1
    rows = [
        [
            cell if place < first or known(str(cell)) else OPEN
            for place, cell in enumerate(row)
        ]
        for row in body
    ]
    filled = [row for row in rows if any(str(cell) != OPEN for cell in row)]
    left = [row for row in rows if row not in filled]
    return [head, *filled, *left[: max(0, MOST_OPEN - len(filled))]]


def without_padding(table, known):
    """A table without the rows of zeros that only make it longer.

    Measured 2026-12-29: three answers of a survey got "Không rõ 0%" and "Khác 0%" after them.
    A zero can be said without a figure, so the names beside it tell whether the user meant it.
    """
    head, *body = table

    def padding(row):
        zeros = [bool(ZERO.fullmatch(str(cell))) for cell in row]
        named = all(zero or known(str(cell)) for zero, cell in zip(zeros, row))
        return any(zeros) and not named

    kept = [row for row in body if not padding(row)]
    return [head, *kept] if kept else table


def joined_line(title, outline, empty):
    """The open line a joined slide also holds, or 0.

    Measured 2026-12-29: "Kết luận và cảm ơn" was taken for the thanks alone, so the deck of a
    thesis without results kept a conclusion the model made up.
    """
    parts = [set(fold(part).split()) for part in re.split(r" và | & |, ", title)]
    if len(parts) < 2:
        return 0
    for number in sorted(empty):
        name = set(fold(outline["slides"][number - 1]["title"]).split())
        if any(part and part <= name for part in parts):
            return number
    return 0


def lines_of(slides, outline, empty=()):
    """The number of the line each slide follows, 0 for none.

    The numbers of the model slip by one when it adds or joins slides (measured 2026-12-29), so
    the title decides; its number counts only for a line no title names, and only when no other
    line is nearer to the title: "Kế hoạch năm 2027" was numbered as "Thực hiện so với kế
    hoạch", which the user gave nothing for, and its four points were emptied.
    """
    names = [set(fold(slide["title"]).split()) for slide in outline["slides"]]
    found, given = [], []
    for slide in slides:
        title = set(fold(str(slide.get("title", ""))).split())
        shares = [len(title & name) / len(name) for name in names]
        best, part = max(shares), slide.get(PART, 0)
        number = shares.index(best) + 1 if best >= 0.6 else 0
        # One word in common ("luận") makes no line the nearest.
        shared = len(title & names[shares.index(best)])
        nearer = (
            best >= 0.5
            and shared > 1
            and not (
                type(part) is int
                and 0 < part <= len(names)
                and shares[part - 1] == best
            )
        )
        given.append(shares.index(best) + 1 if nearer else part)
        if number not in empty and (not number or title != names[number - 1]):
            number = joined_line(str(slide.get("title", "")), outline, empty) or number
        found.append(number)
    return [
        number or (part if part not in found else 0)
        for number, part in zip(found, given)
    ]


def with_open_details(plan, outline, empty, known):
    """A decoded plan without the numbers of its lines, and without what the model made up.

    The model is told to leave open what the user did not give, and still wrote what customers
    said, the career of a team and the age of those asked (measured 2026-12-29). ``known`` says
    whether the user or a source gives a text.
    """
    if type(plan) is not dict or type(plan.get("slides")) is not list:
        return plan
    if not all(type(slide) is dict for slide in plan["slides"]):
        return plan
    plan = copy.deepcopy(plan)
    numbers = lines_of(plan["slides"], outline, empty)
    for slide, number in zip(plan["slides"], numbers):
        slide.pop(PART, None)
        if number not in empty:
            table = slide.get("table")
            asks = number and outline["slides"][number - 1].get("own")
            if asks and table and all(type(row) is list for row in table):
                slide["table"] = without_padding(table, known)
            continue
        say = outline["slides"][number - 1]["say"]
        try:
            for key in ("bullets", "left", "right", "points"):
                if slide.get(key):
                    slide[key] = opened_points(slide[key], say, known)
            if slide.get("table"):
                slide["table"] = opened_table(slide["table"], known)
        except (AttributeError, IndexError, TypeError):
            # What is no slide at all is left for the validator to refuse.
            continue
        slide.pop("notes", None)
    return plan


def without_repeats(plan):
    """A deck whose tables say nothing twice.

    Measured 2026-12-29: CORE filled the nine rows of a sheet of telephone numbers with one and
    the same hot line five times, three of them without a number.
    """

    def kept(table):
        if not isinstance(table, list) or len(table) < 3:
            return table
        rows, seen, named = [table[0]], set(), set()
        full = {
            str(row[0]).casefold()
            for row in table[1:]
            if any(str(cell).strip(" .…") for cell in row[1:])
        }
        for row in table[1:]:
            whole = tuple(str(cell).casefold() for cell in row)
            empty = not any(str(cell).strip(" .…") for cell in row[1:])
            twice = whole[0] and empty and whole[0] in named | full
            if whole not in seen and not twice:
                rows.append(row)
            seen.add(whole)
            named.add(whole[0])
        return rows if len(rows) > 1 else table

    slides = [
        slide | {"table": kept(slide["table"])} if "table" in slide else slide
        for slide in plan["slides"]
    ]
    return plan | {"slides": slides}


def open_slides(plan):
    """The titles of the slides that are left for the user to fill in."""
    titles = []
    for slide in plan["slides"]:
        cells = [cell for row in slide.get("table", ())[1:] for cell in row[1:]]
        points = [*slide.get("bullets", ()), *slide.get("left", ())]
        texts = [str(text) for text in [*cells, *points]]
        if texts and sum(OPEN in text for text in texts) * 2 >= len(texts):
            titles.append(slide["title"])
    return titles
