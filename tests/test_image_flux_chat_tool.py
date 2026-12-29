"""Check /image with a FLUX-like backend (ADR-226): the FLUX prompt, its label and size; SD unchanged."""

from uuid import uuid4

import pytest
from test_chat_tool_image import EnglishPlanner, FakeBackend, english, run, tools_for

from apps.harness import image_tool
from apps.harness.chat_tools import ToolCall
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.image_generation import LocalImageBackend
from src.infrastructure.image_generation_flux import FluxImageBackend


class FluxLikeBackend(FakeBackend):
    """A fake backend that declares a multilingual encoder, a label and a request size."""

    prompt_language = "any"
    model_label = "FLUX.2 [klein] 4B"

    def __init__(self, *, size=(768, 768), **options):
        super().__init__(**options)
        self.size = size

    def request_size(self):
        return self.size


@pytest.mark.asyncio
async def test_flux_backend_gets_the_quoted_words_with_their_diacritics(tmp_path):
    planner = EnglishPlanner(english('A shop sign reading "Phở bò Hà Nội"'))
    backend = FluxLikeBackend()
    store = ArtifactStore(tmp_path / "state")
    outcome = await run(
        tools_for(backend=backend, store=store, planner=planner),
        'Biển hiệu quán ghi "Phở bò Hà Nội"',
    )
    assert outcome.state == "done"
    assert len(planner.calls) == 1
    (call,) = backend.calls
    assert call.prompt == 'A shop sign reading "Phở bò Hà Nội"'
    assert (call.width, call.height) == (768, 768)
    text = outcome.evidence.decode()
    assert "bằng mô hình FLUX.2 [klein] 4B chạy cục bộ" in text
    assert "chỉ hiểu tiếng Anh" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "size", [None, (768,), ("768", 768), (768.0, 768.0), [768, 768], (True, 768)]
)
async def test_a_malformed_request_size_keeps_the_default(tmp_path, size):
    backend = FluxLikeBackend(size=size)
    store = ArtifactStore(tmp_path / "state")
    outcome = await run(tools_for(backend=backend, store=store), "a red bicycle")
    assert outcome.state == "done"
    assert (backend.calls[-1].width, backend.calls[-1].height) == (512, 512)


@pytest.mark.asyncio
async def test_a_request_size_outside_the_schema_is_refused(tmp_path):
    backend = FluxLikeBackend(size=(2048, 2048))
    store = ArtifactStore(tmp_path / "state")
    outcome = await run(tools_for(backend=backend, store=store), "a red bicycle")
    assert outcome.state == "failed" and outcome.code == "tool_arguments_invalid"
    assert backend.calls == []


@pytest.mark.asyncio
async def test_a_raising_request_size_keeps_the_default(tmp_path):
    class Broken(FluxLikeBackend):
        def request_size(self):
            raise RuntimeError("PRIVATE")

    backend = Broken()
    store = ArtifactStore(tmp_path / "state")
    outcome = await run(tools_for(backend=backend, store=store), "a red bicycle")
    assert outcome.state == "done" and backend.calls[-1].width == 512


@pytest.mark.asyncio
async def test_sd15_and_unlabelled_backends_keep_the_rewrite_and_evidence(tmp_path):
    """An SD 1.5 picture: rewrite through CORE, 512x512, the same label."""
    planner = EnglishPlanner()
    backend = FakeBackend()
    store = ArtifactStore(tmp_path / "state")
    outcome = await run(
        tools_for(backend=backend, store=store, planner=planner),
        "Hồ nước lúc bình minh",
    )
    assert outcome.state == "done" and len(planner.calls) == 1
    assert backend.calls[-1].prompt == "a calm lake at sunrise, watercolor"
    assert (backend.calls[-1].width, backend.calls[-1].height) == (512, 512)
    assert "bằng mô hình Stable Diffusion 1.5 chạy cục bộ" in outcome.evidence.decode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "asked, size",
    [
        ("Tạo ảnh dọc một con mèo", (576, 768)),
        ("Tạo ảnh một con mèo", (768, 768)),
    ],
)
async def test_the_users_own_words_choose_the_shape(tmp_path, asked, size):
    """The model's shorter description left "dọc" out (live 2026-12-27)."""
    backend = FluxLikeBackend()
    reader = EnglishPlanner(shape="tall")
    tools = tools_for(
        backend=backend, store=ArtifactStore(tmp_path / "state"), planner=reader
    )
    call = ToolCall("image", "một con mèo", owner_text=asked)
    outcome = await tools.run(uuid4(), call, run_id=uuid4())
    assert outcome.state == "done"
    assert (backend.calls[-1].width, backend.calls[-1].height) == size
    # One prompt call, and the shape question only when the user names a shape.
    assert len(reader.calls) == 1 + ("dọc" in asked)


def test_real_backends_declare_their_prompt_language_and_label():
    sd = LocalImageBackend(environ={})
    assert image_tool.model_label(sd) == image_tool.MODEL_LABEL
    assert not image_tool.multilingual(sd) and image_tool.request_size(sd) is None
    fx = FluxImageBackend(environ={})
    assert (
        image_tool.multilingual(fx)
        and image_tool.model_label(fx) == "FLUX.2 [klein] 4B"
    )
    # Not ready (no measured envelope): no size is offered, so the default applies.
    assert image_tool.request_size(fx) is None
    assert image_tool.model_label(object()) == "Stable Diffusion 1.5"
    assert not image_tool.multilingual(type("B", (), {"prompt_language": "ANY"})())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("backend", "expected"),
    [(FluxLikeBackend(), (768, 768)), (FluxLikeBackend(size=None), (512, 512))],
)
async def test_the_media_translator_gets_the_backend_request_size(
    tmp_path, backend, expected
):
    """ADR-226 + ADR-227 WP5: the translator path keeps the FLUX request size."""

    class Translator:
        def __init__(self):
            self.calls = []

        async def prepare_text(self, text, **options):
            self.calls.append(options)
            return type("Outcome", (), {"prompt": text})()

    translator = Translator()
    planner = EnglishPlanner()
    tools = tools_for(
        backend=backend, store=ArtifactStore(tmp_path / "state"), planner=planner
    )
    tools.app.state.media_prompt = translator
    outcome = await run(tools, "Biển hiệu quán phở")
    assert outcome.state == "done" and planner.calls == []
    (options,) = translator.calls
    assert (options["width"], options["height"]) == expected
    assert (backend.calls[-1].width, backend.calls[-1].height) == expected


@pytest.mark.asyncio
async def test_a_rewritten_description_is_not_blamed_on_the_language(
    tmp_path, monkeypatch
):
    """A multilingual model takes any language: the answer is told of a rewrite, not its text."""

    async def rewritten(*args, **options):
        return "A detailed red bicycle, golden hour"

    monkeypatch.setattr(image_tool, "translated_prompt", rewritten)
    backend = FluxLikeBackend()
    tools = tools_for(backend=backend, store=ArtifactStore(tmp_path / "state"))
    tools.app.state.media_prompt = object()
    outcome = await run(tools, "xe đạp đỏ")
    text = outcome.evidence.decode()
    assert backend.calls[-1].prompt == "A detailed red bicycle, golden hour"
    assert "viết lại mô tả" in text
    assert "chỉ hiểu tiếng Anh" not in text and "golden hour" not in text
