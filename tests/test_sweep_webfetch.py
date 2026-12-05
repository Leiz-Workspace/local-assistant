"""Regression tests for static web text extraction, Content-Type parameters and the Mojeek fallback."""

import logging
from urllib.parse import parse_qs

import pytest
from test_searxng_search import fallback_body, body, fixture_adapter
from test_web_fetch_service import FixtureHTTP, page

from src.application.services.web_fetch_policy import (
    ERROR_CODES,
    WebFetchError,
    representation,
)
from src.infrastructure.searxng_search import SearxNGError
from src.infrastructure.static_web_text import extract_static
from src.infrastructure.web_fetch import BoundedWebFetcher

URL = "https://example.org/article"
WEBFORMS = (
    "<html><head><title>Cổng thông tin</title></head><body>"
    "<form id='form1' method='post'><h1>Thông báo</h1><p>Hạn nộp hồ sơ 15/12.</p></form>"
    "</body></html>"
)


def extract(body_text, media="text/html", encoding="utf-8"):
    """Extract one authored page from a fixed public source URL."""
    return extract_static(body_text.encode(), media, encoding, URL)


def test_webforms_page_keeps_the_text_inside_its_form():
    """ASP.NET WebForms and SharePoint wrap the whole page in one <form>."""
    assert extract(WEBFORMS) == (
        "Cổng thông tin",
        "Thông báo Hạn nộp hồ sơ 15/12.",
        None,
    )


def test_webforms_page_with_outside_text_keeps_both():
    title, text, _ = extract(
        "<html><body><form id='aspnetForm'><p>Thông báo mới.</p></form>"
        "<p>Bản quyền 2026</p></body></html>"
    )
    assert title is None and text == "Thông báo mới. Bản quyền 2026"


def test_form_controls_and_scripts_are_still_removed():
    _, text, _ = extract(
        "<html><body><form><label>Họ tên</label><input value='input-value'>"
        "<select><option>option-a</option><option>option-b</option></select>"
        "<textarea>draft-text</textarea><button>Gửi đi</button>"
        "<script>private-script</script><p>Hạn nộp</p></form>tail</body></html>"
    )
    assert text == "Họ tên Hạn nộp tail"


def test_button_label_outside_a_form_is_kept():
    """Bootstrap accordions put the FAQ question in a <button> outside any form."""
    _, text, _ = extract(
        "<html><body><div class='accordion'><button class='accordion-button'>"
        "Hồ sơ cần những gì?</button><div>Bản sao CCCD.</div></div></body></html>"
    )
    assert text == "Hồ sơ cần những gì? Bản sao CCCD."


def test_inline_select_outside_a_form_keeps_its_text():
    _, text, _ = extract(
        "<html><body><p>Chọn tỉnh: <select><option>Hà Nội</option></select></p>"
        "<textarea>ghi chú</textarea></body></html>"
    )
    assert text == "Chọn tỉnh: Hà Nội ghi chú"


def test_controls_nested_deep_inside_a_form_are_removed():
    _, text, _ = extract(
        "<html><body><form><div><p>Câu hỏi <button>Mở</button>"
        "<span><select><option>opt</option></select></span></p></div></form>"
        "<button>Ngoài form</button></body></html>"
    )
    assert text == "Câu hỏi Ngoài form"


def test_a_form_of_only_controls_reports_empty_text_not_too_much_text():
    with pytest.raises(WebFetchError) as caught:
        extract(
            "<html><body><form><input value='x'><button>Gửi</button></form></body></html>"
        )
    assert caught.value.code == "web_fetch_text_empty"


def test_empty_text_code_is_a_known_fetch_code():
    """An unknown code would be reported as web_fetch_internal."""
    assert "web_fetch_text_empty" in ERROR_CODES
    assert WebFetchError("web_fetch_text_empty").code == "web_fetch_text_empty"


