"""ADR-207 §3.3-3.5: the taint table, the secret filter and entry text normalization."""

import pytest

from src.application.services.memory_policy import (
    MAX_ENTRY_CHARS,
    UNTAINTED_AGENT_TOOLS,
    UNTAINTED_EXPLICIT_TOOLS,
    CompletedTurn,
    MemoryError,
    MemoryTurn,
    content_tokens,
    correction_cue,
    correction_target,
    cross_language_match,
    match_key,
    normalize_entry_text,
    one_off_reminder,
    owner_fact_text,
    refers_to_earlier,
    reminder_request,
    secret_reason,
    similarity,
    text_language,
    turn_tainted,
)


# --- secret filter: every code, positive and negative ------------------------------------------


@pytest.mark.parametrize(
    "text, code",
    [
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIE", "private_key"),
        ("-----BEGIN PRIVATE KEY-----", "private_key"),
        (
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N",
            "jwt",
        ),
        ("key sk-" + "a1B2" * 5, "provider_token"),
        ("pk-abcdefghijklmnop1234", "provider_token"),
        ("ghp_" + "A" * 24, "provider_token"),
        ("gho_" + "b" * 24, "provider_token"),
        ("github_pat_" + "x" * 22, "provider_token"),
        ("xoxb-1234567890-abc", "provider_token"),
        ("AKIA" + "ABCDEFGHIJKLMNOP", "provider_token"),
        ("AIza" + "S" * 32, "provider_token"),
        ("hvs." + "c" * 24, "provider_token"),
        ("glpat-" + "d" * 20, "provider_token"),
        ("Mật khẩu là hunter22", "credential_assignment"),
        ("MAT KHAU: abcd1", "credential_assignment"),
        ("mat khau la qwerty", "credential_assignment"),
        ("Mật khẩu wifi nhà mình là hoa-sen-99", "credential_assignment"),
        ("My password is correct-horse", "credential_assignment"),
        ("pwd=s3cr3t", "credential_assignment"),
        ("Mã PIN là 4821", "credential_assignment"),
        ("otp: 123456", "credential_assignment"),
        ("api key = abcd-efgh", "credential_assignment"),
        ("API_KEY: 12345678", "credential_assignment"),
        ("seed phrase is apple banana", "credential_assignment"),
        ("Khóa bí mật là xyz12345", "credential_assignment"),
        ("Thẻ của mình 4111 1111 1111 1111", "card_number"),
        ("card 4111-1111-1111-1111", "card_number"),
        ("5500005555555559", "card_number"),
        ("Số tài khoản là 0123 456 789", "bank_account"),
        ("STK: 190312345678", "bank_account"),
        ("IBAN DE89370400440532013000", "bank_account"),
        ("token Abcdefghijklmnopqrstuvwxyz0123456789", "high_entropy"),
    ],
)
def test_secret_patterns_are_refused(text, code):
    assert secret_reason(text) == code


@pytest.mark.parametrize(
    "text",
    [
        "Tên là Leiz.",
        "Mình thích trả lời ngắn gọn.",
        "Số điện thoại của mình là 0901 234 567",
        "Email: leiz@example.com",
        "Mật khẩu mạnh là gì?",
        "token là gì",
        "Pin điện thoại hết nhanh",
        "4111 1111 1111 1112",  # fails the Luhn check
        "1234567890123",  # 13 digits, not Luhn
        "69d021d4-1d3a-4b2c-9f0e-1234567890ab",  # lowercase UUID
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "the sk-short value",
        "Đang làm dự án Aevra trên máy cục bộ",
        "",
    ],
)
def test_ordinary_text_is_not_a_secret(text):
    assert secret_reason(text) is None


