"""Terminal interface of `aevra chat`: cell widths, Markdown, colours, keys and the line editor (no terminal needed)."""

import random
import re
import unicodedata

import pytest

from apps.cli.ui import art, commands, markdown, usage, welcome, words
from apps.cli.ui.cells import cut, cut_line, line_width, visible, width, wrap
from apps.cli.ui.editor import Editor
from apps.cli.ui.formula import plain_math
from apps.cli.ui.highlight import highlight
from apps.cli.ui.keys import Decoder, Key
from apps.cli.ui.screen import Screen
from apps.cli.ui.theme import Theme, background_reply, colour_depth, nearest_256

HOSTILE = "a\x1b]0;pwned\x07b\x1b[2Jc\x9b31md\x00e\u202ef\u200bg"
SGR = re.compile(r"\x1b\[[0-9;]*m")


def plain(lines):
    """The characters of styled lines, one string for each line."""
    return ["".join(text for text, _ in line) for line in lines]


def rendered(text, cells=60):
    """Markdown as plain screen lines, empty lines between blocks included."""
    out = []
    for block in markdown.parse(text):
        out += ([""] if block.gap else []) + plain(markdown.render(block, cells))
    return [line.rstrip() for line in out]


# Cells ------------------------------------------------------------------------------------


def test_width_counts_cells_of_vietnamese_marks_and_wide_characters():
    composed, decomposed = "Tiếng Việt", unicodedata.normalize("NFD", "Tiếng Việt")
    assert len(decomposed) > len(composed)
    assert width(composed) == width(decomposed) == 10
    assert width("漢字") == 4
    assert cut("Tiếng Việt", 6) == "Tiếng…" and cut("漢字漢字", 5) == "漢字…"
    assert line_width(cut_line([("漢字", ""), ("漢字", "bold")], 5)) <= 5


def test_wrap_keeps_every_word_and_never_exceeds_the_width():
    text = "Một câu dài có **không** dấu sao và một_từ_dài_hơn_cả_dòng_cho_phép rồi hết"
    for cells in (8, 13, 30, 200):
        lines = wrap([(text, "")], cells)
        assert all(line_width(line) <= cells for line in lines)
        assert "".join(plain(lines)).replace(" ", "") == text.replace(" ", "")
    assert plain(wrap([("a\n\nb", "")], 10)) == ["a", "", "b"]
    assert plain(wrap([("if x:\n    y = 1 + 2", "")], 9)) == [
        "if x:",
        "    y = 1",
        "+ 2",
    ]
    assert all(line_width(line) <= 8 for line in wrap([(" " * 30 + "abc def", "")], 8))


# Colours ----------------------------------------------------------------------------------


def test_paint_is_the_last_escape_of_every_character():
    """Even a span that skipped every earlier check cannot send a control sequence."""
    for theme in (Theme(24, (48, 10, 36)), Theme(8), Theme(4), Theme(0)):
        painted = theme.paint([(HOSTILE + "\n\t", "accent bold"), (HOSTILE, "")])
        left = SGR.sub("", painted)
        assert all(char.isprintable() for char in left)
        assert "pwned" in left and "\\u001b]0;" in left


def test_colour_depth_and_fallbacks():
    assert colour_depth(dict(TERM="xterm-256color", COLORTERM="truecolor")) == 24
    assert colour_depth(dict(TERM="xterm-256color")) == 8
    assert colour_depth(dict(TERM="linux")) == 4
    assert colour_depth(dict(TERM="dumb")) == colour_depth({}) == 0
    assert colour_depth(dict(TERM="xterm", COLORTERM="truecolor", NO_COLOR="1")) == 0
    line = [("x", "accent bold surface")]
    assert Theme(0).paint(line) == "\x1b[1mx\x1b[0m"
    assert Theme(4).paint(line) == "\x1b[31;1mx\x1b[0m"
    assert "48;" not in Theme(24).paint(line)
    assert "48;2;" in Theme(24, (48, 10, 36)).paint(line)
    assert nearest_256((255, 0, 0)) == 196 and nearest_256((8, 8, 8)) == 232
    # A dark red stays red: its green and blue never end on different levels.
    for colour in ((90, 20, 50), (200, 40, 60), (120, 44, 52)):
        code = nearest_256(colour)
        assert code >= 232 or (code - 16) // 6 % 6 == (code - 16) % 6


