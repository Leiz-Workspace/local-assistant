"""The search relevance gate keeps only hits that share topic words with the query.

Live 2026-12-05: "3 cuốn sách hay về lịch sử Việt Nam" got "3 - Wikipedia" and a loan
calculator from the Bing engine; the model then filled the authors from memory and cited the
unrelated pages. A hit must now share at least half of the query's topic words (rounded up);
stopwords, single characters and case do not count.
"""

import unicodedata

import pytest

from src.application.services.search_pipeline import query_terms, relevant_hit

BOOKS = "3 cuốn sách hay về lịch sử Việt Nam"


def test_query_terms_drop_stopwords_digits_of_one_character_and_case():
    assert query_terms(BOOKS) == {"cuốn", "sách", "lịch", "sử", "việt", "nam"}
    assert query_terms("The History OF Rome") == {"history", "rome"}


def test_decomposed_vietnamese_matches_composed_text():
    decomposed = unicodedata.normalize("NFD", "Lịch sử Việt Nam")
    assert query_terms(decomposed) == {"lịch", "sử", "việt", "nam"}
    assert relevant_hit(BOOKS, decomposed, "", "https://example.org/a")


@pytest.mark.parametrize(
    ("title", "snippet", "url"),
    [
        ("3 - Wikipedia", "3 is a number", "https://en.wikipedia.org/wiki/3"),
        (
            "Loan Calculator",
            "Free online calculator",
            "https://www.calculator.net/loan-calculator.html",
        ),
        ("Sách hay", "", "https://example.org/x"),
    ],
)
def test_the_live_unrelated_hits_are_dropped(title, snippet, url):
    assert not relevant_hit(BOOKS, title, snippet, url)


def test_a_hit_on_topic_is_kept():
    assert relevant_hit(
        BOOKS,
        "Top sách lịch sử Việt Nam nên đọc",
        "Đại Việt sử ký toàn thư của Ngô Sĩ Liên",
        "https://example.vn/sach",
    )


def test_a_hit_needs_half_of_the_topic_words():
    # Live 2026-12-05: a news front page shared only "Việt Nam" with the book question.
    assert not relevant_hit(BOOKS, "Tin tức Việt Nam 24h", "", "https://thanhnien.vn/")
    assert relevant_hit(BOOKS, "Lịch sử Việt Nam", "", "https://example.org/a")
    assert relevant_hit(
        "python asyncio timeout", "Asyncio timeout guide", "", "https://x.dev"
    )
    assert not relevant_hit("python asyncio timeout", "Timeouts", "", "https://x.dev")


def test_a_short_query_needs_one_shared_word():
    assert relevant_hit("atlas", "Atlas release", "", "https://example.org")
    assert relevant_hit("giá vàng", "Giá xăng hôm nay", "", "https://example.org")
    assert not relevant_hit("atlas", "Release notes", "", "https://example.org")


def test_the_url_counts_as_hit_text():
    assert relevant_hit("python asyncio", "Docs", "", "https://docs.python.org/asyncio")


def test_a_query_of_only_stopwords_keeps_every_hit():
    assert query_terms("the of và là") == set()
    assert relevant_hit("the of và là", "Anything", "", "https://example.org")


def test_an_unspaced_script_is_matched_by_character_pairs():
    """Review 2026-12-05: a Chinese query was one token that no hit repeated exactly."""
    assert query_terms("越南历史书籍") == {"越南", "南历", "历史", "史书", "书籍"}
    assert relevant_hit(
        "越南历史书籍推荐", "越南历史的十本好书", "", "https://example.cn"
    )
    assert not relevant_hit("越南历史书籍推荐", "天气预报", "", "https://example.cn")
    assert relevant_hit("東京 天気", "東京の天気予報", "", "https://example.jp")


def test_a_mixed_query_needs_both_parts():
    assert relevant_hit("iPhone 16 价格", "iPhone 16 价格比较", "", "https://x.cn")
    assert not relevant_hit("iPhone 16 价格", "iPhone 16 review", "", "https://x.cn")
    assert not relevant_hit("iPhone 16 价格", "Samsung 价格", "", "https://x.cn")


def test_question_filler_and_particles_are_not_topic_pairs():
    assert relevant_hit(
        "请问越南历史书籍推荐什么", "越南历史的十本好书", "", "https://x.cn"
    )
    assert not query_terms("请问什么") & {"请问", "什么"}


def test_compatibility_forms_match_their_plain_forms():
    """Review 2026-12-05: full-width digits and half-width katakana never matched."""
    assert relevant_hit(
        "2026年 衆院選挙 結果", "２０２６年衆院選挙の結果", "", "https://x.jp"
    )
    assert relevant_hit("ﾃﾚﾋﾞ", "テレビ番組表", "", "https://x.jp")
    assert relevant_hit("ＡＴＬＡＳ", "Atlas release", "", "https://x.dev")


def test_a_single_character_term_matches_inside_a_longer_run():
    assert relevant_hit("东", "东京天气", "", "https://x.cn")


def test_korean_words_tolerate_attached_particles():
    assert relevant_hit(
        "한국 역사 책 추천", "한국 역사를 다룬 소설", "", "https://x.kr"
    )
    assert not relevant_hit("한국 역사 책 추천", "영화 추천", "", "https://x.kr")


def test_thai_and_devanagari_are_matched():
    assert relevant_hit("ประวัติศาสตร์ไทย", "หนังสือประวัติศาสตร์ไทยที่ดี", "", "https://x.th")
    assert not relevant_hit("ประวัติศาสตร์ไทย", "ราคาทอง", "", "https://x.th")
    assert relevant_hit("हिन्दी इतिहास", "हिन्दी इतिहास की किताबें", "", "https://x.in")


def test_underscores_separate_url_words():
    """Review 2026-12-05: a Wikipedia URL was one long token."""
    assert relevant_hit(
        "history of vietnam",
        "Docs",
        "",
        "https://en.wikipedia.org/wiki/History_of_Vietnam",
    )


def test_a_character_cut_out_of_a_word_by_a_filler_is_not_a_term():
    assert not relevant_hit("現在の東京の天気", "発現遺伝子の研究", "", "https://x.jp")
    assert not relevant_hit("いのちの電話", "今日の天気はいい", "", "https://x.jp")
    assert not relevant_hit("现在几点", "发现新大陆", "", "https://x.cn")
    assert relevant_hit("现在几点", "北京时间现在几点", "", "https://x.cn")
    assert relevant_hit("猫", "猫の写真", "", "https://x.jp")
