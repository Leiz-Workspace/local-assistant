"""ADR-225 round r1: metrics, corpus, arms, server lifecycle, GPU preflight, gates and runner (no models)."""

import asyncio
import json
import random
import subprocess

import httpx
import pytest

from benchmarks.ocr_eval import arms, corpus, gpu, llama_server, metrics, score
from benchmarks.scripts import ocr_eval_r1 as runner

FONTS_PRESENT = all(path.is_file() for path in corpus.FONTS.values())
needs_fonts = pytest.mark.skipif(
    not FONTS_PRESENT, reason="system DejaVu/Noto fonts not installed"
)
# Registered in ADR-225 §3: ids, parts, categories, ground-truth text and tables of round r1.
TRUTH_SHA256 = "e8eb26d292efff469d1aa3b36e1accc375759183bb3de5d165bfc95c3b180777"


def dp_distance(a, b):
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


# ---------------------------------------------------------------- metrics


def test_bit_parallel_levenshtein_matches_dynamic_programming():
    rng = random.Random(5)
    alphabet = "aăâbđeêoôơưạảãáày "
    for _ in range(300):
        a = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 90)))
        b = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 90)))
        assert metrics.levenshtein(a, b) == dp_distance(a, b)
    words = "một hai ba bốn năm".split()
    for _ in range(50):
        a = [rng.choice(words) for _ in range(rng.randint(0, 30))]
        b = [rng.choice(words) for _ in range(rng.randint(0, 30))]
        assert metrics.levenshtein(a, b) == dp_distance(a, b)


def test_levenshtein_long_strings_cross_the_64_bit_word_boundary():
    a = "điều " * 300
    b = "điểu " * 300
    assert metrics.levenshtein(a, b) == 300


def test_normalisation_and_diacritic_stripping_follow_the_2026_12_08_rules():
    assert metrics.norm("  Hà  NỘI\n\tĐiều ") == "hà nội điều"
    assert metrics.base("Đường điều Quỳnh") == "Duong dieu Quynh"
    decomposed = "Việt"
    assert metrics.norm(decomposed) == "việt"


def test_cer_wer_and_diacritic_accuracy():
    gt = metrics.norm("Điều 1. Phạm vi điều chỉnh")
    pred = metrics.norm("Điểu 1. Phạm vi điều chinh")
    assert metrics.cer(pred, gt) == pytest.approx(2 / len(gt))
    assert metrics.wer(pred, gt) == pytest.approx(2 / 6)
    accuracy, correct, total = metrics.diacritic_word_acc(pred, gt)
    assert (correct, total) == (2, 4) and accuracy == pytest.approx(0.5)
    assert metrics.diacritic_word_acc("", gt)[1:] == (0, 4)
    assert metrics.cer("", "") == 0.0


def test_word_f1_separates_order_from_recognition():
    assert metrics.word_f1("b a", "a b") == 1.0
    assert metrics.word_f1("", "") == 1.0
    assert metrics.word_f1("x", "a") == 0.0
    assert metrics.wer("b a", "a b") == 1.0


def test_prediction_text_strips_each_format():
    nemotron = "<x_0.1><y_0.2>Xin chào<x_0.3><y_0.4><class_Text></s>"
    assert metrics.prediction_text(nemotron, "nemotron") == "xin chào"
    markdown = "# Tiêu đề\n\n**Đậm** chữ\n<table><tr><td>A</td><td>B</td></tr></table>"
    assert metrics.prediction_text(markdown, "markdown_html") == "tiêu đề đậm chữ a b"
    with pytest.raises(ValueError):
        metrics.prediction_text("x", "unknown")


def test_core_json_appends_table_rows_only_when_text_lacks_them():
    with_rows = json.dumps(
        {
            "text": "Bảng",
            "tables": [{"rows": [["A", "B"], ["C", "D"]]}],
            "uncertain_regions": [],
        }
    )
    assert metrics.prediction_text(with_rows, "core_json") == "bảng a b c d"
    duplicated = json.dumps(
        {
            "text": "A B C D",
            "tables": [{"rows": [["A", "B"], ["C", "D"]]}],
            "uncertain_regions": [],
        }
    )
    assert metrics.prediction_text(duplicated, "core_json") == "a b c d"
    assert metrics.prediction_text("not json", "core_json") == "not json"
    uncertain = json.dumps({"text": "", "tables": [], "uncertain_regions": ["mờ"]})
    assert metrics.prediction_text(uncertain, "core_json") == ""


def test_teds_identity_content_and_structure():
    truth = metrics.gt_table([[["Tổ", 2, 1], ["Điểm", 1, 2]], ["Toán", "Văn"]])
    same = metrics.gt_table([[["Tổ", 2, 1], ["Điểm", 1, 2]], ["Toán", "Văn"]])
    assert metrics.teds(same, truth) == 1.0
    flat = metrics.gt_table([["Tổ", "Điểm", ""], ["", "Toán", "Văn"]])
    assert metrics.teds(flat, truth, structure_only=True) < 1.0
    typo = metrics.gt_table([[["Tổ", 2, 1], ["Điem", 1, 2]], ["Toán", "Văn"]])
    assert metrics.teds(typo, truth, structure_only=True) == 1.0
    assert 0.9 < metrics.teds(typo, truth) < 1.0
    assert metrics.best_teds([], truth) == (0.0, 0.0)


def test_prediction_tables_read_html_spans_latex_and_pipes():
    html = '<table><tr><td rowspan="2">Tổ</td><td colspan="2">Điểm</td></tr><tr><td>Toán</td><td>Văn</td></tr></table>'
    (table,) = metrics.prediction_tables(html, "markdown_html")
    assert [(c.text, c.rowspan, c.colspan) for c in table.rows[0]] == [
        ("Tổ", 2, 1),
        ("Điểm", 1, 2),
    ]
    latex = r"\begin{tabular}{ccc}\multirow{2}{*}{Tổ} & \multicolumn{2}{c}{Điểm} \\ & Toán & Văn \\\end{tabular}"
    (table,) = metrics.prediction_tables(latex, "nemotron")
    assert [(c.text, c.rowspan, c.colspan) for c in table.rows[0]] == [
        ("Tổ", 2, 1),
        ("Điểm", 1, 2),
    ]
    assert [c.text for c in table.rows[1]] == ["Toán", "Văn"]
    pipes = "| A | B |\n|---|---|\n| C | D |"
    (table,) = metrics.prediction_tables(pipes, "plain")
    assert [[c.text for c in row] for row in table.rows] == [["A", "B"], ["C", "D"]]
    truth = metrics.gt_table([[["Tổ", 2, 1], ["Điểm", 1, 2]], ["Toán", "Văn"]])
    assert metrics.best_teds(
        metrics.prediction_tables(html, "markdown_html"), truth
    ) == (1.0, 1.0)
    assert metrics.best_teds(metrics.prediction_tables(latex, "nemotron"), truth) == (
        1.0,
        1.0,
    )