def test_the_reported_background_chooses_the_colours():
    assert background_reply(b"\x1b]11;rgb:3030/0a0a/2424\x1b\\") == (48, 10, 36)
    assert background_reply(b"\x1b[?62;22c") is None
    assert Theme(24, (48, 10, 36)).dark is True
    assert Theme(24, (255, 255, 255)).dark is False
    assert Theme(24).dark is None


# Markdown ---------------------------------------------------------------------------------


def test_markdown_blocks_and_inline_styles():
    text = (
        "# Tiêu đề\n\nĐoạn **đậm** và *nghiêng*, `mã`, [trang](https://a.vn/x).\n"
        "- một\n- hai\n  - con\n\ntiếp\n\n1. bước\n\n> trích\n\n---\n- [x] xong\n- [ ] chưa"
    )
    assert rendered(text) == [
        "Tiêu đề",
        "",
        "Đoạn đậm và nghiêng, mã, trang (https://a.vn/x).",
        "",
        "• một",
        "• hai",
        "  ◦ con",
        "",
        "tiếp",
        "",
        "1. bước",
        "",
        "▎ trích",
        "",
        "─" * 60,
        "",
        "✓ xong",
        "○ chưa",
    ]
    spans = markdown.styled("a **b *c*** `d` snake_case_name 2*3*4")
    assert ("b ", "bold") in spans and ("d", "code") in spans
    assert "snake_case_name 2*3*4" in spans[-1][0]
    assert markdown.styled("*sửa `A_B` nhé.*") == [
        ("sửa ", "italic"),
        ("A_B", "code italic"),
        (" nhé.", "italic"),
    ]
    assert markdown.styled("**a** * b * 2 * 3")[-1][0] == " * b * 2 * 3"


@pytest.mark.parametrize("step", [2, 3, 4])
def test_lists_nest_the_same_for_every_indent(step):
    deep = " " * step
    text = f"- a\n{deep}- b\n{deep * 2}- c\n{deep}- d\n- e"
    assert rendered(text) == ["• a", "  ◦ b", "    ▪ c", "  ◦ d", "• e"]


def test_table_fits_the_width_and_becomes_records_when_too_narrow():
    table = (
        "| Hạng mục | Số lượng |\n|:--|--:|\n| Bút bi | 10 |\n"
        "| Vở ô ly rất dài để phải xuống dòng | 200 |\n| thiếu ô |"
    )
    for cells in (30, 50, 90):
        lines = rendered(table, cells)
        assert lines[0].startswith("╭") and lines[-1].startswith("╰")
        assert len({width(line) for line in lines}) == 1 and width(lines[0]) <= cells
    assert "│ Bút bi" in "\n".join(rendered(table, 90))
    narrow = rendered(table, 12)
    assert "╭" not in "".join(narrow) and "Hạng mục:" in " ".join(narrow)
    assert rendered("a | b\nkhông phải bảng") == ["a | b không phải bảng"] or rendered(
        "a | b\nkhông phải bảng"
    ) == ["a | b", "không phải bảng"]


def test_code_keeps_every_character_and_gets_colours():
    code = "```python\ndef f(x):\n    return 'a' * 100  # ghi chú\n```\nhết"
    lines = rendered(code, 24)
    assert lines[0] == "▎ python" and lines[-1] == "hết"
    body = "".join(line.removeprefix("▎ ") for line in lines[2:-2])
    assert body.replace(" ", "") == "return'a'*100#ghichú"
    styles = dict(highlight("def f(x): return 'a' # b", "python"))
    assert styles["def"] == "keyword" and styles["'a'"] == "string"
    assert styles["f"] == "name" and styles["# b"] == "muted italic"
    assert highlight("def x", "text") == [("def x", "")]


