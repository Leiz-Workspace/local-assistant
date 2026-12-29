"""Read-only Swagger UI on the product app, served with ASSISTANT_API_KEYS_DOCS=1: route order, sandbox and headers."""

import base64
import hashlib
import json

import httpx
import pytest
from fastapi import FastAPI

from apps.harness import api_docs, api_keys
from apps.harness.browser import SECURITY
from apps.harness.main import compose

BASE = "http://127.0.0.1:7090"


async def get(app, path):
    """Send one GET through the ASGI app without running its lifespan."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        return await client.get(path)


@pytest.mark.parametrize("value", [None, "", "0"])
def test_flag_off_values(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(api_keys.DOCS_ENV, raising=False)
    else:
        monkeypatch.setenv(api_keys.DOCS_ENV, value)
    assert all(
        getattr(route, "path", None) != "/docs" for route in compose(FastAPI()).routes
    )


@pytest.mark.parametrize("value", ["true", "yes", "1 # bật", " 1", "2"])
def test_invalid_flag_stops_composition(monkeypatch, value):
    monkeypatch.setenv(api_keys.DOCS_ENV, value)
    with pytest.raises(RuntimeError, match="api_keys_docs_flag_invalid"):
        compose(FastAPI())


@pytest.mark.asyncio
async def test_docs_stay_with_the_ui_asset_route_when_off(monkeypatch, tmp_path):
    monkeypatch.delenv(api_keys.DOCS_ENV, raising=False)
    app = compose(FastAPI(), asset_root=tmp_path / "missing")
    response = await get(app, "/docs")
    assert response.status_code in {404, 503}
    assert response.json()["error"]["code"] == "verified_ui_assets_required"
    assert "swagger-ui" not in response.text
    assert all(getattr(route, "path", None) != "/docs" for route in app.routes)


# The browser routes already repeat operation ids across methods; that is not under test here.
@pytest.mark.filterwarnings("ignore:Duplicate Operation ID:UserWarning")
@pytest.mark.asyncio
async def test_docs_serve_a_sandboxed_read_only_swagger_page_when_on(
    monkeypatch, tmp_path
):
    monkeypatch.setenv(api_keys.DOCS_ENV, "1")
    app = compose(FastAPI(), asset_root=tmp_path / "missing")
    response = await get(app, "/docs")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    page = response.text
    assert "<title>Aevra API</title>" in page
    for key, value in SECURITY.items():
        assert response.headers[key] == value
    policy = response.headers["content-security-policy"]
    assert policy.startswith("sandbox allow-scripts;")
    assert "allow-same-origin" not in policy
    assert "connect-src 'none'" in policy and "frame-ancestors 'none'" in policy
    assert f"script-src {api_docs.SWAGGER_UI_SCRIPT} {api_docs.init_hash()};" in policy
    # The pinned bundle is the only remote script; no floating version, favicon host or validator.
    assert api_docs.SWAGGER_UI_SCRIPT in page and "swagger-ui-dist@5/" not in page
    assert "fastapi.tiangolo.com" not in page and "validatorUrl: null" in page
    assert "supportedSubmitMethods: []" in page
    assert f"<script>{api_docs.INIT_SCRIPT}</script>" in page
    schema = await get(app, "/openapi.json")
    assert schema.status_code == 200
    assert "/docs" not in schema.json()["paths"]
    block = page.split('id="aevra-openapi">', 1)[1].split("</script>", 1)[0]
    assert json.loads(block) == schema.json()


@pytest.mark.filterwarnings("ignore:Duplicate Operation ID:UserWarning")
@pytest.mark.asyncio
async def test_head_docs_matches_get_when_on(monkeypatch, tmp_path):
    monkeypatch.setenv(api_keys.DOCS_ENV, "1")
    app = compose(FastAPI(), asset_root=tmp_path / "missing")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        response = await client.head("/docs")
    assert response.status_code == 200
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["content-security-policy"] == api_docs.docs_policy()


def test_schema_block_cannot_close_the_data_block():
    schema = {"info": {"description": "</script><script>alert(1)</script> & <!--"}}
    block = api_docs.schema_block(schema)
    assert "<" not in block and ">" not in block and "&" not in block
    assert json.loads(block) == schema


def test_init_hash_matches_the_inline_script():
    digest = hashlib.sha256(api_docs.INIT_SCRIPT.encode()).digest()
    assert api_docs.init_hash() == "'sha256-" + base64.b64encode(digest).decode() + "'"


def test_docs_route_precedes_the_ui_asset_catch_all(monkeypatch, tmp_path):
    monkeypatch.setenv(api_keys.DOCS_ENV, "1")
    app = compose(FastAPI(), asset_root=tmp_path / "missing")
    paths = [getattr(route, "path", "") for route in app.routes]
    catch_all = [i for i, path in enumerate(paths) if ":path}" in path]
    assert catch_all, paths
    assert paths.index("/docs") < min(catch_all)


@pytest.mark.asyncio
async def test_other_docs_paths_stay_closed_when_on(monkeypatch, tmp_path):
    monkeypatch.setenv(api_keys.DOCS_ENV, "1")
    app = compose(FastAPI(), asset_root=tmp_path / "missing")
    for path in ("/redoc", "/docs/oauth2-redirect"):
        response = await get(app, path)
        assert response.status_code != 200, path
