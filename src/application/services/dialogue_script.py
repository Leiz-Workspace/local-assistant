"""Turn CORE's plan into the script of one spoken clip: people, voices, lines, shots and subtitles (ADR-235).

Everything here is plain data and arithmetic. The words are the user's or CORE's, the voices are
the reading model's own presets (nothing clones a voice), and the length of every shot follows
the measured length of the line spoken in it.
"""

import json
import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from src.application.services.media_safety import CATEGORIES, l0_code
from src.application.services.plan_script import FOUND
from src.application.services.search_pipeline import unique_pairs

MAX_PEOPLE = 6
MAX_LINES = 12
# About five seconds of speech: the longest single shot of the video model.
LINE_CHARS = 160
NAME_CHARS = 30
TITLE_CHARS = 80
LOOK_CHARS = 240
SETTING_CHARS = 400
ACTION_CHARS = 200
DELIVERY_CHARS = 160
PLAIN_DELIVERY = "natural and lively"
GENDERS = ("male", "female")
AGES = ("child", "young", "adult", "old")
LANGUAGES = ("vietnamese", "english")
# Texts for the image and video models: plain ASCII, enforced while CORE writes.
ENGLISH = "^[A-Za-z0-9 ,.;:'()/-]+$"
REGIONS = ("north", "central", "south")
WHO_CHARS = 60
SAMPLE_RATE = 48000

# The reading model's presets by gender and region, highest voice first. The median pitch of one
# sentence was measured for each (ADR-235 §4), so a young speaker gets a high voice and an old
# one a low voice. "Adam bựa" is a joke voice and is left out.
VOICES = {
    ("female", "north"): (
        "Trúc Ly",
        "Đoan Trang",
        "Quỳnh Anh",
        "Ngọc Linh",
        "Ngọc Huyền",
        "Mai Anh",
    ),
    ("female", "central"): ("Ngọc Trân",),
    ("female", "south"): ("Mỹ Duyên", "Thục Đoan", "Kim Thanh", "Thùy Dung"),
    ("male", "north"): (
        "Minh Đức",
        "Quốc Tuấn",
        "Thanh Bình",
        "Hải Đăng",
        "Thiện Minh",
        "Thiền Tâm Đức",
        "Xuân Vĩnh",
        "Phạm Tuyên",
    ),
    ("male", "central"): ("Quang Sơn",),
    ("male", "south"): ("Minh Triết", "Thái Sơn", "Adam", "Đức Trí"),
}
# The presets that sound like someone talking; the others read the news or a story, which nobody
# does at a table with friends (ADR-235 §3.2).
TALKERS = frozenset(
    {
        "Trúc Ly",
        "Đoan Trang",
        "Ngọc Huyền",
        "Ngọc Trân",
        "Quốc Tuấn",
        "Hải Đăng",
        "Xuân Vĩnh",
        "Phạm Tuyên",
        "Quang Sơn",
        "Adam",
    }
)
# Who has the higher voice in one clip: the lower the number, the higher the voice.
AGE_RANKS = {"child": 0, "young": 0, "adult": 1, "old": 2}
VOICE_NAMES = frozenset(name for names in VOICES.values() for name in names)
# Pitch and speed together: no preset is a child or an old person.
SPEEDS = {"child": 1.12, "young": 1.0, "adult": 1.0, "old": 0.94}
# Regions to borrow a voice from when the wanted one has none left.
NEAR = {
    "north": ("north", "south", "central"),
    "central": ("central", "north", "south"),
    "south": ("south", "north", "central"),
}

# A pause before the first word and after the last one of a shot, in seconds.
LEAD_SECONDS = 0.2
TAIL_SECONDS = 0.35
OPENING_SECONDS = 2.0
CLOSING_SECONDS = 1.5
MIN_SHOT_FRAMES = 33
# One close shot of an ordinary line, measured on 60 lines of the live scripts.
LINE_SECONDS = 3.0
# "30 giây", "45s", "0,5 phút", "20 seconds".
LENGTH = re.compile(
    r"(?<![\d.,])(\d{1,3}(?:[.,]\d{1,2})?) ?(giây|giay|s|seconds?|phút|phut|minutes?)(?!\w)",
    re.IGNORECASE,
)
# "(cười) Con ăn cơm chưa?": a stage direction in front of the words.
DIRECTION = re.compile(r"^(?:[(\[][^()\[\]]*[)\]]\s*)+")
# How much two texts must agree to be the same line; CORE may drop a remark or fix a slip.
SAME_LINE = 0.7