def test_a_growing_answer_never_changes_the_blocks_before_its_last():
    """The stream prints finished blocks for good, so they must stay as they were."""
    text = (
        "Mở đầu\nhai dòng\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n- x\n- y\n  tiếp\n\n"
        "```sh\nls -l\n\necho 1\n```\n\n> q\n\n# H\n1. a\n2. b\n\ncuối **đậm**"
    )
    before = []
    for end in range(1, len(text) + 1):
        now = markdown.parse(text[:end])
        kept = before[:-1]
        assert now[: len(kept)] == kept, text[:end]
        before = now


GROWING = (
    "Bảng giá:\n\nTên | Giá\n--- | ---\nBút | 5\nVở | 10\n\nHết.",
    "| a | b |\n|---|---|\nBút | 5\n- | 6\n\nHết.",
    "Giá\nTên | Giá\n:-- | --:\nBút | 5",
    "| x |\n|---|\n| 1 |\n| 2 |\nhết",
    "Ta có:\n\\[\nx = a\n+ b\n- c\n\\]\nvậy x.",
    "$$\n- b\n\nkhông phải công thức",
    "Một\n---\n## C#\n1. a\n\n```py\nx\n\n```\n---",
)


@pytest.mark.parametrize("text", GROWING)
def test_final_blocks_of_a_growing_answer_are_those_of_the_whole(text):
    """A cell or sign still being written never makes a printed block wrong."""
    whole = markdown.parse(text)
    for end in range(len(text) + 1):
        now, final = markdown.parse_growing(text[:end])
        assert final <= len(now) and now[:final] == whole[:final], text[:end]
    assert now == whole


def test_random_answers_stream_as_they_are_drawn_whole():
    pieces = ["| a | b |", "|---|---|", "a | b", "--- | ---", "| x |", "|---|", "- x",
              "  - z", "1. y", "```", "> q", "", "chữ", "---", "# h", "$$", "\\[", "\\]", "+ 1"]  # fmt: skip
    choose = random.Random(7)
    for _ in range(400):
        text = "\n".join(choose.choices(pieces, k=choose.randint(2, 7)))
        whole = markdown.parse(text)
        for end in range(len(text) + 1):
            now, final = markdown.parse_growing(text[:end])
            assert now[:final] == whole[:final], repr(text)


def test_code_keeps_its_signs_beside_formulas():
    for code in (
        "cp $SRC_DIR/* $DST_DIR",
        "export A=$MY_VAR:$B",
        "grep '\\(a\\)' f",
        "a `b` $x_1$",
    ):
        ticks = "``" if "`" in code else "`"
        spans = markdown.styled(f"{ticks}{code}{ticks} với `$X_1` và $y_1$")
        assert (code, "code") in spans and ("$X_1", "code") in spans
        assert spans[-1][0] == " và y₁"
    assert markdown.styled("$x_1$ \\` $y_1$") == [("x₁ ` y₁", "")]
    link = "https://a.vn/?a=$x_1&b=$y"
    assert markdown.styled(link)[0][0] == link


def test_names_with_signs_stay_whole():
    assert rendered("## Lập trình C#") == ["Lập trình C#"]
    assert rendered("## Tiêu đề ##") == ["Tiêu đề"] and rendered("# F# #") == ["F#"]
    assert rendered("biến APP__DB__HOST, a__b__c") == ["biến APP__DB__HOST, a__b__c"]
    assert markdown.styled("một __đậm__, hai") == [
        ("một ", ""),
        ("đậm", "bold"),
        (", hai", ""),
    ]


def test_a_formula_on_lines_of_its_own():
    for start, end in (("\\[", "\\]"), ("$$", "$$")):
        text = f"Ta có:\n{start}\nx = \\frac{{-b}}{{2a}}\n+ c\n{end}\nvậy"
        assert rendered(text) == ["Ta có:", "", "x = (-b)/2a + c", "", "vậy"]
    assert rendered("1. Giải \\[\nx^2\n\\] nhé") == ["1. Giải x² nhé"]


