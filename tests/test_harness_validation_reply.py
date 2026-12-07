"""A validation reply that cannot be encoded is a finite 422, never a 500."""

from uuid import uuid4

from fastapi.testclient import TestClient

from tests.test_product_harness import PREFIX, bearer, product_client  # noqa: F401


def test_a_lone_surrogate_in_a_json_body_is_a_finite_422(product_client):  # noqa: F811
    client, _, settings, _ = product_client
    local = TestClient(
        client.app,
        base_url="http://127.0.0.1:7090",
        client=("127.0.0.1", 49001),
        raise_server_exceptions=False,
    )
    headers = {**bearer(settings), "content-type": "application/json"}
    for path, raw, code in [
        (
            "/memory/reviews",
            '{"text": "x\\ud800", "workspace_id": "%s"}' % uuid4(),
            "invalid_request",
        ),
        (
            "/skills/reviews",
            '{"manifest": "x\\ud800", "workspace_id": "%s"}' % uuid4(),
            "invalid_request",
        ),
        (
            "/chat",
            '{"messages": [{"role": "user", "content": "x\\ud800"}]}',
            "invalid_context_request",
        ),
    ]:
        reply = local.post(PREFIX + path, headers=headers, content=raw.encode())
        assert reply.status_code == 422, path
        assert reply.json() == {"detail": {"code": code}}


def test_an_ordinary_validation_error_keeps_the_default_reply(product_client):  # noqa: F811
    client, _, settings, _ = product_client
    local = TestClient(
        client.app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    )
    headers = {**bearer(settings), "content-type": "application/json"}
    reply = local.post(
        PREFIX + "/memory/reviews", headers=headers, content=b'{"text": 3}'
    )
    assert reply.status_code == 422
    assert isinstance(reply.json()["detail"], list)