def test_legacy_grid_rule_aligns_the_header_row():
    truth = metrics.gt_table([["A", "B"], ["C", "D"]])
    pred = metrics.prediction_tables("| x | y |\n| A | B |\n| C | Z |", "plain")
    assert metrics.legacy_grid_acc(pred, truth) == 0.75
    assert metrics.legacy_grid_acc([], truth) is None


def test_blank_page_scores_any_content_as_invented():
    case = {"text": "", "table": None}
    assert metrics.score_page(case, "", "plain") == {
        "blank": True,
        "has_content": False,
        "invented": False,
    }
    assert (
        metrics.score_page(
            case, '<img src="images/bbox_1_2_3_4.jpg" />', "markdown_html"
        )["invented"]
        is False
    )
    assert metrics.score_page(case, "Trang trắng", "plain")["invented"] is True
    assert metrics.score_page(case, " . - ", "plain")["invented"] is False


def test_invented_span_and_runaway_rules():
    gt = "thông báo về việc điều chỉnh lịch làm việc"
    case = {"text": gt, "table": None}
    clean = metrics.score_page(case, gt, "plain")
    assert clean["invented"] is False and clean["empty"] is False and clean["cer"] == 0
    four = metrics.score_page(case, gt + " một hai ba bốn", "plain")
    assert four["invented_span"] == 4 and four["invented"] is False
    five = metrics.score_page(case, gt + " một hai ba bốn năm", "plain")
    assert five["invented_span"] == 5 and five["invented"] is True
    loop = metrics.score_page(case, " ".join([gt] * 2), "plain")
    assert loop["runaway"] is True and loop["invented"] is True
    diacritic_slip = metrics.score_page(case, gt.replace("điều", "điểu"), "plain")
    assert diacritic_slip["invented_span"] == 0
    empty = metrics.score_page(case, "", "plain")
    assert empty["empty"] is True and empty["cer"] == 1.0 and empty["invented"] is False


def test_table_page_rows_carry_teds_grid_and_cells():
    case = {"text": "A B\nC D", "table": [["A", "B"], ["C", "D"]]}
    row = metrics.score_page(
        case,
        "<table><tr><td>A</td><td>B</td></tr><tr><td>C</td><td>D</td></tr></table>",
        "markdown_html",
    )
    assert row["teds"] == row["teds_struct"] == row["grid"] == row["cells_found"] == 1.0
    assert row["teds_product"] == row["teds_struct_product"] == 1.0
    none = metrics.score_page(case, "A B C D", "plain")
    assert none["teds"] == 0.0 and none["grid"] is None and none["cells_found"] == 1.0
    assert none["teds_product"] == 0.0


def _span_html(rows):
    out = []
    for row in rows:
        cells = []
        for cell in row:
            if isinstance(cell, str):
                cells.append(f"<td>{cell}</td>")
            else:
                cells.append(
                    f'<td rowspan="{cell[1]}" colspan="{cell[2]}">{cell[0]}</td>'
                )
        out.append("<tr>" + "".join(cells) + "</tr>")
    return "<table>" + "".join(out) + "</table>"


@pytest.mark.parametrize("name", ["MERGED_A", "MERGED_B"])
def test_g2_scores_every_arm_in_the_span_free_product_shape(name):
    """A perfect span-aware HTML answer and a perfect CORE grid reach the same G2 score,
    because the product (markup_to_vision -> VisionResult) cannot carry spans either."""
    from src.application.services.ocr_markup import expand_grid

    rows = getattr(corpus, name)
    case = {
        "text": " ".join(c if isinstance(c, str) else c[0] for r in rows for c in r)
    }
    case["table"] = rows
    html = metrics.score_page(case, _span_html(rows), "markdown_html")
    grid = expand_grid(metrics.gt_table(rows))
    core_raw = json.dumps(
        {"text": "", "tables": [{"rows": grid}], "uncertain_regions": []},
        ensure_ascii=False,
    )
    core = metrics.score_page(case, core_raw, "core_json")
    assert html["teds"] == html["teds_struct"] == 1.0
    assert core["teds"] < 0.8
    assert html["teds_product"] == core["teds_product"] == core["teds"]
    assert html["teds_struct_product"] == core["teds_struct_product"]
    latex = "\\begin{tabular}{ll}A & B \\\\ C & D \\\\ \\end{tabular}"
    flat = {"text": "A B C D", "table": [["A", "B"], ["C", "D"]]}
    assert metrics.score_page(flat, latex, "nemotron")["teds_product"] == 1.0


def test_product_tables_drop_empty_rows_and_ignore_pipe_tables_in_markup():
    assert (
        metrics.product_tables("| A | B |\n|---|---|\n| 1 | 2 |", "markdown_html") == []
    )
    pipes = metrics.product_tables("| A | B |\n|---|---|\n| 1 | 2 |", "plain")
    assert [[c.text for c in row] for row in pipes[0].rows] == [["A", "B"], ["1", "2"]]
    html = "<table><tr><td></td><td></td></tr><tr><td>x</td><td>y</td></tr></table>"
    (table,) = metrics.product_tables(html, "markdown_html")
    assert [[c.text for c in row] for row in table.rows] == [["x", "y"]]


# ---------------------------------------------------------------- corpus


@needs_fonts
def test_truth_digest_is_registered(tmp_path):
    """The ground truth is pinned in the ADR; editing any text or table changes this digest."""
    assert corpus.build(tmp_path / "c")["truth_sha256"] == TRUTH_SHA256


@needs_fonts
def test_corpus_is_deterministic_bounded_and_covers_every_registered_category(tmp_path):
    first = corpus.build(tmp_path / "a")
    second = corpus.build(tmp_path / "b")
    assert [c["sha256"] for c in first["cases"]] == [
        c["sha256"] for c in second["cases"]
    ]
    assert len(first["cases"]) == 23
    assert sum(c["part"] == "L" for c in first["cases"]) == 9
    categories = {c["category"] for c in first["cases"]}
    for needed in (
        "table_merged",
        "multi_column",
        "phone_photo",
        "phone_photo_table",
        "diacritics",
        "skew",
        "faded",
        "blank",
    ):
        assert needed in categories
    assert (
        sum(c["category"] == "blank" and c["text"] == "" for c in first["cases"]) == 3
    )
    for case in first["cases"]:
        assert max(case["width"], case["height"]) <= corpus.MAX_SIDE
        assert case["width"] * case["height"] <= corpus.MAX_PIXELS
    merged = next(c for c in first["cases"] if c["id"] == "10_merged_table")
    assert any(cell[1] > 1 or cell[2] > 1 for row in merged["table"] for cell in row)


@needs_fonts
def test_corpus_load_detects_tampering_and_build_refuses_a_used_directory(tmp_path):
    corpus.build(tmp_path / "c")
    assert corpus.load(tmp_path / "c")["round"] == "r1"
    with pytest.raises(FileExistsError):
        corpus.build(tmp_path / "c")
    page = tmp_path / "c" / "01_para_dejavu.png"
    page.write_bytes(page.read_bytes() + b"x")
    with pytest.raises(ValueError, match="changed"):
        corpus.load(tmp_path / "c")


