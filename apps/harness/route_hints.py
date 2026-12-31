"""Record the web pre-router's suggestion outcomes as content-free audit lines for TPE-2 (ADR-202 D11).

The browser's deterministic pre-router only shows suggestion chips; it never runs a tool. Each
accepted chip, dismissed chip row and sent message reports a closed vocabulary here: the event,
the rule identifiers that fired, the suggested tools, the tool the sent message actually named and
the attachment count. No text, URL, file name or query reaches this route or its log line.
"""

import collections
import logging
import time
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from apps.harness.inference import MAX_ATTACHMENTS
from apps.harness.routes import HarnessRoute, owner_service
from apps.harness.service import HarnessError
from src.application.services import capabilities

LOGGER = logging.getLogger(__name__)
# Rule identifiers of prerouter.js, in its evaluation order.
RULES = (
    "url",
    "attachment_edit",
    "create_word",
    "create_excel",
    "create_image",
    "date_question",
    "kb_documents",
    "search_keyword",
    "create_music",
)
WINDOW_SECONDS = 60
WINDOW_EVENTS = 120
Rule = Literal[
    "url",
    "attachment_edit",
    "create_word",
    "create_excel",
    "create_image",
    "date_question",
    "search_keyword",
    "kb_documents",
    "create_music",
]
# Every /command, built from the capability registry (a Literal compares as a set).
Tool = Literal[capabilities.COMMAND_ORDER]

router = APIRouter(prefix="/api/v1/harness", route_class=HarnessRoute)


class RouteHint(BaseModel):
    """One pre-router outcome in a closed vocabulary; unknown keys and values are refused."""

    model_config = ConfigDict(extra="forbid")

    event: Literal["accepted", "dismissed", "sent"]
    rules: list[Rule] = Field(default_factory=list, max_length=len(RULES))
    tools: list[Tool] = Field(default_factory=list, max_length=3)
    chosen: Tool | None = None
    attachments: int = Field(default=0, ge=0, le=MAX_ATTACHMENTS)


class HintLimiter:
    """Bound log lines per owner in a sliding window so a page cannot flood the journal."""

    def __init__(
        self, limit=WINDOW_EVENTS, seconds=WINDOW_SECONDS, clock=time.monotonic
    ):
        """Start with no recorded events."""
        self.limit, self.seconds, self.clock = limit, seconds, clock
        self.events = collections.defaultdict(collections.deque)

    def allow(self, owner):
        """Record one event for the owner, or return False when the window is full."""
        now = self.clock()
        window = self.events[owner]
        while window and now - window[0] >= self.seconds:
            window.popleft()
        if len(window) >= self.limit:
            return False
        window.append(now)
        return True


def hint_limiter(app):
    """Return the process-wide limiter, created on first use."""
    limiter = getattr(app.state, "route_hint_limiter", None)
    if limiter is None:
        limiter = app.state.route_hint_limiter = HintLimiter()
    return limiter


@router.post("/route-hints", status_code=204)
async def route_hint(body: RouteHint, request: Request):
    """Log one pre-router outcome without any message content."""
    owner, _ = await owner_service(request)
    if not hint_limiter(request.app).allow(owner):
        raise HarnessError("route_hint_rate_limited", 429)
    rules = sorted(set(body.rules), key=RULES.index)
    tools = list(dict.fromkeys(body.tools))
    LOGGER.info(
        "chat_preroute_event owner_id=%s event=%s rules=%s tools=%s chosen=%s "
        "matched=%s attachments=%d",
        owner,
        body.event,
        ",".join(rules) or "-",
        ",".join(tools) or "-",
        body.chosen or "-",
        body.chosen is not None and body.chosen in tools,
        body.attachments,
    )
    return Response(status_code=204)
