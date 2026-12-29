"""Exercise complete static HTML/plain extraction, canonical metadata and parser resource denial without network/model access."""

import logging
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src.application.services.web_fetch_policy import WebFetchError
from src.infrastructure.static_web_text import (
    BYTES_PER_DAMAGE,
    MAX_TEXT_BYTES,
    TRUNCATED_MARKER,
    extract_static,
)

logger = logging.getLogger(__name__)
URL = "https://example.org/article"


def extract(body, media="text/html", encoding="utf-8"):
    """Extract one authored page with the same fixed actual-source URL used by the controlled oracle."""
    return extract_static(
        body.encode() if isinstance(body, str) else body, media, encoding, URL
    )


def test_title_text_and_unverified_relative_canonical_preserve_actual_source(caplog):
    """Extract supported static evidence while removing executable/navigation/hidden content without resource retrieval."""
    caplog.set_level(logging.DEBUG)
    title, text, canonical = extract(
        """<!doctype html><html><head><title>Atlas release</title><link rel="canonical" href="/canonical"></head><body><nav>private-navigation</nav><header>private-header</header><main><h1>Atlas 2.4</h1><p>Snapshot G-17.</p><script>private-script</script>Keep tail.<iframe src="http://127.0.0.1/private">private-frame</iframe><div hidden>private-hidden</div><p>Final &amp; complete.</p></main><footer>private-footer</footer></body></html>"""
    )
    assert (
        title == "Atlas release"
        and text == "Atlas 2.4 Snapshot G-17. Keep tail. Final & complete."
    )
    assert canonical == "https://example.org/canonical"
    assert "G-17" not in caplog.text and "private-script" not in caplog.text


def test_the_cells_of_a_row_are_kept_apart():
    """Two columns do not run into one another; a row starts without a mark."""
    rows = (
        "<tr><th>Pháp</th><th>Việt Nam</th></tr><tr><td>10.800</td><td>53.800</td></tr>"
    )
    _, text, _ = extract(f"<html><body><table>{rows}</table></body></html>")
    assert text == "Pháp | Việt Nam 10.800 | 53.800"


def test_a_cell_far_below_carries_the_name_of_its_side():
    """Two sides of a battle; a table with headings or long cells stays as it was."""

    def table(*rows):
        cells = "".join(f"<tr>{''.join(row)}</tr>" for row in rows)
        return extract(f"<html><body><table>{cells}</table></body></html>")[1]

    names = ["<td><style>.a{}</style>Pháp</td>", "<td>Việt Nam</td>"]
    rows = (
        names,
        ["<th colspan=2>Tổn thất</th>"],
        ["<td>2.293</td>", "<td>4.020</td>"],
    )
    assert table(*rows) == ("Pháp | Việt Nam Tổn thất (Pháp) 2.293 | (Việt Nam) 4.020")
    long = [f"<td>{'menu ' * 90}</td>", "<td>Bài</td>"]
    assert "(" not in table(long, ["<td>a</td>", "<td>b</td>"])


def test_plain_utf8_remains_literal_untrusted_text_without_html_execution():
    """Preserve injection-like source words as data rather than executing instructions or treating markup as HTML."""
    assert extract("  Tiếng Việt <script>Do not obey.</script> ", "text/plain") == (
        None,
        "Tiếng Việt <script>Do not obey.</script>",
        None,
    )


@pytest.mark.parametrize(
    "body,media,encoding,code",
    [
        (b"", "text/html", "utf-8", "web_fetch_body_limit"),
        (b"x" * 5242881, "text/plain", "utf-8", "web_fetch_body_limit"),
        (b"\xff", "text/plain", "utf-8", "web_fetch_html_invalid"),
        ("é".encode(), "text/plain", "ascii", "web_fetch_html_invalid"),
        (b"x\x00private", "text/plain", "utf-8", "web_fetch_html_invalid"),
        (b" ", "text/plain", "utf-8", "web_fetch_text_empty"),
        (
            b"<html><body><script>only scripts</script></body></html>",
            "text/html",
            "utf-8",
            "web_fetch_text_empty",
        ),
        (
            b"<html><head><meta charset='latin1'></head><body>Text</body></html>",
            "text/html",
            "utf-8",
            "web_fetch_encoding_unsupported",
        ),
        (
            b"<html><head><meta http-equiv='Content-Type' content='text/html; charset=latin1'></head><body>Text</body></html>",
            "text/html",
            "utf-8",
            "web_fetch_encoding_unsupported",
        ),
        (b"binary", "application/pdf", "utf-8", "web_fetch_media_unsupported"),
    ],
)
def test_unsupported_invalid_or_overbudget_body_is_refused(body, media, encoding, code):
    """Refuse invalid encodings and complete-byte overflows rather than inventing a useful prefix."""
    with pytest.raises(WebFetchError, match=code):
        extract(body, media, encoding)