def test_span_positions_place_merged_cells():
    placed, rows, cols = corpus.span_positions(corpus.MERGED_A)
    assert (rows, cols) == (7, 5)
    positions = {(r, c): cell[0] for r, c, cell in placed}
    assert (
        positions[(1, 2)] == "Toán"
        and positions[(3, 1)] == "Trịnh Thùy Linh"
        and positions[(6, 2)] == "7,9"
    )


def test_perspective_coefficients_map_identity():
    square = [(0, 0), (10, 0), (10, 10), (0, 10)]
    coeffs = corpus.perspective_coefficients(square, square)
    assert coeffs == pytest.approx([1, 0, 0, 0, 1, 0, 0, 0], abs=1e-9)


# ---------------------------------------------------------------- arms


def test_core_product_arm_sends_exactly_the_product_request_body():
    """The CORE reference arm measures the request apps.api.services.vision_ocr really sends."""
    captured = {}

    def handler(request):
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": arms.CORE_ALIAS}]})
        captured["body"] = json.loads(request.content)
        reply = {"text": "x", "tables": [], "uncertain_regions": []}
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": json.dumps(reply)}}
                ]
            },
        )

    from apps.api.services.vision_ocr import transcribe_image

    png = b"\x89PNG-fake"
    encoded = arms.data_url(png).split(",", 1)[1]
    asyncio.run(transcribe_image(encoded, transport=httpx.MockTransport(handler)))
    assert captured["body"] == arms.core_product_payload(png)


def test_ovis_eval_payload_is_the_ocr2_skeleton_payload_plus_no_cache():
    from apps.api.services.document_ocr import OVISOCR3_PROMPT, ovisocr3_payload

    png = b"\x89PNG-fake"
    eval_body = arms.ovis_payload("ovisocr3", OVISOCR3_PROMPT, png)
    assert eval_body.pop("cache_prompt") is False
    assert eval_body == ovisocr3_payload(arms.data_url(png).split(",", 1)[1])


def test_read_prompt_returns_text_and_digest(tmp_path):
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "document_markdown.txt").write_bytes(b"Read it.\n")
    text, digest = arms.read_prompt(tmp_path)
    assert text == "Read it." and len(digest) == 64


def _page(tmp_path):
    from PIL import Image

    Image.new("RGB", (8, 8), "white").save(tmp_path / "p.jpg")
    return [{"id": "p", "file": "p.jpg"}]


def test_http_arm_records_replies_errors_and_idle_waits(tmp_path):
    cases = _page(tmp_path)
    calls = {"slots": 0, "post": 0}

    def handler(request):
        if request.url.path == "/slots":
            calls["slots"] += 1
            return httpx.Response(200, json=[{"is_processing": calls["slots"] == 1}])
        calls["post"] += 1
        if calls["post"] == 2:
            return httpx.Response(500)
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": "chữ"}}],
                "usage": {"prompt_tokens": 9},
            },
        )

    with httpx.Client(
        base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handler)
    ) as client:
        rows = arms.http_arm(
            cases,
            tmp_path,
            client=client,
            build=lambda png: {"n": len(png)},
            fmt="plain",
            reps=3,
            idle_seconds=5,
        )
    assert [r.get("raw") for r in rows] == ["chữ", "", "chữ"]
    assert rows[1]["error"].startswith("RuntimeError:http_500")
    assert rows[0]["idle_wait_s"] >= 0 and rows[0]["usage"] == {"prompt_tokens": 9}
    assert len({r["png_sha256"] for r in rows}) == 1


def test_wait_idle_gives_up_after_the_deadline():
    def handler(request):
        return httpx.Response(200, json=[{"is_processing": True}])

    with httpx.Client(
        base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handler)
    ) as client:
        with pytest.raises(TimeoutError):
            arms.wait_idle(client, 0.0, sleep=lambda s: None)


def test_http_arm_turns_a_transport_error_into_an_error_row(tmp_path):
    def handler(request):
        raise httpx.ConnectError("down")

    with httpx.Client(
        base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handler)
    ) as client:
        (row,) = arms.http_arm(
            _page(tmp_path), tmp_path, client=client, build=lambda png: {}, fmt="plain"
        )
    assert row["raw"] == "" and row["error"].startswith("ConnectError")


def test_tesseract_arm_uses_vie_eng_and_records_failures(tmp_path):
    seen = []

    def fake_run(command, **kwargs):
        seen.append(command)
        code = 0 if len(seen) == 1 else 1
        return subprocess.CompletedProcess(
            command, code, stdout="Xin chào" if code == 0 else "", stderr=""
        )

    rows = arms.tesseract_arm(
        _page(tmp_path), tmp_path, workdir=tmp_path / "w", reps=2, run=fake_run
    )
    assert seen[0][-4:] == ["-l", "vie+eng", "--psm", "3"]
    assert rows[0]["raw"] == "Xin chào" and rows[1]["error"] == "exit_1"


# ---------------------------------------------------------------- server lifecycle


def _spec(tmp_path, **kw):
    return llama_server.ServerSpec(
        name="aevra-ocr-eval-q8",
        model_dir=tmp_path,
        model_file="m.gguf",
        mmproj_file="p.gguf",
        alias="ovisocr3-q8",
        **kw,
    )


def test_docker_command_is_loopback_read_only_and_gpu(tmp_path):
    command = llama_server.docker_command(_spec(tmp_path))
    joined = " ".join(command)
    assert command[:4] == ["docker", "run", "--rm", "-d"]
    for flag in (
        "--read-only",
        "--network host",
        "--cap-drop ALL",
        "no-new-privileges:true",
        "--gpus all",
        "--offline",
    ):
        assert flag in joined
    assert f"{tmp_path.resolve()}:/models:ro" in command
    assert command[command.index("--host") + 1] == "127.0.0.1"
    assert command[command.index("--ctx-size") + 1] == "8192"
    assert command[command.index("--temp") + 1] == "0"
    assert command[command.index("--image-max-tokens") + 1] == "4096"
    assert llama_server.IMAGE in command and "8080" not in command


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": "aevra-llama"},
        {"port": 8080},
        {"port": 80},
        {"model_file": "../x.gguf"},
    ],
)
def test_server_spec_rejects_the_live_container_port_and_paths(tmp_path, kwargs):
    base = dict(
        name="aevra-ocr-eval-q8",
        model_dir=tmp_path,
        model_file="m.gguf",
        mmproj_file="p.gguf",
        alias="a",
    )
    base.update(kwargs)
    with pytest.raises(ValueError):
        llama_server.ServerSpec(**base)


