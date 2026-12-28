"""Vietnamese verse: count syllables, compare rhymes and tones, and name what a poem breaks.

A line of verse is judged by what can be computed: its number of syllables, whether its rhyming
syllables share a final sound, and the even or oblique tone of the places the form fixes
(ADR-238). Whether the poem is any good is not judged here.
"""

import re
import unicodedata

TONES = {
    "\u0300": "huyen",
    "\u0301": "sac",
    "\u0303": "nga",
    "\u0309": "hoi",
    "\u0323": "nang",
}
EVEN = {"ngang", "huyen"}
ONSET = re.compile(
    r"^(?:ngh|ng|nh|gh|gi(?=[aăâeêoôơuưi])|kh|ph|th|tr|ch|qu|[bcdđghklmnprstvx])"
)
CODA = re.compile(r"(?:ch|ng|nh|[cmnptiyou])$")
# Vowels that Vietnamese verse lets rhyme with one another.
FAMILIES = (
    {"a", "ă", "â", "ơ", "ươ", "ư"},
    {"e", "ê", "i", "iê"},
    {"o", "ô", "u", "uô"},
)
LETTER = r"[a-zA-ZÀ-ỹ]"
# One syllable with the punctuation that may stand around it.
SYLLABLE = r"[“‘(–-]{0,2}" + LETTER + r"{1,7}[,.;:!?…”’)–-]{0,3}"
# Faults are weighed: a wrong count breaks the form, a wrong tone only roughens it.
COUNT, RHYME, TONE = 4, 2, 1


def syllables(line):
    """The syllables of a line, in lower case without punctuation."""
    return re.findall(LETTER + "+", unicodedata.normalize("NFC", line or "").lower())


def tone(syllable):
    """The tone of one syllable."""
    for mark in unicodedata.normalize("NFD", syllable):
        if mark in TONES:
            return TONES[mark]
    return "ngang"


def is_even(syllable):
    """Whether the syllable has one of the two even tones (thanh bằng)."""
    return tone(syllable) in EVEN


def sound(syllable):
    """The vowel and the closing sound of a syllable, without its tone."""
    letters = unicodedata.normalize("NFD", syllable.lower())
    plain = unicodedata.normalize("NFC", "".join(c for c in letters if c not in TONES))
    rest = ONSET.sub("", plain) or plain
    # The glide before the vowel is not heard in the rhyme.
    if re.match(r"o[aăe]", rest) or re.match(r"u[âêơy]", rest):
        rest = rest[1:]
    rest = re.sub(r"^y(?=ê)", "i", rest)
    if rest in ("y", "i"):
        return "i", ""
    if re.fullmatch(r"(?:ia|ua|ưa)", rest):
        return {"i": "iê", "u": "uô", "ư": "ươ"}[rest[0]], ""
    coda = CODA.search(rest)
    end = coda[0] if coda and coda.start() else ""
    vowel = rest[: len(rest) - len(end)] if end else rest
    return vowel, {"y": "i", "o": "u"}.get(end, end)


def rhymes(first, second):
    """Whether two syllables rhyme: the same ending and vowels of one family."""
    (one, end), (other, close) = sound(first), sound(second)
    if end != close:
        return False
    return one == other or any({one, other} <= family for family in FAMILIES)


# Common words by rhyme, offered to the model as endings; every one has an even tone.
RHYMES = """
thương đường sương hương trường vương gương nương phương tường vườn
nhà xa ta qua hoa già cha ca hòa ra bà đà là mà tà
vàng làng trang sang ngang mang hàng càng dàng nàng
ai dài hai mai vai hoài ngoài phai trai nài bài
tay bay ngày say đầy gầy mây cây thay hay may dày này đây xây
đâu sâu màu đầu cầu lâu nâu câu nhau sau đau mau giàu
ơi đời trời lời người cười rơi nơi chơi mười tươi khơi vơi phơi
trong lòng sông mong đồng hồng trông không bông nồng vòng cong
con tròn còn non son mòn ngon hồn buồn nguồn
đêm êm thêm mềm thềm niềm tìm chim im em xem
mình tình bình hình xinh xanh anh lành nhanh tranh thành canh cành quanh
yêu chiều nhiều điều diều xiêu liều theo đèo reo treo
xuân gần thân dần chân lần ân sân ngân ngần
thơ mơ chờ bờ giờ tơ xưa mưa trưa đưa vừa chưa thưa
hiền miền liền duyên yên thuyền hiên triền bên nên tên đèn
về quê đê kề hè nghe che tre khe
cao sao nào trào bao dào rào chào ao
êm đềm mùi vui bùi đùi cùng chung rung vùng
""".split()


