"""Templates of written works for Word: essays, lesson plans, stories, poems, scripts (ADR-238).

A document template (ADR-232) is a form to fill in; here the model writes the text. A template
says which parts the work has, how each is written and how the page looks. The host takes the
number of words, lines or chapters from the request, keeps names it was not given off the page,
numbers the parts and draws the file.
"""

import functools
import json
import logging
import re
import unicodedata
from datetime import date
from pathlib import Path

from src.application.services import editions, story_speech, verse
from src.application.services.document_templates import (
    TemplateError,
    clean_text,
    fold,
    supported,
)
from src.application.services.form_compose import line, run
from src.application.services.plan_script import (
    LINE_CAP,
    NO_QUOTES,
    NO_SPEECH,
    ONE_LINE,
    SPOKEN_LINE,
)

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[3] / "configs/writing_templates"
WAYS = ("parts", "poem", "chapters")
KINDS = (
    "text",
    "dashes",
    "numbered",
    "sections",
    "grid",
    "script",
    "questions",
    "answers",
    "fields",
)
NUMBERS = ("roman", "arabic", "none")
KEYS = {"id", "name", "group", "use", "editions", "basis", "way", "look", "guide"}
OPTIONAL = {
    "facts",
    "head",
    "under",
    "parts",
    "form",
    "words",
    "chapters",
    "note",
    "dots",
}
OPTIONAL |= {"cover", "contents", "byline", "sign", "by_grade", "no_quotes"}
# Fixed pages before the table of contents and after the last chapter: a heading and its text.
OPTIONAL |= {"front", "back"}
PART_KEYS = {"key", "label", "hint", "heading", "kind", "number", "columns", "fields"}
PART_KEYS |= {"optional", "of", "options", "many", "new_page", "least"}
# "above" is a wider heading that opens with this part, "prefix" stands before the numbers.
PART_KEYS |= {"above", "level", "prefix"}
FACT_KEYS = {"key", "label", "hint"}
DOTS = "……………………"
# The page of each kind of work. Sizes in points, lengths in millimetres.
LOOKS = {
    "bai_van": dict(size=14, spacing=1.5, first=12.7, after=0, pages="none"),
    "giao_an": dict(size=13, spacing=1.2, first=0, after=3, pages="bottom_center"),
    "tai_lieu": dict(size=13, spacing=1.3, first=10, after=4, pages="bottom_center"),
    "truyen": dict(size=13, spacing=1.35, first=10, after=3, pages="bottom_center"),
    "tho": dict(size=14, spacing=1.4, first=0, after=0, pages="none"),
    "kich": dict(size=13, spacing=1.25, first=0, after=4, pages="bottom_center"),
    "loi_noi": dict(size=14, spacing=1.4, first=10, after=4, pages="bottom_center"),
}
MARGINS = [20, 20, 30, 20]
TEXT_WIDTH = 160
ROMAN = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII")
# Words on one page of each look, to turn "3 trang" into a length.
PAGE_WORDS = {
    "bai_van": 330,
    "truyen": 430,
    "tai_lieu": 430,
    "giao_an": 450,
    "kich": 400,
}
MOST_WORDS = 2300
MOST_CHAPTERS = 12
NUMBER_WORDS = {
    "một": 1,
    "hai": 2,
    "ba": 3,
    "bốn": 4,
    "năm": 5,
    "sáu": 6,
    "bảy": 7,
    "tám": 8,
    "chín": 9,
    "mười": 10,
}
SIZE = re.compile(
    r"(?<![\w.,])(\d{1,3}(?:[.,]\d{3})+|\d{1,5}|" + "|".join(NUMBER_WORDS) + r")"
    r"(?:\s*(?:-|–|đến|tới)\s*(\d{1,5}))?\s*(chữ|từ|trang|chương|khổ|câu thơ|dòng thơ|câu|dòng)"
    r"(?!\w)",
    re.IGNORECASE,
)
UNITS = {"chữ": "words", "từ": "words", "trang": "pages", "chương": "chapters"}
UNITS |= {"khổ": "stanzas", "câu thơ": "lines", "dòng thơ": "lines", "câu": "lines"}
UNITS |= {"dòng": "lines"}


# Folded words that name a written work, for a request that also names a form.
WORKS = re.compile(
    r"(?<!\w)(?:giao an|bai day|bai van|doan van|dan y|(?<!tuyen )(?<!di )(?<!gia )truyen(?! (?:thong|hinh|thanh|dat|mau|nhiem|tai))|tieu thuyet|bai tho|tho luc bat|lam tho|"
    r"kich ban|tieu pham|bai phat bieu|dieu van|nhat ky|hoi ky|tieu luan|de kiem tra|de thi|"
    r"phieu bai tap|de cuong on tap|bai thu hoach)(?!\w)"
)


def require(condition, message):
    """Raise when a template breaks the format."""
    if not condition:
        raise TemplateError(message)


# ---------------------------------------------------------------------------------------------
# The library.


def check_part(part, where):
    """One part: its key, how it is written and what its kind needs."""
    require({"key", "label"} <= set(part) <= PART_KEYS, f"{where}: {sorted(part)}")
    require(re.fullmatch(r"[a-z][a-z0-9_]{0,40}", part["key"]), f"{where}: key")
    kind = part.get("kind", "text")
    require(kind in KINDS, f"{where}: kind {kind}")
    require(part.get("number", "none") in NUMBERS, f"{where}: number")
    if kind == "grid":
        require(1 <= len(part.get("columns", ())) <= 6, f"{where}: columns")
        for column in part["columns"]:
            require(set(column) == {"key", "label", "width"}, f"{where}: {column}")
    if kind == "fields":
        require(part.get("fields"), f"{where}: fields")
        for field in part["fields"]:
            require({"key", "label"} <= set(field) <= FACT_KEYS, f"{where}: {field}")
    if kind == "answers":
        require(part.get("of"), f"{where}: of")


def check_template(template, source):
    """Validate one template."""
    where = f"{source}:{template.get('id')}"
    require(KEYS <= set(template) <= KEYS | OPTIONAL, f"{where}: {sorted(template)}")
    require(re.fullmatch(r"[a-z0-9-]{2,60}", template["id"]), f"{where}: id")
    require(template["way"] in WAYS and template["look"] in LOOKS, f"{where}: way")
    require(editions.sound(template["editions"]), f"{where}: editions")
    for item in template["basis"]:
        require({"text", "url", "checked"} == set(item), f"{where}: basis")
        require(item["url"].startswith("https://"), f"{where}: url")
        date.fromisoformat(item["checked"])
    names = [fact["key"] for fact in template.get("facts", ())]
    for fact in template.get("facts", ()):
        require({"key", "label"} <= set(fact) <= FACT_KEYS, f"{where}: {fact}")
    keys = [part["key"] for part in template.get("parts", ())]
    require(len(set(names + keys)) == len(names + keys), f"{where}: a key twice")
    require("title" not in names + keys, f"{where}: title")
    for part in template.get("parts", ()):
        check_part(part, f"{where}.{part.get('key')}")
        require(set(part.get("of", ())) <= set(keys), f"{where}: of")
    lines = [*template.get("under", ()), template.get("byline", "")]
    for side in template.get("head", ()):
        lines += side
    cover = template.get("cover", {})
    lines += [*cover.get("top", ()), *cover.get("middle", ()), *cover.get("bottom", ())]
    for text in lines:
        require(
            set(re.findall(r"\{(\w+)\}", text)) <= {*names, "year"}, f"{where}: {text}"
        )
    for page in [*template.get("front", ()), *template.get("back", ())]:
        require(set(page) == {"heading", "text"}, f"{where}: {page}")
    if template["way"] == "poem":
        require(template.get("form") in verse.FORMS, f"{where}: form")
    else:
        low, high = template["words"]
        require(50 <= low <= high <= MOST_WORDS, f"{where}: words")
    if template["way"] == "parts":
        require(template.get("parts"), f"{where}: parts")
    if template["way"] == "chapters":
        low, high = template["chapters"]
        require(1 <= low <= high <= MOST_CHAPTERS, f"{where}: chapters")
    return template


