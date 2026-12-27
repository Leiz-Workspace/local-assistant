"""Which sentences ask for a new song (ADR-233): word order, polite forms, no diacritics, English."""

import time

import pytest

from src.application.services.creation_intent import creation_intent, music_intent
from src.application.services.tool_registry import CreationFlags

ASKED = (
    "Tạo một bài nhạc về mùa thu Hà Nội",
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
)
NOT_ASKED = (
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
    ],
)
def test_a_long_message_is_read_quickly(text):
    started = time.perf_counter()
    music_intent(text)
    assert time.perf_counter() - started < 1.5


@pytest.mark.parametrize("value", ["", "  \n ", None, 7])
def test_empty_or_other_values_ask_for_nothing(value):
    assert music_intent(value)[0] is False
