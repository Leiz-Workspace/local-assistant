"""The owner's settings: the file, who may change it, and what turning the internet off does."""

import json
import os
import stat
import threading
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI

from apps.harness import api_keys, knowledge, routes, tailnet
from apps.harness.main import compose, settings_root
from src.application.services.harness_settings import (
    INTERNET_OFF_TEXT,
    STRICT,
    HarnessSettings,
    HarnessSettingsStore,
    SettingsError,
    internet_on,
    keep_uploads_on,
)
from src.application.services.agent_loop import owner_given
from src.application.services.context_composer import compose_context
from src.application.services.tool_registry import ToolRegistry
from src.infrastructure.harness_history import HarnessHistoryStore
from tests.test_agent_create_tools import ReadyTools, agent_client, answer
from tests.test_chat_tools import search_service
from tests.test_harness_api_keys import (
    CHAT,
    TUNNEL,
    build,
    client_for,
    detail_code,
    enable,
    mint,
)
from tests.test_harness_api_keys import bearer as key_bearer
from tests.test_knowledge import NOW, Core, Tools, needs, request
from tests.test_product_harness import (
    PREFIX,
    UI_HEADERS,
    FixtureInference,
    bearer,
    fixture_assets,
    pair,
)

SETTINGS = PREFIX + "/settings"
OFF = {"internet": False, "keep_uploads": False}


@pytest.fixture
def store(tmp_path):
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    return HarnessSettingsStore(root)


@pytest.fixture
def key_file(tmp_path):
    return tmp_path / "keys" / "api-keys.json"


# --- the file ------------------------------------------------------------------------------------


def test_without_a_file_or_a_state_directory_both_are_on(store):
    assert store.read() == HarnessSettings(internet=True, keep_uploads=True)
    for app in (None, SimpleNamespace(), SimpleNamespace(state=SimpleNamespace())):
        assert internet_on(app) and keep_uploads_on(app)


def test_a_change_is_private_atomic_and_seen_at_once(store):
    path = store.root / "settings.json"
    (store.root / "settings.json.new").write_text("left by a crash")
    app = SimpleNamespace(state=SimpleNamespace(user_settings=store))
    store.write(HarnessSettings(internet=False, keep_uploads=True))
    assert not internet_on(app) and keep_uploads_on(app)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == {
        "schema_version": 1,
        "internet": False,
        "keep_uploads": True,
    }
    assert [entry.name for entry in store.root.iterdir()] == ["settings.json"]
    store.write(HarnessSettings(internet=True, keep_uploads=False))
    assert internet_on(app) and not keep_uploads_on(app)


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{",
        "[]",
        '{"internet": true, "keep_uploads": true}',
        '{"schema_version": 2, "internet": true, "keep_uploads": true}',
        '{"schema_version": true, "internet": true, "keep_uploads": true}',
        '{"schema_version": 1, "internet": 1, "keep_uploads": true}',
        '{"schema_version": 1, "internet": true, "keep_uploads": "yes"}',
        '{"schema_version": 1, "internet": true, "keep_uploads": true, "x": 1}',
        " " * 5000,
        "\udcff",
    ],
)
def test_an_invalid_file_turns_both_off_until_saved_again(store, caplog, content):
    path = store.root / "settings.json"
    path.write_text(content, encoding="utf-8", errors="surrogateescape")
    path.chmod(0o600)
    assert store.read() == STRICT == HarnessSettings(False, False)
    assert "harness_settings_invalid" in caplog.text
    store.write(HarnessSettings())
    assert store.read() == HarnessSettings()


def test_a_link_a_directory_a_pipe_or_open_permissions_are_not_trusted(store, tmp_path):
    path, elsewhere = store.root / "settings.json", tmp_path / "elsewhere.json"
    store.write(HarnessSettings())
    path.chmod(0o644)
    assert store.read() == STRICT
    path.rename(elsewhere)
    elsewhere.chmod(0o600)
    path.symlink_to(elsewhere)
    assert store.read() == STRICT
    # A save replaces the link itself and leaves its target alone.
    store.write(HarnessSettings(internet=False))
    assert not path.is_symlink() and json.loads(elsewhere.read_text())["internet"]
    path.unlink()
    os.mkfifo(path, 0o600)
    assert store.read() == STRICT
    path.unlink()
    path.mkdir()
    assert store.read() == STRICT
    with pytest.raises(SettingsError):
        store.write(HarnessSettings())


