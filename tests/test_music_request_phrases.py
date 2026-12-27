"""Which sentences ask for a new song (ADR-234): word order, polite forms, no diacritics, English."""

import time

import pytest

from src.application.services.code_intent import code_intent
from src.application.services.created_files import asks_created_edit
from src.application.services.creation_intent import (
    creation_intent,
    music_intent,
    split_song,
)
from src.application.services.tool_registry import CreationFlags

ASKED = (
    "Tạo một bài nhạc về mùa thu Hà Nội",
    "Bạn có thể hát cho tôi nghe một bài về mẹ không?",
    "Hát cho mình nghe một bài về mẹ",
    "Hát một bài về mẹ đi",
    "hat cho minh nghe mot bai ve me",
    "Mình cần một đoạn nhạc hiệu 15 giây cho kênh Youtube",
    "Mình cần bài hát chúc mừng sinh nhật mẹ",
    "Compose a 1 minute piano piece",
    "Tạo cho tôi một bài hát về mẹ",
    "Làm cho mình một bài nhạc vui về mèo",
    "Làm giúp mình một bài hát sinh nhật cho con gái",
    "Viết một bài hát về tình bạn, giọng nam trầm",
    "Viết cho em một ca khúc buồn về mưa",
    "Sáng tác một ca khúc về Đà Lạt",
    "Sáng tác cho con gái tôi một bài hát ru",
    "Bạn sáng tác giúp mình một bản nhạc piano nhẹ nhàng nhé",
    "Tạo nhạc nền cho video du lịch, dài 1 phút",
    "Làm nhạc không lời để học bài",
    "Tạo một bản nhạc lofi dài 90s",
    "Hãy viết bài hát về quê hương",
    "Nhờ bạn sáng tác hộ một bài hát tặng cô giáo",
    "Bạn có thể tạo một bài hát về biển không?",
    "Có thể viết cho tôi một bài hát về Huế được không?",
    "Bạn ơi, tạo giùm mình một bài nhạc Tết",
    "Tôi muốn tạo một bài hát về gia đình",
    "Mình muốn bạn viết một bài hát rap về lập trình Python",
    "Tôi cần một bài nhạc nền cho video giới thiệu quán cà phê",
    "Cho mình một bài hát về Hà Nội, nhịp chậm",
    "Một bài hát về tình yêu tuổi học trò, viết giúp mình nhé",
    "Vui lòng soạn một giai điệu ngắn cho đoạn quảng cáo",
    "Soạn nhạc cho bài thơ sau",
    "Phổ nhạc cho bài thơ này giúp mình",
    "Làm lại bài hát vừa rồi nhưng vui hơn",
    "Tạo lại bài nhạc đó với giọng nữ",
    "Em tạo giúp anh một bài hát về Sài Gòn",
    "Tóm tắt câu chuyện này rồi viết một bài hát về nó",
    "Viết bài hát tên là “Em ở đâu” về nỗi nhớ",
    "Tạo bài hát về mẹ rồi lưu lời vào file Word",
    "Sáng tác bài hát về 30 năm thành lập công ty, thể loại nào cũng được",
    "tao cho toi mot bai nhac ve mua",
    "sang tac mot ca khuc ve me",
    "viet cho minh mot bai hat ve tinh ban",
    "lam giup minh mot bai hat sinh nhat",
    "tao nhac nen cho video du lich",
    "ban co the sang tac mot bai hat ve bien khong",
    "nho ban viet mot ca khuc tang co giao",
    "lam lai bai hat vua roi nhung vui hon",
    "Compose a song about the sea",
    "Make me a song about my dog",
    "Can you write a short love song for my wife?",
    "Please create some background music for my video",
    "Generate an upbeat instrumental track for a workout",
    "I want a song about friendship",
    "Write a children's song about the alphabet",
    "Read this story and compose a lullaby",
    "Turn this poem into a song",
    "Biến bài thơ này thành một bài hát",
    "Đổi bài hát vừa rồi sang giọng nữ",
    "Xin một bài nhạc nền nhẹ cho buổi thuyết trình",
    "Mình muốn có một bài hát về tuổi thơ",
    "minh muon tao mot bai hat cho me",
    "tao nhac khong loi thu gian",
    "Theo phong cách bolero, viết bài hát về miền Tây",
    "Tạo bài hát về nỗi nhớ không biết em ở đâu",
    "Tạo bài hát về tình yêu là gì",
    "Tạo một bài hát hay quá trời luôn nha",
    "Từ nội dung trên tạo giúp mình một bài nhạc",
    "Giúp tôi một bài hát đám cưới",
    "Tạo bài hát có giọng nữ được không?",
    "Viết một bài ca về thầy cô",
    "Tạo nhạc nền để chèn vào PowerPoint",
    "Write a song about how much I miss you",
    "Create a happy birthday song for Linh",
    "Compose a song, slow and sad",
    "Make a song 60 seconds long",
)
NOT_ASKED = (
    "Mẹ hay hát cho tôi nghe một bài về quê",
    "Hát một bài của Trịnh Công Sơn",
    "Ai hát một bài về mẹ hay nhất?",
    "Viết đoạn văn kể lại lúc bà hát cho em nghe một bài ru",
    "Write a piece about piano makers",
    "Viết lời bài hát về mùa thu",
    "Viết giúp mình lời một bài hát về mẹ",
    "Viết bài hát về mùa thu ra file Word",
    "Soạn bài hát về trường em vào tệp PDF",
    "Mở nhạc Trịnh Công Sơn",
    "Bật một bài hát vui vui",
    "Phát nhạc nền đi",
    "Vẽ tranh theo bài hát Diễm xưa",
    "Tạo một bức tranh theo bài hát Hà Nội mùa vắng những cơn mưa",
    "Tạo ảnh bìa cho bài hát của tôi",
    "Tìm bài hát Em của ngày hôm qua",
    "Tạo danh sách bài hát cho đám cưới",
    "Tạo playlist nhạc tập gym",
    "Gợi ý vài bài hát về mẹ",
    "Ai sáng tác bài hát Tiến quân ca?",
    "Trịnh Công Sơn viết bài hát Diễm xưa năm nào?",
    "Văn Cao sáng tác ca khúc nào nổi tiếng nhất?",
    "Bài hát này nói về điều gì?",
    "Phân tích bài hát Một cõi đi về",
    "Tạo bài thuyết trình về âm nhạc Việt Nam",
    "Làm slide về các bài hát dân ca",
    "Viết bài văn về một bài hát em thích",
    "Viết cảm nhận về bài hát Quê hương",
    "Viết bài giới thiệu nhạc sĩ Phạm Tuyên",
    "Làm thế nào để sáng tác một bài hát?",
    "Hướng dẫn cách tạo nhạc bằng AI",
    "Mình đang viết một bài hát, nhận xét giúp mình",
    "Con tôi vừa sáng tác một bài hát",
    "Đừng tạo bài hát, chỉ viết thơ thôi",
    "Tôi không cần bạn viết bài hát",
    "Phần mềm làm nhạc nào tốt?",
    "Tôi muốn sáng tác một bài hát thì bắt đầu từ đâu?",
    "Dịch bài hát này sang tiếng Anh",
    "Tạo file Excel danh sách bài hát thiếu nhi",
    "Tạo video ca nhạc từ ảnh này",
    "Bạn viết bài hát này à?",
    "Viết lại lời bài hát này cho vui",
    "Làm bài tập về nhạc lý",
    "viet loi bai hat ve mua thu",
    "tim bai hat ve me",
    "ai sang tac bai hat tien quan ca",
    "tao danh sach bai hat cho dam cuoi",
    "mo nhac tru tinh",
    "Who wrote the song Yesterday?",
    "Write a review of this song",
    "Write song lyrics about autumn",
    "Make a playlist of happy songs",
    "How do I write a song?",
    "Write a Python program that plays music",
    "Create a presentation about folk music",
    "Make a music video from these photos",
    "Don't write a song",
    "Bạn viết bài hát hay quá",
    "Bạn có biết sáng tác nhạc không?",
    "Cho tôi một bài hát hay của Trịnh Công Sơn",
    "Viết email mời ca sĩ hát bài hát của tôi",
    "Tôi viết một bài hát, bạn sửa lời giúp nhé",
    "Viết một bài thơ về âm nhạc",
    "bai hat nao hop voi dam cuoi",
    "Translate this song into Vietnamese",
    "Turn this song into a poem",
    "Viết bài ca ngợi thầy cô nhân ngày 20/11",
    "Viết đoạn ca ngợi vẻ đẹp Hạ Long",
    "viet bai ca ngoi me",
    "viet bai ca canh cho nguoi moi nuoi",
    "Làm nhạc có khó không?",
    "Làm nhạc có kiếm được tiền không",
    "Tạo nhạc bằng AI có vi phạm bản quyền không?",
    "Viết bài hát có cần biết nhạc lý không?",
    "Sáng tác nhạc cần học ngành gì",
    "Create a music poster with a guitar",
    "Create a song cover image",
    "Create a music logo",
    "Create a tune-up checklist for my car",
    "Create a beat 'em up game in Python",
    "Write a music blog post",
    "Create a music curriculum for grade 5",
    "Create a music recommendation system",
    "Create a music streaming landing page",
    "make a song request form",
    "Write a music history summary",
)