@functools.lru_cache(maxsize=4)
def library(root=ROOT):
    """Load and check every template once, in the order of the files."""
    templates = {}
    for path in sorted(Path(root).glob("*.json")):
        for template in json.loads(path.read_text(encoding="utf-8"))["templates"]:
            check_template(template, path.name)
            require(template["id"] not in templates, f"duplicate {template['id']}")
            templates[template["id"]] = template
    LOGGER.info("writing_templates_loaded count=%d", len(templates))
    return templates


# ---------------------------------------------------------------------------------------------
# The length the user asks for.


def asked_size(request):
    """The numbers of words, pages, chapters, stanzas or lines the request names.

    A range counts as its upper end; the last number of a unit wins, so "đoạn 200 chữ, sửa
    thành 300 chữ" is three hundred.
    """
    found = {}
    text = unicodedata.normalize("NFC", request or "")
    for match in SIZE.finditer(text):
        number = match[2] or match[1]
        spelled = NUMBER_WORDS.get(number.lower())
        value = spelled or int(re.sub(r"\D", "", number) or 0)
        unit = UNITS[match[3].lower()]
        # "thơ năm chữ", "bài thơ 7 chữ" name a form of verse, not a length.
        if unit == "words" and value < 40:
            continue
        if value:
            found[unit] = value
    if grade := grade_of(text):
        found["grade"] = grade
    return found


# The usual length of a school essay in each year, from the marking guides teachers use.
GRADE_WORDS = {2: (50, 90), 3: (80, 130), 4: (180, 280), 5: (250, 380), 6: (350, 500)}
GRADE_WORDS |= {7: (400, 600), 8: (450, 650), 9: (550, 800)}
GRADE = re.compile(r"(?<!\w)lớp\s*(\d{1,2})(?!\d)", re.IGNORECASE)


def grade_of(request):
    """The school year the request names, or None."""
    found = GRADE.search(unicodedata.normalize("NFC", request or ""))
    return int(found[1]) if found and 1 <= int(found[1]) <= 12 else None


def length(template, size):
    """The lowest and highest number of words one text should have."""
    low, high = template["words"]
    if template.get("by_grade"):
        low, high = GRADE_WORDS.get(size.get("grade"), (low, high))
    wanted = size.get("words") or size.get("pages", 0) * PAGE_WORDS.get(
        template["look"], 400
    )
    if wanted:
        low, high = round(wanted * 0.9), round(wanted * 1.15)
    return min(low, MOST_WORDS), min(high, MOST_WORDS)


def shortened(template, size):
    """What the user asked for beyond what one file can hold, in words for the answer."""
    if template["way"] == "chapters":
        if size.get("chapters", 0) > MOST_CHAPTERS:
            return f"{size['chapters']} chương; mỗi lần viết được tối đa {MOST_CHAPTERS} chương"
        return ""
    if template["way"] != "parts":
        return ""
    wanted = size.get("words") or size.get("pages", 0) * PAGE_WORDS.get(
        template["look"], 400
    )
    if wanted > MOST_WORDS * 1.15:
        return f"khoảng {wanted} chữ; một bài viết liền được tối đa khoảng {MOST_WORDS} chữ"
    return ""


def chapter_count(template, size):
    """How many chapters to write."""
    if asked := size.get("chapters"):
        return min(asked, MOST_CHAPTERS)
    low, high = template["chapters"]
    if pages := size.get("pages"):
        words = pages * PAGE_WORDS.get(template["look"], 400)
        return max(1, min(MOST_CHAPTERS, round(words / template["words"][1]) or 1))
    return (low + high) // 2


def rounds(template, size):
    """The lowest and highest number of rounds of a poem (a round is one turn of its counts)."""
    shape = verse.FORMS[template["form"]]
    if shape.lines:
        return 1, 1
    step = len(shape.counts) or 1
    if size.get("lines"):
        turns = max(1, round(size["lines"] / step))
        return min(turns, 30), min(turns, 30)
    if size.get("stanzas"):
        turns = size["stanzas"] * (2 if step == 2 else 1)
        return min(turns, 30), min(turns, 30)
    return {2: (5, 6), 4: (3, 4)}.get(step, (4, 6))


# ---------------------------------------------------------------------------------------------
# What the model is asked for.


def strict(properties):
    """An object schema with every key required and no others."""
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


TEXT = {"type": "string"}


def texts(least=0, most=60, line=ONE_LINE):
    """A list of paragraphs, each one line."""
    return {
        "type": "array",
        "items": {"type": "string", "pattern": line},
        "minItems": least,
        "maxItems": most,
    }


def part_schema(part, line=ONE_LINE):
    """The schema of one part, or None for a part the host draws itself."""
    kind = part.get("kind", "text")
    least = 0 if part.get("optional") else part.get("least", 1)
    if kind in ("text", "dashes", "numbered"):
        return texts(least, line=line)
    if kind == "answers":
        return None
    if kind == "fields":
        shape = strict({field["key"]: texts(1, 20, line) for field in part["fields"]})
        if not part.get("many"):
            return shape
        shape["properties"] = {"name": TEXT, **shape["properties"]}
        shape["required"] = list(shape["properties"])
        return {"type": "array", "items": shape, "minItems": least, "maxItems": 6}
    if kind == "sections":
        item = strict({"heading": TEXT, "paragraphs": texts(1, 20, line)})
    elif kind == "grid":
        item = strict(
            {
                column["key"]: SECONDS if column["key"] == "giay" else TEXT
                for column in part["columns"]
                if column["key"] != NUMBER
            }
        )
    elif kind == "script":
        item = strict({"who": TEXT, "said": {"type": "string", "pattern": NO_QUOTES}})
    else:
        shape = {"question": TEXT}
        if part.get("options"):
            count = part["options"]
            shape["options"] = {
                "type": "array",
                "items": TEXT,
                "minItems": count,
                "maxItems": count,
            }
            # Worked out before the letter is chosen; CORE otherwise guesses and is often wrong.
            shape[WORKING] = TEXT
            shape["answer"] = {"enum": list("ABCDEF"[:count])}
        else:
            # "Điền dấu câu vào các câu sau" needs the sentences as well.
            shape["items"] = texts(0, 10)
            shape["answer"] = TEXT
        item = strict(shape)
    return {"type": "array", "items": item, "minItems": least, "maxItems": 80}


def is_story(template):
    """Whether a work written in one go is told scene by scene."""
    return (
        template["way"] == "parts"
        and template["look"] == "truyen"
        and len(template["parts"]) == 1
    )


def scene_count(template, size):
    """How many scenes a story of the wanted length has."""
    low, high = length(template, size)
    return min(8, max(2, round((low + high) / 2 / SCENE_WORDS)))


def sized(size):
    """Whether the user said how long the text is to be."""
    return "words" in size or "pages" in size


def scene_length(low, high, told, left):
    """The words that one of the ``left`` scenes should have after ``told`` words.

    Four equal shares of "khoảng 1000 chữ" were each written too long, and the story had 1693
    words (measured 2026-12-31): what one scene takes too much, the next ones have less.
    """
    high = max(high - ENDING_WORDS - told, left * TOLD_WORDS)
    return max(0, min(low - told, high)) // left, high // left


def story_plan(template, count):
    """The schema of what is settled before a story is written; the page never shows it."""
    line = {"type": "string", "pattern": NO_QUOTES}
    scene = strict({"o_dau": line, "viec": line, "thay_doi": line})
    properties = {"title": TEXT}
    for fact in template.get("facts", ()):
        properties[fact["key"]] = TEXT
    person = strict(
        {
            "la_ai": line,
            "gioi": {"enum": list(story_speech.GENDERS)},
            "tuoi": {"type": "integer"},
            "ten": line,
            "goi": line,
            "thay_ten": {"enum": PRONOUNS},
            "muon": line,
        }
    )
    properties[PEOPLE] = {
        "type": "array",
        "items": person,
        "minItems": 1,
        "maxItems": 4,
    }
    properties[THINGS] = {
        "type": "array",
        "items": strict({"ten": line, "ta": line}),
        "minItems": 1,
        "maxItems": 3,
    }
    properties[TELLER] = {"enum": list(TELLERS)}
    properties[TELLER_NAME] = TEXT
    properties[PLOT] = {
        "type": "array",
        "items": scene,
        "minItems": count,
        "maxItems": count,
    }
    return strict(properties)