@pytest.mark.parametrize("section", ["article", "main"])
def test_article_or_main_header_keeps_the_headline(section):
    _, text, _ = extract(
        f"<html><body><header>site-header</header><{section}><header><h1>Tiêu đề bài</h1>"
        f"<nav>section-nav</nav></header><p>Nội dung.</p></{section}></body></html>"
    )
    assert text == "Tiêu đề bài Nội dung."


def test_page_level_header_is_still_removed():
    _, text, _ = extract(
        "<html><body><div><header>site-header</header></div><p>Nội dung.</p></body></html>"
    )
    assert text == "Nội dung."


@pytest.mark.parametrize(
    "title", ["<title></title>", "<title> </title>", "<title>\n\t</title>"]
)
def test_empty_title_is_absent_metadata_not_a_refused_page(title):
    assert extract(
        f"<html><head>{title}</head><body><p>Nội dung đọc được.</p></body></html>"
    ) == (None, "Nội dung đọc được.", None)


def test_title_whitespace_is_normalized():
    title, _, _ = extract(
        "<html><head><title>  Tiêu \n đề  </title></head><body>x</body></html>"
    )
    assert title == "Tiêu đề"


def test_over_budget_title_is_still_refused():
    with pytest.raises(WebFetchError, match="web_fetch_text_limit"):
        extract(
            "<html><head><title>" + "x" * 1025 + "</title></head><body>x</body></html>"
        )


@pytest.mark.parametrize(
    "value,expected",
    [
        ("text/html; charset=utf-8;", ("text/html", "utf-8")),
        ("text/html;charset=UTF-8; ", ("text/html", "utf-8")),
        ("text/html;", ("text/html", "utf-8")),
        ("text/html; ; charset=utf-8", ("text/html", "utf-8")),
        ("text/plain; charset=us-ascii;", ("text/plain", "ascii")),
    ],
)
def test_empty_content_type_parameters_are_skipped(value, expected):
    """RFC 9110 allows empty parameters; PHP sites often send a trailing semicolon."""
    assert representation((("content-type", value),)) == expected


@pytest.mark.parametrize(
    "value,code",
    [
        ("text/html; charset", "web_fetch_encoding_unsupported"),
        ("text/html; charset=latin1;", "web_fetch_encoding_unsupported"),
        (
            "text/html; charset=utf-8; charset=utf-8;",
            "web_fetch_encoding_unsupported",
        ),
        ("text/html; charset=", "web_fetch_encoding_unsupported"),
        ("; charset=utf-8", "web_fetch_media_unsupported"),
    ],
)
def test_other_content_type_faults_are_still_refused(value, code):
    with pytest.raises(WebFetchError, match=code):
        representation((("content-type", value),))


def test_meta_content_type_with_trailing_semicolon_is_read():
    meta = "<meta http-equiv='Content-Type' content='text/html; charset=utf-8;'>"
    assert extract(
        f"<html><head>{meta}</head><body><p>Tiếng Việt</p></body></html>"
    ) == (None, "Tiếng Việt", None)


def test_meta_content_type_with_unsupported_charset_is_still_refused():
    meta = "<meta http-equiv='Content-Type' content='text/html; charset=latin1;'>"
    with pytest.raises(WebFetchError, match="web_fetch_encoding_unsupported"):
        extract(f"<html><head>{meta}</head><body>Text</body></html>")


@pytest.mark.asyncio
async def test_fetcher_reads_webforms_page_with_trailing_semicolon_header():
    http = FixtureHTTP(
        [
            page(
                body=WEBFORMS.encode(),
                headers=(("content-type", "text/html; charset=UTF-8;"),),
            )
        ]
    )
    result = await BoundedWebFetcher(client=http).fetch("https://example.org/")
    assert result.title == "Cổng thông tin"
    assert result.text == "Thông báo Hạn nộp hồ sơ 15/12."