@pytest.mark.parametrize("text", ASKED)
def test_a_request_for_a_song_is_recognized(text):
    assert music_intent(text)[0] is True


@pytest.mark.parametrize("text", NOT_ASKED)
def test_other_sentences_about_songs_are_not(text):
    assert music_intent(text)[0] is False


def kinds(text, previous=None, music=True):
    flags = CreationFlags(documents=True, image=True, music=music)
    return flags.for_request(text, previous).requested


def test_the_words_around_the_song_keep_their_own_kinds():
    """A song for pictures or slides asks for neither; a second thing asked for stays."""
    assert kinds("Tạo bài nhạc cho ảnh cưới của mình") == {"music.generate"}
    assert kinds("Làm nhạc nền cho video giới thiệu file Excel") == {"music.generate"}
    assert kinds("Tạo bài hát về mẹ và vẽ một bức tranh hoa sen") == {
        "music.generate",
        "image.generate",
    }
    assert kinds("Tạo bài hát về mẹ rồi lưu lời vào file Word") == {
        "music.generate",
        "doc.create_docx",
    }
    assert kinds("Viết bài hát về mùa thu ra file Word") == {"doc.create_docx"}
    assert kinds("Vẽ tranh theo bài hát Diễm xưa") == {"image.generate"}


@pytest.mark.parametrize(
    "text, kind",
    [
        ("Tạo bài hát về mẹ và một file Word ghi lời", "doc.create_docx"),
        ("Tạo nhạc nền và slide giới thiệu công ty", "deck.create_pptx"),
        ("Làm bài hát chúc Tết và một file Excel khách mời", "sheet.create_xlsx"),
        ("Write a song about spring and a Word document", "doc.create_docx"),
        ("Create a song and a poster for our school fair", "image.generate"),
        ("Tạo bài hát về mẹ, một file Word ghi lời", "doc.create_docx"),
        ("Tạo bài hát có lời ra file Word", "doc.create_docx"),
    ],
)
def test_a_second_thing_joined_to_the_song_keeps_its_tool(text, kind):
    assert kinds(text) == {"music.generate", kind}