def test_other_spaces_and_joined_emoji_are_shown_as_they_look():
    assert rendered("giá 5\u202f000\u00a0đồng 👩\u200d💻") == ["giá 5 000 đồng 👩💻"]
    assert visible("a\u200db\u200bc\u202e") == "a\\u200db\\u200bc\\u202e"


def test_a_line_is_measured_as_it_will_be_written():
    """An escaped character takes six cells; the line must still fit, or old rows would stay."""
    drawn = []
    screen = Screen(drawn.append, Theme(0), 40, 10)
    for text in ("mô\u200btả " * 8, "a\x1b[2J" * 9, "5\u00a0000 " * 9, "漢\u200b" * 20):
        painted = screen.paint([(text[:9], "bold"), (text[9:], "")])
        assert 30 < width(SGR.sub("", painted)) <= 39


def test_hostile_answers_stay_text_in_every_block():
    shapes = (
        HOSTILE,
        f"# {HOSTILE}",
        f"- {HOSTILE}",
        f"> {HOSTILE}",
        f"```{HOSTILE}\n{HOSTILE}\n```",
        f"| {HOSTILE} | b |\n|---|---|\n| {HOSTILE} | `{HOSTILE}` |",
        f"[{HOSTILE}](https://a.vn/{HOSTILE})",
    )
    for text in shapes:
        for line in rendered(text, 200):
            assert all(char.isprintable() for char in line), text
        assert "\\u001b" in "\n".join(rendered(text, 200))


def test_formulas_become_plain_characters_and_money_stays():
    assert plain_math(r"$12 \times (3+4) = \frac{84}{1}$") == "12 × (3+4) = 84/1"
    assert plain_math(r"\(x^2 + y_1 \leq \sqrt{z}\)") == "x² + y₁ ≤ √z"
    assert plain_math("giá $5 và $10") == "giá $5 và $10"


# Keys -------------------------------------------------------------------------------------


def names(raw):
    """Key names of some bytes."""
    return [key.name for key in Decoder().feed(raw)]


def test_keys_of_common_terminals():
    assert names(b"\x1b[A\x1bOB\x1b[1;5C\x1b[1;3D\x1b[H\x1b[4~\x1b[3~") == [
        "up", "down", "word-right", "word-left", "home", "end", "delete",
    ]  # fmt: skip
    assert names(b"\r\n\x1b\r\x1b[13;2u\x1b[27;2;13~\x7f\t") == [
        "enter", "newline", "newline", "newline", "newline", "backspace", "tab",
    ]  # fmt: skip
    assert names(b"\x03\x04\x15\x0b\x17\x0c") == [
        "ctrl-c", "ctrl-d", "ctrl-u", "ctrl-k", "ctrl-w", "ctrl-l",
    ]  # fmt: skip


def test_split_bytes_wait_for_their_rest():
    decoder = Decoder()
    raw = "ế".encode()
    assert decoder.feed(raw[:1]) == [] and decoder.feed(raw[1:]) == [Key("text", "ế")]
    assert decoder.feed(b"\x1b") == [] and decoder.waiting
    assert decoder.feed(b"[A") == [Key("up")]
    assert decoder.feed(b"\x1b") == [] and decoder.flush() == [Key("esc")]
    assert decoder.feed(b"\x1b[200~mot\r") == [] and not decoder.waiting
    assert decoder.feed(b"hai\x1b[201~x") == [
        Key("paste", "mot\nhai"),
        Key("text", "x"),
    ]


def test_late_replies_of_the_terminal_are_not_typed_text():
    raw = b"a\x1b]11;rgb:3030/0a0a/2424\x1b\\b\x1b[?62;22cc\x1b[I"
    assert "".join(key.text for key in Decoder().feed(raw)) == "abc"


# Editor -----------------------------------------------------------------------------------


def press(editor, *keys):
    """Press keys in order."""
    for key in keys:
        editor.press(key)