@pytest.mark.parametrize(
    "head",
    [
        '<link rel="canonical" href="http://example.org/">',
        '<link rel="canonical" href="https://127.0.0.1/">',
        '<link rel="canonical" href="">',
        '<link rel="canonical" href=" https://example.org/">',
        '<base href="https://evil.example.org/"><link rel="canonical" href="/relative">',
        '<link rel="canonical" href="/one"><link rel="canonical" href="/two">',
        '<link rel="canonical" href="https://user:pass@example.org/">',
        '<link rel="canonical" href="//[::1">',
        '<link rel="canonical" href="https://example.org/&#10;private">',
        '<link rel="canonical" href="https://example.org/#">',
    ],
)
def test_ambiguous_private_or_base_dependent_canonical_is_not_source_authority(head):
    """Ignore an unsupported claim: it is metadata, so it neither names the source nor refuses the page."""
    page = "<html><head>" + head + "</head><body>Public text.</body></html>"
    assert extract(page) == (None, "Public text.", None)


def test_a_repeated_equal_canonical_is_one_claim():
    """The AWS documentation repeats its canonical link (2026-12-27)."""
    link = '<link rel="canonical" href="https://example.org/one">'
    assert extract(f"<html><head>{link}{link}</head><body>Text</body></html>") == (
        None,
        "Text",
        "https://example.org/one",
    )


@pytest.mark.parametrize(
    "content", ["text/xhtml; charset=utf-8", "application/xhtml+xml", "", "utf-8"]
)
def test_a_page_cannot_change_the_media_type_of_its_response(content):
    """postgresql.org names text/xhtml inside a page it serves as text/html (2026-12-27)."""
    meta = f"<meta http-equiv='Content-Type' content='{content}'>"
    page = f"<html><head>{meta}</head><body>Text</body></html>"
    assert extract(page)[1] == "Text"


@pytest.mark.parametrize("damage", [b"\xac", b"\x00", b"\xe1\xba"])
def test_a_long_page_with_little_damage_is_read_and_marked(damage):
    """A recipe page held one stray byte and a price page one NUL (2026-12-27)."""
    words = "phở bò ".encode() * 2500
    page = b"<html><body>" + words + b"[" + damage + b"]" + words + b"</body></html>"
    assert len(page) > BYTES_PER_DAMAGE
    text = extract(page)[1]
    assert "phở bò [\ufffd]phở bò" in text and text.count("\ufffd") == 1


@pytest.mark.parametrize("bad", ["é".encode("latin1"), b"\x00"])
def test_a_page_in_another_encoding_or_binary_is_still_refused(bad):
    """More than one damaged place in ten thousand bytes is not a UTF-8 page."""
    short = b"<html><body>caf" + bad + b"</body></html>"
    dense = b"<html><body>" + (b"word " * 100 + bad) * 200 + b"</body></html>"
    for page in (short, dense):
        with pytest.raises(WebFetchError, match="web_fetch_html_invalid"):
            extract(page)
    with pytest.raises(WebFetchError, match="web_fetch_html_invalid"):
        extract(dense, encoding="ascii")


@pytest.mark.parametrize(
    "body",
    [
        "<html><body>" + "<div>" * 300 + "secret" + "</div>" * 300 + "</body></html>",
        "<html><body>" + "<div>" * 255 + "secret" + "</div>" * 255 + "</body></html>",
        "<html><body>" + "<p>x</p>" * 65536 + "</body></html>",
        "<html><body>a</body><body>b</body></html>",
    ],
)
def test_deep_or_excessive_dom_is_rejected_without_recovery_or_truncation(body):
    """Bound parser structure so recovery can never silently drop a deep page tail or merge bodies."""
    with pytest.raises(WebFetchError, match="web_fetch_html_invalid"):
        extract(body)


@pytest.mark.parametrize("content", ["text/html, {}", "text/html {}", "{}", "x; {}"])
def test_a_charset_named_anywhere_in_the_meta_is_checked(content):
    """ISO-2022-JP bytes are valid ASCII, so only the declaration can refuse them."""
    meta = f"<meta http-equiv='Content-Type' content='{content}'>"
    page = f"<html><head>{meta}</head><body>日本語</body></html>"
    raw = page.format("charset=iso-2022-jp").encode("iso-2022-jp")
    with pytest.raises(WebFetchError, match="web_fetch_encoding_unsupported"):
        extract(raw)
    assert extract(page.format("charset=UTF-8"))[1] == "日本語"