def test_a_picture_with_a_music_word_stays_a_picture():
    for text in (
        "Create a music poster",
        "Create a song cover image",
        "Create a music logo",
    ):
        assert kinds(text) == {"image.generate"}, text


@pytest.mark.parametrize(
    "text, expected",
    [
        (
            "Tạo một bài hát về Huế, một bức ảnh về Huế và một file Word về Huế",
            {"image.generate", "doc.create_docx"},
        ),
        (
            "Create a song, an image and a pdf about cats",
            {"image.generate", "doc.create_pdf"},
        ),
        ("Tạo bài hát về mẹ, một bức ảnh về mẹ", {"image.generate"}),
        ("Tạo bài hát vui, nhẹ nhàng về bức tranh cũ", set()),
    ],
)
def test_a_comma_does_not_hide_the_next_thing(text, expected):
    assert kinds(text) == {"music.generate", *expected}


@pytest.mark.parametrize(
    "text, kind",
    [
        ("tao anh hoang hon va mot bai hat ve hoang hon", "image.generate"),
        ("Tạo ảnh và bài hát về mẹ", "image.generate"),
        ("Tạo ảnh bìa và bài hát", "image.generate"),
        ("Make an Excel budget for the party and a party song", "sheet.create_xlsx"),
        ("Tạo file Word giới thiệu trường và một bài hát về trường", "doc.create_docx"),
        ("Create a picture and a song about cats", "image.generate"),
    ],
)
def test_a_song_named_second_is_asked_for_too(text, kind):
    assert kinds(text) == {kind, "music.generate"}
    assert kinds(text, music=False) == {kind}


