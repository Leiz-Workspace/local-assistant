"""Lay out one filled document template: head, body lines, numbered articles and signatures.

The measures of the ``hanh_chinh`` frame follow Phụ lục I of Nghị định 30/2020/NĐ-CP; the other
frames state their own source beside the numbers (ADR-232).
"""

import re

from src.application.services.document_templates import (
    DOTS,
    HALF_DOTS,
    LONG_DOTS,
    MOTTO,
    SHORT_DOTS,
    TemplateError,
    all_fields,
    parse_line,
    with_fixed,
)
from src.application.services.vietnamese_money import in_words

INLINE = re.compile(
    r"\{([a-z][a-z0-9_]*)(:upper|:long|:short|:caps|:words|:boxes)?\}|(\*\*)|(\*)"
)
# top, bottom, left, right in millimetres; within 20-25, 20-25, 30-35 and 15-20.
MARGINS = {
    "hanh_chinh": [20, 20, 30, 20],
    # Phụ lục I of Nghị định 187/2025/NĐ-CP: 15-20 on three sides, 30-35 on the left.
    "qppl": [20, 20, 30, 20],
    # Hướng dẫn 05-HD/VPTW of 27/5/2026: 15 on the right.
    "dang": [20, 20, 30, 15],
    "don": [20, 20, 30, 20],
    "tron": [20, 20, 30, 20],
}
PAGE_NUMBERS = {
    "hanh_chinh": "top_center",
    "qppl": "top_center",
    "dang": "top_center_large",
}
HEAD_WIDTHS = [62, 100]
SIGN_WIDTHS = [75, 85]
PARTY_POWERS = {"TM.": "T/M", "KT.": "K/T", "TL.": "T/L"}
TEXT_SIZE = 14
FIRST_LINE_MM = 10
ROMAN = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X") + tuple(
    "X" + tail for tail in ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X")
)


def run(text, bold=False, italic=False, underline=False):
    """One run of text."""
    return dict(text=text, bold=bold, italic=italic, underline=underline)


def line(runs, **shape):
    """One paragraph; ``runs`` may be a plain string."""
    if type(runs) is str:
        runs = [run(runs)]
    return dict(type="text", runs=runs, **shape)


def cell(text, size, *, bold=False, italic=False, align="center", **shape):
    """One line of a head or signature cell."""
    return line([run(text, bold, italic)], size=size, align=align, **shape)


def date_text(value, year):
    """The date as official documents write it: days below 10 and months 1-2 take a zero."""
    if not value:
        return f"ngày {SHORT_DOTS} tháng {SHORT_DOTS} năm {year}"
    day, month, year = (int(part) for part in value.split("/"))
    return f"ngày {day:02d} tháng {month if month > 2 else f'0{month}'} năm {year}"


def date_words(value):
    """A date read out in words, as the birth form asks; empty when no date is given."""
    if not value:
        return ""
    day, month, year = (int(part) for part in value.split("/"))
    named = "tư" if month == 4 else in_words(month)
    return f"ngày {in_words(day)} tháng {named} năm {in_words(year)}"


def bare_name(name):
    """A name as it stands under a signature, without "anh", "chị", "ông" or "bà"."""
    return re.sub(r"^(?:anh|chị|ông|bà)\s+(?=\S)", "", name or "", flags=re.IGNORECASE)


