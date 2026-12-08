"""Verify the stack switch request handoff to the host switcher and its state report (ADR-205)."""

import json
import logging
import os
import stat
import time
from datetime import datetime, timedelta, timezone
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
    assert status == {
        "available": False,
        "pending": False,
        "queued": False,
        "stale": False,
        "stale_request": False,
        "state": "idle",
    }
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
    assert response.json() == {
        "available": True,
        "pending": False,
        "queued": False,
        "stale": False,
        "stale_request": False,
        "state": "idle",
    }


def test_get_reports_pending_requests(product_client, runtime):
    """A request not yet taken by the switcher is reported as pending."""
    client, _, settings, _ = product_client
    post(client, settings, {"profile": "unrestricted"})
    reply = client.get(SWITCH, headers=bearer(settings)).json()
    assert reply["pending"] is True and reply["queued"] is True
    # Once the host handler takes it, the request is pending but no longer queued.
    (runtime / "request.json").rename(runtime / "processing.json")
    reply = client.get(SWITCH, headers=bearer(settings)).json()
    assert reply["pending"] is True and reply["queued"] is False
    (runtime / "processing.json").unlink()
    reply = client.get(SWITCH, headers=bearer(settings)).json()
    assert reply["pending"] is False and reply["queued"] is False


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
    if state["state"] == "running":
        # A running state older than STALE_RUNNING_SECONDS reads as stale, so it starts now.
        started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        state = {**state, "started_at": started}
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
        "queued": False,
        "stale": False,
        "stale_request": False,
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
    "value",
    [
        130,
        4,
        "interrupted",
        "docker_unavailable",
        "port_7090_busy",
        "request_expired",
        "config_invalid",
    ],
)
def test_failure_codes_of_the_shared_contract_are_accepted(tmp_path, value):
    """Guard exit codes and the words aevra-shell writes, digits included, pass validation."""
    identifier = str(uuid4())
    write_state(
        tmp_path,
        {"id": identifier, "profile": "core", "state": "failed", "code": value},
    )
    state = stack_switch.read_state(tmp_path)
    assert state["code"] == value and state["state"] == "failed"


@pytest.mark.parametrize(
    "value", ["7090_busy", "Port_7090_busy", "port-7090-busy", "x" * 65, ""]
)
def test_codes_outside_the_word_pattern_are_refused(tmp_path, value):
    """A word must start with a lowercase letter and stay within 64 [a-z0-9_] characters."""
    write_state(
        tmp_path,
        {"id": str(uuid4()), "profile": "core", "state": "failed", "code": value},
    )
    with pytest.raises(ValueError, match="state_code"):
        stack_switch.read_state(tmp_path)


def test_a_queued_request_is_reported_next_to_the_earlier_state(
    product_client, runtime
):
    """While a request waits, state.json still describes the earlier switch; the UI must not
    read its profile as the new target (it checks queued and pending first)."""
    client, _, settings, _ = product_client
    write_state(
        runtime,
        {
            "id": str(uuid4()),
            "profile": "core",
            "state": "done",
            "code": 0,
            "started_at": "2026-12-07T10:00:00Z",
            "finished_at": "2026-12-07T10:01:05Z",
        },
    )
    (runtime / "request.json").write_text(
        stack_switch.request_body("unrestricted").decode()
    )
    reply = client.get(SWITCH, headers=bearer(settings)).json()
    assert reply["queued"] is True and reply["pending"] is True
    assert reply["state"] == "done" and reply["profile"] == "core"


