"""ADR-210 §7.3: `aevra skills ...`, `aevra chat --skill` and `aevra skills migrate` on temp roots."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.cli import main as cli
from apps.cli.client import ApiClient, ClientError
from apps.cli.skills import skill_selector
from apps.harness.main import compose
from src.infrastructure.skill_store import SkillStore
from tests.test_cli_harness_parity import Bridge
from tests.test_product_harness import PREFIX, FixtureInference, bearer, fixture_assets

TEXT = "---\nname: viet-email\ndescription: Viết email\n---\n# Cách viết\n"


@pytest.fixture
def cli_on(monkeypatch, capsys):
    def invoke(client, token, *argv):
        monkeypatch.setattr(cli, "read_token", lambda path: token)
        monkeypatch.setattr(
            cli,
            "ApiClient",
            lambda url, value: ApiClient(url, value, transport=Bridge(client)),
        )
        code = cli.main(list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return invoke


@pytest.fixture
def skills_app(auth_settings, tmp_path):
    user = tmp_path / "config" / "aevra" / "skills"
    claude = tmp_path / "claude-skills"
    user.mkdir(parents=True, mode=0o700)
    claude.mkdir(mode=0o700)
    inference = FixtureInference()
    app = compose(
        FastAPI(),
        inference=inference,
        asset_root=fixture_assets(tmp_path),
        skill_roots=(user, claude),
    )
    with TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    ) as client:
        yield client, inference, auth_settings, user, claude


def write_editor(tmp_path, body):
    script = tmp_path / "editor.py"
    script.write_text(body, encoding="utf-8")
    return f"{sys.executable} {script}"


def test_skill_selector():
    assert skill_selector("viet-email") == {"scope": "user", "name": "viet-email"}
    assert skill_selector("claude:x") == {"scope": "claude", "name": "x"}
    for value in ("system:x", "user:", ":x"):
        with pytest.raises(ClientError) as caught:
            skill_selector(value)
        assert caught.value.code == "skill_selector_invalid"


def test_new_list_show_edit_remove(skills_app, cli_on, tmp_path, monkeypatch):
    client, _, settings, user, claude = skills_app
    token = settings["tokens"][0]
    (claude / "third").mkdir(mode=0o700)
    (claude / "third" / "SKILL.md").write_text(
        "---\nname: third\ndescription: Bên thứ ba\n---\nx\n"
    )
    monkeypatch.setenv(
        "VISUAL",
        write_editor(
            tmp_path,
            "import sys\n"
            "path = sys.argv[1]\n"
            "text = open(path, encoding='utf-8').read()\n"
            "open(path, 'w', encoding='utf-8').write(text + 'Thêm.\\n')\n",
        ),
    )
    code, out, err = cli_on(client, token, "skills", "new", "viet-email")
    assert code == 0, err
    assert json.loads(out) == {"created": "viet-email", "state": "ok"}
    saved = (user / "viet-email" / "SKILL.md").read_text()
    assert saved.startswith("---\nname: viet-email\n") and saved.endswith("Thêm.\n")
    code, out, _ = cli_on(client, token, "skills", "list")
    assert code == 0
    assert "# Của bạn" in out and "/viet-email: khi nào dùng" in out
    assert "/third: Bên thứ ba" in out
    code, out, _ = cli_on(client, token, "--json", "skills", "list")
    assert [row["name"] for row in json.loads(out)] == ["viet-email", "third"]
    code, out, _ = cli_on(client, token, "skills", "show", "third", "--scope", "claude")
    assert code == 0 and out.startswith("# /third (claude, dùng được)")
    code, out, _ = cli_on(client, token, "skills", "edit", "viet-email")
    assert code == 0 and json.loads(out) == {"changed": True, "state": "ok"}
    assert (user / "viet-email" / "SKILL.md").read_text().endswith("Thêm.\nThêm.\n")
    code, out, _ = cli_on(client, token, "skills", "new", "viet-email")
    assert code != 0
    code, out, _ = cli_on(client, token, "skills", "remove", "viet-email")
    assert code == 0 and json.loads(out) == {"removed": "directory"}
    assert not (user / "viet-email").exists()


def test_edit_without_change_sends_nothing(skills_app, cli_on, tmp_path, monkeypatch):
    client, _, settings, user, _ = skills_app
    (user / "viet-email").mkdir(mode=0o700)
    (user / "viet-email" / "SKILL.md").write_text(TEXT)
    monkeypatch.setenv("VISUAL", write_editor(tmp_path, "pass\n"))
    code, out, _ = cli_on(client, settings["tokens"][0], "skills", "edit", "viet-email")
    assert code == 0 and json.loads(out) == {"changed": False}


def test_path_and_migrate_need_no_server(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(
        cli, "ApiClient", lambda *args: pytest.fail("no server call expected")
    )
    assert cli.main(["skills", "path"]) == 0
    assert capsys.readouterr().out.strip() == str(tmp_path / "xdg/aevra/skills")
    assert cli.main(["skills", "path", "a"]) == 0
    assert capsys.readouterr().out.strip().endswith("xdg/aevra/skills/a/SKILL.md")


def legacy_store(state, manifests):
    store = SkillStore(state)
    owner = uuid4()
    for raw in manifests:
        installed = SimpleNamespace(
            identifier=uuid4(), owner_id=owner, workspace_id=uuid4()
        )
        store.save(installed, raw.encode("utf-8"))
    store.close()


def test_migrate_writes_skill_md_and_never_overwrites(monkeypatch, capsys, tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    raw = Path("configs/skills/source-reader.v1.json").read_text()
    legacy_store(state, [raw])
    skills = tmp_path / "skills"
    monkeypatch.setattr(cli, "ApiClient", lambda *args: pytest.fail("no server call"))
    argv = ["skills", "migrate", "--state-dir", str(state), "--skills-dir", str(skills)]
    assert cli.main(argv) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["migrated"] == ["source-reader"] and report["failed"] == 0
    assert (
        report["dropped_permissions"]["source-reader"] == json.loads(raw)["permissions"]
    )
    text = (skills / "source-reader" / "SKILL.md").read_text()
    assert text.startswith("---\nname: source-reader\n")
    assert "migrated_from: legacy-json" in text
    assert oct((skills / "source-reader" / "SKILL.md").stat().st_mode & 0o777) == (
        "0o600"
    )
    # Idempotent: a second run skips the existing skill and writes nothing.
    before = text
    assert cli.main(argv) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["migrated"] == [] and report["skipped_existing"] == ["source-reader"]
    assert (skills / "source-reader" / "SKILL.md").read_text() == before
    # The migrated file is a valid skill of the library.
    from src.infrastructure.skill_library import SkillLibrary

    (entry,) = SkillLibrary(skills, None).entries(uuid4(), None)
    assert entry.state == "ok" and entry.name == "source-reader"


def test_migrate_needs_a_state_dir(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("ASSISTANT_HARNESS_STATE_DIR", raising=False)
    assert cli.main(["skills", "migrate", "--skills-dir", str(tmp_path)]) != 0
    assert "state_dir_required" in capsys.readouterr().err


def test_chat_skill_flag_sends_scope_and_name(skills_app, cli_on, monkeypatch):
    client, inference, settings, user, _ = skills_app
    (user / "viet-email").mkdir(mode=0o700)
    (user / "viet-email" / "SKILL.md").write_text(TEXT)
    os.chmod(user / "viet-email" / "SKILL.md", 0o600)
    code, out, err = cli_on(
        client,
        settings["tokens"][0],
        "chat",
        "--message",
        "Viết email",
        "--skill",
        "viet-email",
    )
    assert code == 0, err
    assert inference.calls[-1][1]["skill"].entry.name == "viet-email"


def test_legacy_commands_are_hidden_but_work(skills_app, cli_on, capsys):
    client, _, settings, _, _ = skills_app
    with pytest.raises(SystemExit):
        cli.main(["skills", "--help"])
    help_text = capsys.readouterr().out
    assert "{list,show,new,edit,path,remove,migrate}" in help_text
    assert "legacy," not in help_text and ",legacy" not in help_text
    code, out, _ = cli_on(client, settings["tokens"][0], "skills", "legacy", "list")
    assert code == 0 and json.loads(out) == []
    listed = client.get(
        PREFIX + "/skills/installations", headers=bearer(settings)
    ).json()
    assert listed == []
