"""Google connector routes (ADR-213 section 16, P8 8.3b): connect, OAuth callback, status, disconnect.

start, status and disconnect need the UI session (and, for the two POSTs, the same-origin CSRF
marker the browser boundary checks). The callback is a top-level navigation back from Google that
may carry no session cookie, so it authenticates itself only by the one-time server-side state and
the PKCE verifier stored with it, and it never echoes a query value.
"""

import asyncio
import html
import logging
import os
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from apps.harness.routes import Contract, HarnessRoute
from apps.harness.service import HarnessError
from src.application.ports.connector_credentials import ConnectorCredentialError
from src.application.services.connector_actions import ConnectorActionError
from src.application.services.connectors import approvable, connector_code
from src.infrastructure.connector_credentials import VaultConnectorCredentialStore
from src.infrastructure.google_connectors.connector import GoogleConnector
from src.infrastructure.google_connectors.oauth import (
    CALLBACK_PATH,
    GoogleAuthError,
    read_client_file,
)
from src.infrastructure.vault_kv import VaultKv, read_approle_file

LOGGER = logging.getLogger(__name__)
PREFIX = "/api/v1/harness"
FLAG_ENV = "ASSISTANT_CONNECTOR_GOOGLE_ENABLED"
# P8 8.5 (ADR-213 §18): the approval cards of connector A tools; only with the Google flag.
ACTIONS_FLAG_ENV = "ASSISTANT_CONNECTOR_ACTIONS_ENABLED"
# ADR-213 §19: the X tools (send mail, delete an event, trash a file); only with both flags.
DESTRUCTIVE_FLAG_ENV = "ASSISTANT_CONNECTOR_DESTRUCTIVE_ENABLED"
CLIENT_FILE_ENV = "ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE"
APPROLE_FILE_ENV = "ASSISTANT_CONNECTOR_VAULT_APPROLE_FILE"
VAULT_ADDR_ENV = "ASSISTANT_CONNECTOR_VAULT_ADDR"
VAULT_CA_ENV = "ASSISTANT_CONNECTOR_VAULT_CA_FILE"
DEFAULT_VAULT_ADDR = "https://127.0.0.1:8200"
PROJECT = Path(__file__).resolve().parents[2]
DEFAULT_VAULT_CA = (PROJECT / ".." / "infras/vault-server/tls/ca.crt").resolve()
# Where the browser lands after a stored grant: the Connectors panel of the Aevra shell.
DONE_LOCATION = "/#/panel/connectors"
# Success is a 200 page that refreshes to DONE_LOCATION rather than a 303: a redirect chain that
# started at accounts.google.com makes the browser send `Sec-Fetch-Site: cross-site` with the
# request for "/", which the browser boundary refuses (local_session_required). A refresh started
# by this same-origin document is a new navigation, sent as same-origin (or none).
MAX_CALLBACK_QUERY = 8192
CALLBACK_FIELDS = ("state", "code", "iss", "error")
# The callback page is static text: no script, style, frame, form or referrer.
CALLBACK_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
}
# HTTP status of each finite code on the JSON routes; other google_* codes answer 502.
API_STATUS = {
    "connector_disabled": 503,
    "google_redirect_not_registered": 409,
    "google_client_file_invalid": 503,
    "google_revoke_failed": 502,
    "vault_unavailable": 503,
    "vault_config_invalid": 503,
    "vault_root_token_refused": 503,
    "connector_not_connected": 404,
    "connector_record_invalid": 409,
    "vault_cas_conflict": 409,
}
# Status of the callback's error page per code; unknown codes answer 502.
CALLBACK_STATUS = {
    "google_state_invalid": 400,
    "google_consent_denied": 400,
    "google_reauth_required": 400,
    "google_redirect_not_registered": 409,
    "vault_cas_conflict": 409,
    "connector_disabled": 503,
    "google_client_file_invalid": 503,
    "vault_unavailable": 503,
    "vault_config_invalid": 503,
    "vault_root_token_refused": 503,
    "connector_record_invalid": 503,
}
# Fixed Vietnamese text of the callback page; the same texts live in the UI's codes.js.
CALLBACK_MESSAGES = {
    "google_state_invalid": "Phiên đăng nhập Google không hợp lệ hoặc đã hết hạn (mỗi lần bấm chỉ dùng được một lần, trong 10 phút). Hãy bấm “Kết nối Google” lại trong Aevra.",
    "google_consent_denied": "Bạn chưa cấp quyền cho Aevra trên trang của Google nên chưa có gì được lưu.",
    "google_reauth_required": "Mã đăng nhập Google đã hết hạn hoặc đã được dùng. Hãy bấm “Kết nối Google” lại.",
    "google_token_failed": "Google không đổi được mã đăng nhập lấy token. Hãy thử lại sau.",
    "google_token_response_invalid": "Google trả về dữ liệu token không hợp lệ nên Aevra không lưu gì.",
    "google_no_refresh_token": "Google không cấp refresh token nên Aevra không giữ được kết nối. Hãy gỡ quyền của Aevra trong tài khoản Google rồi kết nối lại.",
    "google_scope_widened": "Google cấp nhiều quyền hơn Aevra yêu cầu nên Aevra từ chối lưu.",
    "google_redirect_not_registered": "Địa chỉ Aevra đang mở chưa được đăng ký làm redirect URI của OAuth client Google.",
    "google_client_file_invalid": "File OAuth client Google trên máy chủ không hợp lệ.",
    "connector_disabled": "Connector Google chưa sẵn sàng trên máy chủ (cấu hình chưa hợp lệ, xem log product_connector_disabled).",
    "vault_unavailable": "Không lưu được vào Vault (Vault không phản hồi hoặc đang bị khóa). Hãy thử lại sau.",
    "vault_config_invalid": "Cấu hình Vault của connector không hợp lệ (file AppRole, địa chỉ hoặc CA).",
    "vault_root_token_refused": "Vault cấp token root cho AppRole nên Aevra từ chối dùng.",
    "vault_cas_conflict": "Bản ghi kết nối vừa bị thay đổi ở nơi khác. Hãy kết nối lại.",
    "connector_record_invalid": "Bản ghi kết nối trong Vault không hợp lệ.",
}
DONE_PAGE = """<!DOCTYPE html>
<html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="referrer" content="no-referrer"><meta http-equiv="refresh" content="0;url={back}"><title>Aevra · Kết nối Google</title></head>
<body><main><h1>Đã kết nối Google</h1><p>Đang quay lại Aevra…</p><p><a href="{back}">Quay lại Aevra</a></p></main></body></html>
"""
PAGE = """<!DOCTYPE html>
<html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="referrer" content="no-referrer"><title>Aevra · Kết nối Google</title></head>
<body><main><h1>Chưa kết nối được Google</h1><p>{message}</p><p>Mã: {code}</p><p><a href="{back}">Quay lại Aevra</a></p></main></body></html>
"""