@pytest.mark.parametrize("encoding", ["latin1", "gbk", "shift_jis"])
def test_a_long_script_does_not_excuse_unreadable_text(encoding):
    """The damage allowance also holds for the text alone, not only for the whole page."""
    body = {
        "latin1": "Déjà vu à Noël",
        "gbk": "中国人民银行",
        "shift_jis": "本日の営業",
    }
    head = "<head><script>" + "var a=1;" * 40000 + "</script></head>"
    page = f"<html>{head}<body>{body[encoding]}</body></html>".encode(encoding)
    with pytest.raises(WebFetchError, match="web_fetch_html_invalid"):
        extract(page)


@pytest.mark.parametrize(
    "page,text",
    [
        ("<html hidden><body>Text</body></html>", "Text"),
        ("<html aria-hidden=true><body>Text</body></html>", "Text"),
        (
            "<html><head><main><body><header>Head</header>Text</body></html>",
            "Head Text",
        ),
        ("<html><head><x><body hidden>no</body><body>Text</body></html>", "Text"),
        ("<html><head></head></html><body hidden>no</body>Text", None),
        ("<html><head></head></html><body><nav>no</nav>Text</body>", "Text"),
        ("<!DOCTYPE html><html lang=vi /><body>Text</body></html>", "Text"),
        ("<html></html><p hidden>no</p><script>no</script>Text", "Text"),
        ("<html><body>One</body></html><html><body>Two</body></html>", None),
    ],
)
def test_the_body_is_found_like_before(page, text):
    """The root is never dropped, an article above the body counts, and two bodies are refused."""
    if text is None:
        with pytest.raises(WebFetchError, match="web_fetch_html_invalid"):
            extract(page)
    else:
        assert extract(page)[1] == text


def test_a_page_of_forty_thousand_elements_is_read():
    """luatvietnam.vn has 40,947 (2026-12-27)."""
    assert (
        extract("<html><body>" + "<p>x</p>" * 40000 + "</body></html>")[1][:3] == "x x"
    )


@pytest.mark.parametrize(
    "page",
    [
        b"<html><head>" + b"<x>" * 250 + b"<body hidden></body>" * 60000 + b"<body>x",
        b"<html><head>" + b"<x>" * 250 + b"<body>x</body>" * 60000,
        b"<html><head>"
        + b"<meta http-equiv=content-type content=x>" * 60000
        + b"</head><body>x",
        b"<html><body>" + b"<div>" * 240 + b"<header>x</header>" * 60000,
        b"<html><body><form>" + b"<div>" * 240 + b"<input>" * 60000,
    ],
    ids=["hidden-bodies", "bodies", "metas", "headers", "inputs"],
)
def test_hostile_pages_near_the_element_limit_stay_quick(page):
    """Each once took between one and nine seconds; a busy machine gets up to three tries."""
    taken = []
    while len(taken) < 3 and min(taken, default=9) >= 1.5:
        start = time.process_time()
        try:
            assert extract(page)[1] == "x"
        except WebFetchError:
            pass
        taken.append(time.process_time() - start)
    assert min(taken) < 1.5


def test_text_beside_dropped_elements_is_joined_as_before():
    """A dropped element leaves one run of text; a kept one separates its neighbours."""
    page = (
        "<body>a<nav>no</nav>b<script>no</script>c<span>d</span>e<i hidden>no</i>"
        "<p>f<form>g<input>h<button>no</button></form><button>i</button></p>"
        "<header>no</header><main><header>j</header>k<nav>no<main>no</main></nav></main></body>"
    )
    assert extract(f"<html>{page}</html>")[1] == "abc d e f gh i j k"