@pytest.mark.parametrize(
    "text",
    [
        "Tạo file Excel danh sách ca sĩ và bài hát",
        "Tạo bức tranh về cây đàn và bài hát",
        "Tạo ảnh và lời bài hát",
        "Tạo ảnh ban nhạc và nhạc cụ",
        "Make an Excel list of artists and songs",
        "Create a picture and a song poster",
    ],
)
def test_a_song_inside_another_file_is_not(text):
    assert "music.generate" not in kinds(text)


SONG = "**Mẹ \\*ơi\\*** (1 phút 30 giây)\n\nLời bài hát:\n\n**Đoạn 1**\n\nMẹ ơi"
MADE = f"Bài nhạc đã được tạo, bạn có thể xin làm lại.\n\n{SONG}"
ALL = CreationFlags(documents=True, image=True, music=True)


@pytest.mark.parametrize(
    "text",
    [
        "Làm lại với giọng nam nhé",
        "tao lai voi giong nam",
        "Đổi lời đoạn 2",
        "Cho dài 2 phút nhé",
        "Make it slower",
        "Sửa đoạn 2 trong file cho ngắn hơn",
        "Cho mình bản phân tích dữ liệu này",
        "Cảm ơn nhé",
    ],
)
def test_after_a_song_the_tool_is_offered_but_not_requested(text):
    """Whether a message changes the song is for the model: the host asks for nothing."""
    flags = ALL.for_request(text, MADE)
    assert flags.requested == creation_intent(text)
    assert flags.allows("music.generate") and flags.optional("music.generate")
    for other in (
        ALL.for_request(text, "Hà Nội có nhiều hồ."),
        ALL.for_request(text, "**Khởi động** (5 phút)\n\nXoay cổ tay."),
        CreationFlags(documents=True, image=True).for_request(text, MADE),
    ):
        assert not other.allows("music.generate")


def test_a_song_request_after_a_song_is_a_request():
    flags = ALL.for_request("Tạo bài hát về biển", MADE)
    assert flags.requested == {"music.generate"}
    assert not flags.optional("music.generate")
    both = ALL.for_request("Làm lại với giọng nam rồi lưu lời vào file Word", MADE)
    assert both.requested == {"doc.create_docx"} and both.allows("music.generate")


@pytest.mark.parametrize(
    "text",
    [
        "Sửa đoạn 2 trong file cho ngắn hơn",
        "Sửa giọng văn trong file cho trang trọng hơn",
        "Thêm một đoạn kết vào file",
        "Bỏ đoạn cuối trong tài liệu",
        "Change the title in the document",
    ],
)
def test_a_created_file_is_still_edited_after_a_song(text):
    creating = bool(ALL.for_request(text, MADE).requested)
    assert asks_created_edit(text, ["ke-hoach.docx"], MADE, creating)