@pytest.mark.parametrize(
    ("text", "code"),
    [
        # Review: everyday Vietnamese phrasings with a qualifier or an abbreviation.
        ("Pass wifi là Abcd1234", "credential_assignment"),
        ("pass wifi nhà mình là matkhaucuatoi", "credential_assignment"),
        ("mk gmail là hunter22", "credential_assignment"),
        ("pw: s3cret!", "credential_assignment"),
        ("Token của mình là abcd1234efgh5678", "credential_assignment"),
        ("OTP của tôi là 123456", "credential_assignment"),
        ("Mã PIN thẻ ATM là 1234", "credential_assignment"),
        ("Mật khẩu wifi ở nhà mình là matkhau", "credential_assignment"),
        ("Số tài khoản Vietcombank của mình là 0123456789", "bank_account"),
        ("STK VCB: 0123456789", "bank_account"),
        ("Tài khoản ngân hàng của mình là 0123 456 789", "bank_account"),
    ],
)
def test_qualified_and_abbreviated_secrets_are_refused(text, code):
    assert secret_reason(text) == code


@pytest.mark.parametrize(
    "text",
    [
        "Mình pass lại cái xe là xong",
        "Mình pass môn toán là nhờ chăm chỉ",
        "Model có context 128k token là đủ",
        "Secret của món này là nước",
        "Pin điện thoại là loại tốt",
        "Mình làm ở ngân hàng Vietcombank",
    ],
)
def test_everyday_uses_of_short_credential_words_pass(text):
    assert secret_reason(text) is None


def test_secret_reason_tolerates_non_text():
    assert secret_reason(None) is None
    assert secret_reason(42) is None


# --- normalization and keys ----------------------------------------------------------------------


def test_normalize_collapses_whitespace_and_composes():
    decomposed = "Tên là  Leiz\n\nvà thích\ttrà"
    assert normalize_entry_text(decomposed) == "Tên là Leiz và thích trà"


@pytest.mark.parametrize(
    "value, code",
    [
        ("", "memory_input_invalid"),
        ("  \n\t ", "memory_input_invalid"),
        (None, "memory_input_invalid"),
        (5, "memory_input_invalid"),
        ("bad \x00 byte", "memory_input_invalid"),
        ("bell \x07", "memory_input_invalid"),
        ("c1 \x9b control", "memory_input_invalid"),
        ("\ud800", "memory_input_invalid"),
        ("x" * (MAX_ENTRY_CHARS + 1), "memory_entry_too_long"),
    ],
)
def test_normalize_refuses_invalid_text(value, code):
    with pytest.raises(MemoryError) as raised:
        normalize_entry_text(value)
    assert raised.value.code == code


def test_normalize_accepts_exactly_the_limit():
    assert len(normalize_entry_text("x" * MAX_ENTRY_CHARS)) == MAX_ENTRY_CHARS
    # Collapsing whitespace happens before the length check.
    assert (
        normalize_entry_text(" " * 10 + "x" * MAX_ENTRY_CHARS) == "x" * MAX_ENTRY_CHARS
    )


def test_match_key_folds_case_diacritics_and_punctuation():
    assert match_key("Tên là Leiz!") == match_key("ten LA leiz")
    assert match_key("Đà Nẵng") == "da nang"
    assert match_key(None) == ""


def test_similarity_and_content_tokens():
    assert similarity("Mình thích trà xanh", "mình thích trà xanh!") == 1.0
    assert similarity("", "") == 1.0
    assert 0 < similarity("thích trà xanh", "thích cà phê") < 0.8
    assert content_tokens("Tôi tên là Leiz, thích jazz") == frozenset(
        {"ten", "leiz", "thich", "jazz"}
    )


