"""The library of Vietnamese document templates: pick one, ask for its fields, compose the page.

A template (configs/document_templates/*.json, ADR-232) holds the fixed wording, the order of the
parts, the fields to fill in and the legal basis of one kind of document. The model only writes
field values. The host picks the template from the user's words, drops facts the user never gave,
numbers the articles and lays the page out, so the form of the file never depends on the model.

Body lines are short strings: ``kind: text`` with ``{field}``, ``**bold**`` and ``*italic*``;
``?field `` in front keeps a line only when that field has a value (``!field `` when it has none).
"""

import functools
import json
import logging
import re
import unicodedata
from datetime import date, timedelta
from pathlib import Path

from src.application.services import author_words, editions, plan_wording
from src.application.services.file_claim_guard import CAPITALS
from src.application.services.plan_shape import (
    grouped_clauses,
    named_once,
    open_slots,
    open_values,
)
from src.application.services.plan_review import right_accents
from src.application.services.stated_details import (
    coming_months,
    lost_parts,
    missing_details,
    money,
    move_dates,
    only_moment,
    stated_moment,
    times,
    weekdays,
)
from src.application.services.file_claim_guard import fold as folded_line
from src.application.services.vietnam_calendar import (
    named_days,
    planned_moves,
    stated_dates,
    with_named_date,
)
from src.application.services.vietnamese_money import amounts, in_words, money_text

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[3] / "configs/document_templates"
FIELD_KINDS = (
    "line",
    "text",
    "date",
    "money",
    "choice",
    "sections",
    "articles",
    "chapters",
    "grid",
)
LIST_KINDS = ("text", "sections", "articles", "chapters", "grid")
FRAMES = ("hanh_chinh", "qppl", "dang", "don", "tron")
STATUSES = ("bat_buoc", "the_thuc", "thong_dung")
LINE_KINDS = (
    "dashes",
    "clauses",
    "to",
    "rule",
    "title",
    "subtitle",
    "center",
    "p",
    "line",
    "item",
    "heading",
    "right",
    "many",
    "grounds",
    "sections",
    "articles",
    "chapters",
    "grid",
    "row",
    "sign",
    "page_break",
)
# Body lines that name one text field instead of holding wording.
TEXT_LINES = ("many", "to", "grounds", "dashes", "clauses")
TEMPLATE_KEYS = {"id", "name", "group", "aliases", "frame", "status", "basis", "fields"}
TEMPLATE_KEYS |= {"editions"}
TEMPLATE_OPTIONAL = {
    "body",
    "sign",
    "note",
    "formal_only",
    "symbol",
    "options",
    # The last day the legal basis is known to hold; later uses carry a warning.
    "valid_until",
    # Legal ceilings the host warns about: [{"field", "max", "text"}].
    "limits",
    # Folded words of a request that this form does not fit ("dam cuoi", "cho con").
    "not_for",
}
OPTIONS = {
    "without",
    "undated",
    "issuer",
    "under_symbol",
    "first_receiver",
    "no_receivers",
    # "head" and "head_right" put the place and date under the motto, "made_at" writes
    # "Làm tại: …" above the signature.
    "date_line",
}
DOTS = "………………………………"
SHORT_DOTS = "……"
# Blanks that share a line with other labels of a form.
HALF_DOTS = "…" * 6
LONG_DOTS = "…" * 52
MAX_ITEMS = 120
MAX_VALUE_CHARS = 6000
MOTTO = (
    "CỘNG HÒA XÃ HỘI CHỦ NGHĨA VIỆT NAM",
    "Độc lập - Tự do - Hạnh phúc",
)

# Verbs and asking words that make what follows the document to write.
ASK = re.compile(
    r"(?<!\w)(?:tạo|soạn|viết|lập|làm|xuất|thảo|chuẩn bị|cho (?:tôi|mình|em|tớ|anh|chị)|cần|"
    r"muốn|xin|giúp|mẫu|create|make|write|draft|prepare|generate|need)(?!\w)"
)
# A template name right after one of these is what the text is about, not the document asked for.
ABOUT = re.compile(
    r"(?<!\w)(?:về|theo|từ|của|dựa trên|dựa vào|căn cứ|tóm tắt|giải thích|phân tích|so sánh|"
    r"đọc|dịch|trong|about|from|of)\s+(?:(?:các|những|một|cái|bản|file|tệp|mẫu)\s+)*$"
)
# One of these before the name asks for a text on such documents ("danh sách hợp đồng").
OVERVIEW = re.compile(
    r"(?<!\w)(?:tong hop|danh sach|danh muc|liet ke|thong ke|huong dan|cach|so sanh|gioi thieu|"
    r"phan tich|tom tat|giai thich|tim hieu|bai giang|bai viet|bai van|thuyet trinh|"
    r"thuyet minh|tieu luan|cac|nhung|summary|list|guide|compare)(?!\w)"
)
# "Biên bản" alone means the minutes of a meeting; a stocktake written on that form of
# 2026-12-27 had a chair and a vote but no table of goods.
OTHER_RECORD = re.compile(
    r"bien ban (?:ve )?(?:viec )?(?:kiem ke|su co|vi pham|thanh ly|tieu huy|giao|thoa thuan|"
    r"doi chieu|xac nhan|ghi nhan|hien truong|lam viec|kiem tra|mat|hu hong|tai nan|khao sat)(?!\w)"
)
# Everyday words ("báo cáo", "kế hoạch") are official documents only with one of these.
FORMAL = re.compile(
    r"(?<!\w)(?:hành chính|công văn|thể thức|nghị định 30|nđ ?30|30/2020|đúng mẫu|theo mẫu|"
    r"mẫu chuẩn|chuẩn mẫu|văn bản nhà nước|cơ quan nhà nước|quốc hiệu|tiêu ngữ|ubnd|"
    r"ủy ban nhân dân|uỷ ban nhân dân|hđnd|hội đồng nhân dân|kính gửi|trích yếu|"
    r"thông báo(?=.*\b(?:trường|công ty|trung tâm|bệnh viện|cơ quan|xí nghiệp|hợp tác xã))|"
    r"(?:giám đốc|hiệu trưởng|chủ tịch|trưởng phòng|viện trưởng)(?: \S+){1,5} ký|"
    r"chi bộ|đảng ủy|đảng uỷ|số hiệu|phòng ban|sở \w+|phường|xã \w+)(?!\w)"
)


class TemplateError(Exception):
    """Report a broken template file or a value the page cannot hold."""


def fold(value):
    """Lower-case text without accents, punctuation or repeated spaces."""
    plain = unicodedata.normalize("NFD", value.lower().replace("đ", "d"))
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return " ".join(re.findall(r"[a-z0-9]+", plain))


def require(condition, message):
    """Raise TemplateError with a readable reason when a template breaks a rule."""
    if not condition:
        raise TemplateError(message)


# ---------------------------------------------------------------------------------------------
# Loading.


# "mark" is a column of X marks, "blank" one that is filled by hand, such as a signature,
# "share" one of percentages the host works out from the amounts of the column it names.
COLUMN_KEYS = {"key", "label", "width", "mark", "blank", "stated", "share"}


# "after" is the heading of the article a fixed one follows; without it, it is last but one.
FIXED_KEYS = {"heading", "paragraphs", "after"}


def asked(field):
    """The columns of a table the planner fills in."""
    return [column for column in field["columns"] if not column.get("blank")]


def check_field(field, where):
    """Validate one field declaration."""
    require(type(field) is dict, f"{where}: field")
    allowed = {"key", "label", "kind", "hint", "write", "default", "options", "columns"}
    # "stated" is the wording the user must have used for the value to stand; a choice maps
    # each option to its own. "differs" names a field whose value must not be repeated here,
    # "unless" a field and the value of it that leaves this one empty.
    # "least" is how many articles a text can not do without.
    # "fixed" are the articles the law words: the host writes them, never the planner.
    allowed |= {"required", "numbered", "stated", "differs", "unless", "least", "fixed"}
    require({"key", "label"} <= set(field) <= allowed, f"{where}: field keys {field}")
    require(re.fullmatch(r"[a-z][a-z0-9_]{0,40}", field["key"]), f"{where}: key")
    kind = field.get("kind", "line")
    require(kind in FIELD_KINDS, f"{where}: kind {kind}")
    if "least" in field:
        counted = kind in PART_KEYS and type(field["least"]) is int
        require(counted and 1 < field["least"] <= 20, f"{where}: least")
    for part in field.get("fixed", ()):
        require(kind in ("articles", "chapters"), f"{where}: fixed")
        require({"heading", "paragraphs"} <= set(part) <= FIXED_KEYS, f"{where}: fixed")
        require(
            all(type(text) is str for text in part["paragraphs"]), f"{where}: fixed"
        )
    require(
        type(field.get("stated", "")) is str or kind == "choice", f"{where}: stated"
    )
    if kind == "choice":
        # A single option is a box that is ticked or left empty.
        require(field.get("options"), f"{where}: options")
        stated = field.get("stated", {})
        require(set(stated) <= set(field["options"]), f"{where}: stated")
        for pattern in stated.values():
            re.compile(pattern)
    if kind == "grid":
        columns = field.get("columns", ())
        require(1 <= len(columns) <= 12, f"{where}: columns")
        for column in columns:
            require(
                {"key", "label", "width"} <= set(column) <= COLUMN_KEYS,
                f"{where}: column {column}",
            )
            keys = {other["key"] for other in columns}
            require(column.get("share", column["key"]) in keys, f"{where}: share")