def test_readers_never_see_half_a_write(store):
    pairs = (HarnessSettings(True, False), HarnessSettings(False, True))
    store.write(pairs[0])
    seen, failures = set(), []

    def save(value):
        try:
            for _ in range(20):
                store.write(value)
        except SettingsError as error:
            failures.append(error)

    writers = [threading.Thread(target=save, args=(value,)) for value in pairs]
    for writer in writers:
        writer.start()
    while any(writer.is_alive() for writer in writers):
        seen.add(store.read())
    seen.add(store.read())
    assert failures == [] and seen <= set(pairs)


def test_the_run_history_accepts_the_settings_files_beside_it(store):
    """The history refuses unknown names in the state directory; these two are known."""
    store.write(HarnessSettings(internet=False))
    (store.root / "settings.json.new").write_text("")
    history = HarnessHistoryStore(store.root)
    try:
        assert history.names() == []
    finally:
        history.close()


# --- the route -----------------------------------------------------------------------------------


def test_the_owner_reads_and_changes_them_in_the_browser(auth_settings, tmp_path):
    app = build(tmp_path, state=True)
    with client_for(app) as client:
        assert client.get(SETTINGS).status_code == 401
        pair(client, auth_settings)
        assert client.get(SETTINGS, headers=UI_HEADERS).json() == {
            "internet": True,
            "keep_uploads": True,
            "editable": True,
        }
        without_marker = client.put(
            SETTINGS, headers={"Origin": UI_HEADERS["Origin"]}, json=OFF
        )
        assert without_marker.status_code == 403
        assert client.app.state.user_settings.read() == HarnessSettings()
        saved = client.put(SETTINGS, headers=UI_HEADERS, json=OFF)
        assert saved.status_code == 200
        assert saved.json() == {**OFF, "editable": True}
        for body in (
            {},
            {"internet": None},
            {"internet": "true", "keep_uploads": True},
            {"internet": 1, "keep_uploads": True},
            {**OFF, "owner_id": "x"},
        ):
            refused = client.put(SETTINGS, headers=UI_HEADERS, json=body)
            assert refused.status_code == 422, body
        assert client.get(SETTINGS, headers=UI_HEADERS).json() == saved.json()
    assert app.state.user_settings is None
    # A new process finds them again.
    with client_for(build(tmp_path, state=True)) as client:
        body = client.get(SETTINGS, headers=bearer(auth_settings)).json()
        assert body == {**OFF, "editable": True}


def test_a_change_of_one_setting_never_touches_the_other(auth_settings, tmp_path):
    """A window opened earlier sends only its own box, so it cannot turn the internet back on."""
    owner = bearer(auth_settings)
    with client_for(build(tmp_path, state=True)) as client:
        for change, want in (
            ({"internet": False}, (False, True)),
            ({"keep_uploads": False}, (False, False)),
            ({"internet": True}, (True, False)),
        ):
            saved = client.put(SETTINGS, headers=owner, json=change)
            assert saved.status_code == 200, saved.text
            assert (saved.json()["internet"], saved.json()["keep_uploads"]) == want
        # A file nobody can trust counts as both off, also for the switch not being changed.
        client.app.state.user_settings.root.joinpath("settings.json").write_text("{")
        saved = client.put(SETTINGS, headers=owner, json={"keep_uploads": True}).json()
        assert (saved["internet"], saved["keep_uploads"]) == (False, True)


