"""Read the shape of a new picture from the user's words (ADR-226 §18).

The image model draws the size it is given, so "ảnh dọc" came back square. Only plain words about
the frame count: "đi dọc bờ biển" is a place and "đọc sách" is reading.
"""

import re
import unicodedata

STEP = 64
_NOUN = (
    r"(?:ảnh|hình|tranh|bức|tấm|poster|nền|khổ|khung|khung hình|kiểu|chiều|dạng|bản)"
)
_TALL = re.compile(
    rf"\b{_NOUN} (?:chữ nhật )?(?:thẳng )?(?:đứng|dọc)\b(?! (?:theo|bờ|đường|sông|biển|phố))|"
    r"\b(?:portrait|vertical) (?:picture|image|photo|orientation|format|poster)\b|"
    r"\bin portrait\b|\bvertical(?:ly)?\s*[,.]?$",
    re.IGNORECASE,
)
_WIDE = re.compile(
    rf"\b{_NOUN} (?:chữ nhật )?(?:nằm )?ngang\b|"
    r"\blandscape (?:orientation|format|mode)\b|\b(?:horizontal|wide) (?:picture|image|photo|"
    r"format|poster)\b|\b(?:ảnh bìa facebook|banner|panorama)\b",
    re.IGNORECASE,
)
_LONG_TALL = re.compile(
    r"(?<![\d:])9\s?[:x/]\s?16(?![\d:])|\b(?:hình|ảnh) nền (?:cho )?(?:điện thoại|iphone)\b|"
    r"\bphone wallpaper\b|\b(?:story|reels?|tiktok)\b",
    re.IGNORECASE,
)
_LONG_WIDE = re.compile(
    r"(?<![\d:])16\s?[:x/]\s?9(?![\d:])|\b(?:hình|ảnh) nền (?:cho )?(?:máy tính|laptop|desktop|"
    r"pc)\b|\bdesktop wallpaper\b|\bthumbnail\b",
    re.IGNORECASE,
)
# A message typed without diacritics; "anh doc sach" is a picture of someone reading.
_PLAIN = (
    (
        re.compile(
            r"\b(?:anh|hinh|tranh|kho|khung) doc\b(?! (?:sach|bao|truyen|thu|theo|bo))"
        ),
        "tall",
    ),
    (re.compile(r"\b(?:anh|hinh|tranh|kho|khung) (?:nam )?ngang\b"), "wide"),
    (re.compile(r"\b(?:anh|hinh) nen dien thoai\b"), "long_tall"),
    (re.compile(r"\b(?:anh|hinh) nen (?:may tinh|laptop)\b"), "long_wide"),
)
_SHARES = {"tall": (3, 4), "wide": (4, 3), "long_tall": (9, 16), "long_wide": (16, 9)}


def picture_shape(text):
    """The asked shape ("tall", "wide", "long_tall", "long_wide"), or None for the default."""
    text = " ".join(unicodedata.normalize("NFC", str(text or "")).split())
    for pattern, shape in (
        (_LONG_TALL, "long_tall"),
        (_LONG_WIDE, "long_wide"),
        (_TALL, "tall"),
        (_WIDE, "wide"),
    ):
        if pattern.search(text):
            return shape
    if text.isascii():
        for pattern, shape in _PLAIN:
            if pattern.search(text.lower()):
                return shape
    return None


def shaped_size(size, text):
    """``size`` in the shape the text asks for, never larger than it; only a square is changed."""
    shape = picture_shape(text)
    if shape is None or size is None or size[0] != size[1]:
        return size
    width, height = _SHARES[shape]
    long = max(width, height)
    return tuple(round(size[0] * side / long / STEP) * STEP for side in (width, height))