def field_names(text):
    """The fields one body line names."""
    return re.findall(r"\{([a-z][a-z0-9_]*)(?::[a-z]+)?\}", text)


def parse_line(line):
    """Split ``?field kind: text`` into its condition, kind and text."""
    condition = None
    if line[:1] in "?!":
        head, _, line = line.partition(" ")
        condition = (head[1:], head[0] == "?")
    kind, _, text = line.partition(":")
    require(kind in LINE_KINDS, f"line kind: {line}")
    return condition, kind, text.strip()


def check_template(template, source):
    """Validate one template: known keys, a dated legal basis, and no unknown field names."""
    where = f"{source}:{template.get('id')}"
    require(
        TEMPLATE_KEYS <= set(template) <= TEMPLATE_KEYS | TEMPLATE_OPTIONAL,
        f"{where}: keys {sorted(set(template) ^ TEMPLATE_KEYS)}",
    )
    require(re.fullmatch(r"[a-z0-9-]{2,60}", template["id"]), f"{where}: id")
    require(template["frame"] in FRAMES, f"{where}: frame")
    require(template["status"] in STATUSES, f"{where}: status")
    require(template["aliases"], f"{where}: aliases")
    require(editions.sound(template["editions"]), f"{where}: editions")
    for words in template.get("not_for", ()):
        require(words == fold(words) and words, f"{where}: not_for {words}")
    for item in template["basis"]:
        require({"text", "url", "checked"} == set(item), f"{where}: basis {item}")
        require(item["url"].startswith("https://"), f"{where}: url")
        date.fromisoformat(item["checked"])
    for limit in template.get("limits", ()):
        require({"field", "max", "text"} == set(limit), f"{where}: limit")
        keys = {field["key"] for field in template["fields"]}
        require(limit["field"] in keys, f"{where}: limit field")
    if "valid_until" in template:
        date.fromisoformat(template["valid_until"])
    require(set(template.get("options", {})) <= OPTIONS, f"{where}: options")
    # Only a practice form may stand without a legal basis.
    require(template["basis"] or template["status"] == "thong_dung", f"{where}: basis")
    fields = all_fields(template)
    known = {field["key"] for field in fields}
    require(len(known) == len(fields), f"{where}: duplicate field")
    for field in fields:
        check_field(field, where)
    kinds = {field["key"]: field.get("kind", "line") for field in fields}
    for line in template.get("body", ()):
        condition, kind, text = parse_line(line)
        names = field_names(text) + ([condition[0]] if condition else [])
        if kind in TEXT_LINES or kind in LIST_KINDS[1:]:
            require(text in known, f"{where}: {line}")
            wanted = "text" if kind in TEXT_LINES else kind
            require(kinds[text] == wanted, f"{where}: {line} is {kinds[text]}")
        require(kind != "row" or " | " in text, f"{where}: {line}")
        require(set(names) <= known, f"{where}: unknown field in {line}")
    for cell in template.get("sign", ()):
        optional = {"title", "note", "name", "below", "each"}
        require({"title"} <= set(cell) <= optional, f"{where}: sign")
        names = field_names(cell["title"]) + cell.get("name", "").split()
        require(set(names) <= known, f"{where}: unknown field in sign")
    return template


@functools.lru_cache(maxsize=4)
def library(root=ROOT):
    """Load and check every template file once; the order is that of the files."""
    templates = {}
    for path in sorted(Path(root).glob("*.json")):
        for template in json.loads(path.read_text(encoding="utf-8"))["templates"]:
            check_template(template, path.name)
            require(template["id"] not in templates, f"duplicate {template['id']}")
            templates[template["id"]] = template
    LOGGER.info("document_templates_loaded count=%d", len(templates))
    return templates


# ---------------------------------------------------------------------------------------------
# Choosing a template from the user's words.


@functools.lru_cache(maxsize=2048)
def alias_pattern(alias):
    """Compile one alias; `` ~ `` allows up to five words between its parts."""
    parts = [
        r"\s+".join(re.escape(word) for word in part.split())
        for part in alias.split("~")
    ]
    return re.compile(r"(?<!\w)" + r"\s+(?:\S+\s+){0,5}?".join(parts) + r"(?!\w)")


def choose_template(request, templates=None):
    """Return the template whose name the user asks for, or None.

    The earliest name after an asking verb wins ("soạn công văn về quyết định …" is a công văn),
    then the longest one at that place. A request typed without accents is matched without them.
    """
    templates = editions.allowed(library()) if templates is None else templates
    text = " ".join(unicodedata.normalize("NFC", request or "").lower().split())
    bare = fold(text) == " ".join(re.findall(r"\w+", text))
    formal = bool(FORMAL.search(text))
    ask = (
        ASK.search(text)
        if not bare
        else re.search(
            r"(?<!\w)(?:tao|soan|viet|lap|lam|xuat|thao|can|muon|xin|giup|mau|cho|"
            r"create|make|write|draft)(?!\w)",
            fold(text),
        )
    )
    if bare:
        text = fold(text)
    # A name before the verb is usually a source ("hợp đồng đính kèm, soạn biên bản …"), so
    # it counts only when nothing follows; "đơn xin …" holds its own verb.
    first = ask.start() if ask else 0
    return best_name(templates, text, bare, formal, first) or best_name(
        templates, text, bare, formal, 0
    )


def best_name(templates, text, bare, formal, first):
    """The template named earliest at or over ``first``, the longest name winning a tie."""
    best = None
    for template in templates.values():
        if template.get("formal_only") and not formal:
            continue
        if any(
            re.search(rf"(?<!\w){re.escape(words)}(?!\w)", fold(text))
            for words in template.get("not_for", ())
        ):
            continue
        for alias in template["aliases"]:
            name = unicodedata.normalize("NFC", alias.lower())
            if bare:
                name = "~".join(fold(part) for part in name.split("~"))
            for match in alias_pattern(name).finditer(text):
                if match.end() <= first:
                    continue
                if not bare and ABOUT.search(text, 0, match.start()):
                    continue
                if OVERVIEW.search(fold(text[: match.start()])):
                    continue
                if fold(name) == "bien ban" and OTHER_RECORD.match(
                    fold(text[match.start() :])
                ):
                    continue
                key = (match.start(), -len(name.replace("~", " ").split()))
                if best is None or key < best[0]:
                    best = (key, template)
                break
    return best[1] if best else None


# ---------------------------------------------------------------------------------------------
# Fields: the shared ones of each frame, the response schema and the checks on the values.

