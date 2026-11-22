import asyncio
import httpx
from benchmarks.context_har006_v4_transport import CaptureTransport


class Sink:
    def __init__(self):
        self.rows = []

    def write(self, row):
        self.rows.append(row)


async def _run():
    async def handler(request):
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}}]}, request=request
        )

    transport = CaptureTransport(httpx.MockTransport(handler), Sink())
    transport.open(phase="trb", input_id="x", forward=False, cell=1, draw=0, seed=1)
    request = httpx.Request(
        "POST", "http://core/v1/chat/completions", json={"stream": True}
    )
    response = await transport.handle_async_request(request)
    return response, transport.close()


def test_sse_capture():
    response, rows = asyncio.run(_run())
    assert response.status_code == 200
    assert b"[DONE]" in response.content
    assert rows[0]["response"]["stream"] is True
