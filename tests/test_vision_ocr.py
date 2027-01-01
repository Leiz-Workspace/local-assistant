"""Verify bounded loopback model protocol, schema constraints and fail-closed VLM errors."""

import json

import httpx
import pytest

from apps.api.services.vision_ocr import (
    PAGE_MAX_TOKENS,
    PAGE_TOKENS,
    UNSTUCK,
    transcribe_image,
)
from src.application.services.file_storage_policy import StoragePolicyError


@pytest.mark.asyncio
async def test_schema_constrained_transcription_without_tools_or_history():
    """Use only fixed transcription prompts and a sanitized inline image with a strict output schema."""

    def handler(request):
        """Serve a configured CORE identity and inspect its restricted transcription request."""
        assert request.url.host == "127.0.0.1"
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen3.5-9b-core"}]})
        payload = json.loads(request.content)
        assert payload["response_format"]["type"] == "json_schema"
        assert payload["max_tokens"] == 1024 and payload["temperature"] == 0
        assert not payload["chat_template_kwargs"]["enable_thinking"]
        assert "tools" not in payload and len(payload["messages"]) == 2
        assert (
            payload["messages"][1]["content"][1]["image_url"]["url"]
            == "data:image/png;base64,sanitized"
        )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "text": "sample",
                                    "tables": [],
                                    "uncertain_regions": ["blurred"],
                                }
                            )
                        },
                    }
                ]
            },
        )

    result = await transcribe_image("sanitized", transport=httpx.MockTransport(handler))
    assert result["text"] == "sample" and result["engine"] == "qwen3.5-9b-core"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    [
        "model",
        "status",
        "redirect",
        "timeout",
        "length",
        "malformed",
        "schema",
        "large",
        "choices",
    ],
)
async def test_model_failures_are_sanitized(kind):
    """Reject identity drift, redirects, incomplete generation and malformed/oversized model replies."""

    def handler(request):
        """Inject only controlled failures and never echo request raster content into an error."""
        if request.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={
                    "data": [{"id": "wrong" if kind == "model" else "qwen3.5-9b-core"}]
                },
            )
        if kind == "timeout":
            raise httpx.ReadTimeout("private-response", request=request)
        if kind in ("status", "redirect"):
            return httpx.Response(
                503 if kind == "status" else 302,
                headers={"Location": "https://example.invalid"},
            )
        if kind == "large":
            return httpx.Response(200, content=b"x" * 65537)
        if kind == "choices":
            return httpx.Response(200, json={"choices": []})
        content = (
            "broken"
            if kind == "malformed"
            else json.dumps(
                {
                    "text": "x",
                    "tables": [],
                    "uncertain_regions": [],
                    **({"confidence": 99} if kind == "schema" else {}),
                }
            )
        )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "length" if kind == "length" else "stop",
                        "message": {"content": content},
                    }
                ]
            },
        )

    with pytest.raises(StoragePolicyError) as error:
        await transcribe_image("sanitized", transport=httpx.MockTransport(handler))
    assert error.value.code in (
        "vision_unavailable",
        "vision_model_mismatch",
        "vision_invalid_result",
        "vision_incomplete_result",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tail", "asked"),
    [
        (" ." * 400, 2),
        # Against a row of empty cells the other way does nothing, so it is not tried.
        ('"",\n          ' * 60, 1),
        ("".join(f"dòng {n}: {n * 7919}\n" for n in range(80)), 1),
        (" ." * 50, 1),
    ],
)
async def test_a_page_that_got_stuck_is_read_once_more_another_way(tail, asked):
    """Only a reply that ends in a repetition is asked again; a page too long for it is not."""
    sent = []

    def handler(request):
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen3.5-9b-core"}]})
        sent.append(json.loads(request.content))
        whole = {"text": "Ngày 09/03/2018", "tables": [], "uncertain_regions": []}
        stuck = len(sent) == 1
        choice = {
            "finish_reason": "length" if stuck else "stop",
            "message": {
                "content": "Giờ:" + tail if stuck else json.dumps(whole),
            },
        }
        return httpx.Response(200, json={"choices": [choice]})

    reading = transcribe_image("sanitized", transport=httpx.MockTransport(handler))
    if asked == 1:
        with pytest.raises(StoragePolicyError, match="vision_incomplete_result"):
            await reading
    else:
        assert (await reading)["text"] == "Ngày 09/03/2018"
        assert sent[1] == {**sent[0], **UNSTUCK}
    assert len(sent) == asked and "dry_multiplier" not in sent[0]