# --- taint table ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "attachments, explicit, steps, tainted",
    [
        (0, None, [], False),
        (1, None, [], True),
        (0, "search", [], True),
        (0, "fetch", [], True),
        (0, "read", [], True),
        (0, "kb", [], True),
        (0, "convert", [], True),
        *[(0, name, [], False) for name in sorted(UNTAINTED_EXPLICIT_TOOLS)],
        (0, None, [{"tool": "web.search", "state": "completed"}], True),
        (0, None, [{"tool": "file.read_range", "state": "completed"}], True),
        (0, None, [{"tool": "mcp.fixture.echo", "state": "completed"}], True),
        # A failed or rejected read returned no outside content.
        (0, None, [{"tool": "web.fetch", "state": "failed"}], False),
        (0, None, [{"tool": "web.fetch", "state": "rejected"}], False),
        *[
            (0, None, [{"tool": name, "state": "completed"}], False)
            for name in sorted(UNTAINTED_AGENT_TOOLS)
        ],
    ],
)
def test_turn_tainted_table(attachments, explicit, steps, tainted):
    assert (
        turn_tainted(attachments=attachments, explicit_tool=explicit, agent_steps=steps)
        is tainted
    )


@pytest.mark.parametrize("tool", ["doc.create_pdf", "deck.create_pptx"])
def test_pdf_and_pptx_steps_alone_leave_the_turn_untainted(tool):
    """D3 (ADR-210 §19 question 3): like docx and xlsx, a created file is not outside text."""
    steps = [{"tool": tool, "state": "completed"}]
    assert not turn_tainted(attachments=0, explicit_tool=None, agent_steps=steps)
    both = [*steps, {"tool": "doc.create_docx", "state": "completed"}]
    assert not turn_tainted(attachments=0, explicit_tool=None, agent_steps=both)


@pytest.mark.parametrize("command", ["pdf", "pptx"])
def test_explicit_pdf_and_pptx_commands_leave_the_turn_untainted(command):
    assert not turn_tainted(attachments=0, explicit_tool=command, agent_steps=())
    # An attachment still taints the explicit turn.
    assert turn_tainted(attachments=1, explicit_tool=command, agent_steps=())


@pytest.mark.parametrize("tool", ["doc.create_pdf", "deck.create_pptx"])
@pytest.mark.parametrize("order", ["read_first", "create_first"])
def test_a_pdf_or_pptx_turn_that_also_reads_stays_tainted(tool, order):
    create = {"tool": tool, "state": "completed"}
    read = {"tool": "web.fetch", "state": "completed"}
    steps = [read, create] if order == "read_first" else [create, read]
    assert turn_tainted(attachments=0, explicit_tool=None, agent_steps=steps)
    # An attachment taints the turn even when the only step creates the file.
    assert turn_tainted(attachments=1, explicit_tool=None, agent_steps=[create])


def test_turn_tainted_reads_step_objects_and_none():
    class Step:
        tool, state = "knowledge.search", "completed"

    assert turn_tainted(attachments=0, explicit_tool=None, agent_steps=[Step()])
    assert not turn_tainted(attachments=0, explicit_tool=None, agent_steps=None)


def test_turn_records_are_frozen():
    turn = MemoryTurn(owner=None, conversation_id=None, turn_id=None)
    assert (turn.attachments, turn.explicit) == (0, False)
    with pytest.raises(AttributeError):
        turn.explicit = True
    done = CompletedTurn(None, None, None, "a", "", False, False, False)
    with pytest.raises(AttributeError):
        done.tainted = True


@pytest.mark.parametrize(
    ("text", "fact"),
    [
        ("Mình thích trà xanh nhé", "Người dùng thích trà xanh."),
        ("Tôi là người Huế ạ.", "Người dùng là người Huế."),
        ("Con mèo của mình tên Mướp nha!", "Con mèo của người dùng tên Mướp!"),
        # A subject the rule cannot rewrite safely keeps its words.
        ("Mình và vợ thích đi biển", "Mình và vợ thích đi biển."),
        ("Em gái mình tên Lan", "Em gái mình tên Lan."),
        ("I use Linux.", "I use Linux."),
        ("", ""),
    ],
)
def test_owner_fact_text_speaks_about_the_user(text, fact):
    assert owner_fact_text(text) == fact


# --- live CORE run 2026-12-08: memory meta text, forget intent, cross-language grounding --------


