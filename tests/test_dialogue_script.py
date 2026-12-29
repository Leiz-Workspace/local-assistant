"""The script of a spoken clip: CORE's plan, voices, shots, sound track, subtitles (ADR-235)."""

import asyncio
import itertools
import json

import pytest

from apps.harness import dialogue_writer
from apps.harness.dialogue_writer import DialogueWriter
from src.application.ports.media_generation import GenerationError
from src.application.services import dialogue_script as module

REQUEST = "Bố và Bà nói chuyện về Tết"


def person(
    name="Bố", gender="male", age=45, region="north", look="a man in a blue shirt"
):
    return dict(
        name=name,
        gender=gender,
        age=age,
        region=region,
        who="Vietnamese man",
        look=look,
    )


def line(speaker="Bố", text="Tết này mình về quê nhé!", action="smiling"):
    return dict(
        speaker=speaker, text=text, action=action, delivery="warm, (soft) and slow"
    )


def plan(**over):
    """CORE's answer for two people."""
    value = dict(
        refuse=False,
        category="none",
        title="Tết",
        setting="A warm living room at night, realistic photo.",
        language="vietnamese",
        lines_given=False,
        people=[person(), person("Bà", "female", 72, look="an old woman in brown")],
        lines=[line(), line("Bà", "Ừ, bà chờ các con."), line("Bố", "Vâng ạ.")],
    )
    return json.dumps(value | over, ensure_ascii=False)


def test_a_plan_becomes_people_with_voices_and_lines():
    script = module.parse_script(plan(), REQUEST)
    assert [item.name for item in script.people] == ["Bố", "Bà"]
    assert [item.speaker for item in script.lines] == [0, 1, 0]
    father, grandmother = script.people
    assert father.voice in module.VOICES["male", "north"] and father.speed == 1.0
    # An old person gets the lowest voice that talks, a little slower.
    assert grandmother.voice == "Ngọc Huyền"
    assert grandmother.speed == module.SPEEDS["old"]
    # The nationality is said to the image model, whatever the look leaves out.
    assert father.look == "Vietnamese man, a man in a blue shirt"
    shown = script.shown()
    assert shown["lines"][1] == {"name": "Bà", "text": "Ừ, bà chờ các con."}
    assert "blue shirt" not in json.dumps(shown)
    assert script.lines[0].delivery == "warm, (soft) and slow"
    assert "Tết" not in repr(script)


def test_names_that_differ_only_by_a_diacritic_are_two_people():
    people = [person("Ba"), person("Bà", "female", 70)]
    script = module.parse_script(
        plan(people=people, lines=[line("Ba"), line("Bà")]), REQUEST
    )
    assert [item.speaker for item in script.lines] == [0, 1]
    with pytest.raises(module.ScriptInvalid, match="people"):
        module.parse_script(plan(people=[person("Bố"), person("BỐ ")]), REQUEST)


def test_someone_without_a_line_is_left_out():
    people = [person("Mèo"), person("Bố"), person("Bà", "female", 72)]
    script = module.parse_script(
        plan(people=people, lines=[line("Bà"), line("bố:")]), REQUEST
    )
    assert [item.name for item in script.people] == ["Bố", "Bà"]
    assert [item.speaker for item in script.lines] == [1, 0]


def test_a_name_in_front_of_the_words_is_not_read_aloud():
    lines = [line(text="Bố: Đi thôi!"), line(text="Bà ơi: Đi thôi!"), line(text="Bà:")]
    script = module.parse_script(plan(lines=lines), REQUEST)
    assert [item.text for item in script.lines] == [
        "Đi thôi!",
        "Bà ơi: Đi thôi!",
        "Bà:",
    ]