def test_every_stack_of_the_machine_reads_the_same_settings(
    auth_settings, tmp_path, monkeypatch
):
    """Switching stacks used to bring a file-less directory, and so the internet, back."""
    fixture_assets(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))

    def client_of(folder):
        harness = tmp_path / "stacks" / folder / "harness"
        harness.mkdir(mode=0o700, parents=True, exist_ok=True)
        return client_for(
            compose(
                FastAPI(),
                inference=FixtureInference(),
                asset_root=tmp_path / "assets",
                history_dir=harness,
            )
        )

    owner = bearer(auth_settings)
    with client_of("aevra-core-stack") as client:
        assert client.put(SETTINGS, headers=owner, json=OFF).status_code == 200
    assert (tmp_path / "stacks" / "settings.json").is_file()
    with client_of("aevra-unrestricted-stack") as client:
        assert client.get(SETTINGS, headers=owner).json() == {**OFF, "editable": True}
    # An app started without aevra-stack keeps the file in its own directory.
    alone = tmp_path / "state"
    assert settings_root(alone) == alone and settings_root(None) is None


def test_without_a_state_directory_or_a_writable_file_nothing_is_saved(
    auth_settings, tmp_path
):
    owner = bearer(auth_settings)
    with client_for(build(tmp_path)) as client:
        assert client.get(SETTINGS, headers=owner).json() == {
            "internet": True,
            "keep_uploads": True,
            "editable": False,
        }
        refused = client.put(SETTINGS, headers=owner, json=OFF)
        assert (refused.status_code, detail_code(refused)) == (
            503,
            "settings_unavailable",
        )
    with client_for(build(tmp_path, state=True)) as client:
        (tmp_path / "state" / "settings.json").mkdir()
        refused = client.put(
            SETTINGS, headers=owner, json={"internet": True, "keep_uploads": True}
        )
        assert detail_code(refused) == "settings_unavailable"
        assert client.get(SETTINGS, headers=owner).json()["internet"] is False


def key_session(client, key, proxy=TUNNEL):
    """Log a proxied browser in with a key and return its request headers."""
    ui = {
        **proxy,
        "Origin": "https://" + proxy["Host"],
        "X-Harness-UI": "1",
        "Sec-Fetch-Site": "same-origin",
    }
    response = client.post("/ui/session/key", headers=ui, json={"key": key})
    assert response.status_code == 200, response.text
    name = "assistant_harness_session"
    cookie = f"{name}={response.cookies[name]}"
    client.cookies.clear()
    return {**ui, "Cookie": cookie}


def tailnet_on(monkeypatch):
    """The tailnet gate with one origin and one login."""
    host = "aevra.tail1234.ts.net"
    monkeypatch.setenv(tailnet.ACCESS_ENV, "1")
    monkeypatch.setenv(tailnet.ORIGINS_ENV, "https://" + host)
    monkeypatch.setenv(tailnet.LOGINS_ENV, "owner@github")
    return {
        "Host": host,
        "X-Forwarded-For": "100.101.102.103",
        "X-Forwarded-Host": host,
        "X-Forwarded-Proto": "https",
        "Tailscale-User-Login": "owner@github",
    }


@pytest.mark.parametrize("through", ["tunnel", "tailnet"])
def test_a_key_never_changes_them_not_even_from_its_browser_session(
    auth_settings, tmp_path, monkeypatch, key_file, through
):
    key, _ = mint(key_file)
    enable(monkeypatch, key_file)
    monkeypatch.setenv(api_keys.DOCS_ENV, "1")
    proxy = TUNNEL
    if through == "tailnet":
        proxy = tailnet_on(monkeypatch)
    else:
        monkeypatch.delenv(tailnet.ACCESS_ENV, raising=False)
    app = build(tmp_path, state=True)
    with client_for(app) as client:
        for method in ("GET", "PUT"):
            response = client.request(
                method, SETTINGS, headers=key_bearer(key), json=OFF
            )
            assert detail_code(response) == "api_key_path_denied"
        browser = key_session(client, key, proxy)
        seen = client.get(SETTINGS, headers=browser)
        assert seen.status_code == 200, seen.text
        assert seen.json()["editable"] is False and seen.json()["internet"] is True
        refused = client.put(SETTINGS, headers=browser, json=OFF)
        assert refused.status_code == 403
        # The public tunnel forwards no PUT at all; on the tailnet the route refuses it.
        assert detail_code(refused) == (
            "settings_owner_only" if through == "tailnet" else "proxy_key_required"
        )
        assert app.state.user_settings.read() == HarnessSettings()