def story_plan_task(template, count):
    """What CORE is told before the first scene."""
    return (
        f"Host task: lập dàn ý cho “{template['name']}” theo yêu cầu của người dùng ở dưới, đúng "
        f"{count} cảnh. Chỉ trả về một đối tượng JSON; chưa viết truyện.\n"
        f"Cách viết: {template['guide']}\n"
        '- "title" là nhan đề, không ghi loại văn bản, không nhắc tới tệp hay Word.\n'
        f'- "{PEOPLE}": trước hết là mọi người mà yêu cầu nhắc tới, đúng nam nữ, tuổi, nghề như '
        "yêu cầu (cô giáo là nữ, ông lão là nam và già), rồi mới tới người thêm; mỗi người một mục riêng. la_ai là "
        "việc làm, quan hệ; gioi, tuoi là giới tính và số tuổi, yêu cầu không nói thì chọn cho "
        "hợp; ten là tên riêng người Việt hợp với người đó, một hai "
        "tiếng, không ai trùng tên; goi là cách duy nhất lời kể gọi người đó: ông, bà, cô, chú, "
        "anh, chị, thằng hoặc cái, rồi tới tên; thay_ten là một từ thay cho tên trong lời kể, "
        "đúng nam nữ và tuổi; muon là điều đang muốn.\n"
        f'- "{THINGS}": một đến ba đồ vật, nơi chốn, con vật mà cốt truyện cần tới hơn một lần; ta là điều không '
        "đổi suốt truyện: chất liệu, màu, đeo hay để ở đâu, của ai, từ bao giờ.\n"
        f'- "{TELLER}": ai kể truyện, giữ tới cuối; yêu cầu muốn kể bằng lời một nhân vật thì '
        f'là xung_toi. "{TELLER_NAME}": ten của người kể đó, hoặc để rỗng khi là ngoi_ba.\n'
        f'- "{PLOT}": {count} cảnh theo thứ tự. o_dau là nơi và lúc; viec là một việc mới, nêu '
        "ai làm gì và vì sao; thay_doi là điều khác đi sau cảnh đó. Mỗi cảnh một nơi hoặc một "
        "lúc khác, việc sau do việc trước mà ra, không cảnh nào lặp việc của cảnh khác. Giữa "
        "truyện có một chỗ ngoặt, cảnh cuối giải quyết điều nhân vật muốn."
        + describe_facts(template)
    )


# Two scenes that share more of their word pairs than this tell one event.
SAME_SHARE = 0.4


def same_events(plot):
    """The scenes of an outline that tell the event of an earlier one: [(number, earlier)].

    Measured 2026-12-29: three of five scenes had the same man sit on the same chair and watch
    the same dog; whatever the writer of a scene was told, the story went round in circles.
    """
    pairs = [word_pairs(f"{item['viec']} {item['thay_doi']}") for item in plot]
    events = [word_pairs(item["viec"]) for item in plot]
    found = []
    for number, mine in enumerate(pairs):
        for earlier in range(number):
            least = min(len(mine), len(pairs[earlier])) or 1
            event = min(len(events[number]), len(events[earlier])) or 1
            if (
                len(mine & pairs[earlier]) > SAME_SHARE * least
                or len(events[number] & events[earlier]) > SAME_SHARE * event
            ):
                found.append((number + 1, earlier + 1))
                break
    return found


def other_events(plot, same):
    """What CORE is told when scenes of its outline say the same."""
    named = "; ".join(
        f"cảnh {number} lặp cảnh {earlier} (“{plot[number - 1]['viec'][:90]}”)"
        for number, earlier in same
    )
    return (
        f"\nBản trước bị trả lại vì {named}. Lập lại dàn ý: mỗi cảnh một việc khác hẳn, làm tình "
        "thế đổi đi, có thêm người, tin mới hoặc quyết định mới."
    )


def told_texts(least, most, pairs):
    """What a story tells: paragraphs, or stretches of telling and labelled speech."""
    shape = texts(least, most, NO_QUOTES)
    if pairs:
        # A stretch holds some three paragraphs.
        shape |= dict(minItems=2, maxItems=max(2, round(most / 3)))
    telling = {"type": "string", "pattern": NO_SPEECH}
    said = {"type": "string", "pattern": SPOKEN_LINE}
    items = story_speech.stretch(pairs, telling, said) if pairs else shape["items"]
    return shape | {"items": items}


def ending():
    """The slot for the end of a story: the narrator's words, never a line of speech.

    49 of 162 stories stopped at "Anh hứa sao?" or a line like it (counted 2026-12-30).
    """
    items = {"type": "string", "pattern": NO_SPEECH}
    return texts(1, 2) | {"items": items}