def rhyming(word, even=True):
    """Common words that rhyme with ``word``, each once."""
    found = dict.fromkeys(
        item for item in RHYMES if item != word and rhymes(item, word)
    )
    return [item for item in found if is_even(item) == even]


class Form:
    """One form of verse: the syllables of each line, its rhymes and its fixed tones."""

    def __init__(self, counts, links=(), tones=(), lines=None, either=(), pairs=False):
        """``counts`` repeats through the poem.

        ``links`` are ``(line, place, line, place)`` pairs that must rhyme, counted inside one
        round of ``counts``; a line past the round belongs to the next one. ``either`` lists
        groups of links of which one group has to hold. ``tones`` maps a line of the round to
        ``{place: even}``. ``lines`` is the fixed length of the whole poem. ``pairs`` marks
        the forms that rhyme inside a line, which are written two lines at a time.
        """
        self.counts, self.links, self.tones = counts, links, dict(tones)
        self.lines, self.either, self.pairs = lines, either, pairs

    def count(self, index):
        """The syllables of line ``index``, or None in free verse."""
        return self.counts[index % len(self.counts)] if self.counts else None


ALTERNATE = (((1, -1, 3, -1),), ((0, -1, 1, -1), (2, -1, 3, -1)), ((0, -1, 3, -1),))
FORMS = {
    "luc_bat": Form(
        (6, 8),
        links=((0, 6, 1, 6), (1, 8, 2, 6)),
        tones={
            0: {2: True, 4: False, 6: True},
            1: {2: True, 4: False, 6: True, 8: True},
        },
        pairs=True,
    ),
    "song_that_luc_bat": Form(
        (7, 7, 6, 8),
        links=((0, 7, 1, 5), (1, 7, 2, 6), (2, 6, 3, 6), (3, 8, 4, 5)),
        tones={0: {7: False}, 1: {7: True}, 2: {6: True}, 3: {6: True, 8: True}},
        pairs=True,
    ),
    "tu_tuyet": Form(
        (7, 7, 7, 7),
        links=((1, 7, 3, 7),),
        tones={1: {7: True}, 2: {7: False}, 3: {7: True}},
        lines=4,
    ),
    "bat_cu": Form(
        (7,) * 8,
        links=((1, 7, 3, 7), (3, 7, 5, 7), (5, 7, 7, 7)),
        tones={index: {7: index % 2 == 1} for index in range(1, 8)},
        lines=8,
    ),
    "bon_chu": Form((4,) * 4, either=ALTERNATE),
    "nam_chu": Form((5,) * 4, either=ALTERNATE),
    "sau_chu": Form((6,) * 4, either=ALTERNATE),
    "bay_chu": Form((7,) * 4, either=ALTERNATE),
    "tam_chu": Form((8,) * 4, either=ALTERNATE),
    "haiku": Form((5, 7, 5), lines=3),
    "tu_do": Form(()),
}