@pytest.mark.parametrize("missing", ["Origin", "X-Harness-UI"])
def test_a_tunnel_write_without_its_origin_never_happens(
    auth_settings, tmp_path, monkeypatch, key_file, missing
):
    """The refusal used to come after the route had already written (ADR-229 appendix 5)."""
    key, _ = mint(key_file)
    enable(monkeypatch, key_file)
    monkeypatch.setenv(api_keys.DOCS_ENV, "1")
    monkeypatch.delenv(tailnet.ACCESS_ENV, raising=False)
    entry = {"text": "Tôi thích trà", "kind": "preference"}
    with client_for(build(tmp_path, state=True)) as client:
        browser = key_session(client, key)
        forged = {name: value for name, value in browser.items() if name != missing}
        if missing == "Origin":
            forged["Origin"] = "https://evil.example"
        path = PREFIX + "/memory/entries"
        refused = client.post(path, headers=forged, json=entry)
        assert (refused.status_code, detail_code(refused)) == (403, "ui_csrf_required")
        memory = client.get(PREFIX + "/memory", headers=browser).json()
        assert memory["entries"] == []
        assert client.post(path, headers=browser, json=entry).status_code == 201


# --- internet off --------------------------------------------------------------------------------


def test_internet_off_covers_the_browser_and_every_key_at_once(
    auth_settings, tmp_path, monkeypatch, key_file
):
    key, _ = mint(key_file)
    enable(monkeypatch, key_file)
    search = search_service()
    with client_for(build(tmp_path, state=True)) as client:
        client.app.state.web_search_service = search
        pair(client, auth_settings)
        # Sent by hand, so the key's own requests carry no browser cookie.
        name = "assistant_harness_session"
        page = {**UI_HEADERS, "Cookie": f"{name}={client.cookies[name]}"}
        client.cookies.clear()

        def switch(on):
            response = client.put(
                SETTINGS,
                headers=page,
                json={"internet": on, "keep_uploads": True},
            )
            assert response.status_code == 200

        def ask(headers):
            return client.post(
                PREFIX + "/web/search", headers=headers, json={"query": "atlas"}
            )

        switch(False)
        for headers in (key_bearer(key), page):
            refused = ask(headers)
            assert refused.status_code == 503
            assert refused.json()["detail"] == {
                "code": "internet_off",
                "message": INTERNET_OFF_TEXT,
            }
        for command, code in (
            ("/search atlas", "internet_off"),
            ("/fetch https://example.org/", "fetch_disabled"),
        ):
            for headers in (key_bearer(key), page):
                refused = client.post(
                    PREFIX + "/chat",
                    headers=headers,
                    json={"messages": [{"role": "user", "content": command}]},
                )
                assert refused.status_code == 503
                assert refused.json()["detail"] == {
                    "code": code,
                    "message": INTERNET_OFF_TEXT,
                }
        assert search.pipeline.provider.calls == []
        status = client.get(PREFIX + "/status", headers=page).json()
        assert status["web_search"] == {
            "enabled": True,
            "chat": False,
            "reason": "internet_off",
        }
        assert status["chat_tools"]["tools"]["search"] is False
        assert status["chat_tools"]["tools"]["fetch"] is False
        assert (
            client.post(
                PREFIX + "/chat", headers=key_bearer(key), json=CHAT
            ).status_code
            == 200
        )
        switch(True)
        assert ask(key_bearer(key)).status_code == 200
        status = client.get(PREFIX + "/status", headers=page).json()
        assert status["web_search"]["reason"] == "explicit_tool"