@pytest.mark.asyncio
async def test_fetcher_reports_empty_body_text_with_its_own_code():
    http = FixtureHTTP(
        [page(body=b"<html><body><form><input value='x'></form></body></html>")]
    )
    with pytest.raises(WebFetchError) as caught:
        await BoundedWebFetcher(client=http).fetch("https://example.org/")
    assert caught.value.code == "web_fetch_text_empty"


def refused_rows(kind, payload=None):
    """Make every row of a page one the adapter refuses."""
    payload = payload if payload is not None else body(2)
    for row in payload["results"]:
        if kind == "plain_http":
            row["url"] = row["url"].replace("https://", "http://")
        else:
            row["content"] = ""
    return payload


def engines_asked(requests):
    return [parse_qs(item.content.decode())["engines"][0] for item in requests]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["plain_http", "empty_snippet"])
async def test_yandex_page_of_only_refused_rows_falls_back_to_mojeek(kind, caplog):
    caplog.set_level(logging.INFO)
    adapter, requests, _ = fixture_adapter(
        payload=refused_rows(kind), fallback=fallback_body()
    )
    result = await adapter.search(query="atlas", max_results=5)
    assert [hit.url for hit in result.hits] == [
        f"https://example.net/{index}" for index in range(3)
    ]
    assert engines_asked(requests) == ["yandex", "mojeek"]
    assert all(stream.closed for stream in adapter.streams)
    assert "search_searxng_fallback engine=mojeek reason=searxng_rows_refused" in (
        caplog.text
    )
    assert "atlas" not in caplog.text


@pytest.mark.asyncio
async def test_refused_yandex_rows_stay_invalid_when_mojeek_is_unavailable():
    adapter, requests, _ = fixture_adapter(payload=refused_rows("plain_http"))
    with pytest.raises(SearxNGError, match="searxng_response_invalid"):
        await adapter.search(query="atlas", max_results=5)
    assert engines_asked(requests) == ["yandex", "mojeek"]


@pytest.mark.asyncio
async def test_refused_rows_from_both_engines_stay_invalid():
    adapter, requests, _ = fixture_adapter(
        payload=refused_rows("plain_http"),
        fallback=refused_rows("empty_snippet", fallback_body(2)),
    )
    with pytest.raises(SearxNGError, match="searxng_response_invalid"):
        await adapter.search(query="atlas", max_results=5)
    assert engines_asked(requests) == ["yandex", "mojeek"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["plain_http", "empty_snippet"])
async def test_refused_yandex_rows_stay_invalid_when_mojeek_has_no_hit(kind):
    """Yandex found rows the adapter refused: that is not "no sources"."""
    adapter, requests, _ = fixture_adapter(
        payload=refused_rows(kind), fallback=fallback_body(0)
    )
    with pytest.raises(SearxNGError, match="searxng_response_invalid"):
        await adapter.search(query="atlas", max_results=5)
    assert engines_asked(requests) == ["yandex", "mojeek"]
    assert all(stream.closed for stream in adapter.streams)


@pytest.mark.asyncio
async def test_empty_yandex_page_with_empty_mojeek_page_still_reports_no_hits():
    """Without refused rows an empty answer from both engines stays a truthful 0-hit result."""
    adapter, requests, _ = fixture_adapter(payload=body(0), fallback=fallback_body(0))
    result = await adapter.search(query="atlas", max_results=5)
    assert result.hits == ()
    assert engines_asked(requests) == ["yandex", "mojeek"]


@pytest.mark.asyncio
async def test_malformed_yandex_response_does_not_fall_back():
    """A response that is wrong as a whole comes from the instance, not from Yandex's rows."""
    payload = body(2)
    payload["query"] = "other"
    adapter, requests, _ = fixture_adapter(payload=payload, fallback=fallback_body())
    with pytest.raises(SearxNGError, match="searxng_response_invalid"):
        await adapter.search(query="atlas", max_results=5)
    assert engines_asked(requests) == ["yandex"]