class Page:
    """Compose the blocks of one filled template."""

    def __init__(self, template, values, year):
        """Keep the template, its checked values and the year of an undated document."""
        self.template, self.values = template, values
        self.year = (values.get("ngay_van_ban") or f"//{year}").rsplit("/", 1)[1]
        self.kinds = {field["key"]: field for field in all_fields(template)}
        self.blocks = []
        self.signed = False
        # How many articles the document has, once they are written.
        self.articles = 0
        # The table that consecutive "row" lines are filling.
        self.table = None
        self.date_line = template.get("options", {}).get("date_line")

    # -- text ------------------------------------------------------------------------------

    def value(self, key, dots=DOTS):
        """A field as inline text, or dots when it is not given."""
        value = self.values.get(key, "")
        if self.kinds.get(key, {}).get("kind") == "date":
            return (
                value and "/".join(part.zfill(2) for part in value.split("/")) or dots
            )
        if type(value) is list:
            value = "; ".join(item for item in value if type(item) is str)
        if not value and key in ("so_van_ban", "co_quan_viet_tat"):
            return SHORT_DOTS
        return value or dots

    def boxes(self, key):
        """Every option of a choice behind its box, the chosen one ticked."""
        chosen = self.values.get(key)
        return "          ".join(
            ("☒ " if option == chosen else "☐ ") + option
            for option in self.kinds[key]["options"]
        )

    def runs(self, text, bold=False, italic=False):
        """Turn inline markup and fields into runs; a value is never read as markup."""
        result, position = [], 0
        strong, slanted = bold, italic

        def add(value):
            if value:
                result.append(run(value, strong, slanted))

        for match in INLINE.finditer(text):
            add(text[position : match.start()])
            position = match.end()
            if match[1]:
                short = match[2] in (":short", ":caps")
                value = self.value(match[1], HALF_DOTS if short else DOTS)
                if match[2] == ":long":
                    value = date_text(self.values.get(match[1]), self.year)
                elif match[2] == ":words":
                    value = date_words(self.values.get(match[1])) or DOTS
                elif match[2] == ":boxes":
                    value = self.boxes(match[1])
                add(value.upper() if match[2] in (":upper", ":caps") else value)
            elif match[3]:
                strong = not strong
            else:
                slanted = not slanted
        add(text[position:])
        return result or [run("")]

    def paragraph(self, runs, **shape):
        """One body paragraph: justified, first line indented, 6 pt apart."""
        base = dict(
            size=TEXT_SIZE,
            align="justify",
            first_line_mm=FIRST_LINE_MM,
            before_pt=0,
            after_pt=6,
            spacing=1.1,
        )
        shape = {**base, **shape}
        if self.template["frame"] == "dang" and shape["size"] >= 12:
            # Guidance 05-HD/VPTW: a fixed line height of 18 to 22 points.
            shape["exact_pt"] = 18
        block = line(runs, **shape)
        if block["align"] == "justify" and any(
            SHORT_DOTS in item["text"] for item in block["runs"]
        ):
            # A dotted blank cannot break, so justifying would tear the words apart.
            block["align"] = "left"
        self.blocks.append(block)

    # -- head ------------------------------------------------------------------------------

    def motto(self):
        """The national name and motto, with a rule as long as the motto."""
        return [
            cell(MOTTO[0], 13, bold=True),
            cell(MOTTO[1], 14, bold=True, rule=1),
        ]

    def place_date(self):
        """The place and date line."""
        place = self.values.get("dia_danh") or DOTS[:6]
        made = "Làm tại: " if self.date_line == "made_at" else ""
        return f"{made}{place}, {date_text(self.values.get('ngay_van_ban'), self.year)}"

    def symbol(self):
        """The number and symbol line of the document."""
        pattern = self.template.get("symbol", "{so}/{vt}")
        values = dict(
            so=(self.values.get("so_van_ban") or SHORT_DOTS).zfill(2),
            vt=self.values.get("co_quan_viet_tat") or SHORT_DOTS,
            nam=self.year,
        )
        text = re.sub(r"\{(so|vt|nam)\}", lambda match: values[match[1]], pattern)
        # A law names its kind in the number line ("Luật số: …"); the others just say "Số".
        if ":" in pattern:
            return text
        return f"Số {text}" if self.template["frame"] == "dang" else f"Số: {text}"

    def head(self):
        """The head of the document for its frame."""
        frame = self.template["frame"]
        if frame == "tron":
            return
        if frame == "don":
            self.blocks.extend(self.motto())
            if self.date_line in ("head", "head_right"):
                shape = dict(italic=True, before_pt=6)
                if self.date_line == "head_right":
                    shape["align"] = "right"
                self.blocks.append(cell(self.place_date(), 14, **shape))
            return
        options = self.template.get("options", {})
        parent = self.values.get("co_quan_chu_quan", "")
        body = (self.values.get("co_quan") or options.get("issuer") or DOTS).upper()
        size = 14 if frame == "dang" else 13
        left = [cell(parent.upper(), size)] if parent else []
        dated = [] if options.get("undated") else [self.place_date()]
        if frame == "dang":
            left += [cell(body, 14, bold=True), cell("*", 14)]
            under = [cell(self.symbol(), 14)]
            right = [cell("ĐẢNG CỘNG SẢN VIỆT NAM", 15, bold=True, rule=1)]
        else:
            left.append(cell(body, 13, bold=True, rule=0.4))
            under = [cell(self.symbol(), 13, before_pt=6)]
            right = self.motto()
        gap = 0 if frame == "dang" else 6
        beside = [cell(text, 14, italic=True, before_pt=gap) for text in dated]
        if "under_symbol" in options:
            text = self.runs(options["under_symbol"], italic=frame == "dang")
            size = 12 if frame == "dang" else 13
            under.append(line(text, size=size, align="center", before_pt=6))
        # The number and the date share a row, so a long issuer name never splits them.
        rows = [[left, right], [under, beside or [cell("", 13)]]]
        self.blocks.append(dict(type="columns", widths=HEAD_WIDTHS, rows=rows))

    # -- body ------------------------------------------------------------------------------

    def body(self):
        """Compose every body line in order."""
        for raw in self.template.get("body", ()):
            condition, kind, text = parse_line(raw)
            if condition and bool(self.values.get(condition[0])) is not condition[1]:
                continue
            if self.table and kind != "row":
                self.table = None
                self.paragraph("", size=6, after_pt=0, first_line_mm=0)
            getattr(self, "add_" + kind)(text)

    def add_title(self, text):
        """The name of the document kind, in bold capitals."""
        body = self.template.get("body", ())
        named = any(parse_line(raw)[1] == "subtitle" for raw in body)
        after = 0 if named else 8
        shape = dict(align="center", first_line_mm=0, before_pt=14, after_pt=after)
        if self.template["frame"] == "dang":
            shape["size"] = 15
        self.paragraph(self.runs(text, bold=True), spacing=1, keep_next=True, **shape)

    def add_subtitle(self, text):
        """The abstract under the document kind, with its rule in official documents."""
        official = self.template["frame"] in ("hanh_chinh", "qppl")
        shape = dict(align="center", first_line_mm=0, after_pt=2, spacing=1)
        rule = 0.4 if official else 0
        self.paragraph(self.runs(text, bold=True), rule=rule, **shape)
        if self.template["frame"] == "dang":
            shape["after_pt"] = 6
            return self.paragraph("-----", **shape)
        self.paragraph("", size=6, first_line_mm=0, spacing=1, after_pt=4)

    def hold(self):
        """Keep the line above on the page of what follows it."""
        for block in self.blocks[-1:]:
            if block["type"] == "text":
                block["keep_next"] = True

    def add_center(self, text):
        """A centred line; one that is all bold is a heading and stays with what it heads."""
        shape = dict(align="center", first_line_mm=0)
        self.paragraph(self.runs(text), keep_next=text.startswith("**"), **shape)

    def add_right(self, text):
        """A right-aligned line."""
        self.paragraph(self.runs(text), align="right", first_line_mm=0)

    def add_p(self, text):
        """A body paragraph."""
        self.paragraph(self.runs(text))

    def add_line(self, text):
        """A line of a form without a first-line indent."""
        if re.match(r"\{\w+:boxes\}$", text):
            self.hold()
        self.paragraph(self.runs(text), first_line_mm=0, align="left")

    def add_item(self, text):
        """A dashed item."""
        self.paragraph(self.runs("- " + text))

    def add_heading(self, text):
        """A bold heading of the body."""
        self.paragraph(self.runs(text, bold=True), keep_next=True, before_pt=4)

    def add_many(self, key):
        """Every paragraph of a text field; two dotted lines when it is empty."""
        self.hold()
        for item in self.values.get(key) or [LONG_DOTS, LONG_DOTS]:
            for part in item.split("\n"):
                if part.strip():
                    self.paragraph(part.strip())

    def add_to(self, key):
        """The addressees: one beside "Kính gửi:", several as a dashed list under it."""
        items = [
            part.strip(" -–•;.,")
            for item in self.values.get(key) or [DOTS]
            for part in item.split("\n")
            if part.strip(" -–•;.,")
        ]
        party = self.template["frame"] == "dang"
        label = "Kính gửi:"
        if party and self.template["id"].startswith("to-trinh"):
            label = "Kính trình:"
        if party or len(items) == 1:
            shape = dict(align="center", first_line_mm=0, before_pt=6, after_pt=8)
            text = run(" " + "; ".join(items) + ("." if len(items) > 1 else ""))
            return self.paragraph([run(label, italic=party), text], **shape)
        shape = dict(align="left", first_line_mm=0, after_pt=2)
        self.paragraph("Kính gửi:", left_mm=30, before_pt=6, **shape)
        for index, item in enumerate(items, 1):
            end = "." if index == len(items) else ";"
            self.paragraph(f"- {item}{end}", left_mm=51, **shape)
        self.paragraph("", size=6, after_pt=2, first_line_mm=0)

    def add_rule(self, _):
        """A line across the whole text area."""
        self.paragraph("", size=6, rule=1, first_line_mm=0, after_pt=0)

    def add_dashes(self, key):
        """Every entry of a text field as a dashed item."""
        items = [
            part.strip(" -–•;.,")
            for item in self.values.get(key) or [DOTS]
            for part in item.split("\n")
            if part.strip(" -–•;.,")
        ]
        self.hold()
        for index, item in enumerate(items, 1):
            self.paragraph(f"- {item}" + ("." if index == len(items) else ";"))

    def add_clauses(self, key):
        """The articles after the fixed Điều 1, one paragraph each."""
        for index, item in enumerate(self.values.get(key) or [LONG_DOTS], 2):
            label = run(f"Điều {index}. ", bold=True)
            # A hard line break inside a justified paragraph would stretch the first line.
            first, *rest = [part for part in item.split("\n") if part.strip()]
            self.paragraph([label, run(ARTICLE.sub("", first))])
            for part in rest:
                self.paragraph([run(part.strip())])

    def add_grounds(self, key):
        """The legal grounds in italics, each closed by a semicolon and the last by a stop."""
        items = [
            part.strip().rstrip(" ;.,")
            for item in self.values.get(key) or [f"Căn cứ {DOTS}"]
            for part in item.split("\n")
            if part.strip()
        ]
        if self.template["frame"] == "qppl":
            # The template itself ends the grounds with "… ban hành Nghị định …".
            items = [
                item
                for item in items
                if re.match(r"(?:căn cứ|theo|xét|sau khi)(?!\w)", item, re.IGNORECASE)
            ]
        for index, item in enumerate(items, 1):
            # In a normative document a sentence follows the grounds, so all take a semicolon.
            last = index == len(items) and self.template["frame"] != "qppl"
            party = self.template["frame"] == "dang"
            text = ("- " if party else "") + item + ("." if last else ";")
            self.paragraph([run(text, italic=not party)])

    def add_sections(self, key):
        """Sections numbered I, II, III with their paragraphs."""
        parts = self.values.get(key)
        if not parts:
            return self.add_many("")
        plain = len(parts) == 1 and not parts[0]["heading"]
        for index, part in enumerate(parts):
            if part["heading"]:
                number = ROMAN[index] if index < len(ROMAN) else str(index + 1)
                self.add_heading_text(f"{number}. {part['heading'].upper()}")
            elif not plain and index:
                self.paragraph("", size=6, after_pt=0)
            for item in part["paragraphs"]:
                self.paragraph(item)

    def add_heading_text(self, text):
        """A heading made of plain text."""
        self.paragraph([run(text, bold=True)], keep_next=True, before_pt=4)

    def pointed(self, text):
        """A clause without a pointer to an article that this document does not have."""

        def put(match):
            return match[0] if int(match["number"]) <= self.articles else ""

        return POINTED.sub(put, text) if self.articles else text

    def add_articles(self, key):
        """Articles numbered Điều 1, Điều 2 and, inside one, clauses numbered 1, 2, 3."""
        parts = with_fixed(self.kinds.get(key, {}), self.values.get(key))
        self.articles = len(parts or ())
        for index, part in enumerate(parts or [{}] * 2, 1):
            heading, paragraphs = part.get("heading", ""), part.get("paragraphs", [])
            label = run(f"Điều {index}. ", bold=True)
            if heading:
                shape = dict(keep_next=bool(paragraphs))
                self.paragraph([label, run(heading, bold=bool(paragraphs))], **shape)
            else:
                first, paragraphs = (paragraphs or [LONG_DOTS])[0], paragraphs[1:]
                self.paragraph([label, run(first)])
            self.clauses(paragraphs, numbered=heading and len(paragraphs) > 1)

    def clauses(self, paragraphs, numbered):
        """The clauses of one article; the lines after the first are its points a), b)."""
        for number, item in enumerate(paragraphs, 1):
            first, *points = [part.strip() for part in item.split("\n") if part.strip()]
            first = self.pointed(CLAUSE.sub("", first))
            self.paragraph(f"{number}. {first}" if numbered else first)
            for point in points:
                self.paragraph(self.pointed(point))

    def add_chapters(self, key):
        """Articles numbered through the document, under chapters numbered I, II, III."""
        chapter = 0
        parts = with_fixed(self.kinds.get(key, {}), self.values.get(key))
        self.articles = len(parts or ())
        for index, part in enumerate(parts or [{}] * 3, 1):
            if part.get("chapter"):
                shape = dict(align="center", first_line_mm=0, keep_next=True, spacing=1)
                label = ROMAN[chapter] if chapter < len(ROMAN) else str(chapter + 1)
                self.paragraph(
                    [run(f"Chương {label}", True)], before_pt=8, after_pt=0, **shape
                )
                self.paragraph([run(part["chapter"].upper(), True)], **shape)
                chapter += 1
            heading = part.get("heading") or (DOTS if not part else "")
            paragraphs = part.get("paragraphs") or ([LONG_DOTS] if not part else [])
            if not heading:
                heading, paragraphs = paragraphs[0], paragraphs[1:]
            text = [run(f"Điều {index}. {heading}", bold=True)]
            self.paragraph(text, keep_next=True)
            self.clauses(paragraphs, numbered=len(paragraphs) > 1)

    def add_grid(self, key):
        """A bordered table with its header row; three empty rows when nothing is given."""
        self.hold()
        field = self.kinds[key]
        columns = field["columns"]
        rows = [list(row) for row in self.values.get(key) or [[""] * len(columns)] * 3]
        header = [column["label"] for column in columns]
        widths = [column["width"] for column in columns]
        if field.get("numbered"):
            # "numbered" may name the counting column as the official form does.
            count = field["numbered"]
            header = [count if type(count) is str else "STT", *header]
            widths = [12, *widths]
            rows = [[str(number), *row] for number, row in enumerate(rows, 1)]
        scale = 160 / sum(widths)
        self.blocks.append(
            dict(
                type="grid",
                widths=[round(width * scale, 1) for width in widths],
                rows=[header, *rows],
                header=True,
                # Ten columns only fit the page in smaller type.
                size=12 if len(header) < 9 else 10,
            )
        )
        self.paragraph("", size=6, after_pt=0, first_line_mm=0)

    def add_row(self, text):
        """One row of a fixed table; the first row of a run of them is its header."""
        cells = [
            INLINE.sub(lambda match: self.value(match[1], ""), part.strip())
            for part in text.split(" | ")
        ]
        if self.table:
            return self.table["rows"].append(cells)
        widths = [44, 58, 58] if len(cells) == 3 else [160 / len(cells)] * len(cells)
        self.table = dict(type="grid", widths=widths, rows=[cells], header=True)
        self.table["size"] = 12
        self.blocks.append(self.table)

    def add_page_break(self, _):
        """Start a new page."""
        self.blocks.append(dict(type="page_break"))

    # -- signatures ------------------------------------------------------------------------

    def add_sign(self, _=""):
        """The signature block of the frame."""
        self.signed = True
        if self.template.get("sign"):
            self.sign_parties()
            # Some forms go on under the signature.
            return self.paragraph("", size=6, after_pt=2, first_line_mm=0)
        if self.template["frame"] not in ("hanh_chinh", "qppl", "dang"):
            return
        party = self.template["frame"] == "dang"
        if not party:
            self.close_text()
        left = self.receivers(party)
        if self.template.get("options", {}).get("no_receivers"):
            left = [cell("", 13)]
        self.sign_block([[left, self.signer(party)]], SIGN_WIDTHS)

    def close_text(self):
        """End the text with "./." as the sample layouts do."""
        last = self.blocks[-1] if self.blocks else {}
        if last.get("type") != "text" or not last["runs"][-1]["text"].strip(" …"):
            return
        final = last["runs"][-1]
        final["text"] = final["text"].rstrip(" .;/") + "./."

    def receivers(self, party):
        """The list of receivers: the fixed first one, the given ones, then the archive."""
        first = self.template.get("options", {}).get("first_receiver", "")
        articles = max(
            (
                len(self.values.get(key) or [])
                for key, field in self.kinds.items()
                if field.get("kind") in ("articles", "chapters")
            ),
            default=0,
        )
        first = first.replace("{n}", str(articles) if articles else SHORT_DOTS)
        items = [
            re.sub(r"^[-–•\s]+", "", item).rstrip(" ;.,")
            for value in self.values.get("noi_nhan") or []
            for item in value.split("\n")
        ]
        # The host writes "Như trên", "Như Điều n" itself: the planner cannot count articles.
        given = [
            item
            for item in items
            if item and not item.lower().startswith(("lưu", "như "))
        ]
        kept = [item for item in items if item.lower().startswith("lưu")]
        if first == "Như trên":
            # The bodies addressed at the top are already covered by "Như trên".
            top = " ".join(self.values.get("kinh_gui") or []).lower()
            given = [item for item in given if item.lower() not in top]
        if first:
            given.insert(0, first)
        archive = "Lưu: VT"
        if party:
            kept = []
            branch = "chi bộ" in self.values.get("co_quan", "").lower()
            archive = "Lưu Chi bộ" if branch else "Lưu Văn phòng"
        receivers = (given or [DOTS]) + (kept[:1] or [archive])
        left = [
            line([run("Nơi nhận:", True, True)], size=12, align="left")
            if not party
            else line([run("Nơi nhận:", underline=True)], size=14, align="left")
        ]
        for index, item in enumerate(receivers):
            end = "." if index == len(receivers) - 1 else ";"
            shape = dict(size=12 if party else 11, align="left")
            left.append(line(f"- {item}{end}", **shape))
        return left

    def signer(self, party):
        """The power, post and name of the person who signs."""
        right = []
        # Decree 187/2025 sets 13 for the post in normative documents, the others allow 14.
        size = 13 if self.template["frame"] == "qppl" else 14
        power = self.values.get("quyen_han", "")
        above = self.values.get("chuc_vu_cap_tren", "")
        post = self.values.get("chuc_vu_ky", "")
        body = re.match(
            r"(chi bộ|đảng ủy|đảng uỷ|ban chấp hành)(?!\w)",
            self.values.get("co_quan", ""),
            re.IGNORECASE,
        )
        if party and body and not power:
            # A party body decides as a collective, so its secretary signs for it.
            power, above = "TM.", body[1]
        if power == "TM." and not above:
            above = self.values.get("co_quan", "")
        if party:
            power = PARTY_POWERS.get(power, power)
        if power and above:
            right.append(cell(f"{power} {above}".upper(), size, bold=True))
        # A party body signs "T/M" and the post under it in regular capitals.
        right.append(
            cell((post or DOTS).upper(), size, bold=not (party and bool(power)))
        )
        name = bare_name(self.values.get("nguoi_ky")) or DOTS
        right.append(cell(name, 14, bold=True, before_pt=62))
        return right

    def sign_parties(self):
        """The signature cells; a party marked ``each`` signs once for every row of a table."""
        party, *others = self.template["sign"]
        rows = self.values.get(party.get("each")) or []
        column = next(
            (
                place
                for field in all_fields(self.template)
                if field["key"] == party.get("each")
                for place, c in enumerate(field["columns"])
                if c["key"] == "ten"
            ),
            0,
        )
        names = [row[column] for row in rows if row[column]]
        if others or len(names) < 2:
            return self.sign_cells(self.template["sign"])
        wide = 2 if len(names) in (2, 4) else 3
        for start in range(0, len(names), wide):
            signers = names[start : start + wide]
            signers += [None] * (2 - len(signers))
            self.sign_cells(
                [
                    dict(title="THÀNH VIÊN", signer=name)
                    if name
                    else dict(title="", note="", signer=" ")
                    for name in signers
                ]
            )
        return None

    def sign_cells(self, parties):
        """Up to four signature cells side by side, each with its title and note."""
        dots = DOTS[:9] if len(parties) > 2 else DOTS[:24]
        size = 11 if len(parties) == 4 else 13
        cells, names = [], []
        for index, party in enumerate(parties):
            lines = []
            title = "".join(item["text"] for item in self.runs(party["title"]))
            dated = self.template["frame"] == "don" and not self.template.get(
                "options", {}
            ).get("undated")
            if (
                dated
                and self.date_line not in ("head", "head_right")
                and len(parties) < 3
            ):
                last = index == len(parties) - 1
                lines.append(cell(self.place_date() if last else "", 13, italic=True))
            lines.append(cell(title, size, bold=True))
            note = party.get("note", "(Ký, ghi rõ họ tên)")
            lines.append(cell(note, min(size, 12), italic=True))
            cells.append([dict(item, keep_next=True) for item in lines])
            parts = [self.values.get(key, "") for key in party.get("name", "").split()]
            name = bare_name(" ".join(parts).strip()) if all(parts) else ""
            name = party.get("signer") or name
            under = [cell(name or dots, size, bold=bool(name), before_pt=60)]
            under += [cell(text, 9, align="left") for text in party.get("below", ())]
            names.append(under)
        # The names have a row of their own, so a long title never pushes one name down.
        rows = [cells, names]
        widths = {2: [70, 90], 3: [round(160 / 3, 1)] * 3, 4: [37, 43, 43, 37]}
        if len(cells) == 1:
            # Every line of a row must hold on to the next one, or the name slips to a new page.
            blanks = [cell("", 13, keep_next=True), cell("", 13)]
            rows = [[[blank], *row] for blank, row in zip(blanks, rows)]
            # The right cell also holds the place and date, which need 90 mm on one line.
            widths = [50, 110] if self.date_line == "made_at" else widths[2]
            return self.sign_block(rows, widths)
        if len(cells) == 4:
            # Each of the four signs on a day of their own, so the dates stay dotted.
            blank = cell("…, ngày … tháng … năm …", 9, italic=True, keep_next=True)
            rows.insert(0, [[blank]] * 4)
        self.sign_block(rows, widths[len(cells)])
        if self.template["frame"] in ("hanh_chinh", "dang"):
            self.blocks.extend(self.receivers(self.template["frame"] == "dang"))

    def sign_block(self, rows, widths):
        """Place a signature block a little below the text and keep it with it."""
        self.hold()
        self.paragraph("", size=6, after_pt=2, first_line_mm=0, keep_next=True)
        self.blocks.append(dict(type="columns", widths=widths, rows=rows))

    def layout(self):
        """The finished page layout."""
        self.head()
        self.body()
        if not self.signed:
            self.add_sign()
        last = self.blocks[-1]
        if last["type"] == "text" and not any(run["text"] for run in last["runs"]):
            # The gap under a signature is only for a form that goes on; at the end of the
            # file it could open a blank page.
            self.blocks.pop()
        frame = self.template["frame"]
        return dict(
            title=self.values["title"],
            margins_mm=MARGINS[frame],
            page_numbers=PAGE_NUMBERS.get(frame, "none"),
            blocks=self.blocks,
        )


