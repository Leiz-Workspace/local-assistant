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

from src.application.services.file_claim_guard import CAPITALS, fold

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
    # "Cha là bậc trên", "con gái của bố": a father who is "bác Lâm" in the request was "bác" to
    # his own daughter (measured 2026-12-29). The friend of a father is no father.
    (
        re.compile(r"(?<!bạn )(?<!bạn của )\bmẹ\b(?! (?:của )?bạn)", re.I),
        "nữ",
        "mẹ",
        "con",
    ),
    (
        re.compile(
            r"(?<!bạn )(?<!bạn của )\b(?:bố|cha|ba (?:ruột|và con))\b(?! (?:của )?bạn|\s+xứ)",
            re.I,
        ),
        "nam",
        "bố",
        "con",
    ),
)
KINDRED = re.compile(
    r"\b(?:anh em|chị em|anh trai|chị gái|em trai|em gái|sinh đôi|ruột|họ hàng|người yêu|"
    r"yêu nhau|bạn (?:trai|gái|đời)|vợ|chồng)\b",
    re.I,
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
CHILD, GROWN = 13, 18
TITLES = "ông bà cụ cô chú bác anh chị cậu thầy thằng cái".split()
# Titles that only the other gender has.
WRONG = {"nam": "bà cô chị cái".split(), "nữ": "ông chú anh cậu thầy thằng".split()}
# The two relations whose words CORE sometimes chose freely, asked for after the words. A list
# of every relation in front of them was tried and dropped: a teacher and an uncle became
# parents, and the words that followed got worse (measured 2026-12-29).
NEITHER, LOVERS, PARENT = "khong", "vo_chong", "cha_me_con"
PAIR_TASK = (
    "Host task: định cách xưng hô giữa các nhân vật của một truyện Việt Nam. Chỉ trả về một "
    "đối tượng JSON.\n"
    "Mỗi cặp: quan_he là quan hệ giữa hai người và ai là bậc trên, vài chữ. Sau đó mỗi người "
    "một từ: từ người đó tự xưng với người kia, cũng là từ người kia dùng để gọi họ. Hai từ "
    "khớp nhau: anh – em, chị – em (sinh đôi cũng có chị có em), ông – cháu, bà – cháu, cô – em, "
    "thầy – em (giáo viên và học trò), mẹ – con, mẹ chồng – con, chú – cháu. Vợ chồng, người yêu, "
    "bạn cũ khác giới: anh – em. Bạn bè cùng lứa: cả hai là tớ/cậu. Từ có dấu gạch: trước gạch "
    "là tự xưng, sau gạch là người kia gọi (tôi/bà: tự xưng tôi, được gọi là bà).\n"
    "mot_nha: vo_chong khi hai người là vợ chồng hoặc đang yêu nhau; cha_me_con khi một người là "
    "cha, mẹ, cha mẹ chồng hoặc cha mẹ vợ của người kia; còn lại (ông bà, anh chị em, cô chú, "
    "hàng xóm, thầy trò, bạn, bạn cũ, chủ và người làm) là khong.\n"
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
    return once(alone)


def once(people):
    """Nobody twice: "cô Vy" and "Vy" were two people of one story (measured 2026-12-29)."""

    def bare(person):
        first, _, rest = person["ten"].strip().partition(" ")
        return fold(rest if rest and first.casefold() in TITLES else person["ten"])

    held = {}
    for person in people:
        known = held.setdefault((bare(person), person.get("gioi")), person)
        if known is not person and known.get("tuoi") != person.get("tuoi"):
            # A father and a son may share a name.
            held[(bare(person), person.get("tuoi"))] = person
    return list(held.values())


def left_out(people, request):
    """Those the user names with a title ("ông Bảy") who are not among the people."""
    held = " ".join(f" {fold(row['goi'])} {fold(row['ten'])} " for row in people)
    named = re.findall(rf"\b(?i:{'|'.join(TITLES)}) [{CAPITALS}]\w*", request)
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
    if type(age := person.get("tuoi")) is int and title.casefold() in TITLES:
        # Measured 2026-12-29: "chị Na" was nine in the telling of her brother, and two girls
        # of the tenth grade were "cô Hà" and "cô Linh".
        older = title.casefold() in ELDERS - {"anh", "chị"}
        if (age < CHILD and title.casefold() not in ("thằng", "cái")) or (
            older and age < GROWN
        ):
            return name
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
                    "mot_nha": {"enum": [NEITHER, LOVERS, PARENT]},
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


def by_relation(one, two, kind):
    """The words of husband and wife or of parent and child, or None when they are neither.

    Measured 2026-12-29: in one run of two a father was "bác" to his daughter, and a husband
    and wife were "chú" and "chị"; their relation was plain, the words were chosen freely.
    """
    elder, younger = (one, two) if one[2] >= two[2] else (two, one)
    genders = {one[1], two[1]}
    if kind == PARENT and elder[2] - younger[2] >= GENERATION and elder[1] in ONLY:
        word, answer = {"nam": "bố", "nữ": "mẹ"}[elder[1]], "con"
    elif kind == LOVERS and genders == {"nam", "nữ"} and younger[2] >= GROWN:
        elder, word, answer = one if one[1] == "nam" else two, "anh", "em"
    else:
        return None
    return (word, answer) if elder is one else (answer, word)


def by_kin(one, two, relation):
    """The words of a parent or a grandparent, when the relation names one."""
    elder, younger = (one, two) if one[2] >= two[2] else (two, one)
    if elder[2] - younger[2] < GENERATION:
        return None
    # "Cha của Ngân", said of the elder where the people of the story are listed.
    name = younger[0].split()[-1]
    if re.search(
        rf"\b(?:bố|cha|mẹ)\b(?: ruột)?(?: của)? {re.escape(name)}\b", elder[3]
    ):
        relation = f"{relation}. {elder[3]}"
    for named, gender, word, answer in KIN:
        if named.search(relation) and elder[1] == gender:
            return (word, answer) if elder is one else (answer, word)
    return None


def told_as_co(me, other, own, theirs):
    """Whose word "cô" is in the speech of two grown-ups of an age, or an empty text.

    The narrator says "cô" of a woman of 27, and her own lines to her husband did too: "Cô cũng
    đã đặt vé xe" (measured 2026-12-29). Pupils speak of a teacher that way, so not for them.
    """
    if min(me[2], other[2]) < GROWN or abs(me[2] - other[2]) >= GENERATION:
        return ""
    if "cô" in (own, theirs) or "nữ" not in (me[1], other[1]):
        return ""
    return theirs if other[1] == "nữ" else own


def by_title(one, two, first, second):
    """The one who is "cô Hạnh" in the telling is "cô" to a child, too.

    Measured 2026-12-29: the teacher Hạnh called herself "thím", and "ông Bảy" was "chú".
    Mothers and fathers keep their word; "tôi" to a grown-up stays.
    """
    words = [first, second]
    elder = 0 if one[2] >= two[2] else 1
    old, young = (one, two) if elder == 0 else (two, one)
    title, years = old[0].split(" ")[0].casefold(), old[2] - young[2]
    # A woman of 62 may be "bác" to one of 26 and "bà" in the telling.
    least = dict.fromkeys(("ông", "bà", "cụ"), GRANDPARENT)
    if (
        title in ("ông", "bà", "cụ", "cô", "chú", "bác", "thầy")
        and " " in old[0]
        and years >= least.get(title, GENERATION)
        and words[elder] not in PARENTS
        and "/" not in words[elder]
        and words[1 - elder] in YOUNGER
    ):
        words[elder] = title
    return words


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


def friends(one, two, relation):
    """True for two of an age who are friends and no kin, neither the elder of the other.

    Two girls of one class were "chị" and "em" (measured 2026-12-29). A man and a woman who
    are friends of old stay "anh" and "em".
    """
    return (
        abs(one[2] - two[2]) <= 2
        and re.search(r"\bbạn\b", relation, re.I) is not None
        and KINDRED.search(relation) is None
        and (one[1] == two[1] or max(one[2], two[2]) < GROWN + 2)
    )


def told_as_parent(one, two, request):
    """Whether the user names one of the two as the parent and the other as the child.

    "Người cha là bác Lâm 58 tuổi và con gái Ngân": CORE still made them "bác" and "cháu"
    (measured 2026-12-29).
    """
    elder, younger = (one, two) if one[2] >= two[2] else (two, one)
    names = [re.escape(person[0].split()[-1]) for person in (elder, younger)]
    return bool(
        re.search(rf"\b(?i:cha|bố|ba|mẹ)(?: \w+){{0,2}} {names[0]}\b", request)
        and re.search(rf"\b(?i:con)(?: (?:gái|trai|út|cả))? {names[1]}\b", request)
    )


def pairs_from(people, answer, request=""):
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
        first, second = by_title(one, two, first, second)
        settled = by_kin(one, two, said["quan_he"])
        kind = said.get("mot_nha")
        if told_as_parent(one, two, request):
            kind = PARENT
        elif kind == PARENT and {first, second} & {"ông", "bà"}:
            # A grandmother and her grandson were called parent and child.
            kind = NEITHER
        settled = settled or by_relation(one, two, kind)
        first, second = settled or (first, second)
        if friends(one, two, said["quan_he"]) and "/" not in first + second:
            first = second = "tớ/cậu"
        for ai, voi, own_word, other in (
            (one, two, first, second),
            (two, one, second, first),
        ):
            pair = dict(
                ai=ai[0],
                voi=voi[0],
                tu_xung=own_word.split("/")[0],
                goi_nguoi_kia=other.split("/")[-1],
            )
            if word := told_as_co(ai, voi, pair["tu_xung"], pair["goi_nguoi_kia"]):
                pair[AS_CO] = word
            pairs.append(pair)
    return pairs


# A stretch of a story: what the narrator tells, then what is said, each line with its speaker
# named before its words are written.
TOLD, SAID, VOICE, WORDS = "ke", "thoai", "ai", "loi"
AS_CO = "co_la"
SOMEONE, MOST_SAID = "người khác nói", 6


def voices(pairs):
    """The label of every speaker with a listener, with the words the two use: "Na nói với Tín
    (em – anh)".

    Measured 2026-12-29: a mother-in-law who had said "con" all along said "cháu" in lines that
    named no speaker. The label stands right before the words, so CORE writes them after it.
    """
    return [
        f"{pair['ai']} nói với {pair['voi']} ({pair['tu_xung']} – {pair['goi_nguoi_kia']})"
        for pair in pairs
    ]


def stretch(pairs, telling, line):
    """The schema of one stretch; without pairs it is one paragraph of text.

    With one list for both, CORE called nearly all of it "lời kể" and left the speech inside
    (measured 2026-12-29), so the two have places of their own and ``telling`` allows no dash.
    """
    if not pairs:
        return line
    said = _strict(**{VOICE: {"enum": [*voices(pairs), SOMEONE]}, WORDS: line})
    return _strict(
        **{TOLD: telling, SAID: {"type": "array", "items": said, "maxItems": MOST_SAID}}
    )


# What stands beside a word of the younger one when it is no address: "em gái", "đứa cháu",
# "con trâu". After "con" only these make it a person who acts.
BESIDE = "trai gái bé út họ ruột dâu rể nhỏ nội ngoại đích ấy nó".split()
BEFORE = "các những mấy hai ba bốn một đứa thằng trẻ người anh chị ông bà mẹ bố".split()
ACTS = (
    "ạ à ơi nhé nha đi hãy phải đã sẽ đang không chưa chẳng có cứ cũng muốn biết xin đừng nên "
    "cần vẫn được thấy nhớ sợ hiểu về làm ăn học chỉ mới vừa thì là nghe nói ở lại tự rất còn bị "
    "hứa với và mang đưa lấy giữ đến tới vào ra lên xuống ngồi đứng ngủ yêu thương lo tin bận mệt buồn vui đói khỏe ốm ngoan nghĩ gửi mua giúp"
).split()
ADDRESS = re.compile(r"\b(?:em|cháu|con)\b", re.I)
UNCLES = ("cậu", "dì", "mợ", "thím", "dượng")
ELDERS = set("ông bà cụ cô chú bác dì thầy anh chị bố ba mẹ má".split())


def mended(words, pair, others=()):
    """A line of speech with one word for the younger of the two, all through.

    Whoever of the two speaks, "em", "cháu" and "con" mean the same person. Measured 2026-12-29:
    the sheet had "cô – con" and nine of fourteen lines said "em". ``others`` holds the words
    the two have for a third person; beside the right word such a word is left alone.
    """
    young = {pair["tu_xung"], pair["goi_nguoi_kia"]} & YOUNGER
    if len(young) != 1:
        return words
    (right,) = young
    held = right in re.findall(r"\w+", words.casefold())

    def put(match):
        word = match[0].casefold()
        # Only a word right before counts: "Cháu... con sợ", "Dạ không cháu, con đang chạy".
        before = re.findall(r"\w+(?=\s+$)", words[: match.start()])
        kin = r"\bbố mẹ\s+$"
        if right == "cháu":
            # "Bố con cũng từng đi ghe" beside "cháu"; "hai bố con" are two people.
            kin = r"(?<!hai )\b(?:bố|mẹ)\s+$"
        parents = re.search(kin, words[: match.start()], re.I)
        after = re.match(r"\s+(\w+)", words[match.end() :])
        after = after[1] if after else ""
        if (
            word == right
            or (word in others and held)
            or (before and before[0].casefold() in {*BEFORE, *YOUNGER} and not parents)
            or after in BESIDE
            or after.casefold() == right
            or after[:1].isupper()
            or (word == "con" and after and after not in ACTS)
        ):
            return match[0]
        return right.capitalize() if match[0][0].isupper() else right

    return ADDRESS.sub(put, words)


def put_right(words, word, right):
    """One word of address for another wherever it is no name and no third person."""

    def put(match):
        return right.capitalize() if match[0][0].isupper() else right

    return re.sub(
        rf"(?<!hai )(?<!các )(?<!mấy )\b(?i:{word})\b"
        rf"(?! (?:ấy|ta|em|gái|dâu|giáo|bé|cả|[{CAPITALS}]))",
        put,
        words,
    )


def one_self(words, pair, pairs):
    """A line without the word its speaker has for themselves with somebody else.

    Measured 2026-12-29: "Mẹ để chị lo cho", said by the elder daughter to her mother.
    """
    said = set(re.findall(r"\w+", words.casefold()))
    if pair["tu_xung"] in said or pair["goi_nguoi_kia"] not in said:
        return words
    held = {pair["goi_nguoi_kia"], *third(pairs, pair)}
    for other in pairs:
        word = other["tu_xung"]
        if other["ai"] == pair["ai"] and word in ("anh", "chị") and word not in held:
            words = put_right(words, word, pair["tu_xung"])
    return words


def as_friends(words, pair):
    """A line of two friends that speaks as strangers do, in the words the two have.

    Measured 2026-12-29: "Tôi không muốn cô đọc tiếp" between two girls of one class.
    """
    if pair["tu_xung"] == "tớ" and re.search(r"\btôi\b", words, re.I):
        for word in ("cô", "anh", "chị"):
            if not re.search(rf"\b{word} tôi\b", words, re.I):
                words = put_right(words, word, pair["goi_nguoi_kia"])
    return words


def as_equals(words, pair, pairs):
    """A line of two friends with "anh" or "em" in it, in the "tớ" and "cậu" the two have.

    Measured 2026-12-29: "Anh sẽ gửi số tiền này cho cậu" and "tớ thấy điểm của anh" among three
    boys of one class. Beside "cậu" the stray word is the speaker, beside "tớ" the listener;
    beside both or neither nobody can tell, and the line stays.
    """
    if (pair["tu_xung"], pair["goi_nguoi_kia"]) != ("tớ", "cậu"):
        return words
    friends = [
        re.escape(other["voi"].split(" ")[-1])
        for other in pairs
        if other["ai"] == pair["ai"] and other["tu_xung"] == "tớ"
    ]
    if friends:
        # "Anh Khang, anh yên tâm đi": the name alone calls a friend.
        words = re.sub(rf"\b(?i:anh|em|chị) (?=(?:{'|'.join(friends)})\b)", "", words)
    said = set(re.findall(r"\w+", words.casefold()))
    if ("tớ" in said) != ("cậu" in said):
        right = "cậu" if "tớ" in said else "tớ"
        strays = said & {"anh", "em", "chị"}
        if len(strays) == 1:
            words = put_right(words, *strays, right)
    return words


def own(words, pair):
    """A line of speech in which the speaker is no "tôi" beside the word the two have.

    Measured 2026-12-29: "Đây là món quà mẹ tôi gửi tặng em", said by "anh" to "em".
    """
    if pair["tu_xung"] == "tôi":
        return words

    def put(match):
        return pair["tu_xung"].capitalize() if match[0][0] == "T" else pair["tu_xung"]

    return re.sub(r"(?<!chúng )(?<!bọn )\btôi\b", put, words, flags=re.I)


def by_kin_word(words, pair, others):
    """A line in which the title of the telling gives way to the word the two have.

    Measured 2026-12-29: "Bà ơi, bà giữ lấy cái này", said by a daughter to the one whom only
    the narrator calls "bà Hiên".
    """
    title, _, name = pair["voi"].partition(" ")
    title, right = title.casefold(), pair["goi_nguoi_kia"]
    said = re.findall(r"\w+", words.casefold())
    if not name or title not in ELDERS or title in {right, *others} or right in said:
        return words

    def put(match):
        return right.capitalize() if match[0][0].isupper() else right

    return re.sub(rf"\b(?i:{title})\b(?! ?(?:ấy|ta|[{CAPITALS}]))", put, words)


def by_own_kin(words, pair, others):
    """A parent who is "bà Mùi" in the telling and "mẹ" to the listener is no "bà" in between.

    Measured 2026-12-29: six of twenty-three lines of a mother-in-law said "bà" for herself.
    """
    title, _, name = pair["ai"].partition(" ")
    title, right = title.casefold(), pair["tu_xung"]
    if not name or right not in PARENTS or title not in ELDERS - PARENTS:
        return words
    if title in others:
        return words
    return re.sub(
        rf"\b(?i:{title})\b(?! ?(?:ấy|ta|nội|ngoại|con|cụ|ngoài|[{CAPITALS}]))",
        lambda match: right.capitalize() if match[0][0].isupper() else right,
        words,
    )


ROUGH = re.compile(
    r"(?<!lông )(?<!cau )(?<!nhíu )(?<!chau )(?<!nhướng )(?<!mặt )(?<!đôi )\b(mày|tao)\b"
    r"(?! râu)",
    re.I,
)


def polite(words, pair):
    """A line without "mày" and "tao" where the two have words of their own for each other.

    Measured 2026-12-29: a mother-in-law said "mày" in two lines and "con" in all the others.
    """

    def put(match):
        rough = match[1].casefold() == "tao"
        right = pair["tu_xung"] if rough else pair["goi_nguoi_kia"]
        return right.capitalize() if match[1][0].isupper() else right

    return ROUGH.sub(put, words)


def third(pairs, pair):
    """The words the two of a pair have for anybody else."""
    two = {pair["ai"], pair["voi"]}
    return {
        other["goi_nguoi_kia"]
        for other in pairs
        if other["ai"] in two and other["voi"] not in two
    }


def one_parent(words, pair, pairs):
    """The mother of both speakers is "mẹ" between them, not "bà" as the telling calls her.

    Measured 2026-12-29: "Để bà đi, chị" and "bà sẽ ngã", two sisters about their mother; four
    lines of one story. Left alone when anybody of the story is really called "bà".
    """
    mine, theirs = (
        {o["voi"]: o["goi_nguoi_kia"] for o in pairs if o["ai"] == pair[side]}
        for side in ("ai", "voi")
    )
    used = {other[key] for other in pairs for key in ("tu_xung", "goi_nguoi_kia")}
    for person, word in mine.items():
        title = person.split(" ")[0].casefold()
        if word in PARENTS and theirs.get(person) == word and title in {"bà", "ông"}:
            if title not in used:
                words = re.sub(
                    rf"(?<![Ôô]ng )(?<!hai )(?<!các )\b(?i:{title})\b"
                    rf"(?! (?:ấy|ta|nội|ngoại|cụ|cố|già|lão|bà|con|[{CAPITALS}]))",
                    lambda at, word=word: (
                        word.capitalize() if at[0][0].isupper() else word
                    ),
                    words,
                )
    return words


NARRATOR = re.compile(r"(^|[.!?…,;] )(m)ình(?= [^\W\d_])", re.I)


def one_teller(lines):
    """The narrator of a story told as "tôi" is "tôi" throughout, not "mình" from the third scene.

    Only where a sentence or a clause starts; "nhìn mình" and "một mình" may stay.
    """

    def put(match):
        return match[1] + ("Tôi" if match[2] == "M" else "tôi")

    return [
        line if re.match(r"[-–—]", line) else NARRATOR.sub(put, line) for line in lines
    ]


def bare_name(person):
    """The name of a person without a title before it."""
    first, _, rest = person["ten"].strip().partition(" ")
    return rest if rest and first.casefold() in TITLES else person["ten"].strip()


def kin_of_teller(people, pairs, own, request):
    """The pairs with the words of kinship the user has for those the teller speaks of.

    Measured 2026-12-29: told by a girl about "bà ngoại Sáu" and "cậu Phong", her story had
    "mẹ" and "chú Phong". These words name kin and nothing else; "chị Mai" or "bà Hiên" may
    be how anybody calls the wife or the mother of the one who tells, and are left alone.
    """
    kin = {}
    if request.isascii():
        request, plain = request.casefold(), fold
    else:
        plain = str
    for person in people:
        if person["goi"] == own:
            continue
        name = re.escape(plain(bare_name(person)))
        sides = "|".join(
            rf"(?P<{key}>{plain(word)}) (?:{plain('nội')}|{plain('ngoại')})"
            for key, word in (("ong", "ông"), ("ba", "bà"))
        )
        single = {
            "cau": "cậu",
            "di": "dì",
            "mo": "mợ",
            "thim": "thím",
            "duong": "dượng",
        }
        sides += "".join(rf"|(?P<{key}>{plain(word)})" for key, word in single.items())
        found = re.search(rf"\b(?:{sides})(?: {plain('tên')})? {name}\b", request, re.I)
        if not found:
            continue
        word = (single | {"ong": "ông", "ba": "bà"})[found.lastgroup]
        age = person.get("tuoi")
        if word == "cậu" and (type(age) is not int or age < GROWN + 2):
            # "Cậu Phong" of sixteen is a boy, no uncle.
            continue
        side = fold(found[0])
        kin[person["goi"]] = (
            word,
            "nội" if " noi" in side or word == "thím" else "ngoại",
            age,
        )
        pairs = [
            pair | dict(tu_xung="cháu", goi_nguoi_kia=word)
            if (pair["ai"], pair["voi"]) == (own, person["goi"])
            else pair | dict(tu_xung=word, goi_nguoi_kia="cháu")
            if (pair["ai"], pair["voi"]) == (person["goi"], own)
            else pair
            for pair in pairs
        ]
    return [
        pair | between_kin(kin.get(pair["ai"]), kin.get(pair["voi"])) for pair in pairs
    ]


def between_kin(me, other):
    """The words two of the teller's kin have for each other, or nothing to change.

    "Bà ngoại Tư" and "cậu Hải" of one teller are mother and son; in both stories told that way
    (2026-12-29 and 2026-12-30) he called her "bà" and himself "cháu" or "cậu".
    """
    if not me or not other or me[1] != other[1]:
        return {}
    parents = {"bà": "mẹ", "ông": "bố"}
    if (me[0] in parents) == (other[0] in parents):
        return {}
    elder, younger = (me, other) if me[0] in parents else (other, me)
    ages = [age for age in (elder[2], younger[2]) if type(age) is int]
    if len(ages) == 2 and ages[0] - ages[1] < GENERATION:
        return {}
    word = parents[elder[0]]
    own_word, theirs = (word, "con") if elder is me else ("con", word)
    return dict(tu_xung=own_word, goi_nguoi_kia=theirs)


def by_teller(people, pairs, teller, request=""):
    """The people and the pairs, named as the one who tells the story speaks to them.

    Live 2026-12-29: the elder sister told the story as "tôi" and called the younger one
    "chị Hân" on every page, while the two said "chị" and "em" to each other as they should.
    A mother or a father of the teller keeps the name on the sheet and gets the word "mẹ" or
    "bố" for the telling.
    """
    fits = {fold(teller)} if teller else set()
    (own, *_) = [
        one["goi"] for one in people if fits & {fold(one["ten"]), fold(one["goi"])}
    ] or [None]
    pairs = kin_of_teller(people, pairs, own, request)
    said = {pair["voi"]: pair["goi_nguoi_kia"] for pair in pairs if pair["ai"] == own}
    uncles = {
        pair["voi"] for pair in pairs if pair["ai"] == own and pair["tu_xung"] == "cháu"
    }
    named, renamed = [], {}
    for person in people:
        word, name = said.get(person["goi"]), bare_name(person)
        title = person["goi"].split(" ")[0].casefold()
        if word in PARENTS:
            person = person | dict(loi_ke=word)
        elif word in ELDERS or (word == "cậu" and person["goi"] in uncles):
            person = person | dict(goi=f"{word} {name}", thay_ke=word)
        elif word and title in ELDERS | {"cậu"}:
            person = person | dict(goi=name)
        if word == "em":
            # By age alone a sister of 24 was "cô" in the telling of the elder one.
            person = person | dict(thay_ke="em")
        elif word in YOUNGER and person["thay_ten"] in ("anh", "chị", "ông", "bà"):
            other = {"nam": "cậu", "nữ": "cô"}.get(person["gioi"], "em")
            person = person | dict(thay_ke=other)
        if person["goi"] == own:
            person = person | dict(ke=True)
        named.append(person)
    for old, new in zip(people, named):
        renamed[old["goi"]] = new["goi"]
    pairs = [
        pair | {side: renamed.get(pair[side], pair[side]) for side in ("ai", "voi")}
        for pair in pairs
    ]
    return named, pairs


NAMED = r"(?<!tên )(?<!gọi )(?<!là )\b{}\b"
STARTS = re.compile(r"(^|[.!?…]\s+)tôi\b")
# After these words a name is a name, or that of somebody with a title.
UNTOLD = {"tên", "gọi", "là", "em", "tôi", *TITLES}


def told_names(text, people):
    """A telling with each name behind the title its teller uses, or behind none."""
    for person in people:
        name, right = bare_name(person), person["goi"]
        if person.get("ke"):
            # Measured 2026-12-29: told by the husband, the last scene had "em và anh Khoa".
            if right != name:
                text = re.sub(NAMED.format(re.escape(right)), "tôi", text, flags=re.I)
                text = STARTS.sub(lambda match: match[1] + "Tôi", text)
            # A name alone, but not after a title or where a sentence starts: "Mai" is a day.
            text = re.sub(
                rf"(\w+,? ){re.escape(name)}\b",
                lambda match, whole=UNTOLD: (
                    match[0]
                    if match[1].strip(" ,").casefold() in whole
                    else match[1] + "tôi"
                ),
                text,
            )
            continue
        if person.get("loi_ke") or right.casefold().startswith(("thằng ", "cái ")):
            continue

        def put(match, right=right):
            return right[0].upper() + right[1:] if match[0][0].isupper() else right

        text = re.sub(
            rf"(?<!hai )(?<!các )\b(?i:anh|chị|ông|bà|cô|chú|bác|cậu) {re.escape(name)}\b",
            put,
            text,
        )
    return text


def said_names(line, people):
    """A line of speech with the uncles and aunts of the teller under one title.

    Told by a boy about "cậu Hải", the boy said "chú Hải" to his grandmother (2026-12-30).
    What a wife or a mother calls him, "anh Hải" or "con Hải", is left alone.
    """
    for person in people:
        right = person.get("thay_ke")
        if right not in UNCLES:
            continue
        name = re.escape(bare_name(person))
        for wrong in ("chú", "bác", "cô"):
            named = re.sub(
                rf"\b(?i:{wrong})(?= {name}\b)",
                lambda match, right=right: (
                    right.capitalize() if match[0][0].isupper() else right
                ),
                line,
            )
            if named != line:
                # "Chú Hải mang về, chú bảo": the title alone is the same uncle.
                line = put_right(named, wrong, right)
    return line


def fitting(pairs, pair, words):
    """The pair a line is said in, or None when it is said by nobody of the sheet.

    CORE picks the wrong listener now and then: "Chị sẽ không để em làm khổ mẹ" stood under
    "Thảo nói với bà Hiên" (measured 2026-12-29). The words of the line decide when they hold
    both words of another pair of the speaker, unless the line opens with whom the label names.
    "Anh ấy" and "em Na" are nobody who is spoken to, and "Em không cần" calls nobody.
    """
    said = re.findall(rf"\b\w+\b(?! (?:(?i:ấy|ta)\b|[{CAPITALS}]))", words)
    said = [word.casefold() for word in said]
    # "Mẹ yên tâm" calls the mother; "Em không cần" may be the speaker about themselves.
    calls = rf"{pair['goi_nguoi_kia']}\b"
    if pair["goi_nguoi_kia"] in YOUNGER:
        calls += r"(?: (?:ơi|à|ạ|này|nè))?\s*(?:[,.!?…]|$)"

    def held(one):
        return (one["tu_xung"] in said) + (one["goi_nguoi_kia"] in said)

    if re.match(calls, words, re.I) or held(pair) == 2:
        return pair
    for other in pairs:
        if other["ai"] == pair["ai"] and held(other) == 2:
            return other
    if not held(pair) and pair["goi_nguoi_kia"] in ("anh", "chị", "em"):
        # "Con đã vứt rồi" is said to the mother, not to the sister.
        for other in pairs:
            mine = other["ai"] == pair["ai"] and other["tu_xung"] == "con"
            if mine and "con" in said and other["goi_nguoi_kia"] in PARENTS:
                return other
    # The title of the telling is no stranger: "nói cho bà nghe" is said by "bà Mùi" herself.
    titles = {pair[side].split(" ")[0].casefold() for side in ("ai", "voi")}
    # "Bố con cũng từng đứng trước bảng" tells of a father and calls none.
    kin = rf"\b({'|'.join(ELDERS)}) (?:{'|'.join(YOUNGER)})\b"
    titles |= {word.casefold() for word in re.findall(kin, words, re.I)}
    strange = ELDERS & set(said) - third(pairs, pair) - titles
    return None if strange and not held(pair) else pair


def unvoiced(items, pairs=()):
    """The paragraphs as they stand on the page: speech behind a dash, the labels gone."""
    known, told = dict(zip(voices(pairs), pairs)), []
    for item in items:
        if isinstance(item, str):
            told.append(item)
            continue
        told.append(item[TOLD].strip())
        for line in item[SAID]:
            # "Để chờ em. }]}]}.": what closes an answer of CORE, written inside it.
            words = re.split(r"\s*(?:[{}]|\]\s*[,\]])", line[WORDS])[0]
            words = re.sub(r"^[-–—\s]+|\s+[-–—]\s*$", "", words).strip()
            words = re.sub(r"(?<=[?!])\.$", "", words)
            # The dash is the one mark of speech on the page.
            words = re.sub(r"^[«“\"](.*)[»”\"]$", r"\1", words)
            pair = known.get(line[VOICE])
            if pair:
                words = by_kin_word(words, pair, third(pairs, pair))
                if AS_CO in pair and "cô" not in third(pairs, pair):
                    words = put_right(words, "cô", pair[AS_CO])
                if not {"cô", "anh", "chị"} & third(pairs, pair):
                    words = as_equals(as_friends(words, pair), pair, pairs)
                pair = fitting(pairs, pair, words)
            if pair:
                words = by_own_kin(polite(words, pair), pair, third(pairs, pair))
                words = own(mended(words, pair, third(pairs, pair)), pair)
                words = one_parent(one_self(words, pair, pairs), pair, pairs)
            if words[:1].islower() and words[-1:].isalnum():
                # "nội dung rỗng hoặc không có": a place that was filled, not speech.
                continue
            if words[:1] == "(" and words[-1:] == ")":
                # What someone does, not says.
                told.append(words[1:-1].strip())
            elif words:
                told.append(f"– {words[0].upper()}{words[1:]}")
    return [text for text in told if text]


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