# A fixed id keeps the parameter ids identical in every pytest-xdist worker.
FIXED_STATE_ID = "3b0f6f3c-8a52-4f7e-9d0e-6c1f2a4b5d7e"


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        json.dumps({"state": "exploded", "id": FIXED_STATE_ID, "profile": "core"}),
        json.dumps({"state": "running", "id": "not-a-uuid", "profile": "core"}),
        json.dumps({"state": "running", "id": FIXED_STATE_ID, "profile": "other"}),
        json.dumps({"state": "running", "id": FIXED_STATE_ID}),
        json.dumps(
            {"state": "done", "id": FIXED_STATE_ID, "profile": "core", "code": True}
        ),
        json.dumps(
            {"state": "failed", "id": FIXED_STATE_ID, "profile": "core", "code": "Bad!"}
        ),
        json.dumps(
            {
                "state": "done",
                "id": FIXED_STATE_ID,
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
    assert reply == {
        "available": True,
        "pending": False,
        "queued": False,
        "stale": False,
        "stale_request": False,
        "state": "idle",
    }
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


def age_file(path, seconds):
    """Set a file's mtime `seconds` into the past without following links."""
    moment = time.time() - seconds
    os.utime(path, (moment, moment), follow_symlinks=False)


def private_directory(tmp_path):
    """An owner-only switcher directory outside XDG_RUNTIME_DIR."""
    directory = tmp_path / "aevra-switch"
    directory.mkdir(mode=0o700)
    return directory


def test_a_stale_request_is_replaced_and_logged(tmp_path, caplog):
    """A request.json older than 120 s means the host handler is not running; it is replaced."""
    caplog.set_level(logging.INFO)
    directory = private_directory(tmp_path)
    (directory / "request.json").write_text('{"old":true}')
    age_file(directory / "request.json", 121)
    identifier = stack_switch.write_request(directory, "core")
    body = json.loads((directory / "request.json").read_text())
    assert body["id"] == identifier and body["profile"] == "core"
    assert sorted(item.name for item in directory.iterdir()) == ["request.json"]
    assert "stack_switch_request_stale_removed age_s=" in caplog.text
    assert "old" not in caplog.text


def test_a_young_request_still_blocks(tmp_path, caplog):
    """A request.json younger than 120 s is left alone and the write is refused."""
    caplog.set_level(logging.INFO)
    directory = private_directory(tmp_path)
    (directory / "request.json").write_text("{}")
    age_file(directory / "request.json", 100)
    with pytest.raises(FileExistsError):
        stack_switch.write_request(directory, "core")
    assert (directory / "request.json").read_text() == "{}"
    assert "stack_switch_request_stale_removed" not in caplog.text


def test_the_stale_boundary_is_strictly_older_than_120_seconds(tmp_path):
    """Exactly 120 s old is kept; one second more is removed."""
    directory = private_directory(tmp_path)
    path = directory / "request.json"
    path.write_text("{}")
    mtime = os.lstat(path).st_mtime
    assert stack_switch.remove_stale_request(directory, now=mtime + 120) is False
    assert path.exists()
    # A future mtime within the window is kept; beyond it (the clock stepped back) it is stale,
    # as aevra-shell expires a request more than 120 s in the future too.
    assert stack_switch.remove_stale_request(directory, now=mtime - 120) is False
    assert path.exists()
    assert stack_switch.remove_stale_request(directory, now=mtime + 121) is True
    assert not path.exists()
    assert stack_switch.remove_stale_request(directory) is False


def test_a_stale_symlinked_request_is_never_followed_or_removed(tmp_path):
    """A request.json that is a link stays, its target stays, and the write is refused."""
    directory = private_directory(tmp_path)
    target = tmp_path / "target.json"
    target.write_text("keep")
    age_file(target, 600)
    (directory / "request.json").symlink_to(target)
    age_file(directory / "request.json", 600)
    with pytest.raises(FileExistsError):
        stack_switch.write_request(directory, "core")
    assert (directory / "request.json").is_symlink()
    assert target.read_text() == "keep"


def test_a_stale_request_that_is_not_a_regular_file_stays(tmp_path):
    """A directory named request.json is not removed, whatever its age."""
    directory = private_directory(tmp_path)
    (directory / "request.json").mkdir()
    age_file(directory / "request.json", 600)
    assert stack_switch.remove_stale_request(directory) is False
    assert (directory / "request.json").is_dir()


def test_a_stale_request_of_another_user_stays(tmp_path, monkeypatch):
    """Only a request.json owned by this user is removed."""
    directory = private_directory(tmp_path)
    (directory / "request.json").write_text("{}")
    age_file(directory / "request.json", 600)
    real = os.geteuid()
    monkeypatch.setattr(stack_switch.os, "geteuid", lambda: real + 1)
    assert stack_switch.remove_stale_request(directory) is False
    assert (directory / "request.json").exists()


def test_a_request_taken_while_removing_is_not_an_error(tmp_path, monkeypatch, caplog):
    """If the host handler renames the request between lstat and unlink, nothing is removed."""
    caplog.set_level(logging.INFO)
    directory = private_directory(tmp_path)
    path = directory / "request.json"
    path.write_text("{}")
    age_file(path, 600)
    real_unlink = os.unlink

    def taken(target, *args, **kwargs):
        """The handler wins the race: the request becomes processing.json first."""
        if os.fspath(target) == os.fspath(path):
            os.rename(path, directory / "processing.json")
        return real_unlink(target, *args, **kwargs)

    monkeypatch.setattr(stack_switch.os, "unlink", taken)
    assert stack_switch.remove_stale_request(directory) is False
    assert (directory / "processing.json").exists()
    assert "stack_switch_request_stale_removed" not in caplog.text


def test_the_route_replaces_a_stale_request_and_refuses_a_young_one(
    product_client, runtime
):
    """Through POST: a stale request.json gives 202 with a new id; a young one gives 409."""
    client, _, settings, _ = product_client
    (runtime / "request.json").write_text('{"id":"old"}')
    age_file(runtime / "request.json", 100)
    young = post(client, settings, {"profile": "unrestricted"})
    assert young.status_code == 409 and code(young) == "switch_pending"
    age_file(runtime / "request.json", 300)
    fresh = post(client, settings, {"profile": "unrestricted"})
    assert fresh.status_code == 202
    body = json.loads((runtime / "request.json").read_text())
    assert body["id"] == fresh.json()["id"]


def test_a_stale_processing_file_still_blocks(product_client, runtime):
    """Only request.json ages out; processing.json means the handler is working."""
    client, _, settings, _ = product_client
    (runtime / "processing.json").write_text("{}")
    age_file(runtime / "processing.json", 3600)
    response = post(client, settings, {"profile": "unrestricted"})
    assert response.status_code == 409 and code(response) == "switch_pending"
    assert (runtime / "processing.json").exists()


def test_a_failing_stale_removal_is_a_finite_error(
    product_client, runtime, monkeypatch
):
    """An unlink failure other than a vanished file ends in 503, never a crash."""
    client, _, settings, _ = product_client

    def refuse(*args, **kwargs):
        """Fail like a read-only runtime dir."""
        raise PermissionError("denied")

    monkeypatch.setattr(stack_switch, "remove_stale_request", refuse)
    response = post(client, settings, {"profile": "unrestricted"})
    assert response.status_code == 503 and code(response) == "switch_request_failed"


def iso(delta):
    """An ISO 8601 UTC timestamp `delta` before now."""
    return (datetime.now(timezone.utc) - delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_an_old_running_state_with_nothing_pending_is_stale(product_client, runtime):
    """running for over 30 minutes with no request or processing file: stale, not blocking."""
    client, _, settings, _ = product_client
    write_state(
        runtime,
        {
            "id": str(uuid4()),
            "profile": "unrestricted",
            "state": "running",
            "started_at": iso(timedelta(hours=2)),
        },
    )
    reply = client.get(SWITCH, headers=bearer(settings)).json()
    assert reply["state"] == "running" and reply["stale"] is True
    assert post(client, settings, {"profile": "unrestricted"}).status_code == 202
    # The new request makes that old state no longer stale: something is pending again.
    reply = client.get(SWITCH, headers=bearer(settings)).json()
    assert reply["stale"] is False and reply["queued"] is True


@pytest.mark.parametrize(
    "started, processing",
    [
        (timedelta(minutes=10), False),
        (timedelta(hours=2), True),
        (None, False),
    ],
)
def test_a_running_state_that_may_be_live_still_blocks(
    product_client, runtime, started, processing
):
    """A recent run, one with processing.json, or one without started_at is not stale."""
    client, _, settings, _ = product_client
    state = {"id": str(uuid4()), "profile": "unrestricted", "state": "running"}
    if started is not None:
        state["started_at"] = iso(started)
    write_state(runtime, state)
    if processing:
        (runtime / "processing.json").write_text("{}")
    assert client.get(SWITCH, headers=bearer(settings)).json()["stale"] is False
    response = post(client, settings, {"profile": "unrestricted"})
    assert response.status_code == 409 and code(response) == "switch_pending"


def test_stale_running_boundary_and_timestamps():
    """Strictly older than 1800 s; naive timestamps are UTC; invalid ones are never stale."""
    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    state = {"state": "running", "started_at": "2026-12-07T11:30:00Z"}
    assert stack_switch.stale_running(state, False, now) is False
    state["started_at"] = "2026-12-07T11:29:59Z"
    assert stack_switch.stale_running(state, False, now) is True
    assert stack_switch.stale_running(state, True, now) is False
    state["started_at"] = "2026-12-07T11:29:59"
    assert stack_switch.stale_running(state, False, now) is True
    state["started_at"] = "nonsense"
    assert stack_switch.stale_running(state, False, now) is False
    assert stack_switch.stale_running({**state, "state": "failed"}, False, now) is False
    assert stack_switch.stale_running(None, False, now) is False


def test_get_does_not_report_a_stale_request_as_pending(
    product_client, runtime, caplog
):
    """A 600 s old request.json is not pending or queued; the GET flags it and POST replaces it."""
    caplog.set_level(logging.INFO)
    client, _, settings, _ = product_client
    (runtime / "request.json").write_text('{"id":"old"}')
    age_file(runtime / "request.json", 600)
    reply = client.get(SWITCH, headers=bearer(settings)).json()
    assert reply["pending"] is False and reply["queued"] is False
    assert reply["stale_request"] is True and reply["state"] == "idle"
    # The GET only reads: the stale file stays until a POST replaces it.
    assert (runtime / "request.json").read_text() == '{"id":"old"}'
    assert "stale_request=True" in caplog.text
    fresh = post(client, settings, {"profile": "unrestricted"})
    assert fresh.status_code == 202
    reply = client.get(SWITCH, headers=bearer(settings)).json()
    assert reply["pending"] is True and reply["queued"] is True
    assert reply["stale_request"] is False


@pytest.mark.parametrize("seconds, stale", [(100, False), (115, False), (125, True)])
def test_get_stale_request_boundary(product_client, runtime, seconds, stale):
    """Only a request.json strictly older than 120 s stops counting as queued."""
    client, _, settings, _ = product_client
    (runtime / "request.json").write_text("{}")
    age_file(runtime / "request.json", seconds)
    reply = client.get(SWITCH, headers=bearer(settings)).json()
    assert reply["stale_request"] is stale
    assert reply["queued"] is (not stale) and reply["pending"] is (not stale)


def test_a_stale_request_next_to_processing_is_still_pending(product_client, runtime):
    """processing.json keeps the switch pending even when a stale request.json sits beside it."""
    client, _, settings, _ = product_client
    (runtime / "request.json").write_text("{}")
    age_file(runtime / "request.json", 600)
    (runtime / "processing.json").write_text("{}")
    reply = client.get(SWITCH, headers=bearer(settings)).json()
    assert reply["pending"] is True and reply["queued"] is False
    assert reply["stale_request"] is True


def test_an_old_request_the_post_cannot_replace_stays_queued(
    product_client, runtime, tmp_path
):
    """An old symlinked request.json is never stale: the GET and the POST agree it blocks."""
    client, _, settings, _ = product_client
    target = tmp_path / "target.json"
    target.write_text("keep")
    (runtime / "request.json").symlink_to(target)
    age_file(runtime / "request.json", 600)
    reply = client.get(SWITCH, headers=bearer(settings)).json()
    assert reply["queued"] is True and reply["stale_request"] is False
    response = post(client, settings, {"profile": "unrestricted"})
    assert response.status_code == 409 and code(response) == "switch_pending"
    assert target.read_text() == "keep"


def test_a_failing_removal_of_a_stale_request_is_a_finite_error(
    product_client, runtime, monkeypatch
):
    """When the stale request cannot be removed the POST ends in 503 and writes nothing."""
    client, _, settings, _ = product_client
    (runtime / "request.json").write_text('{"id":"old"}')
    age_file(runtime / "request.json", 600)

    def refuse(*args, **kwargs):
        """Fail like a read-only runtime dir."""
        raise PermissionError("denied")

    monkeypatch.setattr(stack_switch, "remove_stale_request", refuse)
    response = post(client, settings, {"profile": "unrestricted"})
    assert response.status_code == 503 and code(response) == "switch_request_failed"
    assert (runtime / "request.json").read_text() == '{"id":"old"}'


def test_request_status_and_pending_follow_the_same_age_rule(tmp_path):
    """request_status, queued and pending agree with remove_stale_request at the boundary."""
    directory = private_directory(tmp_path)
    assert stack_switch.request_status(directory) == "absent"
    path = directory / "request.json"
    path.write_text("{}")
    mtime = os.lstat(path).st_mtime
    assert stack_switch.request_status(directory, now=mtime + 120) == "queued"
    assert stack_switch.pending(directory, now=mtime + 120) is True
    assert stack_switch.request_status(directory, now=mtime + 121) == "stale"
    assert stack_switch.queued(directory, now=mtime + 121) is False
    assert stack_switch.pending(directory, now=mtime + 121) is False
    # A future mtime within the window stays queued; further ahead it is stale.
    assert stack_switch.request_status(directory, now=mtime - 120) == "queued"
    assert stack_switch.request_status(directory, now=mtime - 121) == "stale"
