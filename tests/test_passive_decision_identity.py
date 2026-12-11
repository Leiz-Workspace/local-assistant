"""ADR-216 §12: decision request bytes are identical with ASSISTANT_RAG_PASSIVE on or off.

The O2 turn runs through the authenticated /chat and /chat/stream routes with a prebuilt RAG
scope and a fake retrieval. Each decision is composed by a real ProductInference against a
recording llama fake, so the compared bytes are the payloads llama would receive.
"""

import contextlib
import json
from uuid import UUID

import httpx
import pytest

from apps.harness import routes
from apps.harness.inference import ProductInference
from src.application.services import host_clock
from src.application.services import passive_retrieval as pr
from tests.test_agent_create_tools import agent_client, answer
from tests.test_compact_path_bytes import NOW, Backend
from tests.test_product_harness import PREFIX, bearer

FILE = UUID("00000000-0000-0000-0000-0000000000c1")
QUESTION = "Hợp đồng này hết hạn khi nào?"


class DecisionBackend(Backend):
    """Recording llama fake whose non-stream reply is a valid O2 answer action."""

    def __call__(self, request):
        if request.url.path == "/v1/chat/completions":
            payload = json.loads(request.content)
            if not payload.get("stream"):
                self.payloads.append(payload)
                content = json.dumps(answer("ok"))
                message = {"role": "assistant", "content": content}
                return httpx.Response(
                    200,
                    json={"choices": [{"message": message, "finish_reason": "stop"}]},
                )
        return super().__call__(request)


class Retrieval:
    def __init__(self):
        self.calls = 0

    @contextlib.asynccontextmanager
    async def operation(self, owner, query, *, top_k=5, file_ids=None):
        self.calls += 1
        hit = {
            "file_id": str(FILE),
            "chunk_id": "c1",
            "score": 0.9,
            "text": "Hạn hợp đồng là 31/12.",
        }
        yield {"hits": [hit], "content_trust": "untrusted"}, ()

    async def shutdown(self):
        return None


def real_decisions(inference):
    """Compose every decision with a real ProductInference; record the llama payloads."""
    backend = DecisionBackend()
    product = ProductInference(transport=httpx.MockTransport(backend))
    catalogs = []

    async def action(messages, *, catalog=(), **options):
        catalogs.append([item["name"] for item in catalog])
        await product.action(messages, catalog=catalog, **options)
        return json.dumps(answer("Hạn là 31/12."), ensure_ascii=False)

    inference.action = action
    return backend, catalogs


def turn(auth_settings, tmp_path, monkeypatch, path, flag):
    """One RAG-scoped O2 turn; returns (decision payloads, catalogs, answer options)."""
    monkeypatch.setenv("ASSISTANT_RAG_PASSIVE", flag)
    folder = tmp_path / f"{path.strip('/').replace('/', '-')}-{flag}"
    folder.mkdir()
    client, inference = agent_client(folder, monkeypatch, [], documents=False)
    backend, catalogs = real_decisions(inference)
    retrieval = Retrieval()
    body = {"messages": [{"role": "user", "content": QUESTION}]}
    body["rag_file_ids"] = [str(FILE)]
    with client:
        client.app.state.retrieval_service = retrieval
        response = client.post(PREFIX + path, headers=bearer(auth_settings), json=body)
    assert response.status_code == 200, response.text
    ((_, options),) = inference.calls
    assert retrieval.calls == (1 if flag == "1" else 0)
    return backend.payloads, catalogs, options


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_decision_bytes_are_identical_with_the_flag_on_or_off(
    auth_settings, tmp_path, monkeypatch, path
):
    monkeypatch.setattr(host_clock, "host_now", lambda: NOW)
    # A prebuilt scope: file.search is offered and the passive search has a scope.
    monkeypatch.setattr(routes, "rag_scope", lambda request, owner, body: (FILE,))
    off = turn(auth_settings, tmp_path, monkeypatch, path, "0")
    on = turn(auth_settings, tmp_path, monkeypatch, path, "1")
    (off_payloads, off_catalogs, off_answer), (on_payloads, on_catalogs, on_answer) = (
        off,
        on,
    )
    assert off_payloads and "file.search" in off_catalogs[0]
    assert json.dumps(on_payloads, sort_keys=True) == json.dumps(
        off_payloads, sort_keys=True
    )
    assert on_payloads == off_payloads and on_catalogs == off_catalogs
    for payload in on_payloads:
        text = json.dumps(payload, ensure_ascii=False)
        assert pr.PASSIVE_NOTE not in text and pr.HEADER not in text
    # Not vacuous: with the flag on the answer request carries the passive block.
    assert pr.NOTE_OPTION not in off_answer
    assert pr.NOTE_OPTION in on_answer
    block = on_answer["evidence"][on_answer[pr.NOTE_OPTION]]
    assert block.startswith(pr.HEADER.encode())
    # ADR-217 guarded format: the short untouched hit is kept and closed by "[/R1]".
    assert "Hạn hợp đồng là 31/12." in block.decode() and block.endswith(b"\n[/R1]")