router = APIRouter(prefix=PREFIX, route_class=HarnessRoute)
# No HarnessRoute here: the callback carries neither a bearer token nor, through the tailnet
# gate, necessarily the UI cookie; its one-time state is the authentication.
callback_router = APIRouter(prefix=PREFIX)
# With the flag off, every connector path answers one finite 404 (instead of the browser
# catch-all's 403) without any I/O; it stays out of the OpenAPI schema, so the published
# route set is unchanged.
off_router = APIRouter(prefix=PREFIX)


def connector_google_requested(environ=None):
    """Read the Google connector opt-in: unset or 0 is off, 1 is on, anything else stops startup."""
    source = os.environ if environ is None else environ
    value = source.get(FLAG_ENV, "0")
    if value not in {"0", "1"}:
        raise RuntimeError("connector_google_flag_invalid")
    return value == "1"


def connector_actions_requested(environ=None):
    """Read the approval-card opt-in: unset or 0 is off, 1 is on, anything else stops startup."""
    source = os.environ if environ is None else environ
    value = source.get(ACTIONS_FLAG_ENV, "0")
    if value not in {"0", "1"}:
        raise RuntimeError("connector_actions_flag_invalid")
    return value == "1"


def connector_destructive_requested(environ=None):
    """Read the X-tool opt-in: unset or 0 is off, 1 is on, anything else stops startup."""
    source = os.environ if environ is None else environ
    value = source.get(DESTRUCTIVE_FLAG_ENV, "0")
    if value not in {"0", "1"}:
        raise RuntimeError("connector_destructive_flag_invalid")
    return value == "1"