ARTICLE = re.compile(r"^\s*(?:điều\s+\d+\s*[.:]?)\s*", re.IGNORECASE)
# "theo quy định tại Điều 10" in a contract of six articles (measured 2026-12-29).
POINTED = re.compile(
    r"\s*(?:(?:theo|như|nêu|quy định)\s+){0,3}(?:tại\s+)?(?:(?:điểm \w|khoản \d+)\s+){0,2}"
    r"(?<!\w)Điều (?P<number>\d+)(?!\d)(?!\s*(?:,?\s*(?:của\s+)?(?:Bộ luật|Luật|Nghị|Thông|Hiến|Pháp|Quy)))"
)

CLAUSE = re.compile(r"^\s*(?:\d+\s*[.)]|[-–•])\s*")


def layout_text(layout):
    """All the text of a layout, one line per paragraph or table cell."""
    found = []

    def visit(block):
        if block["type"] == "text":
            found.append("".join(item["text"] for item in block["runs"]))
        elif block["type"] == "columns":
            for item in (
                item for row in block["rows"] for part in row for item in part
            ):
                visit(item)
        elif block["type"] == "grid":
            found.extend(str(item) for row in block["rows"] for item in row)

    for block in layout["blocks"]:
        visit(block)
    return "\n".join(found)


def layout_headings(layout):
    """The headings of a layout, in their order."""
    return [
        "".join(run["text"] for run in block["runs"])
        for block in layout["blocks"]
        if block["type"] == "text" and block.get("level")
    ]


def compose(template, values, year):
    """Return the layout of one template filled with its checked values."""
    if "title" not in values:
        raise TemplateError("value_title")
    return Page(template, values, year).layout()