NUMBER_FIELD = dict(
    key="so_van_ban", label="Số văn bản", hint="chỉ phần số, ví dụ 15; thường để trống"
)
PLACE_FIELD = dict(
    key="dia_danh",
    label="Địa danh ghi trước ngày tháng",
    hint="tên tỉnh, thành phố hoặc xã, phường nơi cơ quan đóng, ví dụ Hà Nội",
)
DATE_FIELD = dict(
    key="ngay_van_ban", label="Ngày ghi trên văn bản", kind="date", hint="dd/mm/yyyy"
)
SIGNER_FIELDS = (
    dict(
        key="quyen_han",
        label="Quyền hạn của người ký",
        kind="choice",
        options=["", "TM.", "KT.", "TL.", "TUQ.", "Q."],
        hint="TM. thay mặt tập thể, KT. ký thay cấp trưởng, TL. thừa lệnh, TUQ. thừa ủy "
        "quyền, Q. quyền; để trống khi người đứng đầu tự ký",
    ),
    dict(
        key="chuc_vu_cap_tren",
        label="Tập thể hoặc chức vụ đứng sau TM., KT., TL., TUQ.",
        hint="ví dụ ỦY BAN NHÂN DÂN, GIÁM ĐỐC; chỉ điền khi có quyền hạn",
    ),
    dict(key="chuc_vu_ky", label="Chức vụ người ký", hint="ví dụ Giám đốc, Chủ tịch"),
    dict(key="nguoi_ky", label="Họ và tên người ký"),
)
RECIPIENTS_FIELD = dict(
    key="noi_nhan",
    label="Nơi nhận",
    kind="text",
    write=True,
    hint="mỗi nơi một dòng, không gạch đầu dòng; không ghi Như trên, Như Điều hay Lưu, "
    "host tự ghi",
)
FRAME_FIELDS = {
    "hanh_chinh": (
        dict(
            key="co_quan_chu_quan",
            label="Cơ quan, tổ chức chủ quản trực tiếp",
            hint="để trống nếu không có",
        ),
        dict(
            key="co_quan",
            label="Cơ quan, tổ chức ban hành",
            required=True,
            hint="tên cơ quan, công ty, trường hoặc phòng ra văn bản này như người dùng nêu",
        ),
        dict(
            key="co_quan_viet_tat",
            label="Chữ viết tắt tên cơ quan ban hành trong ký hiệu",
            hint="chỉ điền khi người dùng nêu, ví dụ UBND, SNV",
        ),
        NUMBER_FIELD,
        PLACE_FIELD,
        DATE_FIELD,
        *SIGNER_FIELDS,
        RECIPIENTS_FIELD,
    ),
    "dang": (
        dict(
            key="co_quan_chu_quan",
            label="Cấp ủy, tổ chức đảng cấp trên trực tiếp",
            hint="ví dụ ĐẢNG BỘ PHƯỜNG …",
        ),
        dict(
            key="co_quan",
            label="Cấp ủy, tổ chức đảng ban hành",
            required=True,
            hint="tên chi bộ, đảng ủy ra văn bản này như người dùng nêu",
        ),
        dict(
            key="co_quan_viet_tat",
            label="Chữ viết tắt tên cơ quan ban hành trong ký hiệu",
            hint="ví dụ CB, ĐU; chỉ điền khi người dùng nêu",
        ),
        NUMBER_FIELD,
        PLACE_FIELD,
        DATE_FIELD,
        *SIGNER_FIELDS,
        RECIPIENTS_FIELD,
    ),
    "don": (PLACE_FIELD, DATE_FIELD),
    "tron": (),
}
FRAME_FIELDS["qppl"] = FRAME_FIELDS["hanh_chinh"]


def all_fields(template):
    """The template's own fields, then the ones its frame needs that it does not redefine."""
    own = list(template["fields"])
    present = {field["key"] for field in own}
    skip = set(template.get("options", {}).get("without", ()))
    shared = [
        field
        for field in FRAME_FIELDS.get(template["frame"], ())
        if field["key"] not in present | skip
    ]
    return own + shared


MOST_TEXTS = 60
# The text keys of one part of a structured field, before its paragraphs.
PART_KEYS = {
    "sections": ("heading",),
    "articles": ("heading",),
    "chapters": ("chapter", "heading"),
}


def same_heading(first, second):
    """True when two articles are about the same thing by their names."""
    words, others = (set(fold(text).split()) for text in (first, second))
    return bool(words and others) and (
        len(words & others) >= 0.6 * min(len(words), len(others))
    )


def own_articles(field, parts):
    """The planner's articles without the ones the host writes from the law.

    The last article is the one on taking effect, which no fixed one replaces.
    """
    fixed = [item["heading"] for item in field.get("fixed", ())]
    return [
        part
        for number, part in enumerate(parts, 1)
        if number == len(parts)
        or not any(same_heading(part.get("heading", ""), name) for name in fixed)
    ]


def without_printed(template, parts):
    """The planner's articles without what the form prints on its own: copies and effect.

    Measured 2026-12-29: a sale of a flat said "02 bản" and "hiệu lực từ ngày ký" right above the
    printed "03 bản" and "hiệu lực từ khi công chứng".
    """
    printed = fold(" ".join(template["body"]))
    marks = [mark for mark in ("lap thanh", "co hieu luc") if mark in printed]
    kept = []
    for part in parts:
        lines = [
            line
            for line in part["paragraphs"]
            if not (
                re.search(r"\bhop dong\b", fold(line)[:40])
                and any(mark in fold(line) for mark in marks)
                and not re.search(r"\d/\d|ngày \d", line)
            )
        ]
        if lines or not part["paragraphs"]:
            kept.append({**part, "paragraphs": lines})
    return kept


def with_fixed(field, parts):
    """The planner's articles with the ones the law words put in their place.

    Measured 2026-12-29: the rules of a company named fines and cut wages as discipline, which
    the Labour Code forbids. What a law fixes is written by the host.
    """
    if not field.get("fixed") or not parts:
        return parts
    parts = own_articles(field, parts)
    for item in field["fixed"]:
        place = max(len(parts) - 1, 0)
        for number, part in enumerate(parts, 1):
            if "after" in item and same_heading(part.get("heading", ""), item["after"]):
                place = number
                break
        parts.insert(
            place, dict(heading=item["heading"], paragraphs=item["paragraphs"])
        )
    return parts


def field_schema(field):
    """The JSON schema of one field value; an empty string or list means "not given"."""
    text = {"type": "string"}
    # A CV came to no end (measured 2026-12-29); a list of the longest forms is well below.
    texts = {"type": "array", "items": text, "maxItems": MOST_TEXTS}
    kind = field.get("kind", "line")
    if kind == "choice":
        return {"enum": list(dict.fromkeys(["", *field["options"]]))}
    if kind == "text":
        return texts
    if kind in PART_KEYS:
        shape = {key: text for key in PART_KEYS[kind]}
        # Measured 2026-12-29: rules for a company held one article of the ten the law wants.
        parts = {
            "type": "array",
            "items": strict(dict(shape, paragraphs=texts)),
            "maxItems": MAX_ITEMS,
        }
        return parts | ({"minItems": field["least"]} if "least" in field else {})
    if kind == "grid":
        return {
            "type": "array",
            "items": strict({column["key"]: text for column in asked(field)}),
            "maxItems": MAX_ITEMS,
        }
    return text


def strict(properties):
    """An object schema with every key required and no others."""
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def fields_schema(template):
    """The response schema of a template: the file title and one property per field."""
    properties = {"title": {"type": "string"}}
    for field in all_fields(template):
        properties[field["key"]] = field_schema(field)
    return strict(properties)


def instructions(template):
    """Tell the planner what each field holds and which ones it may write itself."""
    facts, prose = [], []
    for field in all_fields(template):
        kind = field.get("kind", "line")
        line = f'- "{field["key"]}": {field["label"]}'
        if kind == "sections":
            line += " (danh sách mục, mỗi mục có heading và paragraphs)"
        elif kind == "articles":
            line += (
                " (danh sách điều; heading là tên điều, để trống nếu điều không có tên; "
                "paragraphs là các khoản, không tự ghi chữ Điều hay số thứ tự)"
            )
        elif kind == "chapters":
            line += (
                " (danh sách điều theo thứ tự; chapter là tên chương, chỉ ghi ở điều đầu của "
                "mỗi chương, để trống ở mọi điều nếu văn bản không chia chương; heading là tên "
                "điều; paragraphs là các khoản, mỗi điểm a) b) xuống dòng trong khoản của nó; "
                "không tự ghi chữ Chương, Điều hay số thứ tự)"
            )
        elif kind == "grid":
            columns = ", ".join(
                f"{column['key']}: {column['label']}" for column in asked(field)
            )
            line += (
                f" (danh sách dòng của bảng; {columns}; ô người dùng chưa nêu thì để rỗng, "
                "không ghi lời giải thích)"
            )
        elif kind == "text":
            line += " (danh sách đoạn văn)"
        elif kind == "date":
            line += " (dd/mm/yyyy)"
        elif kind == "money":
            line += (
                " (chép số tiền đúng như người dùng nói, ví dụ 15 triệu; host tự đổi ra "
                "chữ số và chữ viết)"
            )
        if field.get("hint"):
            line += f". Gợi ý: {field['hint']}"
        if field.get("fixed"):
            names = "; ".join(part["heading"] for part in field["fixed"])
            line += f". Host tự viết các điều sau theo luật, không viết lại: {names}"
        if field.get("write") and field.get("required"):
            line += ". BẮT BUỘC soạn khi yêu cầu đã nêu chủ đề, không để rỗng"
        (prose if field.get("write") else facts).append(line)
    parts = [
        f"Host task: điền các ô của mẫu “{template['name']}” cho yêu cầu của người dùng ở "
        "dưới. Host đã có sẵn Quốc hiệu, câu chữ cố định, bố cục và số thứ tự; chỉ trả về một "
        "đối tượng JSON gồm giá trị của từng ô, bằng tiếng Việt đủ dấu. Không ghi lại phần "
        "cố định, không ghi dấu chấm lửng, không ghi chú thích trong ngoặc vuông. "
        '"title" là tên tệp ngắn gọn.',
    ]
    if facts:
        parts.append(
            "Ô thông tin: chỉ ghi điều người dùng đã nêu. Điều chưa nêu thì để chuỗi rỗng "
            '"" (hoặc danh sách rỗng); host sẽ để dòng chấm cho người dùng tự điền. Tuyệt đối '
            "không tự nghĩ ra tên, số, ngày, địa chỉ:\n" + "\n".join(facts)
        )
    if prose:
        parts.append(
            "Ô nội dung: tự soạn đầy đủ, văn phong trang trọng, đúng ý người dùng, không "
            "thêm số liệu, tên hay căn cứ pháp lý mà người dùng không nêu:\n"
            + "\n".join(prose)
        )
    if template.get("note"):
        parts.append("Lưu ý của mẫu: " + template["note"])
    return "\n\n".join(parts)