def test_editor_moves_and_deletes_whole_characters():
    editor = Editor()
    editor.insert("Tie")
    editor.insert("\u0302")
    editor.insert("\u0301")
    assert editor.text == "Tiế"
    editor.insert("ng Việt")
    press(editor, "backspace", "backspace")
    assert editor.text == "Tiếng Vi"
    press(editor, "word-left")
    assert editor.cursor == 6
    press(editor, "ctrl-k", "ctrl-y", "home", "delete", "end")
    assert editor.text == "iếng Vi" and editor.cursor == 7
    press(editor, "ctrl-w")
    assert editor.text == "iếng "
    press(editor, "ctrl-u")
    assert editor.text == ""


def test_editor_refuses_control_characters():
    editor = Editor()
    editor.insert("a\x1b[2J\x00b")
    editor.paste("c\x07\ue000d")
    assert editor.value == "a[2Jbcd"


def test_pasted_spaces_line_ends_and_emoji_survive():
    editor = Editor()
    editor.paste("giá 5\u00a0000\u202fđồng\u2028xin\u3000chào 👩\u200d💻\u200b\u00ad")
    assert editor.value == "giá 5 000 đồng\nxin chào 👩\u200d💻"


def test_an_earlier_message_comes_back_as_it_was_typed():
    editor = Editor()
    typed = "\n".join(f"dòng {n}" for n in range(6))
    for line in typed.split("\n"):
        editor.insert(line)
        editor.press("newline")
    editor.press("backspace")
    assert editor.submit() == typed
    block = "\n".join("dán" for _ in range(9))
    editor.insert("xem ")
    editor.paste(block)
    draft = editor.text
    editor.remember(-1)
    assert editor.text == typed and not editor.pastes
    editor.insert("!")
    editor.remember(1)
    # A long paste is still one label, also after a change to the recalled text.
    assert editor.text == draft and editor.submit() == "xem " + block
    editor.remember(-1)
    assert editor.text == draft and editor.value == "xem " + block


def test_long_paste_is_a_label_and_is_sent_whole():
    editor = Editor()
    block = "\n".join(f"dòng {n}" for n in range(12))
    editor.insert("xem ")
    editor.paste(block)
    assert editor.label(editor.text[-1]) == "[dán 12 dòng]"
    assert len(editor.rows(60)) == 1 and editor.value == "xem " + block
    press(editor, "backspace")
    assert editor.value == "xem "
    editor.paste("hai\ndòng")
    assert editor.submit() == "xem hai\ndòng" and editor.text == ""


def test_history_and_draft():
    editor = Editor()
    for text in ("một", "hai"):
        editor.insert(text)
        editor.submit()
    editor.insert("nháp")
    editor.remember(-1)
    assert editor.text == "hai"
    editor.remember(-1)
    editor.remember(-1)
    assert editor.text == "một"
    editor.remember(1)
    editor.remember(1)
    assert editor.text == "nháp"


@pytest.mark.parametrize("cells", [5, 9, 20])
def test_rows_cover_the_text_and_the_cursor_is_always_on_one(cells):
    editor = Editor()
    editor.insert("Một câu đủ dài\nvà 漢字漢字 nữa từdàihơncảdòng ")
    rows = editor.rows(cells)
    assert "".join(editor.text[a:b] for a, b in rows) == editor.text.replace("\n", "")
    for place in range(len(editor.text) + 1):
        editor.cursor = place
        row, cell = editor.where(cells)
        assert 0 <= row < len(rows) and 0 <= cell <= cells
    steps = 0
    while editor.vertical(-1, cells):
        steps += 1
    assert steps == len(rows) - 1 and editor.where(cells)[0] == 0


# Menu, context and welcome ----------------------------------------------------------------


class Chat:
    """The two options the menu looks at."""

    preset, skill = "fast", None