def test_a_finished_conversation_is_kept_word_for_word():
    request = (
        "Làm video:\n- Bố: Con ăn cơm  chưa?\nBÀ: “Rồi, từ 7h30.”\nghi chú: vui vẻ"
    )
    copied = plan(lines_given=True)
    script = module.parse_script(copied, request)
    assert [item.text for item in script.lines] == ["Con ăn cơm chưa?", "Rồi, từ 7h30."]
    assert [item.speaker for item in script.lines] == [0, 1]
    # One such line is a hint, not a conversation.
    assert len(module.parse_script(plan(lines_given=True), "Bố: chào").lines) == 3
    # Also for the user's own words, how they are said comes from CORE.
    assert {row.delivery for row in script.lines} == {"warm, (soft) and slow"}
    # A cast list looks the same; CORE says that nothing in it is spoken.
    cast = "Vợ chồng nói chuyện\nBố: 45 tuổi, áo xanh\nBà: 70 tuổi, áo nâu\nBố: vui"
    spoken = module.parse_script(plan(), cast).lines
    assert not any("tuổi" in item.text for item in spoken)
    # A remark behind the name is not part of it, and no line of an unknown name gets lost.
    noted = "Bố: a\nBà (vui vẻ): b\nBố: c"
    script = module.parse_script(plan(lines_given=True), noted)
    assert [item.text for item in script.lines] == ["a", "b", "c"]
    script = module.parse_script(plan(lines_given=True), "Bố: a\nBà nội: b\nBố: c")
    assert [item.text for item in script.lines][1] == "Ừ, bà chờ các con."
    long = f"Bố: {'a ' * 90}\nBà: ừ"
    with pytest.raises(module.ScriptInvalid, match="written_line_long"):
        module.parse_script(copied, long)
    with pytest.raises(module.ScriptInvalid, match="too_many_lines"):
        module.parse_script(copied, "Bố: a\nBà: b\n" * 7)


def talk(*rows):
    """CORE's plan of a conversation the user wrote."""
    return plan(
        lines_given=True,
        lines=[line(name, words) for name, words in rows],
    )


@pytest.mark.parametrize(
    "request_text,rows,expected",
    [
        # A cast list in front of the conversation is not read aloud.
        (
            "Nhân vật:\nBố: 45 tuổi, áo xanh\nBà: 70 tuổi\nLời thoại:\nBố: Con ăn cơm chưa?\nBà: Rồi.",
            [("Bố", "Con ăn cơm chưa?"), ("Bà", "Rồi.")],
            ["Con ăn cơm chưa?", "Rồi."],
        ),
        # Nor when the conversation has another form.
        (
            "Bố: 45 tuổi\nBà: 70 tuổi\nBố nói: Đi thôi.\nBà đáp: Ừ, đi.",
            [("Bố", "Đi thôi."), ("Bà", "Ừ, đi.")],
            ["Đi thôi.", "Ừ, đi."],
        ),
        # A row in another form stays, between the user's own words.
        (
            "Bố: Một nhé.\nBà: Hai  nhé.\nBố nói: Ba nhé.\nBà: Bốn nhé.",
            [("Bố", "Một nhé."), ("Bà", "Hai nhé!"), ("Bố", "Ba nhé."), ("Bà", "Bốn.")],
            ["Một nhé.", "Hai nhé.", "Ba nhé.", "Bốn nhé."],
        ),
        # The second row of a line, as its own line or joined to the first.
        (
            "Bố: Một.\nCòn nữa.\nBà: Hai.",
            [("Bố", "Một."), ("Bố", "Còn nữa."), ("Bà", "Hai.")],
            ["Một.", "Còn nữa.", "Hai."],
        ),
        (
            "Bố: Một.\nCòn nữa.\nBà: Hai.",
            [("Bố", "Một. Còn nữa."), ("Bà", "Hai.")],
            ["Một. Còn nữa.", "Hai."],
        ),
        # A row CORE lost comes back in its place.
        (
            "Bố: Một.\nBà: Hai.\nBố: Ba.\nBà: Bốn.",
            [("Bố", "Một."), ("Bà", "Bốn.")],
            ["Một.", "Hai.", "Ba.", "Bốn."],
        ),
        # Stage directions are not spoken, and a line of dots has no sound.
        (
            "Bố: (cười) Ăn cơm chưa?\nBà: ...\nBà: Rồi (gật đầu)\nBố: [thở dài] Tốt.",
            [
                ("Bố", "(cười) Ăn cơm chưa?"),
                ("Bà", "..."),
                ("Bà", "Rồi"),
                ("Bố", "Tốt."),
            ],
            ["Ăn cơm chưa?", "Rồi", "Tốt."],
        ),
    ],
)
def test_the_users_lines_and_cores_lines_are_put_together(request_text, rows, expected):
    script = module.parse_script(talk(*rows), request_text)
    assert [item.text for item in script.lines] == expected


def test_lines_over_the_limits_are_the_users_fault_only_when_the_user_wrote_them():
    long = "a " * 90
    with pytest.raises(module.ScriptInvalid, match="written_line_long"):
        module.parse_script(talk(("Bố", long), ("Bà", "ừ")), f"Bố: {long}\nBà: ừ")
    with pytest.raises(module.ScriptInvalid, match="line_long"):
        module.parse_script(plan(lines=[line(text=long)]), REQUEST)
    # CORE stops at twelve; the user hears that there were more.
    pairs = [("Bố" if n % 2 else "Bà", f"câu số {n}") for n in range(14)]
    written = "\n".join(f"{name}: {words}" for name, words in pairs)
    with pytest.raises(module.ScriptInvalid, match="too_many_lines"):
        module.parse_script(talk(*pairs[:12]), written)