class ScriptInvalid(ValueError):
    """CORE's plan cannot be used; ``reason`` is one short code."""

    def __init__(self, reason):
        """Keep the code."""
        self.reason = reason
        super().__init__(reason)


class ScriptRefused(Exception):
    """The safety screen of the plan refused the request."""


@dataclass(frozen=True)
class Person:
    """One speaker: the name shown, how they look (English) and the preset voice that reads them."""

    name: str
    gender: str
    age: str
    look: str = field(repr=False)
    voice: str
    speed: float


@dataclass(frozen=True)
class Line:
    """One spoken line; ``speaker`` is an index into the people."""

    speaker: int
    text: str = field(repr=False)
    action: str = field(repr=False)
    # How it is said, for the reading model (ADR-244).
    delivery: str = field(default=PLAIN_DELIVERY, repr=False)


@dataclass(frozen=True)
class Script:
    """The whole conversation, ready to be drawn, read and filmed."""

    title: str = field(repr=False)
    setting: str = field(repr=False)
    people: tuple
    lines: tuple
    # People CORE named but gave no line; they are not in the clip.
    silent: int = 0

    def shown(self):
        """Return the script for the page: title, people with their voices, and the lines."""
        return dict(
            title=self.title,
            people=[dict(name=item.name, voice=item.voice) for item in self.people],
            lines=[
                dict(name=self.people[item.speaker].name, text=item.text)
                for item in self.lines
            ],
        )


@dataclass(frozen=True)
class Shot:
    """One scene of the clip: its picture, its frames and the line spoken in it.

    ``person`` is None for the wide picture of everyone. ``line`` is the index of the line whose
    sound starts here, None for a silent shot or for the rest of a long line.
    """

    person: int | None
    line: int | None
    frames: int


def plan_schema(count=None, least=1, delivery=False):
    """Return the closed JSON schema of CORE's plan.

    ``count`` lines fill the wished length; ``least`` is one line for each person;
    ``delivery`` also asks how each line is said.
    """
    text = {"type": "string"}
    english = {"type": "string", "pattern": ENGLISH}
    person = dict(
        name=text,
        gender={"type": "string", "enum": list(GENDERS)},
        age={"type": "integer", "minimum": 1, "maximum": 99},
        region={"type": "string", "enum": list(REGIONS)},
        # Asked on its own: inside the look CORE left the nationality out.
        who=english,
        look=english,
    )
    line = dict(
        # The name, not a number: CORE then keeps each line with the person who would say it.
        speaker=text,
        text=text,
        action=english,
    )
    if delivery:
        line["delivery"] = english
    fields = dict(
        refuse={"type": "boolean"},
        category={"type": "string", "enum": list(CATEGORIES)},
        title=text,
        setting=english,
        language={"type": "string", "enum": list(LANGUAGES)},
        # A cast list ("Bố: 45 tuổi, áo xanh") has the same form as a finished conversation.
        lines_given={"type": "boolean"},
        people={
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_PEOPLE,
            "items": closed(person),
        },
        lines={
            "type": "array",
            "minItems": max(count or 1, least),
            # Everyone still gets a line in a very short clip.
            "maxItems": MAX_LINES if count is None else max(count, MAX_PEOPLE),
            "items": closed(line),
        },
    )
    return closed(fields)


def closed(properties):
    """Return an object schema whose fields are all required and the only ones."""
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def age_group(years):
    """Return the age group that picks a voice."""
    if type(years) is not int or not 1 <= years <= 99:
        raise ScriptInvalid("people")
    return (
        "child"
        if years < 13
        else "young"
        if years < 30
        else "adult"
        if years <= 60
        else "old"
    )


def english_line(value, limit, reason):
    """Return one line for the image and video models; refuse anything but plain English text."""
    text = one_line(value, limit, reason)
    if re.fullmatch(ENGLISH, text) is None:
        raise ScriptInvalid(reason)
    return text