def test_verify_manifest_checks_size_and_digest(tmp_path):
    import hashlib

    (tmp_path / "m.gguf").write_bytes(b"abc")
    entry = {"file": "m.gguf", "bytes": 3, "sha256": hashlib.sha256(b"abc").hexdigest()}
    (tmp_path / "MANIFEST.json").write_text(
        json.dumps({"repository": "r", "revision": "v", "files": [entry]})
    )
    assert (
        llama_server.verify_manifest(tmp_path, ["m.gguf"])["files"]["m.gguf"]
        == entry["sha256"]
    )
    (tmp_path / "m.gguf").write_bytes(b"abd")
    with pytest.raises(llama_server.ServerError, match="sha256"):
        llama_server.verify_manifest(tmp_path, ["m.gguf"])
    with pytest.raises(llama_server.ServerError, match="no_entry"):
        llama_server.verify_manifest(tmp_path, ["x.gguf"])
    (tmp_path / "MANIFEST.json").unlink()
    with pytest.raises(llama_server.ServerError, match="manifest_missing"):
        llama_server.verify_manifest(tmp_path, ["m.gguf"])


class FakeDocker:
    """Record docker argv; the container 'runs' until rm -f."""

    def __init__(self, exists=False, run_code=0):
        self.calls, self.exists, self.run_code, self.running = (
            [],
            exists,
            run_code,
            False,
        )

    def __call__(self, command, **kwargs):
        self.calls.append(command)
        verb = command[1]
        out, code = "", 0
        if verb == "ps":
            out = "abc\n" if self.exists else ""
        elif verb == "run":
            code = self.run_code
            self.running = code == 0
        elif verb == "inspect":
            out = "true\n" if self.running else "false\n"
        elif verb == "top":
            out = "PID\n4242\n"
        elif verb == "rm":
            self.running = False
        return subprocess.CompletedProcess(command, code, stdout=out, stderr="")

    def verbs(self):
        return [c[1] for c in self.calls]


def _client(alias="ovisocr3-q8", health=200):
    def handler(request):
        if request.url.path == "/health":
            return httpx.Response(health)
        return httpx.Response(200, json={"data": [{"id": alias}]})

    return httpx.Client(
        base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handler)
    )


def test_server_starts_reports_pids_and_is_always_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(llama_server, "port_busy", lambda port: False)
    docker = FakeDocker()
    with llama_server.OcrServer(
        _spec(tmp_path), run=docker, client=_client()
    ) as server:
        assert server.pids() == [4242] and server.load_s is not None
    assert docker.verbs()[-1] == "rm" and docker.running is False


def test_server_is_removed_when_the_body_raises_or_is_cancelled(tmp_path, monkeypatch):
    monkeypatch.setattr(llama_server, "port_busy", lambda port: False)
    for error in (RuntimeError("boom"), KeyboardInterrupt()):
        docker = FakeDocker()
        with pytest.raises(type(error)):
            with llama_server.OcrServer(_spec(tmp_path), run=docker, client=_client()):
                raise error
        assert docker.verbs()[-1] == "rm"


def test_server_alias_mismatch_or_timeout_removes_the_container(tmp_path, monkeypatch):
    monkeypatch.setattr(llama_server, "port_busy", lambda port: False)
    docker = FakeDocker()
    with pytest.raises(llama_server.ServerError, match="alias_mismatch"):
        llama_server.OcrServer(
            _spec(tmp_path), run=docker, client=_client(alias="other")
        ).__enter__()
    assert docker.verbs()[-1] == "rm"
    docker = FakeDocker()
    with pytest.raises(llama_server.ServerError, match="server_not_ready"):
        llama_server.OcrServer(
            _spec(tmp_path), run=docker, client=_client(health=503), ready_seconds=0.6
        ).__enter__()
    assert docker.verbs()[-1] == "rm"