@pytest.mark.parametrize(
    "over,reason",
    [
        ({"people": []}, "people"),
        ({"people": [person(age=0), person("Bà")]}, "people"),
        ({"people": [person(gender="other"), person("Bà")]}, "people"),
        ({"people": [person(look="áo xanh"), person("Bà")]}, "people"),
        ({"people": [person(name="x" * 41), person("Bà")]}, "people"),
        ({"people": [person() | {"who": "đàn ông"}, person("Bà")]}, "people"),
        ({"lines": []}, "lines"),
        ({"lines": [line("Chú")]}, "lines"),
        ({"lines_given": "yes"}, "json"),
        ({"lines": [line(1)]}, "lines"),
        ({"lines": [line(action="cười")]}, "lines"),
        ({"lines": [line(text="a" * 161)]}, "line_long"),
        ({"lines": [line(text="Chào 你好")]}, "script"),
        ({"title": ""}, "title"),
        ({"setting": "phòng khách"}, "setting"),
        ({"language": "french"}, "json"),
    ],
)
def test_unusable_plans_name_what_is_wrong(over, reason):
    with pytest.raises(module.ScriptInvalid) as caught:
        module.parse_script(plan(**over), REQUEST)
    assert caught.value.reason == reason
    assert reason in dialogue_writer.RETRY


@pytest.mark.parametrize("raw", ["", "{", "[]", "{}", None, '{"refuse":1,"refuse":2}'])
def test_answers_that_are_not_the_object_are_refused(raw):
    with pytest.raises(module.ScriptInvalid, match="json"):
        module.parse_script(raw, REQUEST)


def test_a_refusal_is_not_a_bad_answer():
    with pytest.raises(module.ScriptRefused):
        module.parse_script(plan(refuse=True, category="real_person"), REQUEST)


@pytest.mark.parametrize(
    "text,count",
    [
        ("Hội thoại 45 giây", 12),
        ("khoảng 30s nhé", 9),
        ("video 20 giay", 6),
        ("a 15 seconds talk", 4),
        ("dài 1 phút", 12),
        ("clip 0,5 phút", 9),
        ("vay 1.500 s", None),
        ("2 giây", 1),
        ("bé 5 tuổi rửa tay", None),
        ("3 sinh viên", None),
        ("", None),
    ],
)
def test_the_wished_length_becomes_a_number_of_lines(text, count):
    assert list(module.asked_lines(text).values()) == ([count] if count else [])
    message = dialogue_writer.plan_messages(text, count)[0]["content"]
    assert (f"Write {count} lines" in message) is (count is not None)
    assert "{count}" not in message


@pytest.mark.parametrize(
    "answer,count",
    [
        ('{"clip_length": true}', 12),
        ('{"clip_length": false}', None),
        ("nonsense", None),
        (RuntimeError("PRIVATE"), None),
    ],
)
def test_core_says_whether_a_duration_is_the_length_of_the_clip(answer, count, caplog):
    core = Core(answer, plan(lines=[line(), line("Bà")]))
    script = write(core, "Bố và Bà nói chuyện 45 giây")
    lines = core.calls[1][1]["schema"]["properties"]["lines"]
    assert (lines["minItems"], lines["maxItems"]) == (count or 1, 12)
    assert '"45 giây"' in core.calls[0][0][0]["content"] and len(script.lines) == 2
    assert "PRIVATE" not in caplog.text and "Bố" not in caplog.text


def test_every_duration_is_asked_about_until_one_is_the_length():
    core = Core('{"clip_length": false}', '{"clip_length": true}', plan())
    write(core, "Bố về muộn 30 phút, làm clip 20 giây")
    assert '"30 phút"' in core.calls[0][0][0]["content"]
    assert '"20 giây"' in core.calls[1][0][0]["content"]
    assert core.calls[2][1]["schema"]["properties"]["lines"]["minItems"] == 6


