"""Who speaks to whom in a story, and with which words for each other (ADR-243).

Measured 2026-12-29 a boy of seventeen called his little sister "chị Na", because the plan of
the story asked for every direction by itself and the words did not fit each other. The host
now lists every couple and lets CORE choose one word for each of the two, out of the words that
fit their gender and the years between them.

Reading the finished speech line by line was tried and dropped: CORE guessed the speaker wrong,
and of some 24 corrections in five stories about four were right and more than ten broke a
sound line.
"""

import itertools
import re

from src.application.services.file_claim_guard import fold

MOST_COUPLES = 15
# The kin CORE names in its own answer settles both words: it wrote "mẹ chồng" and chose "bà".
KIN = (
    (
        re.compile(r"\bmẹ (?:chồng|vợ|con|và con)\b|\bmẹ ruột\b", re.I),
        "nữ",
        "mẹ",
        "con",
    ),
    (re.compile(r"\b(?:bố|ba|cha) (?:chồng|vợ|con)\b", re.I), "nam", "bố", "con"),
    (re.compile(r"\bbà (?:nội|ngoại|cháu)\b", re.I), "nữ", "bà", "cháu"),
    (re.compile(r"\bông (?:nội|ngoại|cháu)\b", re.I), "nam", "ông", "cháu"),
)
GENDERS = ("nam", "nữ", "không rõ")
# What the narrator may call someone, by gender and age; the first one is the plain choice.
CALLED = {
    "nam": (
        (13, ("cậu bé", "nó", "em", "cậu")),
        (20, ("cậu", "nó", "em", "anh")),
        (45, ("anh", "cậu", "chàng")),
        (60, ("ông", "chú", "anh", "bác")),
        (999, ("ông", "cụ")),
    ),
    "nữ": (
        (13, ("cô bé", "nó", "em")),
        (20, ("cô", "nó", "em", "chị")),
        (45, ("cô", "chị", "nàng")),
        (60, ("bà", "cô", "chị", "bác")),
        (999, ("bà", "cụ")),
    ),
}
# What one of a pair is to the other: the word they use for themselves, and after a slash the
# word the other uses for them when it is not the same one.
EITHER = ("em", "cháu", "con", "bác", "cụ", "tớ/cậu", "tôi/bác", "tôi/bạn")
ONLY = {
    "nam": "anh chú ông bố ba cha cậu dượng thầy tôi/anh tôi/ông tôi/chú".split(),
    "nữ": "chị cô bà mẹ má dì mợ thím tôi/chị tôi/bà tôi/cô".split(),
}
PARENTS = {"bố", "ba", "cha", "mẹ", "má"}
YOUNGER = {"em", "cháu", "con"}
# From this many years on, nobody takes the two for one generation.
GENERATION, TWO_GENERATIONS = 12, 25
# A grandmother of 68 was "mẹ" to her grandson of 17 (measured 2026-12-29).
GRANDPARENT = 45
TITLES = "ông bà cụ cô chú bác anh chị cậu thầy thằng cái".split()
# Titles that only the other gender has.
WRONG = {"nam": "bà cô chị cái".split(), "nữ": "ông chú anh cậu thầy thằng".split()}
PAIR_TASK = (
    "Host task: định cách xưng hô giữa các nhân vật của một truyện Việt Nam. Chỉ trả về một "
    "đối tượng JSON.\n"
    "Mỗi cặp: quan_he là quan hệ giữa hai người và ai là bậc trên, vài chữ. Sau đó mỗi người "
    "một từ: từ người đó tự xưng với người kia, cũng là từ người kia dùng để gọi họ. Hai từ "
    "khớp nhau: anh – em, chị – em (sinh đôi cũng có chị có em), ông – cháu, bà – cháu, cô – em "
    "hoặc cô – cháu (cô giáo và học trò), thầy – em, mẹ – con, mẹ chồng – con, chú – cháu. Vợ chồng, người yêu, "
    "bạn cũ khác giới: anh – em. Bạn bè cùng lứa: cả hai là tớ/cậu. Từ có dấu gạch: trước gạch "
    "là tự xưng, sau gạch là người kia gọi (tôi/bà: tự xưng tôi, được gọi là bà).\n"
)


def apart(people):
    """One entry for each person: twins came as one person called "Thảo và Thu"."""
    alone = []
    for person in people:
        names = [name.strip() for name in re.split(r"\s+và\s+|,|&", person["ten"])]
        names = [name for name in names if name] or [person["ten"]]
        if len(names) == 1:
            alone.append(person)
        else:
            alone += [person | dict(ten=name, goi=name) for name in names]
    return alone


def left_out(people, request):
    """Those the user names with a title ("ông Bảy") who are not among the people."""
    held = " ".join(f" {fold(row['goi'])} {fold(row['ten'])} " for row in people)
    named = re.findall(rf"\b(?i:{'|'.join(TITLES)}) [A-ZĐÀ-Ỹ]\w*", request)
    return [
        name
        for name in dict.fromkeys(named)
        if f" {fold(name.split()[1])} " not in held
    ]