@pytest.mark.parametrize(
    "text",
    [
        "Đã xóa thông tin về con mèo Mochi khỏi bộ nhớ.",
        "Đã xoá con mèo Mochi khỏi bộ nhớ.",
        "Thông tin về con mèo đã được xóa.",
        "Người dùng yêu cầu quên con mèo Mochi.",
        "Đã quên chuyện con mèo.",
        "Đã lưu CV vào bộ nhớ.",
        "Removed the cat Mochi from memory.",
        "The cat Mochi has been forgotten.",
        "Deleted from memory: the cat.",
        "User asked to forget the cat.",
        "Memory updated with the new name.",
        "Mochi is no longer remembered.",
    ],
)
def test_statements_about_the_memory_are_meta(text):
    from src.application.services.memory_policy import meta_statement

    assert meta_statement(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "Nuôi con mèo tên Mochi.",
        "Tên là Leiz.",
        "Đã quen dùng vim.",
        "Đang làm dự án về bộ nhớ đệm.",
        "Thích ăn thịt bò.",
        "Prefers short answers.",
        "Works on a memory allocator in Rust.",
        "Không còn nuôi mèo.",
        # Review 2026-12-08: real facts that only share words with a memory operation.
        "Hay bị quên chìa khóa.",
        "Quên mang ví thường xuyên.",
        "Đã xóa tài khoản Facebook.",
        "Muốn quên người yêu cũ.",
        "Đang xây dựng hệ thống memory lưu thông tin người dùng cho Aevra.",
        "Is building a memory system that stores user facts.",
        "Thích lưu ảnh vào bộ nhớ ngoài.",
        "Prefers saving photos to a memory card.",
        "Works on memory management and updates the Linux kernel.",
        "Đang tối ưu bộ nhớ và cập nhật driver GPU.",
        "Was cleared for surgery last week.",
        "Không còn lưu trữ ảnh trên Google Photos.",
        "Mất trí nhớ ngắn hạn sau tai nạn, cần ghi lại mọi thứ.",
        "Stores data in memory for a trading bot.",
        "",
    ],
)
def test_facts_about_the_user_are_not_meta(text):
    from src.application.services.memory_policy import meta_statement

    assert meta_statement(text) is False


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Đã quên con mèo Mochi.", True),
        ("Xóa con mèo Mochi.", True),
        ("Removed the cat Mochi.", True),
        ("The cat Mochi was forgotten.", True),
        ("Đã xóa thông tin về con mèo Mochi khỏi bộ nhớ.", True),
        ("Nuôi con mèo tên Mochi.", False),
        ("Hay quên chìa khóa.", False),
    ],
)
def test_removal_report_is_wider_than_meta_statement(text, expected):
    from src.application.services.memory_policy import removal_report

    assert removal_report(text) is expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Quên chuyện con mèo đi", True),
        ("Xóa thông tin về con mèo nhé", True),
        ("Mình không còn nuôi mèo nữa", True),
        ("Forget about my cat", True),
        ("Please remove that from your memory", True),
        ("That is no longer true", True),
        ("Đừng quên tên mình nhé", False),
        ("Mình quen dùng vim", False),
        ("Don't forget my name", False),
        ("Never forget that I like tea", False),
        ("Mình không còn gì để nói", False),
        ("Kể một chuyện cười", False),
    ],
)
def test_forget_intent(text, expected):
    from src.application.services.memory_policy import forget_intent

    assert forget_intent(text) is expected


@pytest.mark.parametrize(
    "user, text, expected",
    [
        # The entry in the other language than the user's message is still their words.
        (
            "I prefer answers in Vietnamese and short.",
            "Thích câu trả lời bằng tiếng Việt, ngắn gọn.",
            True,
        ),
        ("Mình muốn trả lời bằng tiếng Anh", "Prefers replies in English.", True),
        ("I'm a software engineer", "Là kỹ sư phần mềm.", True),
        # Proper nouns and numbers carry over unchanged.
        ("My name is Leiz", "Tên là Leiz.", True),
        ("I have 2 kids", "Có 2 con.", True),
        # Different concepts or invented facts still share nothing.
        ("I'm a software engineer", "Là bác sĩ.", False),
        ("I prefer answers in Vietnamese", "Thích ăn phở.", False),
        ("I prefer answers in Vietnamese", "Sống ở Tokyo, nói tiếng Nhật.", False),
        ("Ngân hàng mở cửa lúc 8 giờ", "Prefers short answers.", False),
    ],
)
def test_grounding_crosses_english_and_vietnamese_for_narrow_words(
    user, text, expected
):
    from src.application.services.memory_policy import grounded

    assert grounded(text, [user]) is expected