def clean_text(value, limit=MAX_VALUE_CHARS):
    """One value as clean text; a value that only stands for "not given" becomes empty."""
    if type(value) is not str:
        raise TemplateError("value_type")
    text = unicodedata.normalize("NFC", value).replace("\r", "")
    text = "".join(c for c in text if c in "\n\t" or unicodedata.category(c)[0] != "C")
    text = text.strip()
    if len(text) > limit:
        raise TemplateError("value_too_long")
    if re.fullmatch(
        r"[\s.…_\-–/]*|(?:null|none|n/a|không có|chưa có|chưa rõ)", text, re.I
    ):
        return ""
    return "" if re.fullmatch(r"\[[^\]]*\]", text) else text


def texts(value):
    """A list of clean paragraphs without empty ones."""
    if type(value) is not list or len(value) > MAX_ITEMS:
        raise TemplateError("value_type")
    return [item for item in (clean_text(item) for item in value) if item]


def digit_groups(text):
    """The numbers of a text without leading zeros or separators inside a long one."""
    joined = re.sub(r"(?<=\d)[ .,](?=\d)", "", text)
    found = re.findall(r"\d+", text) + re.findall(r"\d+", joined)
    return {group.lstrip("0") for group in found}


# "8h ngày 24/12" and "8 giờ ngày 24 tháng 12" say the same; the digits are what is checked.
FILLER_WORDS = {"gio", "phut", "ngay", "thang", "nam", "tien", "dong", "nguoi"}
SHORT_NAMES = {
    "ubnd": "uy ban nhan dan",
    "hdnd": "hoi dong nhan dan",
    "tp": "thanh pho",
    "cty": "cong ty",
    "ctcp": "cong ty co phan",
    "tnhh": "trach nhiem huu han",
    "bgd": "ban giam doc",
    "gd": "giam doc",
    "cccd": "can cuoc cong dan",
    "thpt": "trung hoc pho thong",
    "thcs": "trung hoc co so",
    "dh": "dai hoc",
    "laptop": "may tinh xach tay",
}


def plain_words(text):
    """The folded words of a text with the usual abbreviations written out."""
    words = [SHORT_NAMES.get(word, word) for word in fold(text).split()]
    return " ".join(words).split()


def supported(value, source):
    """Whether a fact stands in what the user gave: its digits all, and most of its words."""
    joined = re.sub(r"(?<=\d)[ .,](?=\d)", "", value)
    wanted = {group.lstrip("0") for group in re.findall(r"\d+", joined)}
    if not wanted <= digit_groups(source) | {""}:
        return False
    words = [
        word
        for word in plain_words(value)
        if not word.isdigit() and word not in FILLER_WORDS
    ]
    known = set(plain_words(source))
    return not words or sum(word in known for word in words) * 3 >= len(words) * 2


def own_parts(value, source):
    """The parts between commas that the user did say, for a value that is not all theirs."""
    parts = [part.strip() for part in re.split(r"[,;]", value)]
    kept = [part for part in parts if len(part.split()) > 1 and supported(part, source)]
    return ", ".join(kept) if len(parts) > 1 else ""


def spoken(text):
    """An amount in folded words with one word for each digit: "hai mươi tư" is "bốn"."""
    heard = {"tu": "bon", "lam": "nam", "nham": "nam", "linh": "le"}
    words = [heard.get(word, word) for word in fold(text).split()]
    return " ".join(word for word in words if word != "le")


def spells(text, amount):
    """Whether a text is this amount in words, with what it is for: "… nghìn đồng mỗi tháng"."""
    rest = spoken(text)
    if not rest.startswith(spoken(amount)):
        return False
    rest = rest.removeprefix(spoken(amount))
    return bool(re.match(r"$| (?:dong|chan|moi|mot|tren|cho|hang)\b", rest))


PAPER = (
    r"(?:(?:thẻ )?căn cước(?: công dân)?|cccd|cmnd|chứng minh(?: thư)?(?: nhân dân)?|"
    r"hộ chiếu|số định danh(?: cá nhân)?)[^\w]*(?:số[^\w]*)?"
)


def own_paper(value, source):
    """The user's own words for the identity paper whose number the planner dressed up."""
    for number in re.findall(r"(?<!\w)[A-Z]?\d{7,12}(?!\w)", value):
        found = re.search(rf"(?:{PAPER})?(?<!\w){number}(?!\w)", source, re.IGNORECASE)
        if found:
            return found[0].strip()
    return ""


RELATIVE_DAY = re.compile(
    # A lower-case "mai" is tomorrow; "phường Hoàng Mai" is a place.
    r"(?<!\w)(?:hôm nay|ngày mai|(?-i:mai|mốt)|ngày kia|hôm qua|tuần (?:này|sau|tới|trước)|"
    r"tháng (?:này|sau|tới)|thứ (?:hai|ba|tư|năm|sáu|bảy|[2-7])|chủ nhật|cuối tuần|"
    r"hom nay|ngay mai|today|tomorrow|next week)(?!\w)",
    re.IGNORECASE,
)


def supported_date(value, source, today, signing=False):
    """A date the user typed, or one near today when they named a day in words.

    The planner likes to sign a document today, so a ``signing`` date must stand in the
    request as a date; its numbers scattered over the text are not enough.
    """
    if not signing and supported(value, source):
        return True
    day, month, year = (int(part) for part in value.split("/"))
    # "10/2" without a year means the coming one the planner filled in.
    typed = re.search(
        rf"(?<![\d/.-])0?{day}(?:\s*[/.-]\s*|\s+(?:tháng|thang)\s+)0?{month}(?!\d)"
        r"(?:(?:\s*[/.-]\s*|,?\s+(?:năm|nam)\s+)(\d{4}))?",
        source,
        re.IGNORECASE,
    )
    if typed and (int(typed[1]) == year if typed[1] else year - today.year in (0, 1)):
        return True
    near = abs((date(year, month, day) - today).days) <= 62
    return near and bool(RELATIVE_DAY.search(source))


BOARD = re.compile(r"^ban (?:giám đốc|lãnh đạo)\s*", re.IGNORECASE)
FIXED_PROSE = re.compile(
    r"(?:tôi|chúng tôi)?\s*(?:xin )?(?:cam đoan|(?:trân trọng )?cảm ơn)", re.IGNORECASE
)


def clean_prose(items, template):
    """Prose without lines the page already prints and without "[ngày sinh]" stand-ins."""
    keys = {field["key"] for field in template["fields"]}
    fixed = " ".join(template["body"]).lower()
    kept = []
    for item in items:
        if "kinh_gui" in keys and re.match(r"kính gửi(?!\w)", item, re.IGNORECASE):
            continue
        if FIXED_PROSE.match(item) and ("cam đoan" in fixed or "cảm ơn" in fixed):
            continue
        kept.append(re.sub(r"\[[^\[\]]{1,60}\]", "……………", item))
    return kept