def test_menu_filters_commands_tools_and_skills():
    status = {"chat_tools": {"tools": {"docx": True, "calc": True, "kb": False}}}
    skills = [
        dict(name="bao-cao", scope="user", state="ok", description="Viết báo cáo"),
        dict(name="hong", scope="user", state="too_large"),
    ]
    found = commands.Commands(status, skills)
    labels = [item.label for item in found.menu("/", Chat)]
    assert "/docx <yêu cầu>" in labels and "/bao-cao" in labels
    assert not any("/kb" in label or "hong" in label for label in labels)
    assert [item.fill for item in found.menu("/doc", Chat)] == ["/docx "]
    assert found.menu("/docx ", Chat) == [] and found.menu("xin /", Chat) == []
    assert [i.label for i in found.menu("/preset b", Chat)] == ["balanced"]
    assert [i.label for i in found.menu("/skill ", Chat)] == ["bao-cao"]
    assert found.skill("bao-cao") == {"scope": "user", "name": "bao-cao"}
    assert found.skill("hong") is None
    # A server that did not answer hides nothing.
    assert "kb" in commands.Commands().tools


def test_path_completion(tmp_path, monkeypatch):
    (tmp_path / "Báo cáo.txt").write_text("x")
    (tmp_path / "bai").mkdir()
    (tmp_path / ".an").write_text("x")
    (tmp_path / "b\x1b[2J").write_text("x")
    monkeypatch.chdir(tmp_path)
    assert commands.paths("b") == ["bai/", "Báo cáo.txt"]
    assert commands.paths(f"{tmp_path}/b") == [
        f"{tmp_path}/bai/",
        f"{tmp_path}/Báo cáo.txt",
    ]
    assert commands.paths("~") == ["~/"] and commands.paths("~ab") == []
    assert commands.paths(".") == [".an"] and commands.paths("khong/co") == []


def test_context_panel_shows_counted_numbers_only():
    value = dict(
        context_size=32768,
        input_tokens=3000,
        free=29000,
        trimmed_pairs=2,
        categories=[
            dict(id="messages", tokens=2000, in_request=True),
            dict(id="system", tokens=1000, in_request=True),
            dict(id="mcp", tokens=None, in_request=False),
            dict(id="lạ\x1b[2J", tokens=5, in_request=True),
        ],
    )
    text = "\n".join(plain(usage.context_lines(value, "qwen", "fast", 80)))
    assert "9% đã dùng" in text and "3K / 32,8K" in text
    assert "Tin nhắn" in text and "6,1%" in text and "Còn trống" in text
    assert "Dành cho câu trả lời" in text and "MCP" not in text and "\x1b" not in text
    assert "2 cặp hỏi đáp cũ nhất" in text
    empty = "\n".join(plain(usage.context_lines({}, "qwen", "fast", 80)))
    assert "Chưa đo được" in empty and "— / —" in empty and "%" not in empty
    assert line_width(usage.bar([("messages", 1), ("system", 1)], 32768, 40)) == 40


@pytest.mark.parametrize("rows, depth", [(20, 24), (24, 24), (40, 8), (40, 0)])
@pytest.mark.parametrize("cells", [30, 50, 79, 119, 200])
def test_welcome_box_is_straight_at_every_size(cells, rows, depth, tmp_path):
    online = dict(profile="core", id="qwen3.5-9b-core", online=True, loaded=True)
    states = (
        welcome.ServerState(
            "http://127.0.0.1:7090", {}, dict(active="core", models=[online])
        ),
        welcome.ServerState("http://127.0.0.1:7090", error="server_unavailable"),
    )
    for state in states:
        lines = welcome.welcome(state, Chat, tmp_path, 9, rows, depth, cells)
        assert len({line_width(line) for line in lines}) == 1
        assert line_width(lines[0]) <= cells
    text = " ".join(plain(lines))
    assert "Máy chủ chưa chạy" in text and "sẵn sàng" not in text
    assert "Model sẵn sàng" in " ".join(
        plain(welcome.welcome(states[0], Chat, tmp_path, 9, rows, depth, cells))
    )