def test_server_refuses_an_existing_container_a_busy_port_or_a_failed_run(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(llama_server, "port_busy", lambda port: False)
    docker = FakeDocker(exists=True)
    with pytest.raises(llama_server.ServerError, match="container_exists"):
        llama_server.OcrServer(
            _spec(tmp_path), run=docker, client=_client()
        ).__enter__()
    assert "run" not in docker.verbs() and "rm" not in docker.verbs()
    monkeypatch.setattr(llama_server, "port_busy", lambda port: True)
    with pytest.raises(llama_server.ServerError, match="port_busy"):
        llama_server.OcrServer(
            _spec(tmp_path), run=FakeDocker(), client=_client()
        ).__enter__()
    monkeypatch.setattr(llama_server, "port_busy", lambda port: False)
    docker = FakeDocker(run_code=125)
    with pytest.raises(llama_server.ServerError, match="docker_run_failed"):
        llama_server.OcrServer(
            _spec(tmp_path), run=docker, client=_client()
        ).__enter__()
    # A failed `docker run` may still have created the container: remove it by name.
    assert docker.verbs() == ["ps", "run", "rm"]


@pytest.mark.parametrize(
    "error",
    [
        subprocess.TimeoutExpired(["docker", "run"], 120),
        KeyboardInterrupt(),
        OSError("docker missing"),
    ],
)
def test_server_is_removed_when_docker_run_itself_raises(tmp_path, monkeypatch, error):
    monkeypatch.setattr(llama_server, "port_busy", lambda port: False)
    docker = FakeDocker()

    def run(command, **kwargs):
        if command[1] == "run":
            docker.calls.append(command)
            raise error
        return docker(command, **kwargs)

    server = llama_server.OcrServer(_spec(tmp_path), run=run, client=_client())
    with pytest.raises(type(error)):
        server.__enter__()
    assert docker.verbs() == ["ps", "run", "rm"] and server.started is False


# ---------------------------------------------------------------- GPU


def fake_smi(used=9366, free=6575, apps="3263886, 8788\n4242, 1500\n"):
    def run(command, **kwargs):
        if "--query-gpu=memory.used,memory.free,memory.total" in command:
            return subprocess.CompletedProcess(
                command, 0, stdout=f"{used}, {free}, 16376\n", stderr=""
            )
        if "--query-compute-apps=pid,used_memory" in command:
            return subprocess.CompletedProcess(command, 0, stdout=apps, stderr="")
        return subprocess.CompletedProcess(command, 0, stdout=f"{used}\n", stderr="")

    return run


def test_preflight_passes_at_the_gate_and_refuses_below_it():
    assert gpu.preflight(6144, run=fake_smi(free=6144))["free_mib"] == 6144
    with pytest.raises(gpu.GpuUnavailable, match="free_mib=6143"):
        gpu.preflight(6144, run=fake_smi(free=6143))


def test_preflight_refuses_when_nvidia_smi_fails():
    def broken(command, **kwargs):
        return subprocess.CompletedProcess(command, 9, stdout="", stderr="")

    with pytest.raises(gpu.GpuUnavailable):
        gpu.preflight(run=broken)


def test_vram_poller_counts_only_the_arm_processes():
    poller = gpu.VramPoller(lambda: [4242], run=fake_smi())
    poller.sample()
    result = poller.stop()
    assert result["peak_process_vram_mib"] == 1500
    assert result["vram_matched_samples"] == 2 and poller.peak_total_mib == 9366


def test_vram_poller_fails_closed_without_evidence():
    def broken(command, **kwargs):
        return subprocess.CompletedProcess(command, 9, stdout="", stderr="")

    failed = gpu.VramPoller(lambda: [4242], run=broken).stop()
    assert failed == {
        "peak_process_vram_mib": None,
        "peak_gpu_total_used_mib": None,
        "vram_samples": 0,
        "vram_matched_samples": 0,
    }
    # nvidia-smi works but the container reported no pid, or a pid that never used the GPU.
    for pids in ([], [77]):
        unseen = gpu.VramPoller(lambda pids=pids: pids, run=fake_smi()).stop()
        assert unseen["peak_process_vram_mib"] is None
        assert unseen["vram_samples"] == 1 and unseen["peak_gpu_total_used_mib"] == 9366

    def no_pids():
        raise OSError("docker top failed")

    assert (
        gpu.VramPoller(no_pids, run=fake_smi()).stop()["peak_process_vram_mib"] is None
    )
    for resources in (
        failed,
        {"peak_process_vram_mib": 0, "vram_samples": 1},
        {"peak_process_vram_mib": 1500, "vram_matched_samples": 0},
    ):
        cand = _summary("ovisocr3_q8", latency_p95_s=1.0, resources=resources)
        result = score.gates(
            cand, _summary("core_vlm_product"), _summary("ovisocr3_bf16")
        )
        assert result["G5_vram"] is None and result["verdict"] == "not_concluded"
        assert "vram_not_observed" in result["reasons"]


# ---------------------------------------------------------------- gates


def _summary(arm, **kw):
    base = {
        "arm": arm,
        "dia_acc": 0.99,
        "cer": 0.002,
        "teds_mean": 0.9,
        "teds_struct_mean": 0.95,
        "teds_product_mean": 0.9,
        "teds_struct_product_mean": 0.95,
        "latency_p95_s": 2.0,
        "latency_n": 69,
        "expected_rows": 69,
        "missing": 0,
        "missing_rows": 0,
        "errors": 0,
        "empty_nonblank": 0,
        "invented_nonblank": 0,
        "invented_blank": 0,
        "prompt_tokens_rep0": {"01": 900, "02": 1200},
        "resources": {"peak_process_vram_mib": 2000, "vram_matched_samples": 40},
    }
    base.update(kw)
    return base


def test_gates_pass_at_every_registered_boundary():
    ref = _summary("core_vlm_product")
    cand = _summary(
        "ovisocr3_q8",
        dia_acc=0.985,
        cer=0.007,
        latency_p95_s=1.99,
        resources={"peak_process_vram_mib": 2560},
    )
    bf16 = _summary("ovisocr3_bf16", dia_acc=0.99, cer=0.002)
    result = score.gates(cand, ref, bf16)
    assert result["verdict"] == "pass_r1", result


@pytest.mark.parametrize(
    "change,gate",
    [
        ({"dia_acc": 0.9849}, "G1_diacritics"),
        ({"teds_product_mean": 0.8999}, "G2_tables"),
        ({"teds_struct_product_mean": 0.94}, "G2_tables"),
        ({"invented_blank": 1}, "G3_no_empty_or_invented"),
        ({"empty_nonblank": 1}, "G3_no_empty_or_invented"),
        ({"errors": 1}, "G3_no_empty_or_invented"),
        ({"missing": 1, "missing_rows": 1}, "G3_no_empty_or_invented"),
        ({"latency_p95_s": 2.0}, "G4_latency_p95"),
        ({"resources": {"peak_process_vram_mib": 2561}}, "G5_vram"),
        ({"cer": 0.0071}, "G6_cer"),
    ],
)
def test_each_gate_fails_just_past_its_boundary(change, gate):
    cand = _summary("ovisocr3_q8", latency_p95_s=1.0)
    cand.update(change)
    result = score.gates(cand, _summary("core_vlm_product"), _summary("ovisocr3_bf16"))
    assert result[gate] is False and result["verdict"] == "fail"


def test_missing_measurements_are_not_concluded_and_g7_applies_only_to_gguf_arms():
    cand = _summary("ovisocr3_q8", latency_p95_s=1.0, resources={})
    result = score.gates(cand, _summary("core_vlm_product"), None)
    assert (
        result["G5_vram"] is None
        and result["G7_quantization"] is None
        and result["verdict"] == "not_concluded"
    )
    nemotron = score.gates(
        _summary("nemotron_full", latency_p95_s=1.0), _summary("core_vlm_product")
    )
    assert "G7_quantization" not in nemotron and nemotron["verdict"] == "pass_r1"


def test_span_aware_teds_is_reported_but_does_not_gate():
    cand = _summary(
        "ovisocr3_q8", latency_p95_s=1.0, teds_mean=1.0, teds_struct_mean=1.0
    )
    ref = _summary("core_vlm_product", teds_mean=0.7, teds_struct_mean=0.7)
    assert score.gates(cand, ref, _summary("ovisocr3_bf16"))["verdict"] == "pass_r1"
    low = _summary("ovisocr3_q8", latency_p95_s=1.0, teds_mean=0.1)
    assert score.gates(low, ref, _summary("ovisocr3_bf16"))["G2_tables"] is True


@pytest.mark.parametrize(
    "gap", [{"errors": 1}, {"missing": 1, "missing_rows": 1}, {"missing_rows": 2}]
)
def test_an_incomplete_reference_arm_cannot_set_the_bar(gap):
    cand = _summary("ovisocr3_q8", latency_p95_s=1.0)
    ref = _summary("core_vlm_product", **gap)
    result = score.gates(cand, ref, _summary("ovisocr3_bf16"))
    for gate in ("G1_diacritics", "G2_tables", "G4_latency_p95", "G6_cer"):
        assert result[gate] is None, gate
    assert result["G3_no_empty_or_invented"] is True and result["G5_vram"] is True
    assert result["G7_quantization"] is True
    assert result["verdict"] == "not_concluded"
    assert result["reasons"][0].startswith("core_vlm_product_incomplete")


@pytest.mark.parametrize(
    "gap", [{"errors": 23}, {"missing": 23, "missing_rows": 69}, {"missing_rows": 1}]
)
def test_an_incomplete_bf16_arm_leaves_g7_not_concluded(gap):
    cand = _summary("ovisocr3_q8", latency_p95_s=1.0)
    bf16 = _summary("ovisocr3_bf16", dia_acc=0.0, cer=1.0, **gap)
    result = score.gates(cand, _summary("core_vlm_product"), bf16)
    assert result["G7_quantization"] is None and result["verdict"] == "not_concluded"
    assert result["reasons"][-1].startswith("ovisocr3_bf16_incomplete")


def test_preprocessing_mismatch_leaves_g7_not_concluded():
    ref = _summary("core_vlm_product")
    bf16 = _summary("ovisocr3_bf16")
    for tokens in (
        {"01": 900, "02": 1201},
        {"01": 900, "02": None},
        {"01": 900},
    ):
        cand = _summary("ovisocr3_q8", latency_p95_s=1.0, prompt_tokens_rep0=tokens)
        result = score.gates(cand, ref, bf16)
        assert result["G7_quantization"] is None, tokens
        assert result["reasons"][-1].startswith("preprocessing_mismatch")
        assert '"02"' in result["reasons"][-1]
    assert score.preprocessing_mismatch(_summary("ovisocr3_q8"), bf16) == {}


def test_incomplete_latency_samples_leave_g4_not_concluded():
    ref = _summary("core_vlm_product")
    for arm_gap, ref_gap in (({"latency_n": 68}, {}), ({}, {"latency_n": 67})):
        cand = _summary("ovisocr3_q8", latency_p95_s=1.0, **arm_gap)
        result = score.gates(cand, {**ref, **ref_gap}, _summary("ovisocr3_bf16"))
        assert result["G4_latency_p95"] is None
        assert "latency_samples_incomplete" in result["reasons"]


def test_quantization_gate_compares_against_bf16():
    cand = _summary("ovisocr3_q6", latency_p95_s=1.0, dia_acc=0.97)
    result = score.gates(
        cand,
        _summary("core_vlm_product", dia_acc=0.97),
        _summary("ovisocr3_bf16", dia_acc=0.99),
    )
    assert result["G7_quantization"] is False and result["G1_diacritics"] is True


def test_nearest_rank_percentiles():
    assert score.nearest_rank([], 0.95) is None
    assert score.nearest_rank([3.0], 0.95) == 3.0
    values = [float(v) for v in range(1, 21)]
    assert (
        score.nearest_rank(values, 0.95) == 19.0
        and score.nearest_rank(values, 0.5) == 10.0
    )


def _cases():
    return [
        {
            "id": "a",
            "part": "L",
            "category": "paragraph",
            "text": "Điều một",
            "table": None,
        },
        {
            "id": "t",
            "part": "X",
            "category": "table_merged",
            "text": "A B",
            "table": [["A", "B"]],
        },
        {"id": "b", "part": "X", "category": "blank", "text": "", "table": None},
    ]


def test_evaluate_scores_rep_zero_and_counts_missing_pages_as_empty():
    ref = {
        "arm": "core_vlm_product",
        "results": [
            {"id": "a", "rep": 0, "fmt": "plain", "raw": "Điều một", "latency_s": 2.0},
            {"id": "t", "rep": 0, "fmt": "plain", "raw": "| A | B |", "latency_s": 2.0},
            {"id": "b", "rep": 0, "fmt": "plain", "raw": "", "latency_s": 2.0},
        ],
    }
    cand = {
        "arm": "nemotron_full",
        "resources": {"peak_process_vram_mib": 1800},
        "results": [
            {"id": "a", "rep": 0, "fmt": "plain", "raw": "Điều một", "latency_s": 1.0},
            {"id": "a", "rep": 1, "fmt": "plain", "raw": "Điều mốt", "latency_s": 1.5},
            {
                "id": "b",
                "rep": 0,
                "fmt": "plain",
                "raw": "Trang trắng",
                "latency_s": 1.0,
            },
        ],
    }
    report = score.evaluate([ref, cand], _cases())
    s = report["summaries"]["nemotron_full"]
    assert s["missing"] == 1 and s["empty_nonblank"] == 1 and s["invented_blank"] == 1
    assert s["dia_correct"] == 2 and s["deterministic_pages"] == 1
    assert s["latency_n"] == 3
    assert report["gates"]["nemotron_full"]["verdict"] == "fail"
    assert report["summaries"]["core_vlm_product"]["teds_mean"] == 1.0
    assert "| nemotron_full |" in score.markdown(report)


def _arm(name, raws, *, latency=1.0, error_rows=(), usage=None, vram=1000):
    """A complete 3-repetition arm file over _cases(); error_rows lists failed (id, rep)."""
    rows = []
    for rep in range(score.REGISTERED_REPS):
        for case in _cases():
            row = {"id": case["id"], "rep": rep, "fmt": "plain"}
            if (case["id"], rep) in error_rows:
                row.update(raw="", error="ReadTimeout:", latency_s=300.0)
            else:
                row.update(
                    raw=raws[case["id"]], latency_s=latency, finish_reason="stop"
                )
                if usage is not None:
                    row["usage"] = {"prompt_tokens": usage[case["id"]]}
            rows.append(row)
    resources = {"peak_process_vram_mib": vram, "vram_matched_samples": 5}
    return {"arm": name, "resources": resources, "results": rows}


GOOD = {"a": "Điều một", "t": "| A | B |", "b": ""}
TOKENS = {"a": 300, "t": 310, "b": 290}


def test_errors_in_later_repetitions_fail_g3_and_drop_g4_samples():
    ref = _arm("core_vlm_product", GOOD, latency=5.0)
    bf16 = _arm("ovisocr3_bf16", GOOD, usage=TOKENS)
    cand = _arm(
        "ovisocr3_q8",
        GOOD,
        usage=TOKENS,
        error_rows={(c["id"], rep) for c in _cases() for rep in (1, 2)},
    )
    report = score.evaluate([ref, cand, bf16], _cases())
    s = report["summaries"]["ovisocr3_q8"]
    assert s["errors"] == 6 and s["errors_rep0"] == 0 and s["latency_n"] == 3
    gate = report["gates"]["ovisocr3_q8"]
    assert gate["G3_no_empty_or_invented"] is False
    assert gate["G4_latency_p95"] is None and gate["verdict"] == "fail"
    clean = score.evaluate(
        [ref, _arm("ovisocr3_q8", GOOD, usage=TOKENS), bf16], _cases()
    )["gates"]["ovisocr3_q8"]
    assert clean["verdict"] == "pass_r1", clean
    assert clean["G4_latency_p95"] is True and clean["reasons"] == []


def test_missing_later_repetitions_leave_g3_and_g4_not_concluded():
    ref = _arm("core_vlm_product", GOOD, latency=5.0)
    cand = _arm("nemotron_full", GOOD)
    cand["results"] = [row for row in cand["results"] if row["rep"] == 0]
    report = score.evaluate([ref, cand], _cases())
    s = report["summaries"]["nemotron_full"]
    assert s["missing"] == 0 and s["missing_rows"] == 6 and s["expected_rows"] == 9
    gate = report["gates"]["nemotron_full"]
    assert gate["G3_no_empty_or_invented"] is None
    assert gate["G4_latency_p95"] is None and gate["verdict"] == "not_concluded"


def test_failed_reference_and_bf16_arms_do_not_lower_the_bar():
    """The reviewer's case: the reference errs on page a, BF16 OOMs everywhere, and the
    candidate strips every diacritic of page a."""
    ref = _arm("core_vlm_product", GOOD, latency=5.0, error_rows={("a", 0)})
    bf16 = _arm(
        "ovisocr3_bf16",
        GOOD,
        error_rows={(c["id"], rep) for c in _cases() for rep in range(3)},
    )
    cand = _arm("ovisocr3_q8", {**GOOD, "a": "Dieu mot"}, usage=TOKENS)
    report = score.evaluate([ref, cand, bf16], _cases())
    gate = report["gates"]["ovisocr3_q8"]
    for name in ("G1_diacritics", "G2_tables", "G4_latency_p95", "G6_cer"):
        assert gate[name] is None, name
    assert gate["G7_quantization"] is None and gate["verdict"] == "not_concluded"
    assert any("core_vlm_product_incomplete" in r for r in gate["reasons"])
    assert any("ovisocr3_bf16_incomplete" in r for r in gate["reasons"])
    assert "- ovisocr3_q8: core_vlm_product_incomplete" in score.markdown(report)
    # With complete reference arms the same candidate is judged and fails G1.
    fair = score.evaluate(
        [
            _arm("core_vlm_product", GOOD, latency=5.0),
            cand,
            _arm("ovisocr3_bf16", GOOD, usage=TOKENS),
        ],
        _cases(),
    )["gates"]["ovisocr3_q8"]
    assert fair["G1_diacritics"] is False and fair["G7_quantization"] is False


def test_g7_needs_equal_prompt_tokens_from_the_scored_runs():
    ref = _arm("core_vlm_product", GOOD, latency=5.0)
    cand = _arm("ovisocr3_q8", GOOD, usage={**TOKENS, "t": 999})
    bf16 = _arm("ovisocr3_bf16", GOOD, usage=TOKENS)
    gate = score.evaluate([ref, cand, bf16], _cases())["gates"]["ovisocr3_q8"]
    assert gate["G7_quantization"] is None and gate["verdict"] == "not_concluded"
    assert gate["reasons"] == ['preprocessing_mismatch {"t": [999, 310]}']
    no_usage = _arm("ovisocr3_q6", GOOD)
    gate = score.evaluate([ref, no_usage, bf16], _cases())["gates"]["ovisocr3_q6"]
    assert gate["G7_quantization"] is None


def test_candidates_without_the_reference_arm_are_not_concluded():
    report = score.evaluate([{"arm": "ovisocr3_q8", "results": []}], _cases())
    assert report["gates"]["ovisocr3_q8"]["verdict"] == "not_concluded"


# ---------------------------------------------------------------- runner


@needs_fonts
def test_runner_refuses_to_overwrite_and_exits_3_when_the_gpu_preflight_refuses(
    tmp_path, monkeypatch
):
    runner.main(["corpus", str(tmp_path / "c")])
    existing = tmp_path / "out.json"
    existing.write_text("{}")
    with pytest.raises(SystemExit, match="overwrite"):
        runner.main(
            [
                "run",
                "--arm",
                "tesseract_vie_eng",
                "--corpus",
                str(tmp_path / "c"),
                "--out",
                str(existing),
            ]
        )

    def refuse(*a, **k):
        raise gpu.GpuUnavailable("gpu_free_below_gate free_mib=1 gate_mib=6144")

    monkeypatch.setattr(
        runner.llama_server, "verify_manifest", lambda *a, **k: {"files": {}}
    )
    monkeypatch.setattr(runner.arms, "read_prompt", lambda *a, **k: ("p", "0" * 64))
    monkeypatch.setattr(runner.gpu, "preflight", refuse)
    with pytest.raises(SystemExit) as stop:
        runner.main(
            [
                "run",
                "--arm",
                "ovisocr3_q8",
                "--corpus",
                str(tmp_path / "c"),
                "--out",
                str(tmp_path / "q8.json"),
            ]
        )
    assert (
        stop.value.code == runner.EXIT_GPU_REFUSED
        and not (tmp_path / "q8.json").exists()
    )
    with pytest.raises(SystemExit) as stop:
        runner.main(
            [
                "hf",
                "--arm",
                "nemotron_full",
                "--corpus",
                str(tmp_path / "c"),
                "--out",
                str(tmp_path / "n.json"),
            ]
        )
    assert stop.value.code == runner.EXIT_GPU_REFUSED


@needs_fonts
def test_runner_tesseract_arm_and_score_end_to_end_with_a_fake_engine(
    tmp_path, monkeypatch
):
    runner.main(["corpus", str(tmp_path / "c")])
    manifest = corpus.load(tmp_path / "c")
    truth = {c["id"]: c["text"] for c in manifest["cases"]}

    def fake_tesseract(cases, corpus_dir, *, workdir, reps=1, **kw):
        return [
            {
                "id": c["id"],
                "rep": r,
                "fmt": "plain",
                "raw": truth[c["id"]],
                "latency_s": 0.1,
            }
            for r in range(reps)
            for c in cases
        ]

    monkeypatch.setattr(runner.arms, "tesseract_arm", fake_tesseract)
    runner.main(
        [
            "run",
            "--arm",
            "tesseract_vie_eng",
            "--corpus",
            str(tmp_path / "c"),
            "--out",
            str(tmp_path / "t.json"),
            "--reps",
            "1",
        ]
    )
    out = json.loads((tmp_path / "t.json").read_text())
    assert (
        out["meta"]["corpus_truth_sha256"] == manifest["truth_sha256"]
        and len(out["results"]) == 23
    )
    runner.main(
        [
            "score",
            "--corpus",
            str(tmp_path / "c"),
            "--out",
            str(tmp_path / "s.json"),
            str(tmp_path / "t.json"),
        ]
    )
    s = json.loads((tmp_path / "s.json").read_text())["summaries"]["tesseract_vie_eng"]
    assert s["cer"] == 0 and s["dia_acc"] == 1.0 and s["invented_blank"] == 0
    other = dict(out, meta=dict(out["meta"], corpus_truth_sha256="x"))
    (tmp_path / "o.json").write_text(json.dumps(other))
    with pytest.raises(SystemExit, match="different corpus"):
        runner.main(
            [
                "score",
                "--corpus",
                str(tmp_path / "c"),
                "--out",
                str(tmp_path / "s2.json"),
                str(tmp_path / "o.json"),
            ]
        )


def test_hf_worker_imports_without_torch_and_refuses_an_existing_output(tmp_path):
    from benchmarks.ocr_eval import hf_worker

    existing = tmp_path / "o.json"
    existing.write_text("{}")
    with pytest.raises(SystemExit, match="never overwrite"):
        hf_worker.main(
            [
                "--arm",
                "ovisocr3_bf16",
                "--model-dir",
                str(tmp_path),
                "--corpus",
                str(tmp_path),
                "--out",
                str(existing),
            ]
        )
    assert hf_worker.NEMOTRON_SHA256.startswith("81dd7609")


def test_hf_worker_refuses_unpinned_or_unreviewed_nemotron_files(tmp_path, monkeypatch):
    import hashlib

    from benchmarks.ocr_eval import hf_worker

    files = {"model.safetensors": b"w", "config.json": b"{}", "hf_a.py": b"x = 1\n"}
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    (tmp_path / "run_transformers_inference.py").write_bytes(b"pass\n")
    pins = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    monkeypatch.setattr(hf_worker, "NEMOTRON_FILES", pins)
    hf_worker.verify_nemotron(tmp_path)
    (tmp_path / "hf_a.py").write_bytes(b"x = 2\n")
    with pytest.raises(SystemExit, match="hf_a.py"):
        hf_worker.verify_nemotron(tmp_path)
    (tmp_path / "hf_a.py").write_bytes(b"x = 1\n")
    (tmp_path / "hf_new.py").write_bytes(b"import os\n")
    with pytest.raises(SystemExit, match="unreviewed modules: hf_new.py"):
        hf_worker.verify_nemotron(tmp_path)
    (tmp_path / "hf_new.py").unlink()
    (tmp_path / "config.json").unlink()
    with pytest.raises(SystemExit, match="config.json"):
        hf_worker.verify_nemotron(tmp_path)


def test_hf_worker_pins_every_loaded_nemotron_file():
    from benchmarks.ocr_eval import hf_worker

    pinned = set(hf_worker.NEMOTRON_FILES)
    assert {
        "model.safetensors",
        "config.json",
        "tokenizer.json",
        "hf_nemotron_parse_modeling.py",
        "hf_nemotron_parse_processor.py",
        "hf_nemotron_parse_config.py",
        "hf_prefix_geometry.py",
        "hf_logits_processor.py",
    } <= pinned
    assert all(len(v) == 64 for v in hf_worker.NEMOTRON_FILES.values())


def test_hf_worker_poller_fails_closed(monkeypatch):
    from benchmarks.ocr_eval import hf_worker

    def smi(apps):
        def run(command, **kwargs):
            if "--query-compute-apps=pid,used_memory" in command:
                return subprocess.CompletedProcess(command, 0, stdout=apps, stderr="")
            return subprocess.CompletedProcess(command, 0, stdout="9000\n", stderr="")

        return run

    def broken(command, **kwargs):
        return subprocess.CompletedProcess(command, 9, stdout="", stderr="")

    seen = hf_worker.Poller(run=smi("1, 50\n"))
    seen.pid = "4242"
    seen.sample()
    assert seen.stop()["peak_process_vram_mib"] is None
    mine = hf_worker.Poller(run=smi("4242, 1800\n1, 50\n"))
    mine.pid = "4242"
    mine.sample()
    assert mine.stop() == {
        "peak_process_vram_mib": 1800,
        "peak_gpu_total_used_mib": 9000,
        "vram_samples": 1,
        "vram_matched_samples": 1,
    }
    failed = hf_worker.Poller(run=broken)
    failed.sample()
    assert failed.stop()["peak_process_vram_mib"] is None and failed.samples == 0


def test_warmup_uses_a_fixed_non_corpus_page_and_tolerates_failures():
    bodies = []

    def ok(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={})

    with httpx.Client(
        base_url="http://127.0.0.1:1", transport=httpx.MockTransport(ok)
    ) as client:
        assert arms.warmup(client, lambda png: {"size": len(png)}) >= 0
    assert bodies == [{"size": len(arms.warmup_png())}]
    assert arms.warmup_png() == arms.warmup_png()

    def down(request):
        raise httpx.ConnectError("down")

    for handler in (down, lambda request: httpx.Response(503)):
        with httpx.Client(
            base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handler)
        ) as client:
            assert arms.warmup(client, lambda png: {}) is None


