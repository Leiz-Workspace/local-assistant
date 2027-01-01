"""OCR-2 engine selection skeleton (ADR-225 §10): default CORE identity, OvisOCR3 option, fallbacks."""

import asyncio
import contextlib
import hashlib
import json
import logging

import httpx
import pytest

from apps.api.services import document_ocr
from apps.api.services.vision_ocr import transcribe_image
from src.application.services import ocr_engine
from src.application.services.file_storage_policy import StoragePolicyError

CORE_REPLY = {"text": "lõi", "tables": [], "uncertain_regions": []}
OVIS_MARKUP = (
    "# Báo cáo\n\nDoanh thu tăng.\n"
    '<table><tr><td rowspan="2">Tổ</td><td colspan="2">Điểm</td></tr><tr><td>Toán</td><td>Văn</td></tr></table>\n'
    '<img src="images/bbox_1_2_3_4.jpg" />'
)


class Recorder:
    """A MockTransport handler that records requests and serves a model identity and reply."""

    def __init__(self, alias, content, finish="stop", status=200):
        self.alias, self.content, self.finish, self.status = (
            alias,
            content,
            finish,
            status,
        )
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": self.alias}]})
        if self.status != 200:
            return httpx.Response(self.status)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": self.finish, "message": {"content": self.content}}
                ]
            },
        )


def core():
    return Recorder("qwen3.5-9b-core", json.dumps(CORE_REPLY))


def lease_factory(granted=True, log=None):
    @contextlib.asynccontextmanager
    async def lease():
        if log is not None:
            log.append("acquire")
        try:
            yield granted
        finally:
            if log is not None:
                log.append("release")

    return lease


OVIS_ENV = {"ASSISTANT_OCR_ENGINE": "ovisocr3"}


# ---------------------------------------------------------------- selection


@pytest.mark.parametrize(
    "value", [None, "", "core_vlm", " CORE_VLM ", "paddle", "nemotron"]
)
def test_default_and_unknown_values_select_core_vlm(value):
    env = {} if value is None else {"ASSISTANT_OCR_ENGINE": value}
    assert ocr_engine.selected_engine(env) == "core_vlm"


def test_ovisocr3_is_an_option_and_the_process_default_is_core(monkeypatch):
    assert (
        ocr_engine.selected_engine({"ASSISTANT_OCR_ENGINE": "OvisOCR3"}) == "ovisocr3"
    )
    monkeypatch.delenv("ASSISTANT_OCR_ENGINE", raising=False)
    assert ocr_engine.selected_engine() == "core_vlm"


@pytest.mark.parametrize(
    "url,expected",
    [
        (None, "http://127.0.0.1:18091"),
        ("http://127.0.0.1:9000", "http://127.0.0.1:9000"),
        ("http://localhost:9000/", "http://localhost:9000"),
        ("http://[::1]:9000", "http://[::1]:9000"),
    ],
)
def test_loopback_urls_are_accepted(url, expected):
    env = {} if url is None else {"ASSISTANT_OCR_OVISOCR3_URL": url}
    assert ocr_engine.ovisocr3_url(env) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:9000",
        "http://10.0.0.5:9000",
        "http://127.0.0.1",
        "http://user:pw@127.0.0.1:9000",
        "http://127.0.0.1:9000/v1",
        "http://127.0.0.1:9000?x=1",
        "http://127.0.0.1:99999",
        "http://evil.example:9000",
    ],
)
def test_non_loopback_or_decorated_urls_are_refused(url):
    with pytest.raises(ValueError):
        ocr_engine.ovisocr3_url({"ASSISTANT_OCR_OVISOCR3_URL": url})


def test_markup_maps_into_the_vision_contract_without_repeating_tables():
    result = ocr_engine.markup_to_vision(OVIS_MARKUP)
    assert result["text"] == "Báo cáo\nDoanh thu tăng."
    assert result["tables"] == [{"rows": [["Tổ", "Điểm", ""], ["", "Toán", "Văn"]]}]
    assert result["uncertain_regions"] == ["figure_not_transcribed"]
    assert ocr_engine.markup_to_vision("") == {
        "text": "",
        "tables": [],
        "uncertain_regions": [],
    }


def test_prompt_constant_is_the_pinned_official_prompt():
    assert document_ocr.prompt_digest() == document_ocr.OVISOCR3_PROMPT_SHA256
    assert (
        hashlib.sha256(document_ocr.OVISOCR3_PROMPT.encode())
        .hexdigest()
        .startswith("dbf31d58")
    )


# ---------------------------------------------------------------- default path identity


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "env",
    [{}, {"ASSISTANT_OCR_ENGINE": "core_vlm"}, {"ASSISTANT_OCR_ENGINE": "unknown"}],
)
async def test_core_vlm_sends_byte_identical_requests_to_the_existing_path(env):
    direct, dispatched = core(), core()
    expected = await transcribe_image(
        "cGFnZQ==", transport=httpx.MockTransport(direct), max_tokens=900
    )
    got = await document_ocr.transcribe_page(
        "cGFnZQ==",
        transport=httpx.MockTransport(dispatched),
        max_tokens=900,
        environ=env,
    )
    assert got == expected
    assert [(r.method, str(r.url), r.content) for r in direct.requests] == [
        (r.method, str(r.url), r.content) for r in dispatched.requests
    ]
    assert [dict(r.headers) for r in direct.requests] == [
        dict(r.headers) for r in dispatched.requests
    ]


