"""Plain image requests, with and without accents (ADR-226 §14)."""

import pytest

from src.application.services.creation_intent import creation_intent

IMAGE = "image.generate"


@pytest.mark.parametrize(
    "text",
    [
        "Tạo cho tôi 1 bức ảnh con mèo",
        "Tạo cho tôi ảnh hoàng hôn trên biển",
        "Tạo cho tôi tranh phong cảnh làng quê",
        "Tạo hình nền điện thoại",
        "Tạo wallpaper vũ trụ cho điện thoại",
        "tạo giúp mình poster ca nhạc",
        "Minh họa cảnh rừng thu cho tôi",
        "minh hoạ giúp mình một nhân vật hiệp sĩ",
        # Without accents.
        "tao cho toi 1 buc anh con meo",
        "tao cho anh 1 buc anh con meo",
        "tao cho toi anh hoang hon tren bien",
        "tao cho toi tranh phong canh",
        "tao anh con cho",
        "tao hinh con cho",
        "thiet ke cho toi poster ca nhac",
        "ve cho toi con rong",
        "ve con meo",
        "ve chan dung mot co gai",
        "toi muon ve con rong",
        "hay ve mot buc tranh lang que",
    ],
)
def test_a_plain_request_asks_for_an_image(text):
    assert creation_intent(text) == {IMAGE}


@pytest.mark.parametrize(
    "text",
    [
        "Hình nền này đẹp không",
        "Tạo poster bằng PowerPoint",
        "Tạo trang HTML cho poster ca nhạc",
        "Minh họa thuật toán quicksort",
        "Minh họa cảnh báo bằng ví dụ",
        "Cho ví dụ minh họa cảnh báo lỗi",
        "Viết code minh họa nhân vật di chuyển",
        "Tìm hình minh họa nhân vật Tấm",
        # Without accents: "anh" is also a person, English or "ảnh hưởng"; "ve" is also "về".
        "tao cho anh file word",
        "tao giup anh bang luong",
        "tao file word co hinh anh con meo",
        "tao hinh thuc thanh toan moi",
        "trung tam anh ngu o dau",
        "dich sang tieng anh",
        "anh huong cua mua toi lua",
        "lam anh huong toi ai",
        "mo ta buc anh nay",
        "gui anh nay cho toi",
        "ve cho toi bieu do doanh thu",
        "ve giup minh mot so do quy trinh",
        "ve con nguoi viet nam",
        "ve viec tao file",
        "viet bai ve con meo",
        "tom tat bai bao ve canh dong",
        "da ve cho toi roi",
        "dung ve con meo",
        "lam the nao de ve con meo",
    ],
)
def test_other_messages_do_not_ask_for_an_image(text):
    assert IMAGE not in creation_intent(text)