def test_completed_turn_carries_the_agent_texts_with_an_empty_default():
    from uuid import uuid4

    owner = uuid4()
    turn = CompletedTurn(owner, None, None, "a", "", False, False, False)
    assert turn.agent_texts == ()
    assert CompletedTurn(
        owner, None, None, "a", "", True, False, False, ("Viết CV.",)
    ).agent_texts == ("Viết CV.",)


# --- second live replay 2026-12-08: reminders, corrections, references, languages --------------


@pytest.mark.parametrize(
    "text",
    [
        "Nhắc mình uống nước sau 30 phút",
        "Nhớ nhắc mình họp lúc 3 giờ chiều nhé",
        "Hãy nhớ nhắc mình uống thuốc lúc 9h tối",
        "Đặt báo thức 6h sáng mai",
        "hẹn giờ 10 phút giúp mình",
        "Đánh thức mình lúc 6 giờ",
        "remind me in 10 minutes to call mom",
        "Can you set an alarm at 6?",
        "set a timer for 5 minutes",
        "Wake me up at 7",
    ],
)
def test_timed_reminders_alarms_and_timers_are_recognized(text):
    assert reminder_request(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "Đừng nhắc mình về chuyện đó nữa",
        "Don't remind me about it",
        "Mình thích nghe nhạc sau 30 phút làm việc",
        "Nhắc lại câu hỏi đi",
        "Mình tên Leiz",
        "I like timers",
        "",
    ],
)
def test_other_messages_are_not_reminders(text):
    assert reminder_request(text) is False


def test_a_reminder_clause_never_hides_the_fact_beside_it():
    message = "Đặt báo thức 6h sáng mai, mình hay ngủ quên"
    assert one_off_reminder("Hay ngủ quên.", message) is False
    assert one_off_reminder("Cần dậy lúc 6h sáng mai.", message) is True
    assert one_off_reminder("Cần uống nước.", "Nhắc mình uống nước sau 30 phút")
    assert one_off_reminder("Nhắc mình uống thuốc lúc 9h tối.", "") is True
    # Outside a reminder request a fact about reminders is still a fact.
    assert one_off_reminder("Ghét bị nhắc nhở nhiều.", "Mình ghét bị nhắc nhở") is False


@pytest.mark.parametrize(
    "text, cue",
    [
        ("Mình không còn làm Go nữa, giờ làm Rust", "strong"),
        ("I no longer use Go, switched to Rust", "strong"),
        ("Mình chuyển sang Rust rồi", "strong"),
        ("Giờ mình làm backend bằng Rust", "weak"),
        ("now I work at Google", "weak"),
        ("Họp lúc 3 giờ chiều", None),
        ("Mình thích trà xanh", None),
    ],
)
def test_correction_cues(text, cue):
    assert correction_cue(text) == cue


def rows(*texts, origin="auto"):
    return [
        {"id": str(index), "text": text, "origin": origin, "updated_at": ""}
        for index, text in enumerate(texts)
    ]


def test_a_correction_targets_the_entry_whose_old_value_the_user_names():
    entries = rows("Làm backend bằng Go.", "Thích trà xanh.", "Đang làm dự án Aevra.")
    message = "Mình không còn làm Go nữa, giờ làm Rust"
    assert correction_target("Làm Rust.", entries, message)["id"] == "0"
    assert correction_target("Làm backend bằng Rust.", entries, message)["id"] == "0"
    # A weak cue needs most of the entry's words.
    weak = "Giờ mình làm backend bằng Rust"
    assert correction_target("Làm backend bằng Rust.", entries, weak)["id"] == "0"
    assert correction_target("Làm Rust.", entries, weak) is None


