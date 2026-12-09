"""P5 audit lines carry no prompt, skill text, skill name or router input (ADR-210 S15).

D owns this file. The router part is here; A (library scan, CRUD) and B (skill.load,
skill.read_file, transform tools) add their cases with their own fixtures.
"""

import asyncio
import logging
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from apps.harness import inference as inference_module
from apps.harness import routes
from src.application.ports.skill_source import SkillCatalogRow, SkillEntry, SkillView
from src.application.services.capability_router import Route, RouterInvalid

SECRET_TEXT = "SECRET-USER-TEXT-7f3a"
SECRET_NAME = "secret-skill-name-91c2"
SECRET_DESCRIPTION = "SECRET-DESCRIPTION-c0de"
SECRET_BODY = "SECRET-BODY-4b1d"
SECRETS = (SECRET_TEXT, SECRET_NAME, SECRET_DESCRIPTION, SECRET_BODY)


@pytest.fixture(autouse=True)
def router_on(monkeypatch):
    monkeypatch.setenv("ASSISTANT_AGENT_ROUTER", "1")
    monkeypatch.setenv("ASSISTANT_SKILL_CATALOG", "1")


def view():
    entry = SkillEntry(
        scope="workspace",
        name=SECRET_NAME,
        description=SECRET_DESCRIPTION,
        tier="third_party",
        state="ok",
        root_kind="workspace_aevra",
        bytes=100,
        raw_sha256="0" * 64,
        has_files=False,
        ignored_keys=(),
    )
    return SkillView(
        catalog=(SkillCatalogRow(SECRET_NAME, SECRET_DESCRIPTION),),
        names=(SECRET_NAME,),
        entries=(entry,),
    )


def run_route(inference, *, resolve=None):
    service = SimpleNamespace(
        chat_tools=SimpleNamespace(creation_ready=lambda name: False),
        inference=inference,
        resolve_skill=resolve
        or (
            lambda owner, workspace, scope, name: SimpleNamespace(
                instructions=SECRET_BODY
            )
        ),
    )
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(code_runner=None)),
        state=SimpleNamespace(),
    )
    latest = f"dùng skill để viết {SECRET_TEXT}"
    return asyncio.run(
        routes.turn_route(
            service,
            request,
            uuid4(),
            SimpleNamespace(attachments=[], workspace_id=None),
            [{"role": "user", "content": latest}],
            latest,
            {"usage_meter": {}},
            skill_view=view(),
        )
    )


def all_logs(caplog):
    return "\n".join(
        record.getMessage() + " " + repr(record.args) for record in caplog.records
    )


class Fixed:
    def __init__(self, result=None, error=None):
        self.result, self.error = result, error

    async def route(self, messages, **options):
        if self.error is not None:
            raise self.error
        return self.result


@pytest.mark.parametrize(
    "inference",
    [
        Fixed((Route(f"skill:{SECRET_NAME}", True), {"prompt_n": 5, "cache_n": 6})),
        Fixed(error=RouterInvalid()),
        Fixed(error=RuntimeError(SECRET_TEXT)),
        Fixed(error=TimeoutError(SECRET_TEXT)),
    ],
)
def test_router_audit_never_logs_text_names_or_bodies(caplog, inference):
    with caplog.at_level(logging.DEBUG):
        run_route(inference)
    text = all_logs(caplog)
    assert "agent_router" in text
    for secret in SECRETS:
        assert secret not in text


def test_skill_route_logs_only_a_name_digest(caplog):
    import hashlib

    inference = Fixed((Route(f"skill:{SECRET_NAME}"), {}))
    with caplog.at_level(logging.INFO):
        run_route(inference)
    digest = hashlib.sha256(SECRET_NAME.encode()).hexdigest()[:12]
    line = next(
        r.getMessage() for r in caplog.records if "agent_router " in r.getMessage()
    )
    assert "group=skill " in line and f"skill={digest}" in line
    assert any(
        "skill_routed tier=third_party" in r.getMessage() for r in caplog.records
    )


def test_failed_skill_resolution_logs_the_class_only(caplog):
    def resolve(owner, workspace, scope, name):
        raise RuntimeError(f"{SECRET_NAME} {SECRET_BODY}")

    with caplog.at_level(logging.DEBUG):
        run_route(Fixed((Route(f"skill:{SECRET_NAME}"), {})), resolve=resolve)
    text = all_logs(caplog)
    assert "agent_router_skill_failed error=RuntimeError" in text
    for secret in SECRETS:
        assert secret not in text


def test_router_core_call_logs_only_timings(caplog, monkeypatch):
    """ProductInference.route through the real plan(): only counts reach the log."""
    monkeypatch.setattr(inference_module, "require_current_binding", lambda: None)

    async def prepare(self, messages, **options):
        gateway = SimpleNamespace(
            base_url="http://core.test", model_id="core", _timeout=lambda: 5.0
        )
        return gateway, messages, {"preset_selected": "fast", "input_tokens": 300}

    monkeypatch.setattr(inference_module.ProductInference, "prepare", prepare)
    sent = []

    def handler(request):
        sent.append(request.content)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": '{"group":"none","deliberate":false}',
                        },
                    }
                ],
                "timings": {
                    "prompt_n": 210,
                    "cache_n": 4096,
                    "prompt_ms": 30.0,
                    "predicted_n": 9,
                },
            },
        )

    product = inference_module.ProductInference(transport=httpx.MockTransport(handler))
    with caplog.at_level(logging.DEBUG):
        route, timings = asyncio.run(
            product.route(
                [{"role": "user", "content": SECRET_TEXT}],
                groups=("none", f"skill:{SECRET_NAME}"),
                skill_rows=({"name": SECRET_NAME, "description": SECRET_DESCRIPTION},),
            )
        )
    assert route == Route() and timings["cache_n"] == 4096
    assert timings["predicted_n"] == 9
    # The request itself carries the text (it is the model input); the logs never do.
    assert SECRET_TEXT.encode() in sent[0]
    text = all_logs(caplog)
    for secret in SECRETS:
        assert secret not in text