def build_google_connector(environ=None, *, transport=None, vault_transport=None):
    """Return (connector, None) or (None, code) from the environment; reads local files only.

    No Vault or Google request happens here. The AppRole file is checked for shape and the CA file
    is loaded into a TLS context so a broken configuration is reported at startup.
    """
    source = os.environ if environ is None else environ
    client_file = source.get(CLIENT_FILE_ENV)
    approle_file = source.get(APPROLE_FILE_ENV)
    if not client_file or not approle_file:
        return None, "connector_config_missing"
    address = source.get(VAULT_ADDR_ENV) or DEFAULT_VAULT_ADDR
    ca_file = source.get(VAULT_CA_ENV) or str(DEFAULT_VAULT_CA)
    if not os.path.isabs(ca_file):
        return None, "vault_config_invalid"
    try:
        client = read_client_file(client_file)
    except GoogleAuthError as error:
        return None, error.code
    try:
        read_approle_file(approle_file)
        kv = VaultKv(address, ca_file, transport=vault_transport)
        if vault_transport is None:
            kv.ssl_context()
        store = VaultConnectorCredentialStore(approle_file, kv)
    except ConnectorCredentialError as error:
        return None, error.code
    return GoogleConnector(client, store, transport=transport), None


def ui_owner(request):
    """The owner of the presented UI session; bearer callers are refused."""
    owner = getattr(request.state, "ui_owner", None)
    if owner is None:
        raise HarnessError("ui_session_required", 401)
    return owner


def connector_of(request):
    """The composed connector, or 503 connector_disabled when its configuration was refused."""
    connector = getattr(request.app.state, "google_connector", None)
    if connector is None:
        raise HarnessError("connector_disabled", 503)
    return connector


def failure(error):
    """Turn a connector or credential error into the finite HarnessError the API answers."""
    return HarnessError(error.code, API_STATUS.get(error.code, 502))


@router.post("/connectors/google/start")
async def start_google(request: Request):
    """Start a login on the origin the browser used; returns Google's consent URL."""
    owner = ui_owner(request)
    connector = connector_of(request)
    # The browser boundary (apps/harness/browser.py) already refused a POST whose Origin is not the
    # one this app serves before it set the UI owner, so it stays the single place that decides
    # which origins are accepted (ADR-220 adapts only that check for the tailnet origin).
    origin = request.headers.get("origin")
    if origin is None:
        raise HarnessError("ui_csrf_required", 403)
    try:
        url = connector.start(owner, origin)
    except GoogleAuthError as error:
        LOGGER.warning("connector_google_start_refused code=%s", error.code)
        raise failure(error) from None
    return {"authorization_url": url}


@router.get("/connectors/google/status")
async def google_status(request: Request):
    """Report enabled, connected, granted scopes and a finite reason; never a token."""
    owner = ui_owner(request)
    connector = connector_of(request)
    status = await connector.status(owner)
    tools = tool_groups(getattr(request.app.state, "connector_runtime", None))
    if tools is not None:
        # The read-only tool list of the Kết nối panel (ADR-213 §18): names only.
        status = {**status, "tools": tools}
    return status


def tool_groups(runtime):
    """The runtime's tool names grouped by effect (read / create / write / destructive), or None."""
    if runtime is None:
        return None
    try:
        tools = tuple(runtime.manifest.tools)
    except Exception:
        return None
    return {
        "read": [item.name for item in tools if item.effect == "R"],
        "create": [item.name for item in tools if item.effect == "A"],
        "write": [item.name for item in tools if item.effect == "W"],
        "destructive": [item.name for item in tools if item.effect == "X"],
    }


@router.post("/connectors/google/disconnect")
async def disconnect_google(request: Request):
    """Revoke the grant at Google first, then delete the Vault record."""
    owner = ui_owner(request)
    connector = connector_of(request)
    try:
        removed = await connector.disconnect(owner)
    except (GoogleAuthError, ConnectorCredentialError) as error:
        LOGGER.warning("connector_google_disconnect_refused code=%s", error.code)
        raise failure(error) from None
    return {"connected": False, "removed": removed}


def callback_page(code):
    """The fixed error page for one finite code; nothing from the request is shown."""
    message = CALLBACK_MESSAGES.get(code, CALLBACK_MESSAGES["google_token_failed"])
    body = PAGE.format(
        message=html.escape(message),
        code=html.escape(code),
        back=html.escape(DONE_LOCATION),
    )
    return HTMLResponse(
        body,
        status_code=CALLBACK_STATUS.get(code, 502),
        headers=CALLBACK_HEADERS,
    )


def callback_values(request):
    """The single value of each callback field, or None when the query is oversized or repeats one."""
    if len(request.url.query) > MAX_CALLBACK_QUERY:
        return None
    values = {}
    for name in CALLBACK_FIELDS:
        items = request.query_params.getlist(name)
        if len(items) > 1:
            return None
        values[name] = items[0] if items else None
    return values