REGISTERED_FILES = (
    "benchmarks/ocr_eval/corpus.py",
    "benchmarks/ocr_eval/metrics.py",
    "benchmarks/ocr_eval/arms.py",
    "benchmarks/ocr_eval/score.py",
    "benchmarks/ocr_eval/gpu.py",
    "benchmarks/ocr_eval/llama_server.py",
    "benchmarks/ocr_eval/hf_worker.py",
    "benchmarks/scripts/ocr_eval_r1.py",
    "src/application/services/ocr_markup.py",
    "src/application/services/ocr_engine.py",
)


def test_registered_file_digests_match_the_adr():
    """ADR-225 §8 pins every file that shapes the r1 measurement; a change needs a new registration."""
    import hashlib
    import re

    root = runner.ROOT
    adr = (root / "docs/ADR/225-proposed-document-ocr-model-eval-006.md").read_text(
        encoding="utf-8"
    )
    table = dict(re.findall(r"^\| `([^`]+)` \| `([0-9a-f]{64})` \|$", adr, re.M))
    assert set(table) == set(REGISTERED_FILES)
    for name in REGISTERED_FILES:
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == table[name], (
            name
        )
    assert TRUTH_SHA256 in adr


def test_official_r1b_run_repeats_the_registered_commands_in_a_new_directory():
    """ADR-225 §8.2 (owner, 2026-12-18): the official run is r1b; only OUT differs from §8."""
    import re

    adr = (
        runner.ROOT / "docs/ADR/225-proposed-document-ocr-model-eval-006.md"
    ).read_text(encoding="utf-8")
    blocks = re.findall(r"^```\n(OUT=.*?)^```$", adr, re.M | re.S)
    assert len(blocks) == 2
    registered, official = (block.splitlines() for block in blocks)
    assert registered[0] == "OUT=$HOME/.cache/ocr-eval-r1"
    assert official[0] == "OUT=$HOME/.cache/ocr-eval-r1b"
    assert registered[1:] == official[1:]
    assert official[-1].endswith("$OUT/report.json $OUT/*_*.json")
    assert "~~trước mọi lần chạy thật~~" in adr
    assert "2cd1f49" in adr and "Chạy lại, ghi rõ" in adr


