"""Verify the stack switch request handoff to the host switcher and its state report (ADR-205)."""

import json
import logging
import os
import stat
from datetime import datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from apps.harness import stack_switch
from tests.test_product_harness import PREFIX, UI_HEADERS, bearer, pair, product_client

# Re-exported so pytest registers the shared fixture in this module.
__all__ = ["product_client"]
SWITCH = PREFIX + "/stack/switch"


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    """Point XDG_RUNTIME_DIR at a private temp dir holding an installed switcher directory."""
    root = tmp_path / "run"
    root.mkdir(mode=0o700)
    directory = root / "aevra-switch"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(root))
    return directory


def write_state(directory, data, mode=0o600):
    """Write state.json the way the host switcher would."""
    path = directory / "state.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    path.chmod(mode)
    return path


def post(client, settings, body, headers=None):
    """POST one switch request as the bearer principal."""
    return client.post(SWITCH, headers=headers or bearer(settings), json=body)


def code(response):
    """The finite error code of a refusal."""
    return response.json()["detail"]["code"]


def test_switch_directory_follows_xdg_runtime_dir(monkeypatch, tmp_path):
    """One helper resolves the directory; a missing or relative runtime dir means no switcher."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert stack_switch.switch_directory() == tmp_path / "aevra-switch"
    monkeypatch.setenv("XDG_RUNTIME_DIR", "relative/run")
    assert stack_switch.switch_directory() is None
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    assert stack_switch.switch_directory() is None
    assert stack_switch.available(None) is False


def test_request_is_written_atomically_owner_only_and_exact(
    product_client, runtime, caplog
):
    """A valid request publishes request.json (0600, exact keys, <= 512 bytes) and returns 202."""
    client, _, settings, _ = product_client
    caplog.set_level(logging.INFO)
    response = post(client, settings, {"profile": "unrestricted"})
    assert response.status_code == 202
    reply = response.json()
    assert reply["state"] == "requested" and reply["profile"] == "unrestricted"
    assert str(UUID(reply["id"])) == reply["id"]
    path = runtime / "request.json"
    info = os.lstat(path)
    assert stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
    raw = path.read_bytes()
    assert len(raw) <= 512
    body = json.loads(raw)
    assert set(body) == {"id", "profile", "requested_at"}
    assert body["id"] == reply["id"] and body["profile"] == "unrestricted"
    assert body["requested_at"].endswith("Z")
    assert datetime.fromisoformat(body["requested_at"]).utcoffset().total_seconds() == 0
    # Only the published file is left: the temporary copy is gone.
    assert sorted(item.name for item in runtime.iterdir()) == ["request.json"]
    assert (
        f"harness_stack_switch_requested id={reply['id']} from=core to=unrestricted"
        in caplog.text
    )
    for token in settings["tokens"]:
        assert token not in caplog.text
    assert "Bearer" not in caplog.text


def test_a_second_request_is_pending_until_the_switcher_takes_it(
    product_client, runtime
):
    """request.json, processing.json or a running state.json each refuse a new request."""
    client, _, settings, _ = product_client
    assert post(client, settings, {"profile": "unrestricted"}).status_code == 202
    first = (runtime / "request.json").read_bytes()
    second = post(client, settings, {"profile": "unrestricted"})
    assert second.status_code == 409 and code(second) == "switch_pending"
    assert (runtime / "request.json").read_bytes() == first
    (runtime / "request.json").rename(runtime / "processing.json")
    third = post(client, settings, {"profile": "unrestricted"})
    assert third.status_code == 409 and code(third) == "switch_pending"
    (runtime / "processing.json").unlink()
    write_state(
        runtime,
        {"id": str(uuid4()), "profile": "unrestricted", "state": "running"},
    )
    fourth = post(client, settings, {"profile": "unrestricted"})
    assert fourth.status_code == 409 and code(fourth) == "switch_pending"
    assert not (runtime / "request.json").exists()


@pytest.mark.parametrize("state", ["done", "failed"])
def test_a_finished_switch_allows_a_new_request(product_client, runtime, state):
    """A done or failed state.json no longer blocks the next request."""
    client, _, settings, _ = product_client
    write_state(
        runtime,
        {
            "id": str(uuid4()),
            "profile": "unrestricted",
            "state": state,
            "code": 0 if state == "done" else 3,
        },
    )
    assert post(client, settings, {"profile": "unrestricted"}).status_code == 202


def test_the_running_profile_is_refused(product_client, runtime):
    """Asking for the profile that already runs changes nothing."""
    client, _, settings, _ = product_client
    response = post(client, settings, {"profile": "core"})
    assert response.status_code == 409 and code(response) == "profile_already_active"
    assert list(runtime.iterdir()) == []


def test_a_running_turn_refuses_the_switch(product_client, runtime, monkeypatch):
    """While a turn holds admission the switch is refused as stack_busy."""
    client, _, settings, _ = product_client
    service = client.app.state.product_harness
    monkeypatch.setattr(service, "admission", SimpleNamespace(locked=lambda: True))
    response = post(client, settings, {"profile": "unrestricted"})
    assert response.status_code == 409 and code(response) == "stack_busy"
    assert list(runtime.iterdir()) == []


def missing(directory):
    """Remove the switcher directory."""
    directory.rmdir()


def plain_file(directory):
    """Replace the directory with a regular file."""
    directory.rmdir()
    directory.write_text("")


def group_readable(directory):
    """Loosen the directory to 0750."""
    directory.chmod(0o750)


def symlinked(directory):
    """Replace the directory with a symlink to an owner-only directory."""
    target = directory.parent / "elsewhere"
    target.mkdir(mode=0o700)
    directory.rmdir()
    directory.symlink_to(target)


@pytest.mark.parametrize("damage", [missing, plain_file, group_readable, symlinked])
def test_an_uninstalled_or_unsafe_switcher_is_unavailable(
    product_client, runtime, damage
):
    """Missing, not a directory or not owner-only: 409 switch_unavailable and GET available=false."""
    client, _, settings, _ = product_client
    damage(runtime)
    response = post(client, settings, {"profile": "unrestricted"})
    assert response.status_code == 409 and code(response) == "switch_unavailable"
    status = client.get(SWITCH, headers=bearer(settings)).json()
    assert status == {"available": False, "pending": False, "state": "idle"}
    assert not (runtime.parent / "elsewhere" / "request.json").exists()


def test_no_runtime_dir_means_unavailable(product_client, monkeypatch):
    """Without XDG_RUNTIME_DIR the switcher cannot be reached."""
    client, _, settings, _ = product_client
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    response = post(client, settings, {"profile": "unrestricted"})
    assert response.status_code == 409 and code(response) == "switch_unavailable"
    assert client.get(SWITCH, headers=bearer(settings)).json()["available"] is False


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"profile": "other"},
        {"profile": None},
        {"profile": "CORE"},
        {"profile": "unrestricted", "force": True},
        {"profile": "unrestricted", "id": str(uuid4())},
        ["unrestricted"],
        "unrestricted",
    ],
)
def test_any_other_body_is_refused_without_echo(product_client, runtime, body):
    """Only {"profile": core|unrestricted} is accepted; the refusal does not echo the input."""
    client, _, settings, _ = product_client
    response = post(client, settings, body)
    assert response.status_code == 422
    assert response.json() == {"detail": {"code": "invalid_switch_request"}}
    assert list(runtime.iterdir()) == []


def test_a_non_json_body_is_refused(product_client, runtime):
    """A body that is not declared JSON never reaches validation."""
    client, _, settings, _ = product_client
    response = client.post(
        SWITCH,
        headers={**settings["headers"][0], "Content-Type": "text/plain"},
        content=b'{"profile":"unrestricted"}',
    )
    assert response.status_code == 415
    assert list(runtime.iterdir()) == []


def test_a_write_failure_is_a_finite_error(product_client, runtime, monkeypatch):
    """An unwritable switcher directory gives 503 switch_request_failed."""
    client, _, settings, _ = product_client

    def refuse(*args, **kwargs):
        """Fail like a full or read-only runtime dir."""
        raise PermissionError("denied")

    monkeypatch.setattr(stack_switch, "write_request", refuse)
    response = post(client, settings, {"profile": "unrestricted"})
    assert response.status_code == 503 and code(response) == "switch_request_failed"


def test_requests_need_authentication(product_client, runtime):
    """No bearer and no browser session: nothing is written."""
    client, _, _, _ = product_client
    response = client.post(SWITCH, json={"profile": "unrestricted"})
    assert response.status_code == 401
    assert client.get(SWITCH).status_code == 401
    assert list(runtime.iterdir()) == []


def test_get_reports_idle_without_state(product_client, runtime):
    """No state.json: idle, available, nothing pending."""
    client, _, settings, _ = product_client
    response = client.get(SWITCH, headers=bearer(settings))
    assert response.status_code == 200
    assert response.json() == {"available": True, "pending": False, "state": "idle"}


def test_get_reports_pending_requests(product_client, runtime):
    """A request not yet taken by the switcher is reported as pending."""
    client, _, settings, _ = product_client
    post(client, settings, {"profile": "unrestricted"})
    assert client.get(SWITCH, headers=bearer(settings)).json()["pending"] is True


@pytest.mark.parametrize(
    "state",
    [
        {"state": "running", "started_at": "2026-12-07T10:00:00Z"},
        {
            "state": "done",
            "code": 0,
            "started_at": "2026-12-07T10:00:00Z",
            "finished_at": "2026-12-07T10:01:05Z",
        },
        {
            "state": "failed",
            "code": 3,
            "started_at": "2026-12-07T10:00:00+00:00",
            "finished_at": "2026-12-07T10:00:04+00:00",
        },
    ],
)
def test_get_reports_the_validated_state(product_client, runtime, state):
    """running, done and failed are returned with exactly the known fields."""
    client, _, settings, _ = product_client
    identifier = str(uuid4())
    write_state(
        runtime,
        {"id": identifier, "profile": "unrestricted", **state, "secret": "x"},
    )
    reply = client.get(SWITCH, headers=bearer(settings)).json()
    assert reply == {
        "available": True,
        "pending": False,
        "id": identifier,
        "profile": "unrestricted",
        "state": state["state"],
        "code": state.get("code"),
        "started_at": state.get("started_at"),
        "finished_at": state.get("finished_at"),
    }


def test_get_reports_a_refused_request_without_id(product_client, runtime):
    """The switcher's request_invalid failure has no trusted id or profile."""
    client, _, settings, _ = product_client
    write_state(
        runtime,
        {
            "id": None,
            "profile": None,
            "state": "failed",
            "code": "request_invalid",
            "finished_at": "2026-12-07T10:00:00Z",
        },
    )
    reply = client.get(SWITCH, headers=bearer(settings)).json()
    assert reply["state"] == "failed" and reply["code"] == "request_invalid"
    assert reply["id"] is None and reply["profile"] is None


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        json.dumps({"state": "exploded", "id": str(uuid4()), "profile": "core"}),
        json.dumps({"state": "running", "id": "not-a-uuid", "profile": "core"}),
        json.dumps({"state": "running", "id": str(uuid4()), "profile": "other"}),
        json.dumps({"state": "running", "id": str(uuid4())}),
        json.dumps(
            {"state": "done", "id": str(uuid4()), "profile": "core", "code": True}
        ),
        json.dumps(
            {"state": "failed", "id": str(uuid4()), "profile": "core", "code": "Bad!"}
        ),
        json.dumps(
            {
                "state": "done",
                "id": str(uuid4()),
                "profile": "core",
                "started_at": "yesterday",
            }
        ),
        json.dumps({"state": "done", "pad": "x" * 5000}),
        "\xff",
    ],
)
def test_an_invalid_state_file_reads_as_idle(product_client, runtime, content, caplog):
    """Malformed, oversized or out-of-range state.json is never echoed; it reads as idle."""
    client, _, settings, _ = product_client
    caplog.set_level(logging.INFO)
    write_state(runtime, content)
    reply = client.get(SWITCH, headers=bearer(settings)).json()
    assert reply == {"available": True, "pending": False, "state": "idle"}
    assert "harness_stack_switch_state_invalid" in caplog.text