@pytest.mark.asyncio
async def test_a_page_that_stays_stuck_is_given_up_after_two_readings():
    sent = []

    def handler(request):
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen3.5-9b-core"}]})
        sent.append(request)
        choice = {"finish_reason": "length", "message": {"content": "." * 900}}
        return httpx.Response(200, json={"choices": [choice]})

    with pytest.raises(StoragePolicyError, match="vision_incomplete_result"):
        await transcribe_image("sanitized", transport=httpx.MockTransport(handler))
    assert len(sent) == 2


class Busy(httpx.MockTransport):
    """CORE with a line for its memory; ``free`` says whether room comes in time."""

    def __init__(self, handler, free):
        super().__init__(handler)
        self.free, self.rooms = free, []

    async def room(self, tokens):
        self.rooms.append(tokens)
        return self.free


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["no_room", "slow", "broken", "another_model"])
async def test_a_second_reading_that_fails_is_the_fault_of_that_page_alone(failure):
    """A 503 would stop the pages after it too, and they can be read."""
    sent, models = [], []

    def handler(request):
        if request.url.path == "/v1/models":
            models.append(request)
            other = failure == "another_model" and len(models) == 2
            alias = "other" if other else "qwen3.5-9b-core"
            return httpx.Response(200, json={"data": [{"id": alias}]})
        sent.append(request)
        if len(sent) == 2:
            if failure == "slow":
                raise httpx.ReadTimeout("slow")
            return httpx.Response(500)
        choice = {"finish_reason": "length", "message": {"content": "." * 900}}
        return httpx.Response(200, json={"choices": [choice]})

    busy = Busy(handler, failure != "no_room")
    # Another model in its place is no fault of the page.
    changed = failure == "another_model"
    code = "vision_model_mismatch" if changed else "vision_incomplete_result"
    with pytest.raises(StoragePolicyError, match=code) as raised:
        await transcribe_image("sanitized", transport=busy)
    assert raised.value.status_code == (503 if changed else 502)
    assert busy.rooms == [PAGE_TOKENS]
    assert len(sent) == (1 if failure in ("no_room", "another_model") else 2)


def vision_backend(alias, seen):
    """Serve one alias and a valid transcription while recording each request's port and path."""

    def handler(request):
        """Answer the identity probe and the transcription."""
        seen.append((request.url.port, request.url.path))
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": alias}]})
        assert json.loads(request.content)["model"] == alias
        content = json.dumps({"text": "t", "tables": [], "uncertain_regions": []})
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": content}}]
            },
        )

    return handler


@pytest.mark.asyncio
async def test_transcription_follows_the_deployment_profile_base_url(monkeypatch):
    """ADR-201: the alias and validated URL come from the active profile, not a fixed CORE."""
    from apps.api.core import deployment

    monkeypatch.setenv("AEVRA_PROFILE", "core")
    monkeypatch.setenv("AEVRA_MODEL_BASE_URL", "http://127.0.0.1:18085")
    deployment.reset_for_tests()
    seen = []
    alias = "qwen3.5-9b-core"
    result = await transcribe_image(
        "sanitized", transport=httpx.MockTransport(vision_backend(alias, seen))
    )
    assert result["engine"] == alias
    assert {port for port, _ in seen} == {18085}