def file_title(template, value, source):
    """The planner's file title when it only repeats known words, else the template's name."""
    title = clean_text(value, 200).replace("\n", " ")[:110]
    name = re.sub(r"\s*\([^)]*\)", "", template["name"])
    known = set(f"{source} {name} {' '.join(template['aliases'])}".lower().split())
    known = {word.strip(".,;:()\"'“”") for word in known}
    words = [word.strip(".,;:()-–\"'“”") for word in title.lower().split()]
    # A request typed without accents holds "quan" for the "quản" of the title.
    heard = all(word in known or fold(word) in known for word in words if word)
    return title if title and heard else name


# When a meeting is or starts: a wrong hour or year must not take the day of the user along.
MOMENT_KEYS = ("thoi_gian", "bat_dau")


DAYS_LONG = re.compile(r"\s*(\d{1,2})\s*(?:\([^()]*\)\s*)?ngày\b", re.IGNORECASE)


def last_day(values):
    """The last day of a leave from its first day and its length, or "".

    "Nghỉ 3 ngày từ 6/1" left the last day dotted (2026-12-30). A leave that touches a weekend
    may count working days only, so its last day stays for the user.
    """
    length = DAYS_LONG.match(values.get("so_ngay") or "")
    start = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", values.get("tu_ngay") or "")
    if not length or not start or int(length[1]) < 1:
        return ""
    first = date(int(start[3]), int(start[2]), int(start[1]))
    if first.weekday() + int(length[1]) > 5:
        return ""
    return f"{first + timedelta(days=int(length[1]) - 1):%d/%m/%Y}"


def clean_values(template, raw, source, today):
    """Check the planner's values; return them with the labels left empty and those dropped.

    A fact the user's words do not hold is emptied, never kept: an invented ID number or name
    in an application form is worse than a dotted line.
    """
    if type(raw) is not dict:
        raise TemplateError("value_type")
    fields = all_fields(template)
    if set(raw) - {field["key"] for field in fields} - {"title"}:
        raise TemplateError("value_unknown")
    raw = arrange_places(raw)
    values, missing, dropped = {}, [], []
    notice = plan_wording.is_notice(template["name"])

    def own_words(text):
        text = author_words.without_author_words(right_accents(text, source), source)
        text = plan_wording.without_asides(text, source)
        text = plan_wording.without_doubts(text, source) or text
        text = plan_wording.without_false_committee(text, source)
        text = plan_wording.without_invented_contact(text, source)
        if not plan_wording.names_made_up_people(source):
            text = plan_wording.without_invented_email(text, source)
            text = plan_wording.without_invented_people(text, source, notice)
        if notice:
            text = coming_months(text, source, today)
        return plan_wording.open_deadlines(text, source, today) if notice else text

    for field in fields:
        key, kind = field["key"], field.get("kind", "line")
        value = raw.get(key, [] if kind in LIST_KINDS else "")
        if kind == "text":
            value = texts(value)
            if not field.get("write"):
                value = [LABEL_PREFIX.sub("", item) for item in value]
                known = [
                    item
                    for item in value
                    if supported(item, source)
                    or (
                        # "Ban Giám đốc" is the usual addressee inside a company.
                        template["group"] == "Lao động, văn phòng"
                        and key == "kinh_gui"
                        and supported(BOARD.sub("", item), source)
                    )
                ]
                if len(known) < len(value):
                    dropped.append(field["label"])
                value = known
                if key == "kinh_gui" and len(value) > 1:
                    # "Thành phố Đà Nẵng" belongs to the office above it.
                    value = [
                        item for item in value if not BARE_PLACE.match(item)
                    ] or value
        elif kind in PART_KEYS:
            value = clean_parts(value, PART_KEYS[kind])
            if kind != "sections":
                value = split_articles(value)
            if kind == "articles":
                value = without_printed(template, value)
            value = [
                {
                    **part,
                    "paragraphs": plan_wording.without_repeated_lines(
                        part["paragraphs"], source
                    ),
                }
                for part in value
            ]
            if kind != "sections":
                value = [
                    {**part, "paragraphs": grouped_clauses(part["paragraphs"])}
                    for part in own_articles(field, named_once(value))
                ]
        elif kind == "grid":
            value, unknown = clean_grid(field, value, source)
            if unknown:
                dropped.append(field["label"])
        elif kind == "money":
            stated = amounts(clean_text(value))
            total = total_of(template, values) if key == "tong" else None
            if total:
                stated = {total}
            known = stated if total else stated & amounts(source)
            if not stated:
                # "Năm mươi triệu đồng" is the "50 triệu" of the user, spelled out.
                known = {
                    n for n in amounts(source) if spells(clean_text(value), in_words(n))
                }
            if stated and not known:
                dropped.append(field["label"])
            text = clean_text(value)
            if known:
                value = money_text(max(known))
                if not total and re.search(r"\bgia tri\b", fold(field["label"])):
                    value += price_unit(source, max(known))
            else:
                # Money said without a figure ("2 tháng tiền thuê") stays as the user said it.
                wordy = not stated and re.search(r"\w", text)
                value = text if wordy and supported(text, source) else ""
                if wordy and not value:
                    dropped.append(field["label"])
        else:
            value = clean_text(value)
            if kind == "line":
                # A year of birth given as a whole date, which the planner may turn around.
                value = YEAR_FIRST.sub(r"\3/\2/\1", value)
            if kind == "choice" and value not in ("", *field["options"]):
                raise TemplateError("value_choice")
            value = own_place(key, value, source)
            label, colon, rest = value.partition(":")
            if colon and kind == "line" and not supported(value, source):
                # "Lao động dự kiến: 3 người" repeats the label of the field.
                names = set(plain_words(field["label"]))
                if names.issuperset(plain_words(label)):
                    value = rest.strip()
            wanted = field.get("stated")
            if type(wanted) is dict:
                wanted = wanted.get(value)
            other = values.get(field.get("differs"))
            # A shop named after its owner is one the user names apart from the owner.
            copied = (
                other
                and fold(value).endswith(fold(other))
                and fold(source).count(fold(other)) < 2
            )
            if value and (copied or not was_stated(wanted, source)):
                dropped.append(field["label"])
                value = ""
            if kind == "date":
                value = clean_date(value)
            if value and not field.get("write") and kind != "choice":
                known = (
                    supported_date(value, source, today, key == "ngay_van_ban")
                    if kind == "date"
                    else supported(value, source)
                )
                if not known and kind == "line":
                    # The same moment in another form: "19 giờ 30, thứ Sáu ngày 08/01/2027".
                    rest = stated_moment(value, source, today)
                    known = rest is not None and supported(rest, source)
                if key in MOMENT_KEYS and known:
                    # Most words match, but the day is not the one the user named, or
                    # "tối" is gone from the time.
                    days, moment = weekdays(source), only_moment(source)
                    known = not days or set(weekdays(value)) <= set(days)
                    known = known and not (moment and missing_details(moment, [value]))
                if not known:
                    given = value
                    value = own_paper(value, source) if key.endswith("giay_to") else ""
                    if key in MOMENT_KEYS:
                        value = only_moment(source) or spoken_day(source, today)
                    if not value:
                        # "Tiền mặt hoặc chuyển khoản, trả làm 2 đợt": only the second is said.
                        value = own_parts(given, source) if kind == "line" else ""
                        dropped.append(field["label"])
        if "unless" in field and values.get(field["unless"][0]) == field["unless"][1]:
            value = [] if kind in LIST_KINDS else ""
        if value and kind == "line":
            value = LABEL_PREFIX.sub("", value)
            if field.get("write"):
                value = value.rstrip(" .;")
        if field.get("write") and kind == "text":
            value = plan_wording.without_repeated_lines(
                clean_prose(value, template), source
            )
        if field["key"] == "can_cu" and kind == "text":
            value = [blank_references(item, source) for item in value]
        if key in MOMENT_KEYS and value:
            # "Chủ nhật, ngày 10 tháng 01" for "tối chủ nhật 10/1".
            for part in lost_parts(source, value)[:1]:
                value = f"{part.removeprefix('buổi ').capitalize()} {value}"
            value = with_named_date(value, source, today)
        if field.get("write") and value:
            value = plan_wording.rewrite(value, own_words)
        if value:
            value = plan_wording.rewrite(
                value,
                lambda text: "" if NOT_GIVEN.search(fold(text)) else text,
            )
        value = open_values(value, source)
        if not value and "default" in field:
            value = field["default"]
        if not value and key == "den_ngay":
            value = last_day(values)
            if value and field["label"] in dropped:
                dropped.remove(field["label"])
        if not value and field.get("required"):
            missing.append(field["label"])
        values[key] = value
    moves = planned_moves(plan_wording.all_texts(values), source, today, notice)
    for field in fields:
        if moves and field.get("write"):
            values[field["key"]] = plan_wording.rewrite(
                values[field["key"]], lambda text: move_dates(text, moves, today)
            )
    labels = [
        label
        for text in plan_wording.all_texts(values)
        for label in plan_wording.open_labels(text)
    ]
    missing += [f"chỗ trống ({label})" for label in dict.fromkeys(labels)]
    values["title"] = file_title(template, raw.get("title", ""), source)
    sign_for_head(template, values)
    sign_for_body(template, values, source)
    return values, missing, dropped