def test_a_symlinked_state_file_is_not_followed(product_client, runtime, tmp_path):
    """state.json must be a regular file in the switcher directory."""
    client, _, settings, _ = product_client
    target = tmp_path / "state-target.json"
    target.write_text(
        json.dumps({"id": str(uuid4()), "profile": "core", "state": "running"})
    )
    (runtime / "state.json").symlink_to(target)
    reply = client.get(SWITCH, headers=bearer(settings)).json()
    assert reply["state"] == "idle"
    # An unreadable state never blocks a request either.
    assert post(client, settings, {"profile": "unrestricted"}).status_code == 202


def test_browser_requests_need_origin_and_ui_header(product_client, runtime):
    """Through the browser boundary a POST needs the same Origin and x-harness-ui; GET needs the session."""
    client, _, settings, _ = product_client
    assert client.get(SWITCH, headers={"X-Harness-UI": "1"}).status_code == 401
    pair(client, settings)
    read = client.get(SWITCH, headers={"X-Harness-UI": "1"})
    assert read.status_code == 200 and read.json()["available"] is True
    no_origin = client.post(
        SWITCH, headers={"X-Harness-UI": "1"}, json={"profile": "unrestricted"}
    )
    assert no_origin.status_code == 403 and code(no_origin) == "ui_csrf_required"
    foreign = client.post(
        SWITCH,
        headers={"Origin": "http://evil.test", "X-Harness-UI": "1"},
        json={"profile": "unrestricted"},
    )
    assert foreign.status_code == 403
    assert code(foreign) in {"ui_csrf_required", "local_session_required"}
    no_header = client.post(
        SWITCH,
        headers={"Origin": "http://127.0.0.1:7090"},
        json={"profile": "unrestricted"},
    )
    assert no_header.status_code == 403
    assert list(runtime.iterdir()) == []
    accepted = client.post(SWITCH, headers=UI_HEADERS, json={"profile": "unrestricted"})
    assert accepted.status_code == 202
    assert (runtime / "request.json").exists()


def test_write_request_never_replaces_a_waiting_request(tmp_path):
    """The hard-link publish refuses an existing request.json and leaves no temporary file."""
    directory = tmp_path / "aevra-switch"
    directory.mkdir(mode=0o700)
    (directory / "request.json").write_text("{}")
    with pytest.raises(FileExistsError):
        stack_switch.write_request(directory, "core")
    assert sorted(item.name for item in directory.iterdir()) == ["request.json"]
    assert (directory / "request.json").read_text() == "{}"


def test_request_body_refuses_unknown_profiles():
    """Only the two stack profiles can be encoded."""
    with pytest.raises(ValueError):
        stack_switch.request_body("other")
    assert len(stack_switch.request_body("unrestricted")) <= stack_switch.REQUEST_BYTES