def test_the_portrait_is_in_the_welcome_box_where_it_has_room(tmp_path):
    """The small mark is only for small screens and for those without enough colours."""
    online = dict(profile="core", id="qwen", online=True, loaded=True)
    state = welcome.ServerState(
        "http://127.0.0.1:7090", {}, dict(active="core", models=[online])
    )
    box = lambda rows, depth, cells: welcome.welcome(  # noqa: E731
        state, Chat, tmp_path, 9, rows, depth, cells
    )
    drawn = lambda lines: any(" on#" in s for line in lines for _, s in line)  # noqa: E731
    assert drawn(box(40, 24, 119)) and drawn(box(30, 8, 89))
    assert not drawn(box(40, 4, 119)) and not drawn(box(20, 24, 119))
    assert not drawn(box(40, 24, 60))
    # The text fills the height of the picture, and box and input fit a screen of 24 rows.
    for rows, cells, height, size in (
        (40, 119, 24, 44),
        (31, 119, 19, 34),
        (40, 99, 19, 34),
        (24, 79, 18, 32),
    ):
        lines = plain(box(rows, 24, cells))
        assert len(lines) == height <= rows - 5
        beside = [line[size + 4 : -1].strip() for line in lines[1:-1]]
        assert sum(not line for line in beside) <= (3 if size == 44 else 0)
        assert "xem các lệnh" in " ".join(beside)
    # Without a server there is more to say; the last tips give way.
    down = welcome.ServerState("http://127.0.0.1:7090", error="server_unavailable")
    lines = welcome.welcome(down, Chat, tmp_path, 9, 24, 24, 79)
    assert len(lines) == 18 and "aevra stack switch core" in " ".join(plain(lines))


def test_a_deleted_folder_does_not_end_the_chat(tmp_path, monkeypatch):
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    assert welcome.working_folder() == "—"


def test_a_wrong_option_is_not_called_a_failed_turn(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    said = welcome.start_failure("history_policy_required")
    assert "--history-policy" in said and "--history-window" in said
    for code in ("history_policy_required", "invalid_history_policy", "x_y"):
        assert "Lượt này" not in welcome.start_failure(code)
    assert "x_y" in welcome.start_failure("x_y")


def test_model_state_is_never_guessed():
    lines = plain([welcome.ServerState("http://127.0.0.1:7090", {}).model_line()])
    assert lines == ["● Model: chưa rõ tình trạng"]


def test_logo_art_is_recognisable_in_every_depth():
    head = art.emblem(18)
    assert len({len(line) for line in head}) == 1 and 8 <= len(head) <= 12
    filled = sum(text != " " for line in head for text, _ in line)
    # The head and neck fill about half of the box; the corners and the inside stay empty.
    assert 0.3 < filled / (18 * len(head)) < 0.75
    assert head[0][-1][0] == head[-1][-1][0] == " "
    assert all(
        style in {"", "brand"} for line in art.emblem(18, True) for _, style in line
    )
    picture = art.portrait(40)
    assert len(picture) == 20 and all(len(line) == 40 for line in picture)
    assert picture[0][0] == (" ", "") and picture[10][20][1].startswith("#")
    small = art.portrait(34)
    assert len(small) == 17 and all(len(line) == 34 for line in small)
    assert small[0][0] == small[-1][-1] == (" ", "") and small[8][0][0] != " "
    assert len(welcome.logo_lines(100, 40, 24)[0]) == 32
    assert (
        welcome.logo_lines(30, 40, 24)[1] == 28
        and welcome.logo_lines(100, 40, 0)[1] == 28
    )


def test_words_of_numbers_and_codes():
    assert [words.tokens(n) for n in (None, 950, 3800, 32000, 128000)] == [
        "—", "950", "3,8K", "32K", "128K",
    ]  # fmt: skip
    assert words.seconds(3.21) == "3,2 s" and words.seconds(125) == "2 phút 5 s"
    assert "calc_moi" in words.reason("calc_moi")
    assert words.tool_title("calc") == "Tính toán" and "x.y" in words.tool_title("x.y")
    assert words.waiting(dict(state="queued", ahead=2)) == "Đang chờ 2 lượt trước"
    assert words.waiting(dict(state="looked")) == ""