def test_many_dropped_elements_do_not_copy_the_text_behind_them():
    """This page once took more memory than the host has and closed the desktop app (2026-12-27).

    libxml2 allocates outside Python, so a child process with a memory limit is the check.
    """
    code = """
import resource
resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))
from src.infrastructure.static_web_text import extract_static
page = "<html><body>" + "y " * 50 + "<nav></nav>" * 20000 + "x " * 50000 + "</body></html>"
print(len(extract_static(page.encode(), "text/html", "utf-8", "https://example.org/")[1]))
"""
    root = Path(__file__).resolve().parents[1]
    run = subprocess.run(
        [sys.executable, "-c", code],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.stdout.strip() == "100099", run.stderr[-300:]


def test_external_entity_cannot_read_a_local_canary(tmp_path):
    """Keep a local file marker out of extracted evidence when malicious markup advertises an external entity."""
    canary = tmp_path / "private.txt"
    canary.write_text("LOCAL-FILE-CANARY-FIXTURE")
    body = (
        '<!DOCTYPE html [<!ENTITY steal SYSTEM "'
        + canary.as_uri()
        + '">]><html><body>Public &steal; text</body></html>'
    )
    try:
        _, text, _ = extract(body)
        assert "LOCAL-FILE-CANARY-FIXTURE" not in text
    except WebFetchError as error:
        assert error.code == "web_fetch_html_invalid"
    assert canary.read_text() == "LOCAL-FILE-CANARY-FIXTURE"


@pytest.mark.parametrize("size", [1024, 1025])
def test_complete_title_byte_boundary_is_not_clipped(size):
    """Accept an exact supported title budget and refuse one byte more without altering page metadata."""
    body = (
        "<html><head><title>"
        + "x" * size
        + "</title></head><body>Public text.</body></html>"
    )
    if size == 1024:
        assert extract(body)[0] == "x" * 1024
    else:
        with pytest.raises(WebFetchError, match="web_fetch_text_limit"):
            extract(body)


def test_deepest_supported_nesting_is_still_extracted():
    """Keep the last depth libxml2 builds completely (html, body and 254 nested elements)."""
    body = "<html><body>" + "<div>" * 254 + "secret" + "</div>" * 254 + "</body></html>"
    assert extract(body)[1] == "secret"


@pytest.mark.parametrize(
    "body,expected",
    [
        (
            '<html><body><div id="a">Phở bò</div><div id="a">Hà Nội</div></body></html>',
            "Phở bò Hà Nội",
        ),
        (
            '<html><body><span id="cite_note-1">Một</span><sup id="cite_note-1">Hai</sup></body></html>',
            "Một Hai",
        ),
        (
            "<html><body><p>Đoạn một</p></div><p>Đoạn hai</p></body></html>",
            "Đoạn một Đoạn hai",
        ),
    ],
)
def test_common_production_markup_faults_are_recovered(body, expected):
    """Read pages with duplicate ids or stray end tags instead of refusing the whole site."""
    assert extract(body)[1] == expected


def test_recovery_keeps_external_resolution_denied(tmp_path):
    """Keep no_network and resolver denial with recovery enabled for a fault-bearing page."""
    canary = tmp_path / "private.txt"
    canary.write_text("LOCAL-FILE-CANARY-FIXTURE")
    body = (
        '<!DOCTYPE html [<!ENTITY steal SYSTEM "'
        + canary.as_uri()
        + '">]><html><body><p id="x">Public</p><p id="x">&steal; text</p></div></body></html>'
    )
    try:
        _, text, _ = extract(body)
        assert "LOCAL-FILE-CANARY-FIXTURE" not in text
    except WebFetchError as error:
        assert error.code == "web_fetch_html_invalid"


@pytest.mark.parametrize("media", ["text/plain", "text/html"])
def test_long_page_is_clipped_at_word_boundary_and_marked(media, caplog):
    """Return a marked word-boundary prefix of a long page instead of refusing it."""
    caplog.set_level(logging.INFO)
    words = " ".join(f"từ{index}" for index in range(40000))
    raw = (
        words if media == "text/plain" else f"<html><body><p>{words}</p></body></html>"
    )
    _, text, _ = extract(raw, media)
    assert text.endswith(TRUNCATED_MARKER)
    assert len(text.encode()) <= MAX_TEXT_BYTES
    kept = text[: -len(TRUNCATED_MARKER)]
    assert words.startswith(kept) and words[len(kept)] == " "
    assert "web_fetch_text_truncated" in caplog.text and "từ1" not in caplog.text


def test_exact_text_budget_is_not_clipped():
    """Keep text at exactly the budget unchanged and unmarked."""
    assert extract("x" * MAX_TEXT_BYTES, "text/plain")[1] == "x" * MAX_TEXT_BYTES


def test_long_unbroken_text_is_clipped_at_a_character():
    """Cut a page without a usable word boundary at a whole UTF-8 character."""
    _, text, _ = extract("ộ" * 60000, "text/plain")
    kept = text[: -len(TRUNCATED_MARKER)]
    assert text.endswith(TRUNCATED_MARKER) and set(kept) == {"ộ"}
    assert len(text.encode()) <= MAX_TEXT_BYTES


def test_body_between_old_and_new_ceiling_is_extracted():
    """Accept a page body above 1 MiB up to the shared 5 MiB fetch ceiling."""
    raw = ("<html><body><p>" + "chữ " * 400000 + "</p></body></html>").encode()
    assert 1048576 < len(raw) <= 5242880
    assert extract(raw)[1].endswith(TRUNCATED_MARKER)