def test_the_agent_catalog_loses_only_the_two_web_tools(store):
    owner = uuid4()
    plain = ToolRegistry(ReadyTools(), owner).catalog()
    tools = ReadyTools()
    tools.app = SimpleNamespace(state=SimpleNamespace(user_settings=store))
    assert ToolRegistry(tools, owner).catalog() == plain
    store.write(HarnessSettings(internet=False))
    web = {"web.search", "web.fetch"}
    assert web <= {item["name"] for item in plain}
    assert ToolRegistry(tools, owner).catalog() == tuple(
        item for item in plain if item["name"] not in web
    )


def test_a_chat_turn_with_the_internet_off_never_offers_the_web(
    auth_settings, tmp_path, monkeypatch
):
    client, inference = agent_client(tmp_path, monkeypatch, [answer("a"), answer("b")])
    with client:
        for on in (True, False):
            client.app.state.user_settings.write(HarnessSettings(internet=on))
            response = client.post(
                PREFIX + "/chat",
                headers=bearer(auth_settings),
                json={"messages": [{"role": "user", "content": "Tìm giá vàng"}]},
            )
            assert response.status_code == 200, response.text
    offered, withheld = (set(names) for names in inference.catalogs)
    assert offered - withheld == {"web.search", "web.fetch"}
    assert withheld <= offered
    # The model is told that a setting did it, and nothing at all while the web is on.
    on, off = inference.steps
    assert "host_note" not in on and off["host_note"] == routes.OFFLINE_NOTE
    assert "Cài đặt › Internet và tệp" in routes.OFFLINE_NOTE
    # Google is not covered by the setting, and the note is not the owner's text.
    assert "Google (Gmail, Drive, Lịch) không bị ảnh hưởng" in routes.OFFLINE_NOTE
    assert "[Host]" not in owner_given(
        [{"role": "user", "content": "Tìm giá vàng"}], off
    )


@pytest.mark.asyncio
async def test_the_offline_note_counts_with_the_policy_not_as_aevra_md():
    async def count(rows):
        return sum(len(row["content"]) for row in rows)

    async def compose_with(**options):
        return await compose_context(
            [{"role": "user", "content": "Tìm giá vàng"}],
            count_tokens=count,
            preset="fast",
            identity=True,
            now=datetime(2026, 12, 30, tzinfo=timezone.utc),
            layout=True,
            **options,
        )

    plain, _ = await compose_with()
    noted, report = await compose_with(host_note=routes.OFFLINE_NOTE)
    assert noted[0]["content"].replace(routes.OFFLINE_NOTE, "") == plain[0]["content"]
    assert noted[1:] == plain[1:]
    assert "aevra_md" not in {name for name, _ in report["usage_layout"]["system"]}
    assert (await compose_with(host_note=None))[0] == plain


def test_no_offline_note_for_a_profile_without_tools_or_a_request(store):
    app = SimpleNamespace(state=SimpleNamespace(user_settings=store))
    store.write(HarnessSettings(internet=False))
    request = SimpleNamespace(app=app)
    assert routes.offline_note(request, SimpleNamespace(tools_authorized=False)) == ""
    assert routes.offline_note(None, None) == ""


@pytest.mark.asyncio
async def test_writing_a_file_with_the_internet_off_asks_and_opens_nothing(store):
    """Neither the question to CORE nor a page of the encyclopedia."""
    tools = Tools()
    tools.app.state.user_settings = store
    opened = []

    async def fetch(address):
        opened.append(address)
        raise RuntimeError("no network in a test")

    tools.fetcher = SimpleNamespace(fetch=fetch)
    core = Core(needs(["Hương Khê"]))
    store.write(HarnessSettings(internet=False))
    assert await knowledge.gathered(tools, "o", request(), core, NOW) is None
    assert core.asked == [] and tools.queries == []
    # Turned off after the question: no article is opened either.
    await knowledge.articles(
        tools, request(), ["Cần Vương"], "Cần Vương", "bài", knowledge.Found()
    )
    assert opened == []
    store.write(HarnessSettings())
    assert await knowledge.gathered(tools, "o", request(), core, NOW) is not None
    assert len(core.asked) == 1