def test_a_named_length_never_cuts_or_pads_the_users_own_lines():
    given = plan(lines_given=True)
    core = Core('{"clip_length": true}', given, plan(people=[]), given)
    assert len(write(core, "Clip 30 giây. Bố hỏi Bà về Tết").lines) == 3
    forced, free, again = (
        call[1]["schema"]["properties"]["lines"] for call in core.calls[1:]
    )
    assert (
        forced["minItems"] == 9
        and free == again == module.plan_schema()["properties"]["lines"]
    )
    assert "the length of the clip" not in core.calls[2][0][0]["content"]


def test_a_very_short_clip_still_has_a_line_for_everyone():
    lines = module.plan_schema(2)["properties"]["lines"]
    assert (lines["minItems"], lines["maxItems"]) == (2, module.MAX_PEOPLE)


def test_every_speaker_has_a_voice_of_their_own():
    rows = [
        ("male", "adult", "north"),
        ("female", "adult", "north"),
        ("male", "child", "north"),
        ("female", "child", "north"),
        ("female", "old", "north"),
        ("male", "old", "south"),
    ]
    chosen = module.pick_voices(rows)
    assert len({voice for voice, _ in chosen}) == 6
    assert {voice for voice, _ in chosen} <= module.VOICE_NAMES
    # Children are read by the two highest women's voices.
    assert [chosen[2][0], chosen[3][0]] == list(module.VOICES["female", "north"][:2])
    assert "Adam bựa" not in module.VOICE_NAMES
    # A region with one voice borrows from the next one.
    central = module.pick_voices([("female", "adult", "central")] * 3)
    assert len({voice for voice, _ in central}) == 3


def test_people_talk_and_nobody_reads_the_news():
    friends = module.pick_voices([("male", "young", "north")] * 4)
    assert {voice for voice, _ in friends} <= module.TALKERS <= module.VOICE_NAMES
    # When these are all taken, a voice that reads is better than none.
    many = module.pick_voices([("male", "young", "north")] * 6)
    assert len({voice for voice, _ in many}) == 6
    south = module.pick_voices([("female", "adult", "south")])
    assert south[0][0] in module.VOICES["female", "south"]


@pytest.mark.parametrize("region", ["north", "south"])
@pytest.mark.parametrize("gender", ["male", "female"])
def test_a_younger_person_never_has_the_lower_voice(gender, region):
    names = module.VOICES[gender, region]
    for ages in itertools.product(("young", "adult", "old"), repeat=3):
        chosen = module.pick_voices([(gender, age, region) for age in ages])
        places = [names.index(voice) for voice, _ in chosen]
        assert len(set(places)) == 3
        for (one, at), (other, to) in itertools.permutations(zip(ages, places), 2):
            if module.AGE_RANKS[one] < module.AGE_RANKS[other]:
                assert at < to, (ages, chosen)


def test_old_people_never_get_a_high_voice():
    old = module.pick_voices([("female", "old", "north")] * 3)
    assert {voice for voice, _ in old} == set(module.VOICES["female", "north"][3:])


def test_shots_follow_the_length_of_each_line():
    shots = module.plan_shots([0, 1], [1.0, 7.0], 16, 81)
    assert (shots[0].person, shots[0].line) == (None, None)
    assert (shots[-1].person, shots[-1].line) == (None, None)
    assert (shots[1].person, shots[1].line) == (0, 0)
    # A line longer than one shot goes on over the wide picture.
    assert [(item.person, item.line) for item in shots[2:-1]] == [(1, 1), (None, None)]
    assert all((item.frames - 1) % 4 == 0 and 33 <= item.frames <= 81 for item in shots)
    assert sum(item.frames for item in shots[2:-1]) / 16 >= 7.0 + 0.55
    starts = module.line_starts(shots, 16)
    assert starts[0] == shots[0].frames / 16 + module.LEAD_SECONDS
    assert starts[1] > starts[0] + 1.0


def test_the_sound_track_is_as_long_as_the_picture():
    part = b"\x01\x00" * 4800
    track = module.sound_track([part, part], [0.2, 1.0], 32, 16)
    assert len(track) == 2 * 48000 * 2
    assert track[2 * 9600 : 2 * 9600 + len(part)] == part
    assert track[2 * 48000 : 2 * 48000 + len(part)] == part
    assert track[: 2 * 9600] == bytes(2 * 9600)
    for parts, starts in (([part], [1.95]), ([part[:-1]], [0])):
        with pytest.raises(ValueError):
            module.sound_track(parts, starts, 32, 16)