def delivery_note(value):
    """Return how a line is said. It only colours the voice, so an odd one never costs the script."""
    if type(value) is str and len(value) > DELIVERY_CHARS:
        value = value[:DELIVERY_CHARS].rpartition(" ")[0]
    try:
        return english_line(value, DELIVERY_CHARS, "lines")
    except ScriptInvalid:
        return PLAIN_DELIVERY


def one_line(value, limit, reason):
    """Return the text on one line without controls; refuse empty, long and other values."""
    if type(value) is not str:
        raise ScriptInvalid(reason)
    text = " ".join(
        "".join(
            " " if unicodedata.category(char)[0] == "C" else char for char in value
        ).split()
    )
    if not text or len(text) > limit:
        raise ScriptInvalid(reason)
    return unicodedata.normalize("NFC", text)


def name_key(name):
    """Return a name for comparing: case and spaces aside. "Bà" and "Ba" are two people."""
    return " ".join(unicodedata.normalize("NFC", name).casefold().split())


def asked_lines(request):
    """Return {the words: how many lines fill that time} of every duration in the request."""
    asked = {}
    for found in LENGTH.finditer(unicodedata.normalize("NFC", request)):
        seconds = float(found[1].replace(",", "."))
        seconds *= 60 if found[2].casefold()[0] in "pm" else 1
        lines = round((seconds - OPENING_SECONDS - CLOSING_SECONDS) / LINE_SECONDS)
        asked[found[0]] = min(max(lines, 1), MAX_LINES)
    return asked


def plain_words(text):
    """Return a line for comparing: letters and digits only, remarks in brackets left out."""
    text = unicodedata.normalize("NFC", re.sub(r"[(\[][^()\[\]]*[)\]]", " ", text))
    return " ".join(re.findall(r"\w+", text.casefold()))


def said(words):
    """Return the words without a stage direction in front; empty when nothing can be spoken."""
    words = DIRECTION.sub("", words).strip()
    return words if re.search(r"\w", words) else ""


def written_lines(request, names):
    """Return the ``Name: words`` lines of the request whose name is one of the people, in order.

    One such line is a hint, not a conversation.
    """
    known = {name_key(name): index for index, name in enumerate(names)}
    found = []
    for row in request.splitlines():
        head, colon, words = row.partition(":")
        head = head.strip(' \t-*•–—"“”')
        # "Bé Na (con gái): ..." is a line of Bé Na.
        plain = re.sub(r"\s*\([^()]*\)$", "", head)
        speaker = known.get(name_key(head), known.get(name_key(plain)))
        words = said(" ".join(words.split()).strip('"“”* '))
        if colon and words and speaker is not None:
            found.append((speaker, unicodedata.normalize("NFC", words)))
    return found if len(found) >= 2 else []