PER_UNIT = re.compile(
    r"(?:/|\s(?:một|mỗi|1|mot|moi)\s|\s*/\s*)(?P<unit>buổi|giờ|ngày|tuần|tháng|người|suất|bộ|cái|"
    r"chiếc|kg|m2|hộ|ca|buoi|gio|ngay|tuan|thang|nguoi|suat)(?!\w)",
    re.IGNORECASE,
)


def price_unit(source, amount):
    """ " cho mỗi buổi" when the user gave the amount as a price, else "".

    Measured 2026-12-27: "200 nghìn một buổi" became the whole value of a tutoring contract.
    """
    for match in PER_UNIT.finditer(source):
        before = source[max(0, match.start() - 24) : match.start()]
        near = re.search(r"\d[\d.,]*\s*(?:[^\W\d_]+\s*){0,2}$", before)
        if near and amount in amounts(near[0]):
            return f" cho mỗi {match['unit'].lower()}"
    return ""


# "Yêu cầu người dùng chưa nêu lý do cụ thể" stood as the reason in an application.
NOT_GIVEN = re.compile(
    r"\bnguoi (?:dung|yeu cau) (?:chua|khong) (?:neu|cung cap|cho biet|noi)\b"
)
# The planner sometimes copies the label in front of the value.
LABEL_PREFIX = re.compile(
    r"^(?:(?:thẩm quyền|quyền hạn)(?: của)?:?|kính gửi:?|tôi (?:tên )?là:?|quyết định của"
    r"(?=\s+(?:tổng|phó|giám đốc|chủ tịch|hội đồng|ban |ủy ban|trưởng|hiệu trưởng)))\s+(?=\S)",
    re.IGNORECASE,
)
REFERENCE = re.compile(
    r"(?P<date>ngày \d{1,2}(?: tháng \d{1,2} năm |/\d{1,2}/)\d{4})"
    r"|(?P<dotted>ngày [\d.…X]+/[\d.…X]+/[\d.…X]+)"
    r"|số (?P<number>[.…]*[\d/][\w/.…-]*)"
    r"|(?P<year>năm \d{4})",
    re.IGNORECASE,
)


def blank_references(text, source):
    """Dot out dates and numbers of legal grounds that the user never gave.

    The planner knows the names of laws but invents their dates and numbers.
    """

    def replace(match):
        if supported(match[0], source):
            return match[0]
        if match["date"] or match["dotted"]:
            return "ngày …… tháng …… năm ……"
        return "số ……" if match["number"] else "năm ……"

    return re.sub(r"\s+của[\s.…;]*$", "", REFERENCE.sub(replace, text))


FIGURE = re.compile(r"(?<![\w])(\d+(?:[.,/]\d+)*)(?:\s*(m[23](?!\w)|[^\W\d_]+))?")
PAIRED_MONEY = re.compile(
    r"(?<!\w)\d+(?:[.,]\d+)?\s*(?:tỷ|tỉ|ty|ti)\s*\d+\s*(?:triệu|trieu|tr)(?!\w)",
    re.IGNORECASE,
)
UNITS = {"h": "gio", "g": "gio", "tr": "trieu", "k": "nghin", "ngan": "nghin"}


def in_letters(match, page):
    """Whether a page writes a small count in words: "cọc một tháng" for "cọc 1 tháng"."""
    unit = re.match(r"\s*([^\W\d_]+)", match.string[match.end(1) :])
    if not unit or not re.fullmatch(r"0?\d{1,2}", match[1]):
        return False
    said = f"{in_words(int(match[1]))} {unit[1]}"
    return bool(re.search(rf"(?<!\w){re.escape(said)}(?!\w)", page, re.IGNORECASE))


def unused_figures(request, page):
    """Figures of the user's request that the finished page does not show.

    A detail the planner leaves out must reach the user as a note, not disappear.
    """
    shown = digit_groups(page) | {str(item) for item in amounts(page)}
    plain = re.sub(r"\b0+(?=\d)", "", fold(page))
    # A table holds the number in a cell of its own, away from its unit.
    alone = {cell.strip().lstrip("0") for cell in page.split("\n")}
    pairs = {figure_key(match) for match in FIGURE.finditer(page)}
    # "Tổng số lao động (dự kiến): 5" shows the "5 lao động" of the request.
    for row in page.split("\n"):
        label, _, value = row.rpartition(":")
        if value.strip().isdigit():
            number = value.strip().lstrip("0")
            pairs |= {(number, word) for word in fold(label).split()}
    missed = []
    # "5 tỷ 200 triệu" is one amount; its first half alone stands nowhere.
    request = PAIRED_MONEY.sub(
        lambda match: (
            money_text(max(amounts(match[0]))) if amounts(match[0]) else match[0]
        ),
        request,
    )
    for match in FIGURE.finditer(request):
        stated = {str(item) for item in amounts(match[0])}
        groups = {group.lstrip("0") for group in re.findall(r"\d+", match[1])}
        long = len(groups) > 1 or any(len(group) > 2 for group in groups)
        # "tháng 1 tập trung …": the word before the number names it, not the one after.
        # A comma parts them: "lớp 5, 2 buổi" is no "5 2", which "... lớp 5.\n2. Nội dung" has.
        before = re.search(r"([^\W\d_]+) $", request[: match.start()])
        label = f"{fold(before[1])} {match[1].lstrip('0')}" if before else ""
        named = label and re.search(rf"\b{re.escape(label)}\b", plain)
        if (
            match[1].lstrip("0") in alone
            or named
            or stated & shown
            or figure_key(match) in pairs
            or in_letters(match, page)
        ):
            continue
        if long and groups <= shown:
            continue
        missed.append(match[0].strip(" .,/"))
    return list(dict.fromkeys(missed))[:8]


def figure_key(match):
    """A number without leading zeros and the folded word right after it."""
    unit = fold(match[2] or "")
    return match[1].strip(".,/").lstrip("0"), UNITS.get(unit, unit)


def sign_for_head(template, values):
    """Write "KT." over a deputy's post when the planner left the power out.

    Decree 30/2020 has a deputy sign for the head of the body; party bodies sign "T/M".
    """
    post = values.get("chuc_vu_ky", "")
    match = re.match(r"phó\s+(\S.*)", post, re.IGNORECASE)
    if template["frame"] not in ("hanh_chinh", "qppl"):
        return
    if not match:
        if post and values.get("quyen_han") == "KT.":
            # The head signs alone; "KT. GIÁM ĐỐC" over "GIÁM ĐỐC" is wrong.
            values["quyen_han"] = values["chuc_vu_cap_tren"] = ""
        return
    if values.get("quyen_han", "") == "":
        values["quyen_han"] = "KT."
    if values["quyen_han"] == "KT." and not values.get("chuc_vu_cap_tren"):
        head = match[1]
        values["chuc_vu_cap_tren"] = "Trưởng phòng" if head == "phòng" else head


# Bodies that decide together; only for them does one person sign "TM." (Decree 30/2020).
COLLECTIVE = re.compile(
    r"(?:ủy ban|uỷ ban|ubnd|hội|hđnd|hđqt|hđtv|chính phủ|quốc hội|ban|đoàn|công đoàn|"
    r"liên đoàn|tập thể|chi bộ|đảng)(?!\w)",
    re.IGNORECASE,
)


def sign_for_body(template, values, source):
    """Drop a "TM." the planner added for a body its head runs alone, such as a company."""
    if template["frame"] not in ("hanh_chinh", "qppl") or (
        values.get("quyen_han") != "TM."
    ):
        return
    body = (
        values.get("chuc_vu_cap_tren")
        or values.get("co_quan")
        or template.get("options", {}).get("issuer", "")
    )
    asked = re.search(r"(?<!\w)(?:TM\.|T/M|thay mặt)", source, re.IGNORECASE)
    if not COLLECTIVE.match(body.strip()) and not asked:
        values["quyen_han"] = values["chuc_vu_cap_tren"] = ""