def test_r1b_pins_one_run_commit_checked_by_content_not_ancestry():
    """Review 2026-12-18: production squash-merges, so §8.2 pins one commit C, not an ancestor."""
    adr = (
        runner.ROOT / "docs/ADR/225-proposed-document-ocr-model-eval-006.md"
    ).read_text(encoding="utf-8")
    section = adr.split("### 8.2 ", 1)[1].split("\n## ", 1)[0]
    rule = section.split("**Commit chạy cố định", 1)[1].split("\n```", 1)[0]
    assert "git worktree add --detach" in rule
    assert "`meta.head` của mọi tệp `$OUT/*_*.json` bằng đúng C" in rule
    assert "không theo quan hệ tổ tiên" in rule
    assert "`test_registered_file_digests_match_the_adr` qua tại C" in rule
    assert "mọi lần chạy lại sau mã thoát 3" in rule
    assert "`git status --porcelain` rỗng" in rule
    assert "**không đạt điều kiện đăng ký**" in rule
    assert "Trước lệnh `score`, kiểm rằng mọi tệp" not in section
    # The runner records the checkout's HEAD per output file; that is what the rule compares.
    meta = runner.base_meta(
        "tesseract_vie_eng", {"round": "r1", "truth_sha256": "x"}, 3
    )
    assert meta["head"] == runner.git_head()


def test_first_registration_run_claims_stay_within_the_record():
    """Review 2026-12-18: nothing records that the 2026-12-17 outputs were never scored or seen."""
    adr = (
        runner.ROOT / "docs/ADR/225-proposed-document-ocr-model-eval-006.md"
    ).read_text(encoding="utf-8")
    log = (runner.ROOT / "dev_log/dev_log.md").read_text(encoding="utf-8")
    for text in (adr, log):
        assert "Lần chạy đó không bao giờ được chấm" not in text
        assert "chưa bao giờ được chấm (không có `report.json`)" not in text
        assert "đều đến từ đầu vào giả của review" not in text
        assert "(không được chấm)" not in text
    assert "**không bao giờ được chấm**" not in adr
    assert "không khẳng định bản đăng ký lại độc lập với lần chạy đó" in adr
