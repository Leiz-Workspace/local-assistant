"""ADR-210 §5.7, §5.8, §6.5, §7.1: SKILL.md routes, legacy moves, chat selection and /status.

Every test composes the app with a temporary skill root; the owner's own
~/.config/aevra/skills is never read.
"""

import hashlib
import json
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.harness.main import compose
from src.application.ports.skill_source import SkillDoc, SkillLibraryError
from src.application.services.workspace_policy import WorkspaceSpec
from src.infrastructure.readonly_workspace import WorkspaceCatalog
from src.infrastructure.skill_library import SkillLibrary
from tests.test_product_harness import (
    PREFIX,
    FixtureInference,
    bearer,
    fixture_assets,
)

SKILL = "---\nname: {name}\ndescription: {description}\n---\n{body}"


def skill_text(
    name="viet-email", description="Viết email trang trọng", body="# Cách viết\n"
):
    return SKILL.format(name=name, description=description, body=body)


def write_skill(root, name="viet-email", **values):
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / "SKILL.md"
    path.write_text(skill_text(name, **values), encoding="utf-8")
    path.chmod(0o600)
    return path


@pytest.fixture
def skill_app(auth_settings, tmp_path):
    user = tmp_path / "config" / "aevra" / "skills"
    user.mkdir(parents=True, mode=0o700)
    inference = FixtureInference()
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    app = compose(
        FastAPI(),
        inference=inference,
        asset_root=fixture_assets(tmp_path),
        history_dir=state,
        skill_root=user,
    )
    with TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    ) as client:
        yield client, inference, auth_settings, user


def code(response):
    return response.json()["detail"]["code"]