@off_router.api_route(
    "/connectors/{path:path}",
    methods=["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH"],
    include_in_schema=False,
)
async def connector_not_enabled(path: str):
    """The Google connector is not part of this process (ASSISTANT_CONNECTOR_GOOGLE_ENABLED)."""
    return JSONResponse(
        {"detail": {"code": "connector_not_enabled"}},
        status_code=404,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


# --- approval cards of connector A tools (P8 8.5, ADR-213 §18) ----------------------------

actions_router = APIRouter(prefix=PREFIX, route_class=HarnessRoute)
# With the actions flag off (Google on), the two decision paths answer one finite 404 outside
# the OpenAPI schema, so the published route set is unchanged.
actions_off_router = APIRouter(prefix=PREFIX)


class ConnectorActionDecision(Contract):
    """The conversation the card is shown in; it must be the one the call was recorded for."""

    conversation_id: UUID | None = None


def actions_of(request):
    """The pending-action table and an approvable runtime, else 503 connector_disabled."""
    store = getattr(request.app.state, "connector_actions", None)
    runtime = getattr(request.app.state, "connector_runtime", None)
    if store is None or not approvable(runtime):
        raise HarnessError("connector_disabled", 503)
    return store, runtime


def decided(store_call, owner, action_id, conversation_id):
    """Run one table call; a finite ConnectorActionError becomes the API error."""
    try:
        return store_call(owner, action_id, conversation_id)
    except ConnectorActionError as error:
        LOGGER.info("connector_action_refused code=%s", error.code)
        raise HarnessError(error.code, error.status) from None


@actions_router.post("/connectors/actions/{action_id}/approve")
async def approve_connector_action(
    action_id: UUID, body: ConnectorActionDecision, request: Request
):
    """Run exactly the stored call once and return its result as a tool result frame.

    The record is consumed before the call starts, so a second click, a retry after a
    failure or a cancelled request can never run it again; a new card needs a new turn.
    A W/X call carries the guard of its card: a changed target answers the failed frame
    connector_action_stale and nothing is written (ADR-213 §19).
    """
    owner = ui_owner(request)
    store, runtime = actions_of(request)
    action = decided(store.take, owner, action_id, body.conversation_id)
    frame = {"request_id": action.id, "tool": action.tool}
    outcome = "ok"
    guarded = {} if action.guard is None else {"guard": action.guard}
    try:
        result = await runtime.execute_approved(
            owner, action.tool, action.call_arguments(), **guarded
        )
        text = getattr(result, "text", None)
        if type(text) is not str:
            raise HarnessError("connector_unavailable", 502)
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except Exception as error:
        outcome = connector_code(error)
        return {**frame, "state": "failed", "code": outcome}
    finally:
        LOGGER.info(
            "connector_action_approved tool=%s tainted=%s outcome=%s",
            action.tool,
            action.tainted,
            outcome,
        )
    return {**frame, "state": "completed", "code": None, "result": text}


@actions_router.post("/connectors/actions/{action_id}/reject")
async def reject_connector_action(
    action_id: UUID, body: ConnectorActionDecision, request: Request
):
    """Discard the stored call; it never runs."""
    owner = ui_owner(request)
    store, _ = actions_of(request)
    action = decided(store.discard, owner, action_id, body.conversation_id)
    LOGGER.info("connector_action_rejected tool=%s", action.tool)
    return {"request_id": action.id, "tool": action.tool, "state": "rejected"}


@actions_off_router.api_route(
    "/connectors/actions/{path:path}",
    methods=["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH"],
    include_in_schema=False,
)
async def connector_actions_not_enabled(path: str):
    """The approval cards are not part of this process (ASSISTANT_CONNECTOR_ACTIONS_ENABLED)."""
    return JSONResponse(
        {"detail": {"code": "connector_actions_not_enabled"}},
        status_code=404,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@callback_router.get(CALLBACK_PATH.removeprefix(PREFIX))
async def google_callback(request: Request):
    """Finish a login from Google's redirect, then send the browser to the Connectors panel."""
    values = callback_values(request)
    connector = getattr(request.app.state, "google_connector", None)
    if values is None:
        outcome = "google_state_invalid"
    elif connector is None:
        outcome = "connector_disabled"
    else:
        try:
            await connector.complete(**values)
            outcome = "ok"
        except (GoogleAuthError, ConnectorCredentialError) as error:
            outcome = error.code
    LOGGER.info("connector_google_callback outcome=%s", outcome)
    if outcome != "ok":
        return callback_page(outcome)
    return HTMLResponse(
        DONE_PAGE.format(back=html.escape(DONE_LOCATION)),
        status_code=200,
        headers=CALLBACK_HEADERS,
    )