def faults(form, lines):
    """What the lines break: a list of ``(weight, line number, wording)``."""
    shape, found = FORMS[form], []
    spoken = [syllables(line) for line in lines]
    if shape.lines and len(lines) != shape.lines:
        found.append(
            (COUNT, 0, f"bài phải có đúng {shape.lines} câu, đang có {len(lines)}")
        )
    if not shape.counts:
        return found
    size = len(shape.counts)
    if not shape.lines and len(lines) % size:
        found.append(
            (COUNT, 0, f"số câu phải chia hết cho {size}, đang có {len(lines)}")
        )
    for index, words in enumerate(spoken):
        wanted = shape.count(index)
        if len(words) != wanted:
            found.append(
                (
                    COUNT,
                    index + 1,
                    f"có {len(words)} tiếng, phải có đúng {wanted} tiếng",
                )
            )

    def at(line, place):
        """The syllable at a place, or None when the line is too short or missing."""
        words = spoken[line] if line < len(spoken) else []
        place = len(words) - 1 if place == -1 else place - 1
        return words[place] if 0 <= place < len(words) else None

    for start in range(0, len(lines), size):
        for line, place, other, spot in shape.links:
            first, second = at(start + line, place), at(start + other, spot)
            if first and second and not rhymes(first, second):
                found.append(
                    (
                        RHYME,
                        start + other + 1,
                        f"tiếng thứ {spot} (“{second}”) phải vần với tiếng thứ {place} của "
                        f"câu {start + line + 1} (“{first}”)",
                    )
                )
        if shape.either and start + size <= len(lines):
            ends = [at(start + line, -1) for line in range(size)]
            sound_groups = [
                all(rhymes(ends[a], ends[b]) for a, _, b, _ in group)
                for group in shape.either
                if all(ends)
            ]
            if sound_groups and not any(sound_groups):
                found.append(
                    (
                        RHYME,
                        start + size,
                        f"tiếng cuối (“{ends[3]}”) phải vần với tiếng cuối của câu "
                        f"{start + 2} (“{ends[1]}”)",
                    )
                )
        for line, places in shape.tones.items():
            for place, even in places.items():
                word = at(start + line, place)
                if word and is_even(word) != even:
                    kind = "thanh bằng" if even else "thanh trắc"
                    found.append(
                        (
                            TONE,
                            start + line + 1,
                            f"tiếng thứ {place} (“{word}”) phải là {kind}",
                        )
                    )
    return found


def is_couplet(first, second):
    """Whether two lines make a câu đối: as long as each other, oblique ending, then even."""
    one, two = syllables(first), syllables(second)
    return len(one) == len(two) > 0 and not is_even(one[-1]) and is_even(two[-1])


def owed(form, lines):
    """The syllable the next line has to rhyme with, its place there, and the tone wanted.

    None when the next line is free.
    """
    shape, size, index = FORMS[form], len(FORMS[form].counts), len(lines)
    for line, place, other, spot in shape.links:
        for start in (index % size, index % size + size):
            before = index + line - other
            if other == start and 0 <= before < index:
                word = syllables(lines[before])[place - 1]
                even = shape.tones.get(index % size, {}).get(spot, is_even(word))
                return word, spot, even
    return None


def matched(form, lines, firsts, seconds, more):
    """The best next pairs of lines: ``(weight, first, second)``, lightest first.

    Any first line may stand with any second one, so a dozen of each give over a hundred pairs
    to find a rhyme in. ``more`` says whether the poem goes on after the pair.
    """
    at, spoken = len(lines), [set(syllables(line)) for line in lines]
    ends = {word for line in lines for word in syllables(line)[5:]}
    found = []
    for first in dict.fromkeys(firsts):
        for second in dict.fromkeys(seconds):
            one, two = syllables(first), syllables(second)
            cost = weight(
                [f for f in faults(form, [*lines, first, second]) if f[1] > at]
            )
            # A rhyme with the same word is none, and a line said before is not a new one.
            cost += len({*one[5:], *two[5:]} & ends) > 0
            cost += len({*one[-1:], *two[5:]}) < len([*one[-1:], *two[5:]])
            cost += len(set(one) & set(two)) >= 3
            cost += 3 * any(
                len({*said} & old) >= 4 for said in (one, two) for old in spoken
            )
            if more and len(rhyming(two[-1])) < 4:
                cost += 1
            found.append((cost, first, second))
    return sorted(found, key=lambda item: item[0])


def weight(found):
    """How far a poem is from its form; zero is a poem without a fault."""
    return sum(item[0] for item in found)


def line_pattern(count):
    """A schema pattern for one line of ``count`` syllables, or None in free verse."""
    if not count:
        return None
    return f"^{SYLLABLE}( {SYLLABLE}){{{count - 1}}}$"
