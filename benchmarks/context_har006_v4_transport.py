"""V4 transport wrapper: v3 capture semantics plus an SSE capture response."""

from __future__ import annotations

import json
import httpx
from benchmarks import context_har006_v3 as v3

SSE_CAPTURE = b'data: {"choices":[{"delta":{"content":""},"finish_reason":null}]}\n\ndata: [DONE]\n\n'


class CaptureTransport(v3.RecordingTransport):
    async def completion(self, request, body, context, record):
        if context.get("forward") is False and json.loads(body).get("stream") is True:
            context["completions"] += 1
            record.update(
                status=200, response={"sse": SSE_CAPTURE.decode(), "stream": True}
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=SSE_CAPTURE,
                request=request,
            )
        return await super().completion(request, body, context, record)