DATE_FIGURES = re.compile(
    r"(?<![\d/])0?(\d{1,2})(?:[/.-]| tháng | thang )0?(\d{1,2})(?!\d)"
)
COUNTED = re.compile(r"(?<![\d/.,])(\d{1,3}) ([a-z]+)(?: [a-z]+)?")


def blank_head(template, values):
    """The parts of the document head left dotted, so the answer never says they are filled."""
    names = dict(
        so_van_ban="số văn bản",
        co_quan_viet_tat="chữ viết tắt cơ quan",
        dia_danh="địa danh",
        ngay_van_ban="ngày, tháng ghi trên văn bản",
    )
    used = {field["key"] for field in all_fields(template)}
    return [name for key, name in names.items() if key in used and not values.get(key)]


def written_numbers(template, values, source):
    """Figures in the prose the planner wrote that the user never gave, for a review note."""
    known = digit_groups(source) | {""} | {str(item) for item in amounts(source)}
    found = []
    for field in all_fields(template):
        if not field.get("write") or field["key"] == "noi_nhan":
            continue
        value = values.get(field["key"])
        parts = value if isinstance(value, list) else [value or ""]
        for part in parts:
            texts_in = part.values() if isinstance(part, dict) else [part]
            for text in texts_in:
                for item in text if isinstance(text, list) else [text]:
                    item = re.sub(r"(?m)^\s*(?:Điều\s+)?\d+[.)]\s", "", item)
                    joined = re.sub(r"(?<=\d)[.,](?=\d{3}(?!\d))", "", item)
                    found += re.findall(
                        r"\d+ tháng \d+ năm \d+|tháng \d+(?: năm \d+)?|năm \d{4}|\d+(?:/\d+)*\S*(?:\s+\S+)?",
                        joined,
                    )
    unknown = [
        item.strip(" .,;:()")
        for item in found
        if not {group.lstrip("0") for group in re.findall(r"\d+", item)} <= known
    ]
    return list(dict.fromkeys(unknown))[:8]


YEAR_FIRST = re.compile(r"^(\d{4})[/.-](\d{1,2})[/.-](\d{1,2})$")


def clean_date(value):
    """Normalize dd/mm/yyyy, also written year first; anything else counts as not given."""
    value = YEAR_FIRST.sub(r"\3/\2/\1", value)
    match = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", value)
    if not match:
        return ""
    day, month, year = (int(part) for part in match.groups())
    try:
        date(year, month, day)
    except ValueError:
        return ""
    return f"{day}/{month}/{year}"


HEADED = re.compile(
    r"^\s*(?:điều\s+\d+\s*[.:]?|chương\s+[\divx]+\s*[.:]?|mục\s+[\divx]+\s*[.:]|[ivx]+\s*[.)]|\d+\s*[.)]|[a-zđ]\))\s*",
    re.IGNORECASE,
)


ARTICLE_MARK = re.compile(r"^\s*điều\s+\d+\s*[.:]\s*(?=\S)", re.IGNORECASE)


def split_articles(parts):
    """The parts with each "Điều 3. …" among the paragraphs of another article as its own.

    Measured 2026-12-30: a decision had three headings with "Điều 1." to "Điều 5." below them,
    and the page read "Điều 1. … Điều 1. …", "1. Điều 2. …" and "2. . Quyết định này".
    """
    split = []
    for part in parts:
        marked = [bool(ARTICLE_MARK.match(text)) for text in part["paragraphs"]]
        whole = [ARTICLE_MARK.sub("", text) for text in part["paragraphs"]]
        if sum(marked) < 2:
            split.append({**part, "paragraphs": whole})
            continue
        first = marked.index(True)
        if first:
            split.append({**part, "paragraphs": whole[:first]})
        for text, starts in zip(whole[first:], marked[first:]):
            if starts:
                split.append({**part, "heading": "", "paragraphs": [text]})
            else:
                split[-1]["paragraphs"].append(text)
    return split


def clean_parts(value, names):
    """Sections or articles: drop numbers the model wrote, since the host numbers them."""
    if type(value) is not list or len(value) > MAX_ITEMS:
        raise TemplateError("value_type")
    parts = []
    for item in value:
        if type(item) is not dict or set(item) != {*names, "paragraphs"}:
            raise TemplateError("value_type")
        part = {
            name: HEADED.sub("", clean_text(item[name], 600).replace("\n", " ")).rstrip(
                " .:;"
            )
            for name in names
        }
        part["paragraphs"] = [open_slots(text) for text in texts(item["paragraphs"])]
        if part["heading"] or part["paragraphs"]:
            parts.append(part)
    return parts


ASKING_WORDS = frozenset(
    "tao soan viet lap lam xuat thao can muon xin giup mau cho toi minh em anh chi hay file word "
    "docx tep van ban mot cai ban don to giay bieu theo ve cua va voi co gom bang la de cac nhung "
    "nay do trong tai duoc nhe nha gium ho nhu mot moi vui long hien tai kem them ra vao ngay thang "
    "nam gio sang trua chieu toi thu hai ba tu sau bay chu nhat".split()
)


LOST_NOTE = (
    "Các chi tiết sau người dùng đã nêu nhưng biểu mẫu vừa điền không có. Điền lại toàn bộ biểu "
    "mẫu, đưa từng chi tiết vào đúng ô của nó, giữ nguyên những ô đã đúng và không thêm chi "
    "tiết nào người dùng không nêu:\n"
)


def lost_details(request, text, today, template=None):
    """What the user said that a filled form does not hold, for a second try.

    Measured 2026-12-27: "gồm 3 máy tính và 2 máy in" left both quantities open, "từ thứ tư"
    left the dates open and "xác nhận tạm trú" never named the residence.
    """
    page, asked = fold(text), fold(request)
    page_words = set(re.findall(r"[a-z]+", page))
    # Measured 2026-12-29: the price of a motorbike, "24 triệu", stayed an open line.
    sums = set(money(request).values())
    lost = [
        f"{item} đồng" if item in sums else item
        for item in missing_details(request, [text])
        if item.startswith(("ngày ", "buổi ")) or item in sums
    ]
    page_dates = {(d.day, d.month) for _, d in named_days(text, today)}
    for match in DATE_FIGURES.finditer(text.lower()):
        page_dates.add((int(match[1]), int(match[2])))
    for words, day in named_days(request, today):
        if (day.day, day.month) not in page_dates and fold(words) not in page:
            lost.append(f"{words} ({day.day}/{day.month}/{day.year})")
    for match in COUNTED.finditer(asked):
        shown = re.search(rf"(?<!\d)0*{int(match[1])}(?!\d)", page)
        if not shown and match[2] not in ("trieu", "nghin", "ngan", "ty", "gio", "nam"):
            lost.append(request[match.start() : match.end()])
    if template:
        # "Làm CV ứng tuyển" names the form, not a detail of it.
        names = " ".join([template["name"], *template.get("aliases", ())])
        page_words |= set(re.findall(r"[a-z]+", fold(names)))
    said = " ".join(unicodedata.normalize("NFC", request).split())
    for clause in re.split(r"[,;:.!?]\s+", said):
        words, phrases = re.findall(r"\w+", clause), [[]]
        for word in words:
            if word.isdigit() or fold(word) in ASKING_WORDS:
                phrases.append([])
            else:
                phrases[-1].append(fold(word))
        # A phrase counts as lost when the page misses one of its words. The whole clause is
        # named: told "dùng thành" and "MISA sđt", CORE wrote just that into a CV it had filled
        # in well (measured 2026-12-29).
        if any(len(p) >= 2 and not set(p) <= page_words for p in phrases):
            while words and fold(words[0]) in ASKING_WORDS:
                clause = clause[clause.index(words[0]) + len(words[0]) :].lstrip()
                words = words[1:]
            lost.append(clause.rstrip(" .,;:!?"))
    return list(dict.fromkeys(lost))