def forbid_http(monkeypatch):
    """Make any HTTP client construction fail so a refusal provably precedes network I/O."""
    from apps.api.services import vision_ocr

    def forbidden(*arguments, **options):
        """Fail if the refused profile reaches the model client."""
        pytest.fail("vision HTTP client constructed for a refused profile")

    monkeypatch.setattr(vision_ocr.httpx, "AsyncClient", forbidden)


@pytest.mark.usefixtures("text_only_unrestricted")
@pytest.mark.asyncio
async def test_unrestricted_active_profile_is_refused_before_any_request(
    monkeypatch, caplog
):
    """ADR-201 D3: under unrestricted no image reaches the model; not even /v1/models is probed."""
    from apps.api.core import deployment

    caplog.set_level("INFO")
    monkeypatch.setenv("AEVRA_PROFILE", "unrestricted")
    deployment.reset_for_tests()
    seen = []
    with pytest.raises(StoragePolicyError) as error:
        await transcribe_image(
            "sanitized",
            transport=httpx.MockTransport(
                vision_backend("qwen3.5-9b-unrestricted", seen)
            ),
        )
    assert (error.value.code, error.value.status_code) == ("vision_unavailable", 503)
    assert seen == []
    assert "vision_refused code=vision_profile_not_allowed" in caplog.text
    assert "sanitized" not in caplog.text
    forbid_http(monkeypatch)
    with pytest.raises(StoragePolicyError) as error:
        await transcribe_image("sanitized")
    assert error.value.code == "vision_unavailable"


@pytest.mark.usefixtures("text_only_unrestricted")
@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["unrestricted", "Core", "x"])
async def test_explicit_non_vision_profile_is_refused_before_any_request(
    monkeypatch, profile
):
    """An explicit profile that is not a main model is refused even when the process runs core."""
    seen = []
    forbid_http(monkeypatch)
    with pytest.raises(StoragePolicyError) as error:
        await transcribe_image(
            "sanitized",
            transport=httpx.MockTransport(vision_backend("qwen3.5-9b-core", seen)),
            profile=profile,
        )
    assert error.value.code == "vision_unavailable"
    assert seen == []


def test_the_main_models_may_read_pictures():
    """ADR-260: both main models see; non-strings and other names are never allowed."""
    from apps.api.core.deployment import vision_allowed

    assert vision_allowed("core") and vision_allowed("unrestricted")
    for value in ("Unrestricted", "CORE", " core", "", None, ["core"]):
        assert not vision_allowed(value)


@pytest.mark.asyncio
async def test_max_tokens_keyword_reaches_the_request_and_prompt_is_unchanged():
    """ADR-201 S2: callers may lower the output budget; the D21 prompt stays byte-identical."""
    from apps.api.services import vision_ocr

    seen = []

    def handler(request):
        """Record the transcription payload."""
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen3.5-9b-core"}]})
        seen.append(json.loads(request.content))
        content = json.dumps({"text": "t", "tables": [], "uncertain_regions": []})
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": content}}]
            },
        )

    await transcribe_image(
        "sanitized", transport=httpx.MockTransport(handler), max_tokens=512
    )
    assert seen[0]["max_tokens"] == 512
    assert seen[0]["messages"][0]["content"] == vision_ocr.PROMPT
    assert vision_ocr.PROMPT.startswith("Transcribe visible text exactly and")
    # Without this the signer beside the list of recipients was left out of real letters.
    assert "the left part and then the right part" in vision_ocr.PROMPT


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, PAGE_MAX_TOKENS + 1, True, 1.5, "1024"])
async def test_invalid_max_tokens_is_refused_before_any_request(value):
    """An out-of-range or non-integer budget fails before the model is contacted."""
    seen = []

    def handler(request):
        """Fail if any request is sent."""
        seen.append(request.url.path)
        return httpx.Response(500)

    with pytest.raises(StoragePolicyError) as error:
        await transcribe_image(
            "sanitized", transport=httpx.MockTransport(handler), max_tokens=value
        )
    assert error.value.code == "vision_invalid_request"
    assert seen == []