def test_no_correction_without_a_cue_or_on_an_owner_entry():
    entries = rows("Làm backend bằng Go.")
    assert correction_target("Làm backend bằng Rust.", entries, "Mình làm Rust") is None
    owned = rows("Làm backend bằng Go.", origin="owner_edit")
    message = "Mình không còn làm Go nữa, giờ làm Rust"
    assert correction_target("Làm backend bằng Rust.", owned, message) is None
    assert correction_target("Làm backend bằng Rust.", entries, message, {"0"}) is None
    # Nothing in common with the new text: another subject.
    assert correction_target("Thích cà phê.", entries, message) is None


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Nhớ giúp mình những điều trên nhé", True),
        ("Ghi nhớ nội dung ở trên giúp mình", True),
        ("Remember what I just said", True),
        ("Remember this.", True),
        ("remember that I like tea", False),
        ("Nhớ giúp mình là mình thích trà xanh", False),
    ],
)
def test_a_reference_to_earlier_content(text, expected):
    assert refers_to_earlier(text) is expected


def test_cross_language_copies_of_one_fact():
    assert text_language("Tên là Leiz.") == "vi"
    assert text_language("Name is Leiz.") == "en"
    assert text_language("Leiz.") is None
    assert cross_language_match("Tên là Leiz.", "Name is Leiz.")
    assert cross_language_match("Thích trả lời bằng tiếng Việt.", "Prefers Vietnamese.")
    assert cross_language_match("Sống ở Đà Nẵng.", "Lives in Đà Nẵng.")
    # Same language is left to similarity; nothing specific in common is no match.
    assert not cross_language_match("Tên là Leiz.", "Leiz là kỹ sư.")
    assert not cross_language_match("Thích trà xanh.", "Likes green tea.")


# --- adversarial review of the second replay fixes ---------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Mẹ hay nhắc mình ăn sáng",
        "Mình hay đặt báo thức lúc 6h",
        "Mình thường hẹn giờ 25 phút khi làm việc",
        "Mình ghét tiếng báo thức vào buổi sáng",
        "My mom used to remind me to eat breakfast",
        "Coffee helps wake me up",
        "You remind me of my brother",
        "Mình hay quên uống nước",
    ],
)
def test_habits_and_dislikes_about_reminders_are_facts_not_requests(text):
    assert reminder_request(text) is False
    # A fact the user states is never dropped as a one-off task.
    assert one_off_reminder(text, text) is False


def test_a_habit_in_an_earlier_clause_does_not_hide_the_request():
    message = "Mình hay quên uống nước, nhắc mình sau 30 phút nhé"
    assert reminder_request(message) is True
    assert one_off_reminder("Hay quên uống nước.", message) is False
    assert reminder_request("Can you help me set a timer for 5 minutes?") is True


@pytest.mark.parametrize(
    "text, entry, message",
    [
        ("Người dùng cũng thích chó.", "Thích mèo.", "Thật ra mình cũng thích chó"),
        ("Thích chó.", "Thích mèo.", "Thật ra mình thích chó"),
        ("Also likes dogs.", "Likes cats.", "Actually I also like dogs"),
        ("Likes dogs.", "Likes cats.", "Actually I like dogs"),
        ("Has a dog called Ben.", "Has a cat called Mochi.", "Actually I have a dog"),
    ],
)
def test_a_parallel_or_added_fact_never_replaces_an_entry(text, entry, message):
    assert correction_target(text, rows(entry), message) is None


def test_an_additive_word_is_never_a_correction():
    assert correction_cue("Giờ mình cũng làm Rust") is None
    assert correction_cue("Now I also use Rust") is None
    assert correction_cue("Mình không còn làm Go nữa") == "strong"
