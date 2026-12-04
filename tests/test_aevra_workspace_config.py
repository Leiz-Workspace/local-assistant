"""Verify the operator helper writes exactly the workspace config the application loader accepts."""

import json
import logging
import os
import stat
from uuid import UUID, uuid4

import pytest

from apps.api.storage.workspaces import load_workspace_catalog
from scripts import aevra_workspace_config as helper

OWNER = "6f1c1e2a-3b4d-4e5f-8a9b-0c1d2e3f4a5b"


@pytest.fixture
def paths(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "main.py").write_text("print('hi')\n")
    secrets = tmp_path / "secrets"
    secrets.mkdir(mode=0o700)
    return root, secrets / "workspaces.json"


def run(*argv):
    return helper.main([str(item) for item in argv])


def args(root, output, *extra, owner=OWNER, label="Project"):
    return [
        "--owner-id",
        owner,
        "--root",
        root,
        "--label",
        label,
        "--output",
        output,
        *extra,
    ]


def test_written_file_loads_through_the_real_loader(paths):
    root, output = paths
    workspace = str(uuid4())
    assert run(*args(root, output, "--workspace-id", workspace)) == helper.EXIT_OK
    info = os.lstat(output)
    assert stat.S_ISREG(info.st_mode)
    assert stat.S_IMODE(info.st_mode) == 0o600
    assert info.st_nlink == 1
    catalog = load_workspace_catalog(str(output))
    (spec,) = catalog.specifications
    assert spec.owner_id == UUID(OWNER)
    assert spec.workspace_id == UUID(workspace)
    assert spec.root == str(root)
    assert spec.name == "Project"
    value = json.loads(output.read_text())
    assert set(value) == {"description", "workspaces"}
    assert set(value["workspaces"][0]) == {"owner_id", "workspace_id", "root", "name"}
    # No temporary file is left beside the published one.
    assert sorted(path.name for path in output.parent.iterdir()) == [output.name]


def test_workspace_id_defaults_to_a_fresh_uuid(paths, caplog):
    caplog.set_level(logging.INFO)
    root, output = paths
    assert run(*args(root, output)) == helper.EXIT_OK
    (spec,) = load_workspace_catalog(str(output)).specifications
    assert spec.workspace_id.version == 4
    assert f"workspace_id={spec.workspace_id}" in caplog.text


def test_existing_output_is_refused_unless_replace(paths, caplog):
    root, output = paths
    assert run(*args(root, output)) == helper.EXIT_OK
    first = output.read_bytes()
    assert run(*args(root, output, label="Other")) == helper.EXIT_REFUSED
    assert "code=output_exists" in caplog.text
    assert output.read_bytes() == first
    assert run(*args(root, output, "--replace", label="Other")) == helper.EXIT_OK
    (spec,) = load_workspace_catalog(str(output)).specifications
    assert spec.name == "Other"
    assert os.lstat(output).st_nlink == 1
    assert stat.S_IMODE(os.lstat(output).st_mode) == 0o600


def test_symlink_output_is_refused_even_with_replace(paths, tmp_path, caplog):
    root, output = paths
    target = tmp_path / "target.json"
    target.write_text("keep")
    output.symlink_to(target)
    for extra in ((), ("--replace",)):
        assert run(*args(root, output, *extra)) == helper.EXIT_REFUSED
    assert caplog.text.count("code=output_symlink") == 2
    assert target.read_text() == "keep"
    assert output.is_symlink()


def test_directory_output_with_replace_is_refused(paths, caplog):
    root, output = paths
    output.mkdir()
    assert run(*args(root, output, "--replace")) == helper.EXIT_REFUSED
    assert "code=output_not_regular" in caplog.text


@pytest.mark.parametrize(
    ("make", "code"),
    [
        (lambda root, tmp: "relative/project", "root_relative"),
        (lambda root, tmp: str(tmp / "missing"), "root_missing"),
        (lambda root, tmp: str(root / "main.py"), "root_not_directory"),
        (lambda root, tmp: str(root) + "//", "root_not_normalized"),
        (lambda root, tmp: str(root) + "/./", "root_not_normalized"),
        (lambda root, tmp: str(root) + "/../project", "root_not_normalized"),
    ],
)
def test_bad_roots_are_refused_without_writing(paths, tmp_path, caplog, make, code):
    root, output = paths
    assert run(*args(make(root, tmp_path), output)) == helper.EXIT_REFUSED
    assert f"code={code}" in caplog.text
    assert not output.exists()
    assert list(output.parent.iterdir()) == []


def test_symlinked_root_is_refused(paths, tmp_path, caplog):
    root, output = paths
    link = tmp_path / "link"
    link.symlink_to(root)
    assert run(*args(link, output)) == helper.EXIT_REFUSED
    assert "code=root_symlink" in caplog.text
    assert run(*args(link / "nested", output)) == helper.EXIT_REFUSED
    assert not output.exists()