@pytest.mark.parametrize(
    "text",
    [
        "Cho mình bản phân tích dữ liệu này",
        "Làm bản thống kê doanh thu theo tháng",
        "Thêm vào bản này cột tổng rồi tính trung bình",
        "Làm lại biểu đồ này",
    ],
)
def test_data_is_still_computed_after_a_song(text):
    creating = bool(ALL.for_request(text, MADE).requested)
    assert code_intent(text, data_attachments=1, creating=creating)


@pytest.mark.parametrize(
    "block, found",
    [
        (SONG, True),
        ("**Lofi** (45 giây)", True),
        ("**Lofi** (2 phút)\n\nBạn muốn bài dài 5 phút, nhưng chỉ được 2 phút.", True),
        ("**Khởi động** (5 phút)\n\nXoay cổ tay.\n\n**Chạy** (10 phút)\n\nĐều.", False),
        ("Phần **mở bài** (1 phút)", False),
    ],
)
def test_only_the_hosts_song_block_is_a_song(block, found):
    assert split_song(f"Xong.\n\n{block}") == (
        ("Xong.\n\n", block) if found else (f"Xong.\n\n{block}", "")
    )


def test_what_was_offered_is_read_before_the_lyrics():
    """Long lyrics never push the offer out of reach, and nothing in them is an offer."""
    lyrics = "\nTôi có thể tạo một file Excel" + "\nla la" * 900
    file = f"Xong. Bạn có muốn mình lưu lời vào file Word không?\n\n{SONG}{lyrics}"
    assert kinds("Có, làm đi", file) == {"doc.create_docx"}
    again = f"Bạn có muốn mình làm lại với phong cách khác không?\n\n{SONG}"
    assert ALL.for_request("Có, làm đi", again).allows("music.generate")


def test_a_short_yes_takes_the_offer_of_a_song():
    offer = "Mình có thể sáng tác một bài hát về Hà Nội cho bạn. Bạn có muốn không?"
    assert kinds("Có, làm đi", offer) == {"music.generate"}
    assert kinds("co, lam di", offer) == {"music.generate"}
    assert kinds("Hà Nội có gì đẹp?", offer) == frozenset()


def test_without_the_flag_nothing_changes():
    for text in (*ASKED, *NOT_ASKED):
        assert kinds(text, music=False) == creation_intent(text), text
        assert "music.generate" not in creation_intent(text)


@pytest.mark.parametrize(
    "text",
    [
        "tạo cho " * 4000,
        "tạo cho a b c d e " * 2000,
        "make me a " * 4000,
        "một bài hát " * 3000,
        "cho tôi một bài hát về " * 1500,
        "tạo" + " " * 20000 + "nhạc",
        "tao cho toi mot bai nhac " * 1000,
        "tạo nhạc có " * 3000,
        "write a song and " * 3000,
        "tạo ảnh, một bài " * 3000,
        "tạo ảnh và một bài hát, " * 1500,
    ],
)
def test_a_long_message_is_read_quickly(text):
    started = time.perf_counter()
    ALL.for_request(text, MADE)
    split_song("**a** (" * 3000 + "\n" * 3000)
    assert time.perf_counter() - started < 1.5


@pytest.mark.parametrize("value", ["", "  \n ", None, 7])
def test_empty_or_other_values_ask_for_nothing(value):
    assert music_intent(value)[0] is False


def test_a_song_stays_changeable_after_a_few_short_words():
    """ "Hay quá, cảm ơn bạn" between a song and its change took the tool away."""
    for recent, offered in ((("Vâng.", MADE), True), (("Vâng.", "Dạ."), False)):
        flags = ALL.for_request("Đổi sang giọng nam trầm", "Vâng.", recent)
        assert flags.optional("music.generate") is offered
        assert flags.allows("music.generate") is offered
        assert flags.requested == frozenset()