def called(person, request=""):
    """What a person is called in the telling, always with their name.

    The words of the user come first ("ông Bảy" was "chú Bảy" through a whole story).

    Measured 2026-12-29: two plans called their people "con" and "cô" alone, and the words of
    address were then given to the wrong one.
    """
    word, name = person["goi"].strip(), person["ten"].strip()
    said = re.search(rf"\b({'|'.join(TITLES)}) {re.escape(name)}\b", request, re.I)
    if said:
        return f"{said[1].lower()} {name}"
    title, _, rest = word.partition(" ")
    if title.casefold() in WRONG.get(person.get("gioi"), ()):
        # "Cô Quân" was a doctor of 34 (measured 2026-12-29).
        title = pronoun(person | dict(thay_ten=title.casefold()))
        word = f"{title} {rest or name}" if title in TITLES else name
    if fold(name) in fold(word):
        return word
    if fold(name).split(" ")[0] in map(fold, TITLES) and " " in name:
        return name
    return f"{word} {name}" if fold(word) in map(fold, TITLES) else name


def couples(people):
    """Every two people of ``(name, gender, age, who they are)``, so none is forgotten."""
    return list(itertools.combinations(people, 2))[:MOST_COUPLES]


def words_for(person, other):
    """The words one may be to the other, by gender and by the years between them."""
    kinds = [person[1]] if person[1] in ONLY else list(ONLY)
    words = [*EITHER, *(word for kind in kinds for word in ONLY[kind])]
    years = person[2] - other[2]
    if years >= GENERATION:
        peers = {"anh", "chị"} if years >= TWO_GENERATIONS else set()
        peers |= PARENTS if years >= GRANDPARENT else set()
        return [
            word
            for word in words
            if word not in YOUNGER
            and word != "tớ/cậu"
            and word.split("/")[-1] not in peers
        ]
    if years <= -GENERATION:
        return [word for word in words if word in YOUNGER or word[:4] == "tôi/"]
    return words


def pair_schema(people):
    """One answer for each couple, a word for each of the two under their name.

    Measured 2026-12-29: asked for each direction by itself, CORE had Na call her brother "chị"
    and Quân call Vy "chị" while she said "em". One word for each fits by construction.
    """
    return _strict(
        **{
            f"cap_{number}": _strict(
                **{
                    "quan_he": {"type": "string", "maxLength": 80},
                    one[0]: {"enum": words_for(one, two)},
                    two[0]: {"enum": words_for(two, one)},
                }
            )
            for number, (one, two) in enumerate(couples(people), 1)
        }
    )


def pair_task(people, request):
    """The question about every couple of the story."""
    who = "\n".join(f"- {name}: {about}" for name, _, _, about in people)
    rows = "\n".join(
        f"cap_{number}: {one[0]} và {two[0]}"
        for number, (one, two) in enumerate(couples(people), 1)
    )
    return f"{PAIR_TASK}\nNhân vật:\n{who}\n\nCác cặp:\n{rows}\n\nTruyện: {request}"


def by_kin(one, two, relation):
    """The words of a parent or a grandparent, when the relation names one."""
    elder, younger = (one, two) if one[2] >= two[2] else (two, one)
    if elder[2] - younger[2] < GENERATION:
        return None
    for named, gender, word, answer in KIN:
        if named.search(relation) and elder[1] == gender:
            return (word, answer) if elder is one else (answer, word)
    return None


def by_years(one, two, first, second):
    """Nobody is "em" to someone a generation older, but a pupil to an old teacher."""
    words = [first, second]
    for me, other, mine in ((one, two, 0), (two, one, 1)):
        theirs = words[1 - mine]
        if words[mine] != "em" or other[2] - me[2] < TWO_GENERATIONS:
            continue
        if theirs not in ("thầy", "cô"):
            words[mine] = "con" if theirs in PARENTS else "cháu"
    return words


def pairs_from(people, answer):
    """How each one speaks to the other, both ways of every couple.

    Two who got one and the same word ("cô" and "cô" for twins) are told apart by age.
    """
    pairs = []
    for number, (one, two) in enumerate(couples(people), 1):
        said = answer[f"cap_{number}"]
        first, second = said[one[0]], said[two[0]]
        if first == second and "/" not in first:
            elder = 0 if one[2] >= two[2] else 1
            word = {"nam": "anh", "nữ": "chị"}.get((one, two)[elder][1], "anh")
            first, second = (word, "em") if elder == 0 else ("em", word)
        first, second = by_years(one, two, first, second)
        first, second = by_kin(one, two, said["quan_he"]) or (first, second)
        for ai, voi, own, other in (
            (one, two, first, second),
            (two, one, second, first),
        ):
            pairs.append(
                dict(
                    ai=ai[0],
                    voi=voi[0],
                    tu_xung=own.split("/")[0],
                    goi_nguoi_kia=other.split("/")[-1],
                )
            )
    return pairs


def _strict(**properties):
    """An object that has all of its properties and no other."""
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def pronoun(person):
    """The word that stands for a person in the telling, held to their gender and age.

    Measured 2026-12-29: the plan had "ông" for a boy in the eleventh grade, and every scene
    followed it.
    """
    word, age = person["thay_ten"], person.get("tuoi")
    if type(age) is not int or not 0 < age < 130:
        return word
    for limit, words in CALLED.get(person.get("gioi"), ()):
        if age < limit:
            return word if word in words else words[0]
    return word