def test_relative_or_symlinked_parent_output_is_refused(paths, tmp_path, caplog):
    root, output = paths
    assert run(*args(root, "workspaces.json")) == helper.EXIT_REFUSED
    assert "code=output_relative" in caplog.text
    link = tmp_path / "secrets-link"
    link.symlink_to(output.parent)
    assert run(*args(root, link / "workspaces.json")) == helper.EXIT_REFUSED
    assert "code=output_parent_symlink" in caplog.text
    assert run(*args(root, tmp_path / "absent" / "w.json")) == helper.EXIT_REFUSED
    assert "code=output_parent_missing" in caplog.text
    assert not output.exists()


@pytest.mark.parametrize(
    ("label", "code"),
    [
        ("", "workspace_name_invalid"),
        ("   ", "workspace_name_invalid"),
        ("x" * 81, "workspace_name_invalid"),
        ("bad\nlabel", "workspace_name_invalid"),
    ],
)
def test_invalid_labels_are_refused(paths, caplog, label, code):
    root, output = paths
    assert run(*args(root, output, label=label)) == helper.EXIT_REFUSED
    assert f"code={code}" in caplog.text
    assert not output.exists()


def test_label_boundary_of_eighty_characters_is_accepted(paths):
    root, output = paths
    assert run(*args(root, output, label="x" * 80)) == helper.EXIT_OK
    assert load_workspace_catalog(str(output)).specifications[0].name == "x" * 80


@pytest.mark.parametrize(
    "owner", ["not-a-uuid", OWNER.upper(), OWNER.replace("-", ""), ""]
)
def test_non_canonical_owner_is_a_usage_error(paths, owner):
    root, output = paths
    assert run(*args(root, output, owner=owner)) == helper.EXIT_USAGE
    assert not output.exists()


def test_missing_required_arguments_are_usage_errors(paths):
    root, output = paths
    assert run("--owner-id", OWNER, "--root", root) == helper.EXIT_USAGE
    assert run("--help") == helper.EXIT_OK
    assert not output.exists()


def test_loader_rejection_leaves_no_file(paths, monkeypatch, caplog):
    """A root the app cannot open (here: a refused discover) publishes nothing."""
    root, output = paths
    import apps.api.storage.workspaces as workspaces

    def refuse(path):
        raise ValueError("workspace_config_invalid")

    monkeypatch.setattr(workspaces, "load_workspace_catalog", refuse)
    assert run(*args(root, output)) == helper.EXIT_REFUSED
    assert "code=config_rejected_by_loader" in caplog.text
    assert list(output.parent.iterdir()) == []


def test_output_created_after_the_check_is_not_clobbered(paths, monkeypatch, caplog):
    """The no-replace publish uses link(2), so a concurrently created file wins."""
    root, output = paths
    original = helper.checked_output

    def racing(path, replace):
        result = original(path, replace)
        output.write_text("concurrent")
        return result

    monkeypatch.setattr(helper, "checked_output", racing)
    assert run(*args(root, output)) == helper.EXIT_REFUSED
    assert "code=output_exists" in caplog.text
    assert output.read_text() == "concurrent"
    assert sorted(path.name for path in output.parent.iterdir()) == [output.name]


def test_replace_keeps_the_existing_workspace_id(paths):
    """Checkpoints and approvals are keyed by workspace_id, so --replace keeps it."""
    root, output = paths
    assert run(*args(root, output)) == helper.EXIT_OK
    (before,) = load_workspace_catalog(str(output)).specifications
    assert run(*args(root, output, "--replace", label="Renamed")) == helper.EXIT_OK
    (after,) = load_workspace_catalog(str(output)).specifications
    assert after.workspace_id == before.workspace_id
    assert after.name == "Renamed"


def test_replace_refuses_a_different_workspace_id(paths, caplog):
    root, output = paths
    assert run(*args(root, output)) == helper.EXIT_OK
    first = output.read_bytes()
    extra = ("--replace", "--workspace-id", str(uuid4()))
    assert run(*args(root, output, *extra)) == helper.EXIT_REFUSED
    assert "code=replace_changes_workspace_id" in caplog.text
    assert output.read_bytes() == first


@pytest.mark.parametrize("change", ["owner", "root", "many"])
def test_replace_refuses_to_drop_other_workspaces(paths, tmp_path, caplog, change):
    """A replace that would drop or re-own another configured entry is refused."""
    root, output = paths
    other = tmp_path / "other"
    other.mkdir()
    assert run(*args(root, output)) == helper.EXIT_OK
    if change == "many":
        value = json.loads(output.read_text())
        value["workspaces"].append(
            {
                "owner_id": OWNER,
                "workspace_id": str(uuid4()),
                "root": str(other),
                "name": "Second",
            }
        )
        output.write_text(json.dumps(value))
        output.chmod(0o600)
    first = output.read_bytes()
    owner = str(uuid4()) if change == "owner" else OWNER
    target = other if change == "root" else root
    assert run(*args(target, output, "--replace", owner=owner)) == helper.EXIT_REFUSED
    assert "code=replace_drops_workspaces" in caplog.text
    assert output.read_bytes() == first


def test_root_with_one_trailing_slash_is_stored_normalized(paths):
    """Audit finding 48: tab-completion adds a trailing slash to a directory."""
    root, output = paths
    assert run(*args(str(root) + "/", output)) == helper.EXIT_OK
    (spec,) = load_workspace_catalog(str(output)).specifications
    assert spec.root == str(root)