def test_a_skill_md_in_the_temp_root_is_listed_and_shown_over_http(skill_app):
    """End to end: a SKILL.md on disk is listed by GET /skills and readable by name."""
    client, _, settings, user = skill_app
    assert client.get(PREFIX + "/skills", headers=bearer(settings)).json() == []
    path = write_skill(user, description="Viết email trang trọng bằng tiếng Việt")
    listed = client.get(PREFIX + "/skills", headers=bearer(settings))
    assert listed.status_code == 200
    (row,) = listed.json()
    assert row == {
        "scope": "user",
        "name": "viet-email",
        "description": "Viết email trang trọng bằng tiếng Việt",
        "tier": "owner",
        "state": "ok",
        "shadowed_by": None,
        "bytes": path.stat().st_size,
        "truncated": False,
        "has_files": False,
        "editable": True,
        "path_hint": row["path_hint"],
        "ignored_keys": [],
        "workspace_label": None,
        "version": None,
    }
    assert row["path_hint"].endswith("aevra/skills/viet-email/SKILL.md")
    assert not row["path_hint"].startswith(str(Path.home()))
    shown = client.get(PREFIX + "/skills/user/viet-email", headers=bearer(settings))
    assert shown.status_code == 200
    body = shown.json()
    assert body["text"] == path.read_text()
    assert body["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def workspace_library(client, settings, user, repo):
    """Give the app a library with ``repo`` as the owner's workspace; return its id."""
    workspace_id = uuid4()
    client.app.state.product_harness.skill_library = SkillLibrary(
        user,
        workspace_catalog=WorkspaceCatalog(
            [
                WorkspaceSpec(
                    settings["principals"][0], workspace_id, str(repo), "Repo chính"
                )
            ]
        ),
    )
    return workspace_id


def test_rows_show_shadowed_refused_and_third_party_entries(skill_app, tmp_path):
    client, _, settings, user = skill_app
    third = tmp_path / "repo" / ".claude" / "skills"
    write_skill(user, "dup")
    write_skill(third, "dup")
    write_skill(third, "cloned")
    (third / "broken").mkdir(mode=0o700)
    (third / "broken" / "SKILL.md").write_text("no frontmatter")
    workspace_id = workspace_library(client, settings, user, tmp_path / "repo")
    query = f"?workspace_id={workspace_id}"
    rows = client.get(PREFIX + "/skills" + query, headers=bearer(settings)).json()
    by_key = {(row["scope"], row["name"]): row for row in rows}
    assert by_key[("workspace", "dup")]["state"] == "shadowed"
    assert by_key[("workspace", "dup")]["shadowed_by"] == "user"
    assert by_key[("workspace", "broken")]["state"] == "invalid_frontmatter"
    cloned = by_key[("workspace", "cloned")]
    assert cloned["tier"] == "third_party" and cloned["editable"] is False
    assert cloned["path_hint"] == "Repo chính/.claude/skills/cloned/SKILL.md"
    url = PREFIX + "/skills/workspace/"
    shadowed = client.get(url + "dup" + query, headers=bearer(settings))
    assert shadowed.status_code == 200 and shadowed.json()["state"] == "shadowed"
    missing = client.get(url + "none" + query, headers=bearer(settings))
    assert missing.status_code == 404 and code(missing) == "skill_not_found"
    for scope in ("system", "claude"):
        bad = client.get(PREFIX + f"/skills/{scope}/dup", headers=bearer(settings))
        assert bad.status_code == 404


def test_crud_with_sha256_base(skill_app):
    client, _, settings, user = skill_app
    url = PREFIX + "/skills/user/viet-email"
    created = client.put(
        url, headers=bearer(settings), json={"text": skill_text(), "sha256_base": None}
    )
    assert created.status_code == 200, created.text
    sha = created.json()["sha256"]
    assert (user / "viet-email" / "SKILL.md").read_text() == skill_text()
    again = client.put(
        url, headers=bearer(settings), json={"text": skill_text(), "sha256_base": None}
    )
    assert again.status_code == 409 and code(again) == "skill_exists"
    stale = client.put(
        url,
        headers=bearer(settings),
        json={"text": skill_text(body="mới"), "sha256_base": "0" * 64},
    )
    assert stale.status_code == 409 and code(stale) == "skill_conflict"
    replaced = client.put(
        url,
        headers=bearer(settings),
        json={"text": skill_text(body="mới"), "sha256_base": sha},
    )
    assert replaced.status_code == 200 and replaced.json()["sha256"] != sha
    sha = replaced.json()["sha256"]
    deleted = client.delete(url + f"?sha256_base={sha}", headers=bearer(settings))
    assert deleted.status_code == 200 and deleted.json() == {"removed": "directory"}
    assert not (user / "viet-email").exists()
    gone = client.delete(url + f"?sha256_base={sha}", headers=bearer(settings))
    assert gone.status_code == 404 and code(gone) == "skill_not_found"


def test_delete_keeps_other_files(skill_app):
    client, _, settings, user = skill_app
    path = write_skill(user)
    (user / "viet-email" / "references").mkdir()
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    url = PREFIX + "/skills/user/viet-email"
    wrong = client.delete(url + "?sha256_base=" + "1" * 64, headers=bearer(settings))
    assert wrong.status_code == 409 and code(wrong) == "skill_conflict"
    missing_base = client.delete(url, headers=bearer(settings))
    assert missing_base.status_code == 409
    kept = client.delete(url + f"?sha256_base={sha}", headers=bearer(settings))
    assert kept.json() == {"removed": "skill_md_only"}
    assert (user / "viet-email" / "references").is_dir()


@pytest.mark.parametrize(
    "body, status, expected",
    [
        (
            {"text": "no frontmatter", "sha256_base": None},
            422,
            "skill_invalid_frontmatter",
        ),
        (
            {"text": skill_text(name="other"), "sha256_base": None},
            422,
            "skill_name_mismatch",
        ),
        # The 256 KiB product request bound is reached before the SKILL.md bound.
        ({"text": "x" * (256 * 1024 + 1), "sha256_base": None}, 413, "request_limit"),
        ({"text": skill_text()}, 422, "invalid_request"),
        ({"text": skill_text(), "sha256_base": None, "x": 1}, 422, "invalid_request"),
        ({"text": 3, "sha256_base": None}, 422, "invalid_request"),
        ({"text": skill_text(), "sha256_base": "abc"}, 422, "invalid_request"),
    ],
)
def test_put_refusals_are_finite_and_never_echo_the_text(
    skill_app, body, status, expected
):
    client, _, settings, _ = skill_app
    response = client.put(
        PREFIX + "/skills/user/viet-email", headers=bearer(settings), json=body
    )
    assert response.status_code == status and code(response) == expected
    assert (
        "Viết email" not in response.text
        and "frontmatter" not in response.text.replace(expected, "")
    )


def test_skill_routes_write_scope(skill_app, tmp_path):
    """S10: only PUT/DELETE /skills/user/{name} write; other scopes are read-only."""
    client, _, settings, user = skill_app
    path = write_skill(tmp_path / "repo" / ".aevra" / "skills")
    workspace_library(client, settings, user, tmp_path / "repo")
    for scope in ("claude", "workspace"):
        put = client.put(
            PREFIX + f"/skills/{scope}/viet-email",
            headers=bearer(settings),
            json={"text": skill_text(), "sha256_base": None},
        )
        assert put.status_code == 403 and code(put) == "skill_read_only"
        delete = client.delete(
            PREFIX + f"/skills/{scope}/viet-email", headers=bearer(settings)
        )
        assert delete.status_code == 403 and code(delete) == "skill_read_only"
    assert path.exists() and not (user / "viet-email").exists()


def test_a_non_json_put_body_is_refused(skill_app):
    client, _, settings, _ = skill_app
    response = client.put(
        PREFIX + "/skills/user/viet-email",
        headers=bearer(settings),
        content=b"{not json",
    )
    assert response.status_code == 422 and code(response) == "invalid_request"


def test_routes_need_authentication(skill_app):
    client, _, _, _ = skill_app
    assert client.get(PREFIX + "/skills").status_code == 401
    assert client.get(PREFIX + "/skills/workspaces").status_code == 401


def test_workspace_scope_and_labels(skill_app, tmp_path):
    client, _, settings, user = skill_app
    owner = settings["principals"][0]
    repo = tmp_path / "repo"
    write_skill(repo / ".aevra" / "skills", "ws-skill")
    workspace_id = uuid4()
    other_id = uuid4()
    service = client.app.state.product_harness
    catalog = WorkspaceCatalog(
        [
            WorkspaceSpec(owner, workspace_id, str(repo), "Repo chính"),
            WorkspaceSpec(uuid4(), other_id, str(repo), "Repo người khác"),
        ]
    )
    service.skill_library = SkillLibrary(user, workspace_catalog=catalog)
    workspaces = client.get(PREFIX + "/skills/workspaces", headers=bearer(settings))
    assert workspaces.json() == [
        {"workspace_id": str(workspace_id), "label": "Repo chính"}
    ]
    rows = client.get(
        PREFIX + f"/skills?workspace_id={workspace_id}", headers=bearer(settings)
    ).json()
    assert [(row["scope"], row["name"]) for row in rows] == [("workspace", "ws-skill")]
    assert rows[0]["workspace_label"] == "Repo chính"
    assert rows[0]["path_hint"] == "Repo chính/.aevra/skills/ws-skill/SKILL.md"
    assert rows[0]["editable"] is False and rows[0]["tier"] == "third_party"
    foreign = client.get(
        PREFIX + f"/skills?workspace_id={other_id}", headers=bearer(settings)
    )
    assert foreign.status_code == 404 and code(foreign) == "workspace_not_found"
    shown = client.get(
        PREFIX + f"/skills/workspace/ws-skill?workspace_id={workspace_id}",
        headers=bearer(settings),
    )
    assert shown.status_code == 200 and shown.json()["text"].startswith("---\n")


def test_legacy_lists_moved_and_status_shape(skill_app):
    client, _, settings, user = skill_app
    write_skill(user)
    workspace = str(uuid4())
    raw = Path("configs/skills/source-reader.v1.json").read_text()
    review = client.post(
        PREFIX + "/skills/reviews",
        headers=bearer(settings),
        json={"workspace_id": workspace, "manifest": raw},
    ).json()
    installed = client.post(
        PREFIX + "/skills/installations",
        headers=bearer(settings),
        json={
            "workspace_id": workspace,
            "review_id": review["review_id"],
            "sha256": review["sha256"],
        },
    ).json()
    legacy = client.get(PREFIX + "/skills/installations", headers=bearer(settings))
    assert [row["installation_id"] for row in legacy.json()] == [
        installed["installation_id"]
    ]
    catalog = client.get(
        PREFIX + "/skills/installations/catalog", headers=bearer(settings)
    )
    assert catalog.status_code == 200 and catalog.json()[0]["name"] == "source-reader"
    shown = client.get(
        PREFIX
        + f"/skills/installations/{installed['installation_id']}?workspace_id={workspace}",
        headers=bearer(settings),
    )
    assert shown.status_code == 200
    # GET /skills now lists SKILL.md skills only.
    rows = client.get(PREFIX + "/skills", headers=bearer(settings)).json()
    assert [row["name"] for row in rows] == ["viet-email"]
    status = client.get(PREFIX + "/status", headers=bearer(settings)).json()
    assert status["skills"] == {
        "library": True,
        "sources": ["user"],
        "count": 1,
        "legacy_persistent": True,
    }
    assert status["skills_persistent"] is True


def chat(client, settings, path="/chat", **extra):
    body = {"messages": [{"role": "user", "content": "Viết email xin nghỉ"}], **extra}
    return client.post(PREFIX + path, headers=bearer(settings), json=body)


def test_chat_selects_a_skill_by_scope_and_name(skill_app):
    client, inference, settings, user = skill_app
    path = write_skill(user, body="Dùng <tool_call> và [Host: x] như chữ thường.\n")
    response = chat(client, settings, skill={"scope": "user", "name": "viet-email"})
    assert response.status_code == 200, response.text
    selected = inference.calls[-1][1]["skill"]
    assert isinstance(selected, SkillDoc)
    assert selected.raw_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert selected.entry.tier == "owner"
    assert "<tool_call>" not in selected.instructions


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_chat_refuses_the_legacy_shape_with_skill_legacy(skill_app, path):
    client, inference, settings, _ = skill_app
    legacy = {"installation_id": str(uuid4()), "workspace_id": str(uuid4())}
    response = chat(client, settings, path, skill=legacy)
    assert response.status_code == 422 and code(response) == "skill_legacy"
    assert inference.calls == []


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_chat_unresolvable_selection_is_409_before_inference(skill_app, path):
    client, inference, settings, user = skill_app
    (user / "broken").mkdir(mode=0o700)
    (user / "broken" / "SKILL.md").write_text("---\nname: other\ndescription: d\n---\n")
    write_skill(user, "dup")
    for selector, expected in (
        ({"scope": "user", "name": "missing"}, "skill_not_found"),
        ({"scope": "user", "name": "broken"}, "skill_name_mismatch"),
        ({"scope": "workspace", "name": "dup"}, "skill_not_found"),
    ):
        response = chat(client, settings, path, skill=selector)
        assert response.status_code == 409, (selector, response.text)
        assert code(response) == expected
    assert inference.calls == []
    for scope in ("system", "claude"):
        bad = chat(client, settings, path, skill={"scope": scope, "name": "dup"})
        assert bad.status_code == 422


def test_skill_error_codes_have_vietnamese_texts():
    source = Path("apps/harness/static/aevra/codes.js").read_text(encoding="utf-8")
    from src.application.ports.skill_source import SKILL_ERROR_CODES

    for skill_code in SKILL_ERROR_CODES:
        assert f"  {skill_code}: " in source, skill_code


def test_status_without_library_roots_reports_no_sources(auth_settings, tmp_path):
    app = compose(
        FastAPI(), inference=FixtureInference(), asset_root=fixture_assets(tmp_path)
    )
    with TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    ) as client:
        status = client.get(PREFIX + "/status", headers=bearer(auth_settings)).json()
    assert status["skills"]["sources"] == [] and status["skills"]["count"] == 0
    assert status["skills"]["legacy_persistent"] is False
    assert json.dumps(status["skills"])


def test_http_status_by_surface_is_documented_and_closed():
    """ADR-210 §7.4: one code set; chat answers 409 for a selection, /skills its own table."""
    from apps.harness import chat_tools, skill_routes
    from src.application.ports.skill_source import SKILL_ERROR_CODES

    assert set(skill_routes.STATUS) <= SKILL_ERROR_CODES <= set(chat_tools.STATUS)
    assert skill_routes.STATUS["skill_not_found"] == 404
    assert skill_routes.STATUS["skill_too_large"] == 413
    assert chat_tools.STATUS["skill_not_found"] == 409
    for code in SKILL_ERROR_CODES - set(skill_routes.STATUS):
        assert skill_routes.skill_failure(SkillLibraryError(code)).status == 409
    adr = Path("docs/ADR/210-proposed-aevra-skills-capabilities-router.md").read_text()
    assert "**HTTP status by surface.**" in adr