def scene(low, high, last, pairs=(), exact=False, held=0):
    """The schema of one scene, with a slot of its own for the end of the story.

    ``exact``: the user gave the length. CORE fills every place, so a story of "khoảng 1000
    chữ" had five scenes of three stretches and 2261 words (measured 2026-12-31). ``held``:
    the words a stretch of this story had so far.
    """
    least = max(3, low // 90)
    shape = {"doan": told_texts(least, max(least + 4, high // 22), pairs)}
    if exact:
        whole = held or (STRETCH_WORDS if pairs else TOLD_WORDS)
        most = max(1, round(high / whole))
        shape["doan"] |= dict(minItems=1, maxItems=most)
    if last:
        shape[ENDING] = ending()
    return strict(shape)


def pair_line(pair):
    """How one person addresses another, as a line of the sheet."""
    return (
        f"- {pair['ai']} nói với {pair['voi']}: xưng “{pair['tu_xung']}”, gọi "
        f"“{pair['goi_nguoi_kia']}”."
    )


def speech_note(pairs):
    """The words of address once more, where CORE reads them last before it writes.

    Two friends of the tenth grade were "tớ" and "cậu" in the sheet and "tôi" and "cô" in
    every scene (measured 2026-12-29).
    """
    said = "; ".join(
        f"{pair['ai']} nói với {pair['voi']} xưng “{pair['tu_xung']}”, gọi "
        f"“{pair['goi_nguoi_kia']}”"
        for pair in pairs
    )
    return f" Trong mọi câu thoại: {said}." if said else ""


def telling_note(people):
    """What the one who tells calls the others, once more where CORE reads last.

    With the words on the sheet alone, a younger sister was still "cô ấy" to the elder one who
    told the story (measured 2026-12-29).
    """
    told, teller = [], None
    for person in people:
        word, name = person.get("loi_ke"), person["goi"]
        if person.get("ke"):
            teller = name
        if word:
            told.append(f"{name} là “{word}”")
        elif person.get("thay_ke") == "em":
            other = {"nam": "“cậu ấy”, “anh ta”", "nữ": "“cô ấy”, “cô ta”"}
            shy = other.get(person["gioi"])
            told.append(
                f"{name} là “{name}” hoặc “em”" + (f", không phải {shy}" if shy else "")
            )
        elif person.get("thay_ke"):
            told.append(f"{name} là “{name}” hoặc “{person['thay_ke']}”")
    if not told or not teller:
        return ""
    return (
        f" Người kể “tôi” là {teller} từ đầu tới cuối: chỉ kể điều {teller} thấy, nghe và nghĩ. "
        f"Trong lời kể của “tôi”: {'; '.join(told)}."
    )


def thing_line(thing, told):
    """One thing of the sheet; ``told``: the telling so far, which may have shown it already."""
    line = (
        f"- {thing['ten']}: {thing['ta']}. Chỉ nhắc khi việc của cảnh cần tới, và khi nhắc "
        "thì đúng như vậy."
    )
    if told and f" {fold(thing['ten'])} " in f" {fold(told)} ":
        line += " Cảnh trước đã tả rồi: gọi ngắn gọn, không tả lại chất liệu, màu sắc."
    return line


def cast(plan, told=""):
    """The people of a story, with one name each and the words they use to one another."""
    teller = plan.get(TELLER_NAME) if plan[TELLER] == "xung_toi" else None
    lines = []
    for person in plan[PEOPLE]:
        who = f"- {person['goi']} (tên {person['ten']}): {person['la_ai']}"
        if "tuoi" in person:
            who += f", {person['gioi']}, {person['tuoi']} tuổi"
        if teller and fold(teller) in (fold(person["ten"]), fold(person["goi"])):
            told = (
                "Đây là người kể: lời kể chỉ xưng “tôi”, không gọi người này bằng tên"
            )
        else:
            named = person.get("thay_ke") or story_speech.pronoun(person)
            told = f"Lời kể chỉ gọi là “{person['goi']}” hoặc “{named}”"
            if person.get("loi_ke"):
                told = f"Lời kể chỉ gọi là “{person['loi_ke']}”"
        lines.append(f"{who}; muốn {person['muon']}. {told}.")
    lines += [pair_line(pair) for pair in plan[SPEECH_PAIRS]]
    # A scene sees only the last lines before it: a gold ring was a silver one two scenes later.
    lines += [
        # Told to keep them in every scene, CORE told of the bell and the paper in every
        # paragraph (measured 2026-12-29).
        thing_line(thing, told)
        for thing in plan[THINGS]
    ]
    return "\n".join(lines)


def place(item):
    """Where a scene is, without its hour: “Nhà kho, trưa” is “nha kho”."""
    # fold() drops the comma, so the hour goes first.
    return fold(re.split(r"[,;.–(]", item["o_dau"])[0])


def so_far(scenes, index):
    """What stands when a scene begins, so it goes on from there instead of starting over.

    Measured 2026-12-29: three scenes of one story in the same room each opened its door and let
    the same person come in, because nothing said that it had happened.
    """
    if not index:
        return ""
    done = "\n".join(
        f"- {item['viec']} → {item['thay_doi']}" for item in scenes[:index]
    )
    text = f"\nĐã xảy ra rồi, người đọc đã biết, không kể hay dựng lại:\n{done}\n"
    if place(scenes[index]) == place(scenes[index - 1]):
        text += (
            "Vẫn ở nơi cũ: ai đang ở đó thì vẫn ở đó, không cho bước vào lần nữa, không tả lại "
            "căn phòng, đồ vật, âm thanh; vào ngay việc mới.\n"
        )
    return text


def scene_task(template, plan, index, before, words, told=""):
    """What CORE is told for one scene: the plan and only the last lines written.

    ``told`` is the whole story so far.
    """
    listed = "\n".join(
        f"{number}. {item['o_dau']}: {item['viec']}"
        for number, item in enumerate(plan[PLOT][index:], index + 1)
    )
    people = cast(plan, told)
    current, last = plan[PLOT][index], index + 1 == len(plan[PLOT])
    text = (
        f"Host task: viết cảnh {index + 1} của “{plan['title']}”. Chỉ trả về một đối tượng "
        f"JSON.\n{COMMON}\nCách viết: {template['guide']}\n"
        f"Người kể: {TELLERS[plan[TELLER]]}\nNhân vật:\n{people}\n"
        f"{so_far(plan[PLOT], index)}\nCác cảnh từ đây:\n{listed}\n"
    )
    if before:
        text += f"\nCảnh trước dừng ở đây, viết tiếp ngay sau đó, không kể lại:\n…{before}\n"
    text += (
        f"\nChỉ viết cảnh {index + 1}. Nơi và lúc: {current['o_dau']}. Việc: {current['viec']}. "
        f"Sau cảnh này: {current['thay_doi']}.\n"
        f'"doan" là các đoạn của cảnh, khoảng {words} chữ. {VOICE_NOTE if plan[SPEECH_PAIRS] else STORY_NOTE}'
        + speech_note(plan[SPEECH_PAIRS])
        + telling_note(plan[PEOPLE])
    )
    if last:
        return (
            text
            + f' "{ENDING}" là một hai đoạn lời kể khép lại cả truyện, không phải lời thoại: '
            "điều nhân vật muốn rốt cuộc được hay mất, họ thành ra thế nào, bằng việc và hình ảnh "
            "cụ thể."
        )
    return text + " Dừng khi việc của cảnh này xong, không viết sang cảnh sau."


def told_end(lines, ending):
    """Whether the end of a story is still there once what was told twice is gone."""
    ending = plain_list(ending)
    return bool(lines) and any(
        lines[-1] in item or item in lines[-1] for item in ending
    )


def scenes(count, low, high, pairs=()):
    """The schema of the scenes: a slot each, too short to go round in circles in.

    One long list let CORE tell the same scene again and again until the answer was cut
    (2026-12-28); a slot that ends sends it on to the next event of its plan.
    """
    least = max(2, low // count // 90)
    slot = told_texts(least, max(least + 3, high // count // 25), pairs)
    # A slot of its own for the end: a scene that met its limit left the story hanging.
    return strict(
        {f"canh_{number}": slot for number in range(1, count + 1)} | {ENDING: ending()}
    )


def quotes_from_memory(template):
    """Whether the work would quote books and poems, which CORE makes up (2026-12-28)."""
    return template.get("no_quotes", False)


def schema(template, size, given=False):
    """The response schema of a work written in one go.

    ``given`` says the user or a page read for them supplied text that may be quoted.
    """
    line = NO_QUOTES if quotes_from_memory(template) and not given else ONE_LINE
    properties = {"title": TEXT}
    for fact in template.get("facts", ()):
        properties[fact["key"]] = TEXT
    if template["way"] == "poem":
        shape = verse.FORMS[template["form"]]
        low, high = rounds(template, size)
        if shape.counts:
            turn = strict(
                {
                    f"cau_{index}": {
                        "type": "string",
                        "pattern": verse.line_pattern(count),
                    }
                    for index, count in enumerate(shape.counts, 1)
                }
            )
        else:
            turn = strict({"lines": texts(2, 10)})
        properties["verses"] = {
            "type": "array",
            "items": turn,
            "minItems": low,
            "maxItems": high,
        }
        return strict(properties)
    if template["look"] == "truyen":
        # The way to the end is settled before the first line; the page never shows it.
        properties[PLOT] = texts(3, 6)
    for part in template["parts"]:
        if (found := part_schema(part, line)) is not None:
            properties[part["key"]] = found
    return strict(properties)


KIND_NOTES = {
    "text": "danh sách đoạn văn, mỗi phần tử là một đoạn",
    "dashes": "danh sách ý, mỗi phần tử một ý, không tự ghi gạch đầu dòng",
    "numbered": "danh sách bước hoặc ý theo thứ tự, không tự ghi số",
    "sections": "danh sách mục, mỗi mục có heading (không tự ghi số) và paragraphs",
    "grid": "danh sách dòng của bảng",
    "script": "danh sách lời: who là tên người nói, said chỉ là lời nói, cử chỉ đặt trong ngoặc "
    "đơn ở đầu; mô tả hành động hay cảnh thì để who rỗng",
    "questions": "danh sách câu hỏi, không tự ghi “Câu 1”, không tự ghi A, B, C, D; items chỉ "
    "dùng khi đề nói “các câu sau”, “các phép tính sau”: mỗi phần tử một câu cho học sinh làm, chưa "
    "có lời giải, không tự ghi a), b), ví dụ question “Điền dấu chấm hoặc dấu chấm hỏi vào cuối mỗi "
    "câu.”, items “Hôm nay trời đẹp …”, “Bạn tên là gì …”, answer “a) dấu chấm; b) dấu chấm hỏi”; "
    "các trường hợp khác để danh sách rỗng. Câu trắc nghiệm có đúng một phương án đúng, "
    "cach_tinh là cách tìm ra đáp án, answer theo đúng kết quả đó. Câu tự luận: answer trình bày "
    "từng bước rồi mới tới kết quả",
}
COMMON = (
    "Viết bằng tiếng Việt đủ dấu, tự nhiên, đúng chính tả. Không dùng ký hiệu markdown, không "
    "ghi tên phần vào trong đoạn văn, không ghi chú cho người soạn, không để chỗ trống trong "
    "ngoặc vuông. Tự viết, không chép lại tác phẩm đã có."
)


def describe_part(part):
    """One line that tells the model what a part holds."""
    kind = part.get("kind", "text")
    if kind == "fields":
        inside = "; ".join(
            f"{field['key']}: {field['label']}"
            + (f" ({field['hint']})" if field.get("hint") else "")
            for field in part["fields"]
        )
        note = f"gồm {inside}; mỗi ô là danh sách đoạn văn"
        if part.get("many"):
            note = f"danh sách, mỗi phần tử có name (tên, không tự ghi số) và {note}"
    elif kind == "grid":
        columns = ", ".join(
            f"{item['key']}: {item['label']}"
            for item in part["columns"]
            if item["key"] != NUMBER
        )
        note = f"{KIND_NOTES[kind]}; {columns}"
    else:
        note = KIND_NOTES[kind]
    line_ = f'- "{part["key"]}": {part["label"]} ({note})'
    if part.get("hint"):
        line_ += f". {part['hint']}"
    if part.get("optional"):
        line_ += ". Để danh sách rỗng nếu không cần"
    return line_


def describe_facts(template):
    """The names and details the model may only copy from the user's words."""
    rows = [
        f'- "{fact["key"]}": {fact["label"]}'
        + (f" ({fact['hint']})" if fact.get("hint") else "")
        for fact in template.get("facts", ())
    ]
    if not rows:
        return ""
    return (
        "\n\nÔ thông tin: chỉ chép điều người dùng đã nêu; chưa nêu thì để chuỗi rỗng, không "
        "tự nghĩ ra:\n" + "\n".join(rows)
    )


def size_note(template, size):
    """The length, said the way the model follows best: in words and in parts."""
    if template["way"] == "poem":
        shape = verse.FORMS[template["form"]]
        low, high = rounds(template, size)
        if not shape.counts:
            return f"Độ dài: {low} đến {high} khổ, mỗi khổ 3 đến 6 câu."
        step = len(shape.counts)
        if low == high:
            return f"Độ dài: đúng {low * step} câu."
        return f"Độ dài: từ {low * step} đến {high * step} câu."
    low, high = length(template, size)
    return f"Độ dài toàn bài: khoảng {low} đến {high} chữ."


def instructions(template, size, given=False):
    """The task of a work written in one go."""
    parts = [
        f"Host task: viết “{template['name']}” cho yêu cầu của người dùng ở dưới. Host lo trình "
        "bày, tiêu đề các phần và đánh số; chỉ trả về một đối tượng JSON.",
        COMMON,
        "Cách viết: "
        + template["guide"]
        + (f" {NO_QUOTE_NOTE}" if quotes_from_memory(template) and not given else ""),
        size_note(template, size),
    ]
    text = "\n".join(parts) + describe_facts(template)
    if template["way"] == "poem":
        shape = verse.FORMS[template["form"]]
        text += '\n\n"title" là nhan đề bài thơ, không nhắc tới tệp hay Word. "verses" là các khổ thơ'
        if shape.counts:
            counts = ", ".join(
                f"cau_{index} đúng {count} tiếng"
                for index, count in enumerate(shape.counts, 1)
            )
            text += f", mỗi khổ gồm {counts}"
        return text + "."
    rows = [describe_part(part) for part in template["parts"] if part_schema(part)]
    if template["look"] == "truyen":
        rows.insert(
            0,
            f'- "{PLOT}": ba đến sáu việc chính theo thứ tự, việc cuối là cái kết; chỉ để host '
            "đọc. Viết truyện theo đúng các việc này, tới cái kết thì dừng, không kể thêm",
        )
        rows.append(STORY_NOTE)
    return (
        text
        + '\n\n"title" là nhan đề hoặc tên bài, không ghi loại văn bản, không nhắc tới tệp hay Word. Các phần:\n'
        + "\n".join(rows)
    )


# ---------------------------------------------------------------------------------------------
# Reading the answer.

MARKUP = re.compile(r"\*\*|__|(?<!\w)#{1,6}\s+|`")
# "[Tên giám đốc]": a gap for the user. "[Ar] 3d5" and "[0; 5]" are not.
GAP = re.compile(r"\[([^\W\d_]+(?:[ /,-]+[^\W\d_]+)+)\]")
SINGLE = re.compile(r"(?<!\w)'([^'\n]{2,200})'(?!\w)")
FILE_WORDS = re.compile(
    r"\s*\(?\b(?:(?:ra|xuất|sang|dạng|file|tệp)\s+)+(?:ms\s+|microsoft\s+)?"
    r"(?:word|docx)\b.*$",
    re.IGNORECASE,
)
PLOT = "dien_bien"
PEOPLE = "nhan_vat_chinh"
SPEECH_PAIRS = "xung_ho"
THINGS = "chi_tiet"
PRONOUNS = ["anh", "chị", "cô", "cậu", "em", "ông", "bà", "nó", "tôi"]
TELLER = "nguoi_ke"
TELLER_NAME = "ten_nguoi_ke"
TELLERS = {
    "xung_toi": "một nhân vật trong truyện, xưng “tôi” từ đầu tới cuối",
    "ngoi_ba": "người ngoài truyện, gọi nhân vật bằng tên hoặc “anh”, “cô”, “ông”, “bà”; "
    "không xưng “tôi”, không gọi ai là “con” trong lời kể",
}
ENDING = "ket"
# How the answer of a multiple choice question is found; checked against, never printed.
WORKING = "cach_tinh"
SCENE_WORDS = 280
# What CORE writes for one stretch with its speech, and for one paragraph.
STRETCH_WORDS, TOLD_WORDS = 220, 80
ENDING_WORDS = 80
# The column of a table the host numbers itself, and the length of a scene of a video.
NUMBER = "canh"
SECONDS = {"type": "string", "pattern": r"^\d{1,3}$"}
STORY_NOTE = (
    "Mỗi đoạn kể là một phần tử; mỗi câu nói của nhân vật là một phần tử riêng, bắt đầu bằng "
    "dấu gạch ngang, ví dụ “- Con về rồi đây.”, không kèm lời kể."
)
VOICE_NOTE = (
    "Mỗi phần tử là một quãng của cảnh, gồm hai phần. "
    f'"{story_speech.TOLD}": đoạn kể, chỉ có lời người kể, không có câu nào nhân vật nói ra. '
    f'"{story_speech.SAID}": những câu nhân vật nói với nhau ngay sau đoạn kể đó, theo thứ tự, '
    "để rỗng khi không ai nói. "
    f'Mỗi câu: "{story_speech.VOICE}" chọn trước, đúng người nói và người nghe, trong ngoặc là từ người nói tự '
    f'xưng rồi từ gọi người nghe; "{story_speech.WORDS}" chỉ là lời người đó nói, dùng đúng hai từ ấy, không '
    "kèm lời kể. Khi có hai người trở lên thì phần lớn các quãng có hai đến năm câu, câu sau đáp "
    "câu trước. Mỗi câu là một ý trọn vẹn, tự nhiên như người thật nói, cho biết thêm điều mới về việc đang xảy ra; "
    "không nói một hai chữ, không nhại lại câu trước."
)
SCENE_NOTE = (
    "Mỗi cảnh kể một việc mới từ lúc bắt đầu tới lúc xong, không kể lại việc, câu nói hay hình "
    "ảnh đã có ở cảnh trước."
)
NO_QUOTE_NOTE = (
    "Không trích nguyên văn thơ, văn, lời nhân vật: hãy nói lại bằng lời của bài viết. Chỉ nêu "
    "tên tác phẩm, năm tháng, sự kiện mà bạn chắc chắn."
)
BULLET = re.compile(r"^\s*(?:[-–•*+]|\d{1,2}[.)])\s+")


def plain(value):
    """One text without markdown and doubled spaces; ``***`` between scenes stays."""
    text = clean_text(value, 8000)
    if re.fullmatch(r"[\s*~–—-]{3,}", text):
        return "***"
    text = GAP.sub(DOTS, MARKUP.sub("", text))
    # Twice, for a title quoted inside a quoted sentence.
    text = SINGLE.sub(r"“\1”", SINGLE.sub(r"“\1”", text))
    return re.sub(r"[ \t]+", " ", text).strip()


def rejoined(items):
    """Paragraphs that met the limit of one item, put together again: "lóe b" and "a dưới".

    A syllable has one group of vowels, so "bộ" and "máy" stay two words.
    """
    whole, cut = [], False
    for item in items:
        if item.strip() != "***" and (KEY_LINE.match(item) or not LETTER.search(item)):
            continue
        if cut and item.lstrip()[:1].islower():
            seam = whole[-1].split(" ")[-1] + item.split(" ")[0]
            whole[-1] += item if len(VOWELS.findall(fold(seam))) == 1 else f" {item}"
        else:
            if cut:
                whole[-1] = whole_sentences(whole[-1])
            whole.append(item)
        cut = len(item) == LINE_CAP and not ENDED.search(item)
    if cut:
        whole[-1] = whole_sentences(whole[-1])
    return whole


def whole_sentences(text):
    """A paragraph nobody went on with, up to its last full sentence."""
    found = re.match(r".*[.!?…](?=\s)", text, re.S)
    return found[0] if found else text


def plain_list(value, bullets=False):
    """Clean paragraphs; one item with line breaks counts as several."""
    if type(value) is not list:
        raise TemplateError("value_type")
    if all(type(item) is str for item in value):
        value = rejoined(value)
    items = [part for item in value for part in plain(item).split("\n")]
    items = [BULLET.sub("", item) if bullets else item.strip() for item in items]
    return [item for item in items if item]


def without_heading(items, part):
    """Drop a first paragraph that only repeats the name of the part."""
    names = {fold(part["label"]), fold(part.get("heading", ""))}
    if len(items) > 1 and fold(items[0]).strip() in names:
        return items[1:]
    return items


def clean_part(part, value):
    """The checked value of one part."""
    kind = part.get("kind", "text")
    if kind in ("text", "dashes", "numbered"):
        return without_heading(plain_list(value, kind != "text"), part)
    if kind == "fields":
        rows = value if part.get("many") else [value]
        cleaned = []
        for row in rows:
            item = {
                field["key"]: plain_list(row[field["key"]]) for field in part["fields"]
            }
            if part.get("many"):
                item["name"] = BULLET.sub("", plain(row["name"]))
            cleaned.append(item)
        return cleaned if part.get("many") else cleaned[0]
    rows = []
    for row in value:
        if kind == "sections":
            item = dict(
                heading=re.sub(r"^(?:[IVX]+|\d+)[.)]\s*", "", plain(row["heading"])),
                paragraphs=plain_list(row["paragraphs"]),
            )
        elif kind == "questions":
            item = dict(question=re.sub(r"^Câu \d+[.:]\s*", "", plain(row["question"])))
            item["answer"] = plain(row["answer"])
            items = [
                re.sub(r"^[a-j][.)]\s*", "", text)
                for text in plain_list(row.get("items", []))
            ]
            # The numbers of the question itself, cut out of it, are not things to do.
            if any(fold(text) not in fold(item["question"]) for text in items):
                item["items"] = items
            if "options" in row:
                item["options"] = [
                    re.sub(r"^[A-F][.)]\s*", "", plain(text)) for text in row["options"]
                ]
        else:
            item = {key: plain(text) for key, text in row.items()}
            if any(column["key"] == NUMBER for column in part.get("columns", ())):
                item = {NUMBER: str(len(rows) + 1), **item}
        if any(item.values()):
            rows.append(item)
    return rows


def sound_couplets(rows):
    """The câu đối that keep the rule, each first half once."""
    kept = {
        row["ve_tren"]: row
        for row in rows
        if verse.is_couplet(row["ve_tren"], row["ve_duoi"])
    }
    return list(kept.values())


SPEECH = re.compile(r"(?<=[:.!?…]) (?=[–-] ?[^\W\d_])")
LOOP = re.compile(r"(?<!\S)(\S+(?: \S+){1,7})(?: \1){3,}")
# What only a second speaker can be.
ANSWER = re.compile(r"(?<=:) (?=[–-] ?[^\W\d_])")
SPOKEN = re.compile(r"^[–-] ?")


def ended(text):
    """A paragraph that met the cap, back to the end of its last whole sentence."""
    if len(text) < LINE_CAP - 5:
        return text
    return re.sub(r"(?<=[.!?…])[^.!?…]*$", "", text)


def unlooped(text):
    """A paragraph cut where it starts to go round: "chị sẽ đợi anh, anh về đi, chị sẽ…"."""
    seen = {}
    for clause in re.finditer(r"[^,.;!?…]+", text):
        words = clause[0].casefold().strip()
        if len(words.split()) < 3:
            continue
        seen.setdefault(words, []).append(clause.start())
        if len(seen[words]) == 3:
            return text[: seen[words][1]].rstrip(" ,.;") + "."
    return text


def looping(text):
    """Whether a phrase is written four times running ("chứ gì chứ gì chứ gì chứ gì")."""
    return LOOP.search(text) is not None


def word_pairs(line):
    """The pairs of neighbouring words of a line."""
    words = [word.casefold() for word in re.findall(r"[^\W_]+", line)]
    return set(zip(words, words[1:]))


def told_before(line, seen):
    """Whether a line says again, in other words or not, what one of the last lines said.

    ``seen`` holds the pairs of neighbouring words of the lines so far. "– Vâng." may come twice.
    """
    pairs = word_pairs(line)
    if len(line.split()) < 5 or len(pairs) < 3:
        return False
    if any(len(pairs & other) > 0.7 * len(pairs) for other in seen):
        return True
    seen.append(pairs)
    return False


# "giọng run rẩy: - Anh ngủ quên à?" starts a line of its own each time.
NEXT_TURN = re.compile(r"(?<=[.!?…]) (?=[–-] ?[^\W\d_])")
# "– Lan hỏi, giọng run." tells who spoke.
NARRATED = re.compile(
    r"^[–-] ?(?:[^\W\d_]+ ){1,4}(?:hỏi|nói|đáp|bảo|kêu|gọi|gật|cười|thở dài|thì thầm|trả lời|"
    r"lắc đầu|reo|quát|hét|ngắt lời)\b"
)
# The name of the next field written as text: "#ket".
KEY_LINE = re.compile(r"\s*\W?(?:ket|doan|canh_\d+|title)\W*$")
LETTER = re.compile(r"\w")
ASIDE = re.compile(r"(?<=\S) [–-] ?")
VOWELS, ENDED = re.compile(r"[aeiouy]+"), re.compile(r"[.!?…:”\"]\s*$")
SAID_NEXT = re.compile(r"(?<=:)\s+(?=[-–—]\s)")
# The plan's words are not the story's: "Cảnh 3 kết thúc khi con Tú đứng trước cửa".
SCENE_LABEL = re.compile(
    r"^Cảnh (?:\d+|cuối|này)(?: (?:kết thúc|khép lại|bắt đầu|mở ra)(?: (?:khi|với|bằng))?|\s*[:.])\s*(\w)",
    re.IGNORECASE,
)


THE_END = re.compile(r"\W*(?:hết|the end|kết thúc)\W*", re.IGNORECASE)


def without_said(item, seen):
    """A paragraph without the long sentences that stand word for word in an earlier one."""
    sentences = re.split(r"(?<=[.!?…])\s+", item)
    kept = [
        text
        for text in sentences
        if len(text.split()) < 8 or not any(word_pairs(text) <= line for line in seen)
    ]
    return item if len(kept) == len(sentences) else " ".join(kept)


def first_upper(match):
    """The first letter after what was taken away, as a sentence starts."""
    return match[1].upper()


def turns(text):
    """A line of speech cut where someone else answers: "– Đợi ông. – Vâng ạ."

    After words of the narrator (“– Xem này, – ông Tu bảo. – Lạ không?”) the same person goes on.
    """
    parts = NEXT_TURN.split(text) if SPOKEN.match(text) else [text]
    lines = parts[:1]
    for part in parts[1:]:
        *said, last = ASIDE.split(lines[-1])
        aside = bool(said) and last[:1].islower()
        if aside or NARRATED.match(part) or SPOKEN.sub("", part)[:1].islower():
            lines[-1] += f" {part}"
        else:
            lines.append(part)
    return lines


def story_lines(items, seen=None):
    """The paragraphs of a story: speech on lines of its own, nothing said twice."""
    lines, seen = [], [] if seen is None else seen
    parted = (
        # In a line of speech a later dash brings the narrator back.
        (ANSWER if SPOKEN.match(text) else SPEECH).split(text, maxsplit=1)
        for item in items
        for said in SAID_NEXT.split(SCENE_LABEL.sub(first_upper, unlooped(item)))
        for text in turns(said)
    )
    for item in (ended(part) for parts in parted for part in parts):
        # The narrator's words that belonged after this comma stand in a line of their own.
        item, earlier = re.sub(r"[,;]$", ".", item), list(seen)
        if THE_END.fullmatch(item):
            continue
        # What someone says after "nói:" stays, or the line before it would hang.
        if told_before(item, seen) and not (lines and lines[-1].endswith(":")):
            continue
        if not (item := without_said(item, earlier)):
            continue
        if item != "***" or (lines and lines[-1] != "***"):
            lines.append(item)
    while lines and (lines[-1] == "***" or lines[-1].endswith(":")):
        lines.pop()
    return lines


def clean_title(value):
    """The title without the words about the file ("Mẹ ra Word")."""
    title = plain(value).strip(' .“”"')
    title = FILE_WORDS.sub("", title).strip(' .,:–-“”"') or title
    if not title:
        raise TemplateError("value_title")
    return title


def clean_heading(value):
    """The name of a section without a number of its own."""
    return re.sub(r"^(?:[IVX]+|\d+(?:\.\d+)*)[.)]?\s+", "", plain(value))


def blanks(value):
    """The names of the gaps a model leaves in square brackets, each once."""
    found = [name for text in all_text(value) for name in GAP.findall(text)]
    return list(dict.fromkeys(name.strip() for name in found))


def clean_facts(template, raw, source):
    """The facts that stand in the user's words, and the names of the others."""
    kept, missing = {}, []
    for fact in template.get("facts", ()):
        value = plain(raw.get(fact["key"], ""))
        if fact["key"] == "mon" and not supported(value, source):
            # "Hóa học" for the "Hóa" the user typed.
            value = value.split(" ")[0]
        if value and supported(value, source):
            kept[fact["key"]] = value
        else:
            missing.append(fact["label"])
    return kept, missing


def clean_answer(template, raw, source):
    """The checked values of a work: title, facts, parts or verses, and the missing facts."""
    if type(raw) is not dict:
        raise TemplateError("value_type")
    title = clean_title(raw.get("title", ""))
    facts, missing = clean_facts(template, raw, source)
    values = dict(title=title[:200], facts=facts)
    try:
        if template["way"] == "poem":
            values["verses"] = [
                plain_list(row["lines"])
                if "lines" in row
                else [plain(v) for v in row.values()]
                for row in raw["verses"]
            ]
        else:
            for part in template["parts"]:
                if part.get("kind") != "answers":
                    values[part["key"]] = clean_part(part, raw[part["key"]])
                if template["look"] == "truyen" and part.get("kind", "text") == "text":
                    values[part["key"]] = story_lines(values[part["key"]])
    except (KeyError, TypeError, AttributeError):
        raise TemplateError("value_type") from None
    return values, missing


# Works read out or sent in the user's own name: what they tell must be true.
OWN_WORDS = {
    "bai-gioi-thieu-ban-than",
    "bai-phat-bieu",
    "bai-thu-hoach",
    "dieu-van",
    "kich-ban-mc",
    "phat-bieu-dam-cuoi",
    "thu",
}


def all_text(value):
    """Every text of a value, in order."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in all_text(item)]
    if isinstance(value, list):
        return [text for item in value for text in all_text(item)]
    return []


def word_count(value):
    """The number of words (tiếng) of a value."""
    return sum(len(re.findall(r"[^\W_]+", text)) for text in all_text(value))


# ---------------------------------------------------------------------------------------------
# The page.


class Work:
    """Draw one written work as a layout of ``form_layout``."""

    def __init__(self, template, values, year, pages=()):
        """``pages`` are the page numbers of the headings, known after a first rendering."""
        self.template, self.values = template, values
        self.facts = {**values["facts"], "year": str(year)}
        self.look = LOOKS[template["look"]]
        self.pages = list(pages)
        self.blocks, self.headings = [], []
        self.question = 0

    # -- lines -----------------------------------------------------------------------------

    def add(self, runs, **shape):
        """One paragraph in the look of the work."""
        shape = {
            "size": self.look["size"],
            "align": "justify",
            "first_line_mm": self.look["first"],
            "after_pt": self.look["after"],
            "spacing": self.look["spacing"],
            **shape,
        }
        self.blocks.append(line(runs, **shape))

    def heading(self, text, level=1, **shape):
        """A heading Word knows as one, so it is in the contents and the navigation pane."""
        self.headings.append((text, level))
        size = self.look["size"] + (1 if level == 1 else 0)
        shape = {
            "align": "left",
            "first_line_mm": 0,
            "before_pt": 10 if level == 1 else 6,
            "after_pt": 4,
            "keep_next": True,
            "size": size,
            **shape,
        }
        self.add([run(text, bold=True, italic=level == 3)], level=level, **shape)

    def filled(self, text):
        """A line of the head with its facts, or "" when it has none of them."""
        names = re.findall(r"\{(\w+)\}", text)
        known = [name for name in names if self.facts.get(name)]
        if names and not known and not self.template.get("dots"):
            return ""
        return re.sub(r"\{(\w+)\}", lambda m: self.facts.get(m[1]) or DOTS, text)

    def head(self):
        """The two columns at the top: school and teacher, or name and class."""
        sides = [
            [text for item in side if (text := self.filled(item))]
            for side in self.template.get("head", ())
        ]
        if not any(sides):
            return
        cells = [
            [line(text, size=self.look["size"], spacing=1.15) for text in side or [""]]
            for side in sides
        ]
        widths = [TEXT_WIDTH / len(cells)] * len(cells)
        self.blocks.append(dict(type="columns", widths=widths, rows=[cells]))
        self.add("", size=6, first_line_mm=0)

    def title(self):
        """The title, the lines under it and the author."""
        text = self.values["title"]
        prefix = self.template["name"] if self.template["look"] == "giao_an" else ""
        centered = dict(align="center", first_line_mm=0, keep_next=True, spacing=1.15)
        if prefix:
            self.add([run(prefix.upper(), bold=True)], **{**centered, "size": 14})
        size = {"tho": 18, "truyen": 18, "bai_van": 16, "kich": 17}.get(
            self.template["look"], 16
        )
        self.add(
            [run(text.upper(), bold=True)],
            **{**centered, "size": size, "before_pt": 4, "after_pt": 4},
        )
        for item in self.template.get("under", ()):
            if shown := self.filled(item):
                self.add([run(shown, italic=not prefix)], **{**centered, "after_pt": 2})
        if byline := self.filled(self.template.get("byline", "")):
            self.add([run(byline, italic=True)], **centered)
        self.add("", size=8, first_line_mm=0, keep_next=True)

    def cover(self):
        """A cover page: lines at the top, the title in the middle, names at the bottom."""
        cover, centered = self.template["cover"], dict(align="center", first_line_mm=0)
        top = [text for item in cover.get("top", ()) if (text := self.filled(item))]
        for text in top:
            self.add([run(text.upper(), bold=True)], **centered, size=14, spacing=1.2)
        gap = 96 if len(top) < 3 else 84
        self.add("", size=24, before_pt=gap, **centered)
        for item in cover.get("middle", ()):
            if text := self.filled(item):
                self.add([run(text, italic=True)], **centered, size=16, after_pt=10)
        self.add(
            [run(self.values["title"].upper(), bold=True)],
            **centered,
            size=26,
            spacing=1.15,
            after_pt=14,
        )
        bottom = [
            text for item in cover.get("bottom", ()) if (text := self.filled(item))
        ]
        for _ in range(2 if len(bottom) < 3 else 1):
            self.add("", size=24, before_pt=90, **centered)
        for index, text in enumerate(bottom):
            self.add(
                [run(text)],
                **centered,
                size=14,
                before_pt=48 if index == 0 else 0,
                after_pt=4,
            )

    def pages_of(self, pages):
        """Fixed pages such as a declaration or an empty list of sources."""
        for page in pages:
            shape = dict(align="center", size=16, new_page=True, after_pt=16)
            self.heading(page["heading"], **shape)
            for text in page["text"]:
                self.add(text)

    def contents(self):
        """The table of contents; the headings are filled in once all are known."""
        self.add(
            [run("MỤC LỤC", bold=True)],
            align="center",
            first_line_mm=0,
            size=16,
            after_pt=10,
            new_page=True,
        )
        self.blocks.append(dict(type="contents", entries=[], size=13))

    # -- parts -----------------------------------------------------------------------------

    def prose(self, items):
        """Paragraphs; a line of stars between two scenes stands in the middle."""
        for item in items:
            if item == "***":
                self.add(
                    "* * *", align="center", first_line_mm=0, before_pt=6, after_pt=6
                )
                continue
            # A line of speech starts with a dash in Vietnamese books.
            self.add(re.sub(r"^[-—]\s*", "– ", item))

    def part(self, part):
        """One part under its heading."""
        kind, value = part.get("kind", "text"), self.values.get(part["key"])
        if kind == "answers":
            return self.answers(part)
        if not value:
            return
        shape = dict(new_page=True) if part.get("new_page") else {}
        if part.get("above"):
            self.heading(part["above"], **shape)
            shape = {}
        if part.get("heading"):
            self.heading(part["heading"], part.get("level", 1), **shape)
        getattr(self, f"part_{kind}")(part, value)

    def part_text(self, _, value):
        """Plain paragraphs."""
        self.prose(value)

    def part_dashes(self, _, value):
        """A dashed list."""
        for item in value:
            self.add(f"- {item}", first_line_mm=0, left_mm=5)

    def part_numbered(self, _, value):
        """A numbered list."""
        for index, item in enumerate(value, 1):
            self.add(f"{index}. {item}", first_line_mm=0, left_mm=5)

    def part_sections(self, part, value):
        """Headed sections."""
        style = part.get("number", "none")
        level = 2 if part.get("heading") else 1
        for index, item in enumerate(value, 1):
            mark = {"roman": f"{ROMAN[min(index, 12) - 1]}. ", "arabic": f"{index}. "}
            if item["heading"]:
                self.heading(mark.get(style, "") + item["heading"], level)
            self.prose(item["paragraphs"])

    def part_fields(self, part, value):
        """Labelled fields, once or for each of several named items."""
        rows = value if part.get("many") else [value]
        for index, row in enumerate(rows, 1):
            if part.get("many"):
                self.heading(f"{part.get('prefix', '')}{index}. {row['name']}", 3)
            for field in part["fields"]:
                items = row[field["key"]]
                if not items:
                    continue
                label = run(f"{field['label']}: ", bold=True)
                if len(items) == 1:
                    self.add([label, run(items[0])])
                    continue
                self.add([label], keep_next=True)
                for item in items:
                    text = BULLET.sub("", item)
                    self.add(f"- {text}", first_line_mm=0, left_mm=5)

    def part_grid(self, part, value):
        """A bordered table."""
        columns = part["columns"]
        scale = TEXT_WIDTH / sum(column["width"] for column in columns)
        self.blocks.append(
            dict(
                type="grid",
                widths=[round(column["width"] * scale, 1) for column in columns],
                rows=[
                    [column["label"] for column in columns],
                    *([row[column["key"]] for column in columns] for row in value),
                ],
                header=True,
                size=12,
            )
        )
        self.add("", size=6, first_line_mm=0, after_pt=0)

    def part_script(self, _, value):
        """Lines of a play: the speaker in bold, stage directions in italics."""
        for item in value:
            if not item["who"]:
                text = item["said"].strip("() ")
                self.add([run(f"({text})", italic=True)], left_mm=8)
                continue
            who = item["who"].rstrip(": ")
            self.add([run(f"{who.upper()}: ", bold=True), run(item["said"])])

    def part_questions(self, part, value):
        """Numbered questions; short options stand side by side."""
        for item in value:
            self.question += 1
            label = run(f"Câu {self.question}. ", bold=True)
            options, items = item.get("options", []), item.get("items", [])
            self.add(
                [label, run(item["question"])],
                keep_next=bool(options or items),
                first_line_mm=0,
            )
            for letter, text in zip("abcdefghij", items):
                self.add(f"{letter}) {text}", first_line_mm=0, left_mm=8, align="left")
            if not options:
                continue
            named = [f"{letter}. {text}" for letter, text in zip("ABCDEF", options)]
            longest = max(map(len, named), default=0)
            across = 4 if longest <= 18 else 2 if longest <= 40 else 1
            if across == 1 or len(named) % across:
                for text in named:
                    self.add(text, first_line_mm=0, left_mm=8, align="left")
                continue
            rows = [
                [
                    [line(text, size=self.look["size"])]
                    for text in named[start : start + across]
                ]
                for start in range(0, len(named), across)
            ]
            widths = [TEXT_WIDTH / across] * across
            self.blocks.append(dict(type="columns", widths=widths, rows=rows))
            self.add("", size=6, first_line_mm=0, after_pt=0)

    def answers(self, part):
        """The key to the questions of other parts, on a page of its own."""
        kinds = {item["key"]: item for item in self.template["parts"]}
        self.heading(part.get("heading", "ĐÁP ÁN"), new_page=True)
        number, letters, written = 0, [], []
        for key in part["of"]:
            for item in self.values.get(key) or []:
                number += 1
                pair = (number, item["answer"])
                (letters if kinds[key].get("options") else written).append(pair)
        for start in range(0, len(letters), 10):
            row = letters[start : start + 10]
            cells = [
                ["Câu", *(str(n) for n, _ in row)],
                ["Đáp án", *(a for _, a in row)],
            ]
            widths = [20, *[14] * len(row)]
            self.blocks.append(dict(type="grid", widths=widths, rows=cells, size=12))
            self.add("", size=6, first_line_mm=0, after_pt=0)
        for index, text in written:
            self.add([run(f"Câu {index}. ", bold=True), run(text)], first_line_mm=0)

    # -- whole works -----------------------------------------------------------------------

    def poem(self):
        """The stanzas, set in from the left so the poem stands in the middle of the page."""
        shape = verse.FORMS[self.template["form"]]
        verses = self.values["verses"]
        paired = shape.counts == (6, 8)
        if paired:
            # Two couplets make a stanza on the page.
            verses = [sum(verses[i : i + 2], []) for i in range(0, len(verses), 2)]
        longest = max((len(text) for stanza in verses for text in stanza), default=30)
        left = max(15, min(60, (TEXT_WIDTH - longest * 2.45) / 2))
        for stanza in verses:
            for index, text in enumerate(stanza):
                # In lục bát the line of six stands a little to the right of the line of eight.
                step = 8 if paired and index % 2 == 0 else 0
                last = index == len(stanza) - 1
                self.add(
                    text,
                    align="left",
                    left_mm=left + step,
                    after_pt=12 if last else 0,
                    keep_next=not last,
                )
        if author := self.facts.get("tac_gia"):
            self.add(
                [run(author, italic=True)], align="left", left_mm=min(100, left + 45)
            )

    def chapters(self):
        """Every chapter on a new page."""
        rows = self.values["chapters"]
        for index, chapter in enumerate(rows, 1):
            name = re.sub(
                r"^chương\s+\w+\s*[:.–-]\s*", "", chapter["title"], flags=re.I
            )
            self.heading(
                f"Chương {index}. {name}",
                align="center",
                size=16,
                new_page=True,
                before_pt=24,
                after_pt=16,
            )
            if chapter["body"] and isinstance(chapter["body"][0], dict):
                for number, item in enumerate(chapter["body"], 1):
                    if item["heading"]:
                        self.heading(f"{index}.{number}. {item['heading']}", 2)
                    self.prose(item["paragraphs"])
            else:
                self.prose(chapter["body"])

    def layout(self):
        """The finished layout."""
        if self.template.get("cover"):
            self.cover()
            self.pages_of(self.template.get("front", ()))
            if self.template.get("contents"):
                self.contents()
        else:
            self.head()
            self.title()
        if self.template["way"] == "poem":
            self.poem()
        elif self.template["way"] == "chapters":
            self.chapters()
        else:
            started = not self.template.get("cover")
            for part in self.template["parts"]:
                before = len(self.blocks)
                self.part(part)
                if not started and len(self.blocks) > before:
                    self.blocks[before]["new_page"] = started = True
        self.pages_of(self.template.get("back", ()))
        for text in self.template.get("sign", ()):
            self.add(
                [run(text, bold=True)], align="right", first_line_mm=0, before_pt=12
            )
        for block in self.blocks:
            if block["type"] == "contents":
                pages = [*self.pages, *[0] * len(self.headings)]
                block["entries"] = [
                    dict(text=text, level=level, page=page)
                    for (text, level), page in zip(self.headings, pages)
                ]
        return dict(
            title=self.values["title"],
            margins_mm=MARGINS,
            page_numbers=self.look["pages"],
            blocks=self.blocks,
        )


def compose(template, values, year, pages=()):
    """The page layout of one checked work."""
    return Work(template, values, year, pages).layout()