# ---------------------------------------------------------------- ovisocr3 option


@pytest.mark.asyncio
async def test_ovisocr3_reads_maps_and_validates_under_a_lease(caplog):
    ovis, log = Recorder("ovisocr3", OVIS_MARKUP), []
    with caplog.at_level(logging.INFO):
        result = await document_ocr.transcribe_page(
            "cGFnZQ==",
            transport=httpx.MockTransport(core()),
            environ=OVIS_ENV,
            lease=lease_factory(log=log),
            ocr_transport=httpx.MockTransport(ovis),
        )
    assert result["engine"] == "ovisocr3" and result["tables"][0]["rows"][1] == [
        "",
        "Toán",
        "Văn",
    ]
    assert log == ["acquire", "release"]
    body = json.loads(ovis.requests[1].content)
    assert body == document_ocr.ovisocr3_payload("cGFnZQ==")
    assert (
        ovis.requests[0].url.host == "127.0.0.1" and ovis.requests[0].url.port == 18091
    )
    assert (
        "Doanh thu" not in caplog.text
        and "ocr_engine_page engine=ovisocr3" in caplog.text
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["no_lease", "refused", "status", "alias", "bad_url"])
async def test_unavailable_ovisocr3_falls_back_to_core_vision(case, caplog):
    fallback = core()
    ovis = Recorder(
        "other" if case == "alias" else "ovisocr3",
        OVIS_MARKUP,
        status=503 if case == "status" else 200,
    )
    env = dict(OVIS_ENV)
    if case == "bad_url":
        env["ASSISTANT_OCR_OVISOCR3_URL"] = "http://10.1.1.1:80"
    lease = None if case == "no_lease" else lease_factory(granted=case != "refused")
    with caplog.at_level(logging.WARNING):
        result = await document_ocr.transcribe_page(
            "cGFnZQ==",
            transport=httpx.MockTransport(fallback),
            environ=env,
            lease=lease,
            ocr_transport=httpx.MockTransport(ovis),
        )
    assert result["engine"] == "qwen3.5-9b-core" and len(fallback.requests) == 2
    assert "ocr_engine_fallback engine=ovisocr3" in caplog.text
    if case in ("no_lease", "refused", "bad_url"):
        assert ovis.requests == []


@pytest.mark.asyncio
async def test_ovisocr3_deadline_falls_back_and_releases_the_lease(monkeypatch):
    monkeypatch.setattr(document_ocr, "OVISOCR3_TIMEOUT_SECONDS", 0.05)
    log = []

    async def slow(request):
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "ovisocr3"}]})
        await asyncio.sleep(5)
        return httpx.Response(200)

    fallback = core()
    result = await document_ocr.transcribe_page(
        "cGFnZQ==",
        transport=httpx.MockTransport(fallback),
        environ=OVIS_ENV,
        lease=lease_factory(log=log),
        ocr_transport=httpx.MockTransport(slow),
    )
    assert result["engine"] == "qwen3.5-9b-core" and log == ["acquire", "release"]


@pytest.mark.asyncio
async def test_cancellation_propagates_releases_the_lease_and_never_falls_back():
    log, started, fallback = [], asyncio.Event(), core()

    async def hang(request):
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "ovisocr3"}]})
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(
        document_ocr.transcribe_page(
            "cGFnZQ==",
            transport=httpx.MockTransport(fallback),
            environ=OVIS_ENV,
            lease=lease_factory(log=log),
            ocr_transport=httpx.MockTransport(hang),
        )
    )
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert log == ["acquire", "release"] and fallback.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content,finish,code",
    [
        (OVIS_MARKUP, "length", "vision_incomplete_result"),
        (
            "<table>" + "<tr><td>x</td></tr>" * 150 + "</table>" + "y" * 70000,
            "stop",
            "vision_invalid_result",
        ),
    ],
)
async def test_invalid_ovisocr3_results_fail_closed_without_fallback(
    content, finish, code
):
    fallback = core()
    with pytest.raises(StoragePolicyError) as error:
        await document_ocr.transcribe_page(
            "cGFnZQ==",
            transport=httpx.MockTransport(fallback),
            environ=OVIS_ENV,
            lease=lease_factory(),
            ocr_transport=httpx.MockTransport(
                Recorder("ovisocr3", content, finish=finish)
            ),
        )
    assert error.value.code == code and fallback.requests == []


@pytest.mark.asyncio
async def test_oversized_ovisocr3_reply_is_refused_before_decoding():
    def huge(request):
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "ovisocr3"}]})
        return httpx.Response(200, content=b"x" * (65 * 1024))

    with pytest.raises(StoragePolicyError) as error:
        await document_ocr.transcribe_ovisocr3(
            "cGFnZQ==",
            environ={},
            lease=lease_factory(),
            transport=httpx.MockTransport(huge),
        )
    assert error.value.code == "vision_invalid_result"


def test_skeleton_is_not_wired_into_any_product_route():
    """OCR-2 proper (owner approval, INFRA-2 lease) wires it; until then no product module uses it.

    ``core_pool`` only books room for its calls, should anybody ever make one.
    """
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1]
    users = [
        path.relative_to(root).as_posix()
        for folder in ("apps", "src")
        for path in (root / folder).rglob("*.py")
        if "document_ocr" in path.read_text(encoding="utf-8")
        and path.name not in {"document_ocr.py", "core_pool.py"}
    ]
    assert users == []