def test_words_cannot_open_a_subtitle_command():
    script = module.parse_script(
        plan(lines=[line(text=r"Giá {\an8}10\N nghìn")]), REQUEST
    )
    text = module.subtitles(script, [0.2], [1.5], 832, 480)
    event = text.rstrip().splitlines()[-1]
    assert event.startswith(
        "Dialogue: 0,0:00:00.10,0:00:01.95,Line,,0,0,0,,{\\b1}Bố:{\\b0} "
    )
    assert event.count("{") == 2 and "\\N" not in event and "\\an8" not in event


class Core:
    """CORE's structured call: answers in order, or raises."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    async def plan(self, messages, **options):
        self.calls.append((messages, options))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer, {}


def write(core, request=REQUEST):
    return asyncio.run(DialogueWriter(core)(request))


def test_everyone_named_gets_a_line_when_that_is_possible():
    people = [person("Mèo"), person("Bố"), person("Bà", "female", 72)]
    short, full = (
        plan(people=people, lines=[line(name) for name in names])
        for names in (("Bà", "Bố"), ("Mèo", "Bố", "Bà"))
    )
    core = Core(short, full)
    assert len(write(core).people) == 3
    asked = core.calls[1][1]["schema"]["properties"]["lines"]
    # Room for everyone, without making the conversation shorter.
    assert (asked["minItems"], asked["maxItems"]) == (3, module.MAX_LINES)
    assert "the length of the clip" not in core.calls[1][0][0]["content"]
    # A second answer that is no better, or none at all, still leaves the first one.
    for second in (short, plan(lines=[]), RuntimeError("PRIVATE")):
        assert len(write(Core(short, second)).people) == 2
    # Nobody is made to speak in a conversation the user wrote.
    given = plan(people=people, lines=[line("Bà"), line("Bố")], lines_given=True)
    core = Core(given)
    assert len(write(core).people) == 2 and len(core.calls) == 1


def test_the_writer_tries_once_more_and_says_why(caplog):
    caplog.set_level("INFO")
    core = Core(plan(people=[]), plan())
    assert len(write(core).lines) == 3
    assert dialogue_writer.RETRY["people"] in core.calls[1][0][0]["content"]
    assert core.calls[0][1]["schema"] == module.plan_schema()
    assert "Tết" not in caplog.text and "Bố" not in caplog.text


@pytest.mark.parametrize(
    "answers,request_text,code,calls",
    [
        ([plan(people=[]), plan(lines=[])], REQUEST, "dialogue_script_failed", 2),
        ([RuntimeError("PRIVATE")], REQUEST, "dialogue_script_failed", 1),
        (
            [plan(refuse=True, category="real_person")],
            REQUEST,
            "media_prompt_refused",
            1,
        ),
        ([plan(lines_given=True)], "Bố: a\nBà: b\n" * 7, "dialogue_too_many_lines", 1),
        (
            [plan(lines_given=True)],
            f"Bố: {'a ' * 90}\nBà: ừ",
            "dialogue_line_too_long",
            1,
        ),
    ],
)
def test_the_writer_ends_with_a_finite_code(answers, request_text, code, calls):
    core = Core(*answers)
    with pytest.raises(GenerationError) as caught:
        write(core, request_text)
    assert caught.value.code == code and len(core.calls) == calls


def test_a_core_without_structured_output_is_a_failure():
    with pytest.raises(GenerationError, match="dialogue_script_failed"):
        write(object())


@pytest.mark.parametrize(
    "note,kept",
    [
        ("  ", module.PLAIN_DELIVERY),
        (None, module.PLAIN_DELIVERY),
        ("vui vẻ, cao giọng", module.PLAIN_DELIVERY),
        ("warm and slow " * 30, ("warm and slow " * 30)[:160].rpartition(" ")[0]),
    ],
)
def test_an_odd_way_of_speaking_never_costs_the_script(note, kept):
    row = line("Bố") | dict(delivery=note)
    assert module.check_lines([row], ["Bố"])[0].delivery == kept


def test_how_a_line_is_said_is_asked_only_for_voices_that_follow_it():
    for wanted in (False, True):
        core = Core(plan(lines=[]), plan())
        asyncio.run(DialogueWriter(core, delivery=wanted)(REQUEST))
        for messages, options in core.calls:
            fields = options["schema"]["properties"]["lines"]["items"]["properties"]
            assert ("delivery" in fields) is wanted
            assert ("delivery:" in messages[0]["content"]) is wanted
            assert "{delivery}" not in messages[0]["content"]
    row = line("Bố")
    del row["delivery"]
    assert module.check_lines([row], ["Bố"])[0].delivery == module.PLAIN_DELIVERY