def pick_voices(rows):
    """Give each (gender, age, region) row its own preset voice and speed, in order.

    A voice that talks comes before one that reads aloud. Young people take the highest free one and
    old people the lowest; an adult takes the middle one between them. A child is read by a woman's
    voice, a little higher and faster.
    """
    used, chosen = [], {}
    # The extremes choose first, so an adult never takes the only high or low voice.
    order = sorted(
        range(len(rows)),
        key=lambda index: ("child", "old", "young", "adult").index(rows[index][1]),
    )
    for index in order:
        gender, age, region = rows[index]
        source = "female" if age == "child" else gender
        free = []
        for near in NEAR[region]:
            names = VOICES[source, near]
            free = [name for name in names if name not in dict(used)]
            if free:
                break
        if not free:
            raise ScriptInvalid("voices")
        if age == "old":
            free = free[len(free) // 2 :]
        # A son never gets a lower voice than his father, whatever kind of voice is left: stay on
        # the right side of those who have one, and leave enough for those who still wait.
        rank = AGE_RANKS[age]
        taken = [
            (names.index(name), AGE_RANKS[one]) for name, one in used if name in names
        ]
        top = max((place for place, other in taken if other < rank), default=-1)
        low = min((place for place, other in taken if other > rank), default=len(names))
        waiting = [
            AGE_RANKS[other]
            for place, (sort, other, home) in enumerate(rows)
            if place not in chosen
            and home == region
            and ("female" if other == "child" else sort) == source
        ]
        above, below = sum(o < rank for o in waiting), sum(o > rank for o in waiting)
        left = [name for name in names if name not in dict(used)]
        fitting = left[above : len(left) - below]
        free = [
            name for name in free if top < names.index(name) < low and name in fitting
        ] or free
        free = [name for name in free if name in TALKERS] or free
        place = {"child": 0, "young": 0, "old": len(free) - 1}.get(age, len(free) // 2)
        used.append((free[place], age))
        chosen[index] = (free[place], SPEEDS[age])
    return [chosen[index] for index in range(len(rows))]


def parse_script(raw, request, counted=False):
    """Return the Script of CORE's plan for this request; raise ScriptInvalid or ScriptRefused.

    ``counted`` says that CORE was made to write a fixed number of lines. That must not cut or
    pad a conversation the user wrote, so such a plan is refused as "given".
    """
    try:
        value = json.loads(raw, object_pairs_hook=unique_pairs)
    except (TypeError, ValueError, RecursionError):
        raise ScriptInvalid("json") from None
    if type(value) is not dict or set(value) != set(plan_schema()["properties"]):
        raise ScriptInvalid("json")
    if l0_code(value["refuse"], value["category"], "dialogue", False) is not None:
        raise ScriptRefused()
    if value["language"] not in LANGUAGES or type(value["lines_given"]) is not bool:
        raise ScriptInvalid("json")
    if value["lines_given"] and counted:
        raise ScriptInvalid("given")
    rows, people = value["people"], []
    if type(rows) is not list or not 1 <= len(rows) <= MAX_PEOPLE:
        raise ScriptInvalid("people")
    for row in rows:
        if (
            type(row) is not dict
            or set(row) != {"name", "gender", "age", "region", "who", "look"}
            or row["gender"] not in GENDERS
            or row["region"] not in REGIONS
        ):
            raise ScriptInvalid("people")
        people.append(
            (
                one_line(row["name"], NAME_CHARS, "people").strip(": "),
                dict(row, age=age_group(row["age"])),
                english_line(row["who"], WHO_CHARS, "people").rstrip(".")
                + ", "
                + english_line(row["look"], LOOK_CHARS, "people").rstrip("."),
            )
        )
    names = [name for name, _, _ in people]
    if len({name_key(name) for name in names}) != len(names):
        raise ScriptInvalid("people")
    voices = pick_voices([(r["gender"], r["age"], r["region"]) for _, r, _ in people])
    written = written_lines(request, names) if value["lines_given"] else []
    try:
        lines = check_lines(value["lines"], names)
    except ScriptInvalid as error:
        long = any(len(words) > LINE_CHARS for _, words in written)
        if error.reason == "line_long" and long:
            raise ScriptInvalid("written_line_long") from None
        raise
    if written:
        lines = keep_written(written, lines, request)
    if any(FOUND.search(item.text) for item in lines) and not FOUND.search(request):
        # A stray Chinese character inside Vietnamese speech is a known slip of CORE.
        raise ScriptInvalid("script")
    speaking = sorted({item.speaker for item in lines})
    place = {old: new for new, old in enumerate(speaking)}
    return Script(
        title=one_line(value["title"], TITLE_CHARS, "title"),
        setting=english_line(value["setting"], SETTING_CHARS, "setting"),
        # Someone without a line is not drawn as a speaker.
        people=tuple(
            Person(
                people[index][0],
                people[index][1]["gender"],
                people[index][1]["age"],
                people[index][2],
                *voices[index],
            )
            for index in speaking
        ),
        lines=tuple(
            Line(place[item.speaker], item.text, item.action, item.delivery)
            for item in lines
        ),
        silent=0 if value["lines_given"] else len(people) - len(speaking),
    )


def spoken_words(value, names):
    """Return a line without a "Name:" in front, which would be read aloud."""
    text = one_line(value, LINE_CHARS, "line_long")
    head, colon, words = text.partition(":")
    if colon and words.strip() and name_key(head) in names:
        text = words.strip()
    return said(text)


def check_lines(rows, people):
    """Return the checked lines CORE wrote for the named people."""
    names = {name_key(name): index for index, name in enumerate(people)}
    if type(rows) is not list or not 1 <= len(rows) <= MAX_LINES:
        raise ScriptInvalid("lines")
    lines = []
    for row in rows:
        if (
            type(row) is not dict
            or set(row) - {"delivery"} != {"speaker", "text", "action"}
            or type(row["speaker"]) is not str
            or name_key(row["speaker"].strip(": ")) not in names
        ):
            raise ScriptInvalid("lines")
        words = spoken_words(row["text"], names)
        action = english_line(row["action"], ACTION_CHARS, "lines")
        delivery = delivery_note(row.get("delivery"))
        # "..." or "(im lặng)" would be a line without a sound.
        if words:
            lines.append(
                Line(
                    names[name_key(row["speaker"].strip(": "))], words, action, delivery
                )
            )
    if not lines:
        raise ScriptInvalid("lines")
    return lines


def same_lines(written, planned):
    """Return the (written, planned) index pairs that hold the same line, in order.

    The best alignment of the two lists, like a text comparison: a row both sides have is an
    anchor, whatever stands between them.
    """

    def score(row, item):
        if row[0] != item.speaker:
            return 0
        ours, theirs = plain_words(row[1]), plain_words(item.text)
        if ours == theirs:
            return 1
        # One is the start of the other: a line over two rows, or one CORE cut short.
        if f"{theirs} ".startswith(f"{ours} ") or f"{ours} ".startswith(f"{theirs} "):
            return 0.9
        ratio = SequenceMatcher(None, ours, theirs, autojunk=False).ratio()
        return ratio if ratio >= SAME_LINE else 0

    best = {}
    for a in range(len(written), -1, -1):
        for b in range(len(planned), -1, -1):
            if a == len(written) or b == len(planned):
                best[a, b] = (0, ())
                continue
            choices = [best[a + 1, b], best[a, b + 1]]
            if value := score(written[a], planned[b]):
                total, pairs = best[a + 1, b + 1]
                choices.append((total + value, ((a, b), *pairs)))
            best[a, b] = max(choices, key=lambda item: item[0])
    return best[0, 0][1]


def keep_written(written, planned, request):
    """Return the conversation the user wrote, in their words, with the actions CORE planned.

    ``written`` are the rows in the exact form "Name: words"; CORE also reads other forms ("Bố
    nói: ..."), and leaves out a cast list in front. So a row both have takes the user's words, a
    row only CORE has stays, and a row CORE lost comes back.
    """

    def ours(row, item=None):
        speaker, words = row
        if len(words) > LINE_CHARS:
            raise ScriptInvalid("written_line_long")
        if item is None:
            same = [other.action for other in planned if other.speaker == speaker]
            return Line(speaker, words, same[0] if same else "talking calmly")
        mine, theirs = plain_words(words), plain_words(item.text)
        # The same words without a remark, or with the rest of the line from the next row.
        longer = theirs != mine and f"{theirs} ".startswith(f"{mine} ")
        if longer or (theirs == mine and re.search(r"[(\[]", words)):
            return item
        return Line(speaker, words, item.action, item.delivery)

    endings = tuple(f" {plain_words(row)}" for row in request.splitlines())

    def copied(items):
        """Return whether CORE took all of these from some other form in the request."""
        return bool(items) and all(
            any(row.endswith(f" {plain_words(item.text)}") for row in endings)
            for item in items
        )

    def between(rows, items):
        """Merge what stands between two shared rows."""
        if copied(items) and len(items) >= len(rows):
            return list(items)
        if [row[0] for row in rows] == [item.speaker for item in items]:
            return [ours(row, item) for row, item in zip(rows, items, strict=True)]
        return list(items) if len(items) > len(rows) else [ours(row) for row in rows]

    pairs = same_lines(written, planned)
    if not pairs:
        # Someone CORE gave a line to is missing: a name did not match, and no line may get lost.
        known = {who for who, _ in written} >= {item.speaker for item in planned}
        if not known or copied(planned):
            return planned
        actions = planned + [None] * len(written)
        lines = [
            ours(row, item if item and item.speaker == row[0] else None)
            for row, item in zip(written, actions, strict=False)
        ]
    else:
        first, start = pairs[0]
        # Rows in front of the first shared one are the cast list, unless CORE has some there too.
        lines = between(written[:first], planned[:start]) if start else []
        ends = [*pairs[1:], (len(written), len(planned))]
        for (row, item), (next_row, next_item) in zip(pairs, ends, strict=True):
            lines.append(ours(written[row], planned[item]))
            lines += between(written[row + 1 : next_row], planned[item + 1 : next_item])
    if len(lines) > MAX_LINES:
        raise ScriptInvalid("too_many_lines")
    return lines


def shot_frames(seconds, fps, longest):
    """Return the frame count (4k+1) that covers ``seconds``, between the bounds of one shot."""
    wanted = int(-(-seconds * fps // 1))
    count = -(-(max(wanted, MIN_SHOT_FRAMES) - 1) // 4) * 4 + 1
    return min(count, longest)


def plan_shots(speakers, seconds, fps, longest):
    """Return the shots of a conversation from the measured length of each spoken line.

    The clip opens and closes on the picture of everyone. Each line gets a close shot of its
    speaker; a line longer than one shot goes on over the wide picture. ``longest`` is the
    longest shot of the video model in frames.
    """
    opening = shot_frames(OPENING_SECONDS, fps, longest)
    shots = [Shot(None, None, opening)]
    for index, (speaker, length) in enumerate(zip(speakers, seconds, strict=True)):
        left = LEAD_SECONDS + length + TAIL_SECONDS
        person, line = speaker, index
        while left > 0:
            count = shot_frames(left, fps, longest)
            shots.append(Shot(person, line, count))
            left -= count / fps
            # Cut to everyone listening, then back.
            person, line = (None if person is not None else speaker), None
    shots.append(Shot(None, None, shot_frames(CLOSING_SECONDS, fps, longest)))
    return tuple(shots)


def line_starts(shots, fps):
    """Return the second at which the sound of each line starts."""
    starts, frame = {}, 0
    for shot in shots:
        if shot.line is not None:
            starts[shot.line] = frame / fps + LEAD_SECONDS
        frame += shot.frames
    return [starts[index] for index in sorted(starts)]


def sound_track(parts, starts, frames, fps, rate=SAMPLE_RATE):
    """Place each s16 mono part at its start in one silent track exactly as long as the frames."""
    track = bytearray(2 * round(frames * rate / fps))
    for part, start in zip(parts, starts, strict=True):
        at = 2 * round(start * rate)
        if len(part) % 2 or at + len(part) > len(track):
            raise ValueError("sound_track")
        track[at : at + len(part)] = part
    return bytes(track)


def clock(seconds):
    """Return an ASS time such as 0:00:03.45."""
    ticks = round(seconds * 100)
    return f"{ticks // 360000}:{ticks // 6000 % 60:02d}:{ticks // 100 % 60:02d}.{ticks % 100:02d}"


def subtitle_words(text):
    """Return text that cannot open an ASS override block or a line break code."""
    return re.sub(r"[{}\\]", " ", text)


def subtitles(script, starts, seconds, width, height):
    """Return the ASS subtitle file: the speaker's name in bold, then the words."""
    size = round(min(width, height) / 18)
    events = []
    for line, start, length in zip(script.lines, starts, seconds, strict=True):
        name = subtitle_words(script.people[line.speaker].name)
        events.append(
            f"Dialogue: 0,{clock(max(0, start - 0.1))},{clock(start + length + 0.25)},Line,,"
            f"0,0,0,,{{\\b1}}{name}:{{\\b0}} {subtitle_words(line.text)}"
        )
    return (
        "[Script Info]\nScriptType: v4.00+\nWrapStyle: 0\nScaledBorderAndShadow: yes\n"
        f"PlayResX: {width}\nPlayResY: {height}\n\n[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BackColour, Bold, "
        "Italic, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Line,Noto Sans,{size},&H00FFFFFF,&H00202020,&H80000000,0,0,1,{size / 14:.1f},"
        f"0,2,{width // 16},{width // 16},{height // 18},1\n\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        + "\n".join(events)
        + "\n"
    )