def spoken_day(request, today):
    """The one day a user names without an hour: "tối thứ sáu, ngày 1/1/2027"."""
    days = named_days(request, today)
    if not days and not times(request):
        stated = stated_dates(folded_line(request), today)
        # "ngày 28/12" went with the hour and the year the planner made up for it.
        if len(stated) != 1:
            return ""
        day = stated[0]
        return f"ngày {day.day:02} tháng {day.month:02} năm {day.year}"
    if len(days) != 1:
        return ""
    ((words, day),) = days
    part = re.search(rf"(sáng|trưa|chiều|tối|đêm) {re.escape(words)}", request.lower())
    said = f"{part[1]} {words}" if part else words
    return f"{said}, ngày {day.day}/{day.month}/{day.year}"


def over_limits(template, values):
    """The warnings for values above a legal ceiling; a monthly rate counts for a year."""
    found = []
    for limit in template.get("limits", ()):
        value = values.get(limit["field"], "")
        match = re.search(r"\d+(?:[.,]\d+)?", value)
        if not match:
            continue
        number = float(match[0].replace(",", "."))
        if "%" in value and "tháng" in value.lower():
            number *= 12
        if number > limit["max"]:
            found.append(limit["text"])
    return found


def fill_shares(rows, index, columns, of):
    """Work out the share of each row in a total, when every amount is known and no share is."""
    at = [column["key"] for column in columns].index(of)
    for row in rows:
        # "góp 300 triệu" stands under what is given; its worth is the same amount.
        money_cells = [i for i, cell in enumerate(row) if amounts(cell)]
        if (
            not row[at]
            and len(money_cells) == 1
            and len(amounts(row[money_cells[0]])) == 1
        ):
            worth = max(amounts(row[money_cells[0]]))
            row[at] = f"{worth:,}".replace(",", ".")
            row[money_cells[0]] = "Tiền"
    sums = [max(amounts(row[at]), default=0) for row in rows]
    if len(rows) < 2 or not all(sums) or any(row[index] for row in rows):
        return
    for row, amount in zip(rows, sums):
        share = f"{100 * amount / sum(sums):.2f}".rstrip("0").rstrip(".")
        row[index] = share.replace(".", ",") + "%"


def priced(field, known, cells, source, alone):
    """Work out one row of a price table: the host multiplies, the planner never does.

    A quantity or unit price the planner left out of a one-row table is read from the request
    ("20 bộ", "1,2 triệu một bộ").
    """
    at = {column["key"]: index for index, column in enumerate(field["columns"])}
    known, cells = list(known), list(cells)
    name = next((at[key] for key in ("ten", "noi_dung", "hang") if key in at), None)
    if "sl" in at and name is not None and not known[at["sl"]] and known[name]:
        # "3 máy tính và 2 máy in": the count stands before the name of the row.
        item = r"\s+".join(map(re.escape, known[name].lower().split()))
        counts = set(
            re.findall(
                rf"(?<![\w.,/])(\d{{1,6}})\s+(?:(?:cái|chiếc|bộ|con|quyển|tờ)\s+)?{item}(?!\w)",
                source.lower(),
            )
        )
        if len(counts) == 1:
            known[at["sl"]] = cells[at["sl"]] = counts.pop()
    if not {"dv", "sl", "gia", "tien"} <= set(at):
        return known, cells
    unit = re.escape(known[at["dv"]].lower())
    if alone and unit:
        counts = set(re.findall(rf"(?<![\w.,])(\d+)\s+{unit}(?!\w)", source.lower()))
        if not known[at["sl"]] and len(counts) == 1:
            known[at["sl"]] = cells[at["sl"]] = counts.pop()
        each = re.search(
            rf"(\d[\d.,]*(?:\s*[^\W\d]+){{0,2}}?)\s*(?:/|một|mỗi|1)\s*{unit}(?!\w)",
            source.lower(),
        )
        if not known[at["gia"]] and each:
            known[at["gia"]] = cells[at["gia"]] = each[1]
    price = amounts(known[at["gia"]])
    if price:
        known[at["gia"]] = cells[at["gia"]] = figures(max(price))
    count = re.fullmatch(r"0*(\d{1,9})", known[at["sl"]])
    if price and count:
        known[at["tien"]] = cells[at["tien"]] = figures(max(price) * int(count[1]))
    return known, cells


def total_of(template, values):
    """The sum of a fully priced table, or None."""
    for field in template["fields"]:
        keys = [column["key"] for column in field.get("columns", ())]
        rows = values.get(field["key"])
        if "gia" in keys and "tien" in keys and rows:
            sums = [amounts(row[keys.index("tien")]) for row in rows]
            return sum(max(item) for item in sums) if all(sums) else None
    return None


def figures(number):
    """A whole number with a dot between groups of three digits."""
    return f"{number:,}".replace(",", ".")


def was_stated(rule, source):
    """Whether the wording a field or column asks for stands in the request."""
    return not rule or bool(re.search(rule, source, re.IGNORECASE))


ADDRESS_TAIL = re.compile(
    r",\s*(?:phường|xã|đặc khu|thị trấn|quận|huyện|thị xã|thành phố|tp\.?|tỉnh)\s.*$",
    re.IGNORECASE | re.DOTALL,
)
LEVEL = re.compile(r"^(?:thành phố|tp\.?|tỉnh)\s+(?=\S)", re.IGNORECASE)
BARE_PLACE = re.compile(
    r"^(?:thành phố|tp\.?|tỉnh|phường|xã)\s+\S+(?:\s\S+){0,3}$", re.IGNORECASE
)


HAMLET = re.compile(
    r"^(.+?),\s*((?:phường|xã|đặc khu|thị trấn)\s.+)$", re.IGNORECASE | re.DOTALL
)


def arrange_places(raw):
    """Put each part of a three-line address on its own line.

    "xóm 5, xã Nghi Lộc" fills the street line too, and the address for tax notices is only
    wanted where it differs from the head office.
    """
    raw = dict(raw)
    for key in [key for key in raw if key.endswith("_xa")]:
        street, found = key[:-2] + "nha", HAMLET.match(str(raw[key]))
        if found and not raw.get(street):
            raw[street], raw[key] = found[1], found[2]
    parts = ("nha", "xa", "tinh")
    if all(
        raw.get(f"thue_{part}") in ("", raw.get(f"tru_so_{part}")) for part in parts
    ):
        raw |= {f"thue_{part}": "" for part in parts if f"thue_{part}" in raw}
    return raw


def own_place(key, value, source):
    """A part of an address without what the planner added around the user's words."""
    if key.endswith("_nha"):
        value = ADDRESS_TAIL.sub("", value)
        if value.isdigit():
            # "14" of "14 Lê Thanh Nghị, phường …": the street follows the number.
            street = (
                rf"((?:(?:ngõ|ngách|hẻm|đường|phố)\s|[{CAPITALS}])[^,;.\n]{{1,60}}),"
            )
            found = re.findall(rf"(?<![\w/]){value}\s+{street}", source)
            if len(set(found)) == 1:
                return f"{value} {found[0]}"
        return value
    if key.endswith("_tinh") and not supported(value, source):
        return LEVEL.sub("", value)
    return value


def clean_grid(field, value, source):
    """Grid rows as lists of cells in column order, and whether a cell was not the user's.

    Empty rows are dropped. Unless the planner may write the table, a cell the user's words do
    not hold is emptied like any other fact.
    """
    if type(value) is not list or len(value) > MAX_ITEMS:
        raise TemplateError("value_type")
    rows, unknown = [], False
    for row in value:
        if type(row) is not dict or set(row) != {c["key"] for c in asked(field)}:
            raise TemplateError("value_type")
        cells = [
            clean_text(row[column["key"]], 600)
            if not column.get("blank") and was_stated(column.get("stated"), source)
            else ""
            for column in field["columns"]
        ]
        marks = [index for index, c in enumerate(field["columns"]) if c.get("mark")]
        marked = [index for index in marks if cells[index]]
        for index in marks:
            cells[index] = ""
        if not field.get("write"):
            known = [
                cell
                if supported(cell, source) or amounts(cell) & amounts(source)
                else ""
                for cell in cells
            ]
            known, cells = priced(field, known, cells, source, len(value) == 1)
            unknown = unknown or known != cells
            cells = known
        if any(cells):
            for index in marked:
                cells[index] = "X"
            rows.append(cells)
    for index, column in enumerate(field["columns"]):
        if "share" in column:
            fill_shares(rows, index, field["columns"], column["share"])
        if column.get("mark"):
            # The only row is the marked one; two marks would contradict each other.
            alone = len(rows) == 1 or sum(bool(row[index]) for row in rows) > 1
            for row in rows if alone else ():
                row[index] = "X" if len(rows) == 1 else ""
    return rows, unknown
