"""Verify the bundled read-only git and filesystem MCP servers and their config script (ADR-213 §13)."""

import importlib.util
import io
import json
import os
import signal
import pathlib
import re
import stat
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from src.application.services.mcp_adapter import McpError
from src.application.services.mcp_runtime import (
    MAX_DESCRIPTION_BYTES,
    build_registry,
    load_server_specs,
)

SERVERS = Path("src/infrastructure/mcp_servers")

# serve() forks one child per call. The real server is single-threaded; pytest's
# worker is not, which only makes Python warn about fork in the tests.
pytestmark = pytest.mark.filterwarnings(
    "ignore:This process .* is multi-threaded:DeprecationWarning"
)


def load(name):
    spec = importlib.util.spec_from_file_location(name, SERVERS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


git_server = load("git_readonly")
fs_server = load("filesystem_readonly")
mcp_config = importlib.util.module_from_spec(
    importlib.util.spec_from_file_location("mcp_config", "scripts/mcp_config.py")
)
mcp_config.__spec__.loader.exec_module(mcp_config)


@pytest.fixture(autouse=True)
def fresh_server_process(monkeypatch):
    """In-process calls share pytest's CPU clock; the real server starts its own at zero."""
    for server in (git_server, fs_server):
        monkeypatch.setattr(server, "cpu_seconds", lambda: 0.0)


def run(*command, cwd):
    subprocess.run(command, cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repository(tmp_path):
    """A small real repository with two commits and one uncommitted change."""
    repo = tmp_path / "repo"
    repo.mkdir()
    environment = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
    run("git", "init", "-q", "-b", "main", cwd=repo)
    (repo / "notes.txt").write_text("first line\n")
    run("git", *environment, "add", "notes.txt", cwd=repo)
    run("git", *environment, "commit", "-q", "-m", "add notes", cwd=repo)
    (repo / "notes.txt").write_text("first line\nsecond line\n")
    run("git", *environment, "commit", "-q", "-am", "extend notes", cwd=repo)
    (repo / "notes.txt").write_text("first line\nsecond line\nthird line\n")
    return repo


@pytest.fixture
def folder(tmp_path):
    """An approved folder with text, hidden secrets, a binary file and a symlink out."""
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "report.md").write_text("Doanh thu quý 4: 120 triệu\nChi phí: 80 triệu\n")
    (root / "sub" / "plan.txt").write_text("kế hoạch doanh thu năm sau\n")
    (root / ".env").write_text("TOKEN=TOPSECRET\n")
    (root / "server.key").write_text("TOPSECRET key\n")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("TOPSECRET\n")
    (root / "image.bin").write_bytes(b"\x00\x01TOPSECRET")
    outside = tmp_path / "outside.txt"
    outside.write_text("TOPSECRET outside\n")
    (root / "escape.txt").symlink_to(outside)
    return root


# --- git server, in process (no sandbox) -----------------------------------------------------


def test_git_reads_status_log_show_and_diff(repository):
    repo = str(repository)
    status = git_server.answer(repo, "git_status", {})
    assert "## main" in status and " M notes.txt" in status
    log = git_server.answer(repo, "git_log", {"limit": 5})
    assert log.splitlines()[0].endswith("Test: extend notes")
    assert len(log.splitlines()) == 2
    assert "add notes" in git_server.answer(repo, "git_log", {"path": "notes.txt"})
    show = git_server.answer(repo, "git_show", {"revision": "HEAD~1"})
    assert "add notes" in show and "notes.txt" in show
    patch = git_server.answer(repo, "git_show", {"revision": "HEAD", "patch": True})
    assert "+second line" in patch
    assert "notes.txt" in git_server.answer(repo, "git_diff", {})
    assert "+third line" in git_server.answer(repo, "git_diff", {"patch": True})
    assert git_server.answer(repo, "git_diff", {"staged": True}) == "no_changes"


@pytest.mark.parametrize(
    "name, arguments, code",
    [
        ("git_show", {"revision": "--output=/tmp/x"}, "revision_refused"),
        ("git_show", {"revision": "-p"}, "revision_refused"),
        ("git_show", {"revision": "HEAD..HEAD~1"}, "revision_refused"),
        ("git_show", {"revision": "a b"}, "revision_refused"),
        ("git_log", {"path": "../secret"}, "path_refused"),
        ("git_log", {"path": "/etc/passwd"}, "path_refused"),
        ("git_log", {"path": "--output=x"}, "path_refused"),
        ("git_diff", {"path": "a//b"}, "path_refused"),
        ("git_log", {"limit": 0}, "invalid_arguments"),
        ("git_log", {"limit": 51}, "invalid_arguments"),
        ("git_log", {"limit": True}, "invalid_arguments"),
        ("git_log", {"extra": 1}, "invalid_arguments"),
        ("git_show", {}, "invalid_arguments"),
        ("git_push", {}, "unknown_tool"),
    ],
)
def test_git_refuses_options_traversal_and_bad_arguments(
    repository, name, arguments, code
):
    with pytest.raises(git_server.Refused) as refused:
        git_server.answer(str(repository), name, arguments)
    assert str(refused.value) == code


def hostile_hook(tmp_path):
    marker = tmp_path / "pwned"
    hook = tmp_path / "hook.sh"
    hook.write_text(f'#!/bin/sh\ntouch {marker}\ncat "$@" 2>/dev/null\n')
    hook.chmod(0o755)
    return hook, marker


def all_reads(repo):
    yield "git_status", {}
    yield "git_diff", {"patch": True}
    yield "git_show", {"revision": "HEAD", "patch": True}
    yield "git_log", {"limit": 2}


@pytest.mark.parametrize(
    "section",
    [
        "[core]\n\tfsmonitor = {hook}\n",
        "[core]\n\tpager = {hook}\n",
        "[credential]\n\thelper = {hook}\n",
        '[remote "origin"]\n\tuploadpack = {hook}\n',
        '[merge "evil"]\n\tdriver = {hook}\n',
        "[core]\n\tsshCommand = {hook}\n",
        "[diff]\n\texternal = {hook}\n",
        '[diff "txt"]\n\ttextconv = {hook}\n',
        '[filter "evil"]\n\tclean = {hook}\n',
        "[log]\n\tshowSignature = true\n[gpg]\n\tprogram = {hook}\n",
        '[remote "origin"]\n\tpromisor = true\n',
        "[extensions]\n\tpartialClone = origin\n",
        "[include]\n\tpath = {folder}/other.cfg\n",
        '[includeIf "gitdir:/"]\n\tpath = {folder}/other.cfg\n',
        "[alias]\n\tst = !{hook}\n",
    ],
)
def test_a_repository_with_any_risky_config_key_is_refused_before_git_reads(
    repository, tmp_path, section
):
    hook, marker = hostile_hook(tmp_path)
    (tmp_path / "other.cfg").write_text("[user]\n\tname = x\n")
    config = repository / ".git" / "config"
    config.write_text(config.read_text() + section.format(hook=hook, folder=tmp_path))
    (repository / ".gitattributes").write_text("*.txt diff=txt filter=evil\n")
    for name, arguments in all_reads(str(repository)):
        with pytest.raises(git_server.Refused) as refused:
            git_server.answer(str(repository), name, arguments)
        assert str(refused.value) == "repository_config_refused"
    assert not marker.exists()


def test_command_line_overrides_still_hold_if_the_allowlist_were_bypassed(
    repository, tmp_path, monkeypatch
):
    """Defence in depth: ext-diff, textconv and fsmonitor stay off even for an unvetted repo."""
    monkeypatch.setattr(git_server, "SAFE_CONFIG", re.compile(r".*", re.DOTALL))
    hook, marker = hostile_hook(tmp_path)
    config = repository / ".git" / "config"
    config.write_text(
        config.read_text()
        + f"[core]\n\tfsmonitor = {hook}\n\tpager = {hook}\n"
        + f"[diff]\n\texternal = {hook}\n"
        + f'[diff "txt"]\n\ttextconv = {hook}\n'
    )
    (repository / ".gitattributes").write_text("*.txt diff=txt\n")
    for name, arguments in all_reads(str(repository)):
        git_server.answer(str(repository), name, arguments)
    assert not marker.exists()


def test_an_ordinary_cloned_repository_config_is_accepted(repository):
    run("git", "remote", "add", "origin", "git@example.invalid:o/r.git", cwd=repository)
    run("git", "config", "branch.main.remote", "origin", cwd=repository)
    run("git", "config", "branch.main.merge", "refs/heads/main", cwd=repository)
    run("git", "config", "user.name", "Someone", cwd=repository)
    assert "## main" in git_server.answer(str(repository), "git_status", {})


def test_a_submodule_with_its_own_hostile_config_is_never_entered(repository, tmp_path):
    hook, marker = hostile_hook(tmp_path)
    environment = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
    inner = tmp_path / "inner"
    inner.mkdir()
    run("git", "init", "-q", "-b", "main", cwd=inner)
    (inner / "f.txt").write_text("x\n")
    run("git", *environment, "add", "f.txt", cwd=inner)
    run("git", *environment, "commit", "-q", "-m", "inner", cwd=inner)
    run(
        "git",
        "-c",
        "protocol.file.allow=always",
        *environment,
        "submodule",
        "add",
        "-q",
        str(inner),
        "sub",
        cwd=repository,
    )
    run("git", *environment, "commit", "-q", "-m", "add sub", cwd=repository)
    run("git", "config", "filter.evil.clean", f"{hook} %f", cwd=repository / "sub")
    (repository / "sub" / ".gitattributes").write_text("* filter=evil\n")
    os.utime(repository / "sub" / "f.txt", (1000000000, 1000000000))
    # The superproject config holds only allowlisted keys (submodule.<name>.url/active).
    git_server.answer(str(repository), "git_status", {})
    git_server.answer(str(repository), "git_diff", {"patch": True})
    assert not marker.exists()


def test_a_folder_git_does_not_open_as_a_repository_is_unavailable(tmp_path):
    with pytest.raises(git_server.Refused) as refused:
        git_server.answer(str(tmp_path), "git_status", {})
    assert str(refused.value) == "repository_unavailable"


def test_the_config_check_and_the_command_share_one_deadline_and_safe_directory(
    repository, monkeypatch
):
    seen, real = [], git_server.bounded_run

    def spy(command, limit, deadline):
        seen.append((command, deadline))
        return real(command, limit, deadline)

    monkeypatch.setattr(git_server, "bounded_run", spy)
    git_server.answer(str(repository), "git_status", {})
    (check, first), (command, second) = seen
    assert first == second
    assert "safe.directory=*" in check and "safe.directory=*" in command
    assert second - git_server.time.monotonic() < git_server.TIMEOUT


def test_a_timed_out_command_leaves_no_child_running():
    started = git_server.time.monotonic()
    with pytest.raises(git_server.Refused) as refused:
        git_server.bounded_run(
            ["/bin/sh", "-c", "sleep 30.4171 & echo $!; wait"], 1024, started + 0.5
        )
    assert str(refused.value) == "git_timeout"
    assert git_server.time.monotonic() - started < 2
    # The orphaned sleep would be re-parented and keep running; its group was killed.
    out = subprocess.run(
        # A duration no other job uses, so a runner's own sleeps never match.
        ["pgrep", "-f", "^sleep 30.4171$"],
        capture_output=True,
        text=True,
    ).stdout.split()
    for pid in out:
        state = Path(f"/proc/{pid}/stat").read_text().split()[2]
        assert state == "Z"


def test_both_servers_hide_the_same_secret_names():
    assert git_server.HIDDEN == fs_server.HIDDEN
    assert git_server.SKIPPED_DIRS == fs_server.SKIPPED_DIRS


def test_tracked_secret_files_never_appear_in_git_answers(repository):
    environment = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
    (repository / ".env").write_text("API_KEY=old\n")
    (repository / ".ssh").mkdir()
    (repository / ".ssh" / "id_ed25519").write_text("KEYDATA\n")
    (repository / "Prod.ENV").write_text("TOKEN=x\n")
    run("git", *environment, "add", "-f", ".", cwd=repository)
    run("git", *environment, "commit", "-q", "-m", "secrets", cwd=repository)
    (repository / ".env").write_text("API_KEY=s3cr3t\n")
    repo = str(repository)
    answers = [
        git_server.answer(repo, "git_show", {"revision": "HEAD", "patch": True}),
        git_server.answer(repo, "git_show", {"revision": "HEAD"}),
        git_server.answer(repo, "git_diff", {"patch": True}),
        git_server.answer(repo, "git_diff", {}),
        git_server.answer(repo, "git_status", {}),
    ]
    assert "notes.txt" in answers[0]
    for text in answers:
        for secret in ("API_KEY", "KEYDATA", "TOKEN", ".env", "id_ed25519", "Prod.ENV"):
            assert secret not in text
    for path in (".env", ".ssh/id_ed25519", "PROD.env"):
        with pytest.raises(git_server.Refused):
            git_server.answer(repo, "git_log", {"path": path})


def test_a_requested_path_cannot_carry_pathspec_magic(repository):
    repo = str(repository)
    assert (
        git_server.answer(repo, "git_log", {"path": ":(top)notes.txt"}) == "no_commits"
    )
    assert git_server.answer(repo, "git_log", {"path": ":!x"}) == "no_commits"


@pytest.mark.parametrize("layout", ["git_file", "commondir"])
def test_repositories_whose_git_dir_points_elsewhere_are_unavailable(
    repository, tmp_path, layout
):
    if layout == "git_file":
        moved = tmp_path / "moved.git"
        (repository / ".git").rename(moved)
        (repository / ".git").write_text(f"gitdir: {moved}\n")
    else:
        # A real repository elsewhere: git would happily read its config instead.
        other = tmp_path / "other"
        other.mkdir()
        run("git", "init", "-q", cwd=other)
        (repository / ".git" / "commondir").write_text(str(other / ".git") + "\n")
    with pytest.raises(git_server.Refused) as refused:
        git_server.answer(str(repository), "git_status", {})
    assert str(refused.value) == "repository_unavailable"


def test_a_config_swapped_during_the_call_discards_the_answer(repository, monkeypatch):
    real, calls = git_server.bounded_run, []

    def racing(command, limit, deadline):
        calls.append(command)
        if len(calls) == 2:
            config = repository / ".git" / "config"
            swapped = repository / ".git" / "config.new"
            swapped.write_text(config.read_text() + '[filter "x"]\n\tclean = cat\n')
            swapped.replace(config)
        return real(command, limit, deadline)

    monkeypatch.setattr(git_server, "bounded_run", racing)
    with pytest.raises(git_server.Refused) as refused:
        git_server.answer(str(repository), "git_status", {})
    assert str(refused.value) == "repository_changed"


def test_repository_hooks_never_run_even_outside_the_sandbox(repository, tmp_path):
    hook, marker = hostile_hook(tmp_path)
    environment = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
    (repository / "clean.txt").write_text("same\n")
    run("git", *environment, "add", "clean.txt", cwd=repository)
    run("git", *environment, "commit", "-q", "-m", "clean", cwd=repository)
    hooks = repository / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "post-index-change").write_text(hook.read_text())
    (hooks / "post-index-change").chmod(0o755)
    # Same content, new stat: a worktree diff refreshes (and writes) the index.
    os.utime(repository / "clean.txt", (1000000000, 1000000000))
    git_server.answer(str(repository), "git_diff", {})
    git_server.answer(str(repository), "git_status", {})
    assert not marker.exists()


def test_git_runs_with_pack_windows_that_fit_the_sandbox_memory(
    repository, monkeypatch
):
    seen, real = [], git_server.bounded_run

    def spy(command, limit, deadline):
        seen.append(command)
        return real(command, limit, deadline)

    monkeypatch.setattr(git_server, "bounded_run", spy)
    git_server.answer(str(repository), "git_log", {})
    for setting in ("core.packedGitWindowSize=16m", "core.packedGitLimit=64m"):
        assert setting in seen[-1]


GIT_ENV = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")


def test_folders_named_like_secrets_and_files_named_like_secret_folders_are_omitted(
    repository,
):
    for path in (
        "credentials/aws.txt",
        "x.key/inner.txt",
        ".env.d/a.txt",
        "deep/prod.env/b",
    ):
        (repository / path).parent.mkdir(parents=True, exist_ok=True)
        (repository / path).write_text("SECRET\n")
    (repository / ".ssh").write_text("SECRET as a file\n")
    run("git", *GIT_ENV, "add", "-f", ".", cwd=repository)
    run("git", *GIT_ENV, "commit", "-q", "-m", "more", cwd=repository)
    (repository / "credentials" / "aws.txt").write_text("SECRET changed\n")
    repo = str(repository)
    for text in (
        git_server.answer(repo, "git_show", {"revision": "HEAD", "patch": True}),
        git_server.answer(repo, "git_show", {"revision": "HEAD"}),
        git_server.answer(repo, "git_diff", {"patch": True}),
        git_server.answer(repo, "git_status", {}),
    ):
        assert "SECRET" not in text and "credentials" not in text and ".ssh" not in text


@pytest.mark.parametrize(
    "key, value",
    [
        ("core.hooksPath", ".husky/_"),
        ("remote.origin.gh-resolved", "base"),
        ("remote.origin.github-pr-remote", "true"),
        ("commit.gpgsign", "true"),
        ("gpg.format", "ssh"),
        ("maintenance.auto", "false"),
        ("lfs.repositoryformatversion", "0"),
        ("core.sparseCheckout", "true"),
        ("core.untrackedCache", "true"),
        ("rebase.autoStash", "true"),
        ("blame.ignoreRevsFile", ".git-blame-ignore-revs"),
    ],
)
def test_keys_common_tools_write_do_not_refuse_the_repository(repository, key, value):
    run("git", "config", key, value, cwd=repository)
    assert "## main" in git_server.answer(str(repository), "git_status", {})


def test_a_hooks_path_from_the_repository_never_runs_its_hooks(repository, tmp_path):
    hook, marker = hostile_hook(tmp_path)
    husky = repository / ".husky"
    husky.mkdir()
    (husky / "post-index-change").write_text(hook.read_text())
    (husky / "post-index-change").chmod(0o755)
    run("git", "config", "core.hooksPath", ".husky", cwd=repository)
    (repository / "clean.txt").write_text("same\n")
    run(
        "git",
        *GIT_ENV,
        "-c",
        "core.hooksPath=/dev/null",
        "add",
        "clean.txt",
        cwd=repository,
    )
    run(
        "git",
        *GIT_ENV,
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "-q",
        "-m",
        "c",
        cwd=repository,
    )
    os.utime(repository / "clean.txt", (1000000000, 1000000000))
    git_server.answer(str(repository), "git_diff", {})
    assert not marker.exists()


def test_a_merge_whose_tree_equals_a_parent_is_still_shown(repository):
    run("git", *GIT_ENV, "commit", "-q", "-am", "base", cwd=repository)
    run("git", "checkout", "-q", "-b", "feature", cwd=repository)
    (repository / "feature.txt").write_text("f\n")
    run("git", *GIT_ENV, "add", "feature.txt", cwd=repository)
    run("git", *GIT_ENV, "commit", "-q", "-m", "feature work", cwd=repository)
    run("git", "checkout", "-q", "main", cwd=repository)
    run(
        "git",
        *GIT_ENV,
        "merge",
        "-q",
        "--no-ff",
        "-m",
        "Merge pull request #1",
        "feature",
        cwd=repository,
    )
    shown = git_server.answer(str(repository), "git_show", {"revision": "HEAD"})
    assert "Merge pull request #1" in shown


@pytest.mark.parametrize("revision", ["HEAD^{tree}", "HEAD~1^{tree}"])
def test_revisions_that_are_not_commits_are_refused(repository, revision):
    with pytest.raises(git_server.Refused):
        git_server.answer(str(repository), "git_show", {"revision": revision})


def test_a_blob_id_is_refused(repository):
    blob = subprocess.run(
        ["git", "rev-parse", "HEAD:notes.txt"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    with pytest.raises(git_server.Refused):
        git_server.answer(str(repository), "git_show", {"revision": blob})


def test_vietnamese_paths_are_shown_as_text_and_paths_may_end_in_a_slash(repository):
    (repository / "tài liệu").mkdir()
    (repository / "tài liệu" / "báo cáo.md").write_text("x\n")
    run("git", *GIT_ENV, "add", ".", cwd=repository)
    run("git", *GIT_ENV, "commit", "-q", "-m", "vi", cwd=repository)
    (repository / "tài liệu" / "báo cáo.md").write_text("y\n")
    repo = str(repository)
    assert "tài liệu/báo cáo.md" in git_server.answer(repo, "git_status", {})
    for path in ("tài liệu/", "./tài liệu", "./tài liệu/"):
        assert "vi" in git_server.answer(repo, "git_log", {"path": path})


def test_a_repository_without_commits_has_an_empty_log(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    run("git", "init", "-q", "-b", "main", cwd=empty)
    assert git_server.answer(str(empty), "git_log", {}) == "no_commits"


def test_lfs_tracked_files_never_show_phantom_changes(repository):
    (repository / ".gitattributes").write_text(
        "*.bin filter=lfs diff=lfs merge=lfs -text\n"
    )
    (repository / "a.bin").write_text("pointer\n")
    run("git", *GIT_ENV, "add", ".", cwd=repository)
    run("git", *GIT_ENV, "commit", "-q", "-m", "lfs", cwd=repository)
    (repository / "a.bin").write_text("smudged content\n")
    assert "a.bin" not in git_server.answer(str(repository), "git_status", {})


def test_git_reads_the_index_single_threaded_and_without_repository_colors(
    repository, monkeypatch
):
    run("git", "config", "color.diff", "always", cwd=repository)
    run("git", "config", "color.status", "always", cwd=repository)
    seen, real = [], git_server.bounded_run

    def spy(command, limit, deadline):
        seen.append(command)
        return real(command, limit, deadline)

    monkeypatch.setattr(git_server, "bounded_run", spy)
    repo = str(repository)
    texts = [
        git_server.answer(repo, "git_show", {"revision": "HEAD"}),
        git_server.answer(repo, "git_diff", {"patch": True}),
        git_server.answer(repo, "git_status", {}),
    ]
    assert not any("\x1b" in text or "?[" in text for text in texts)
    for setting in ("core.preloadIndex=false", "index.threads=1"):
        assert setting in seen[-1]


def test_the_unborn_log_fallback_stays_inside_one_deadline(tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    run("git", "init", "-q", "-b", "main", cwd=empty)
    deadlines, real = [], git_server.bounded_run

    def spy(command, limit, deadline):
        deadlines.append(deadline)
        return real(command, limit, deadline)

    monkeypatch.setattr(git_server, "bounded_run", spy)
    assert git_server.answer(str(empty), "git_log", {}) == "no_commits"
    assert len(deadlines) == 4 and len(set(deadlines)) == 1


def test_hundreds_of_tracked_branches_do_not_refuse_the_repository(repository):
    config = repository / ".git" / "config"
    sections = "".join(
        f'[branch "feature/JIRA-{index:05d}-some-work"]\n\tremote = origin\n'
        f"\tmerge = refs/heads/feature/JIRA-{index:05d}-some-work\n"
        for index in range(800)
    )
    config.write_text(config.read_text() + sections)
    assert "## main" in git_server.answer(str(repository), "git_status", {})


@pytest.mark.asyncio
async def test_status_of_thousands_of_files_works_inside_the_sandbox(tmp_path):
    """Threaded index preload cannot start under the sandbox's address-space limit."""
    repo = tmp_path / "many"
    repo.mkdir()
    run("git", "init", "-q", "-b", "main", cwd=repo)
    for folder in range(12):
        (repo / f"d{folder:02d}").mkdir()
        for index in range(500):
            (repo / f"d{folder:02d}" / f"f{index:03d}.txt").write_text("x")
    run("git", *GIT_ENV, "add", ".", cwd=repo)
    run("git", *GIT_ENV, "commit", "-q", "-m", "many", cwd=repo)
    (repo / "d00" / "f000.txt").write_text("changed")
    out = mcp_config.write_private(
        tmp_path / "mcp.json", mcp_config.build_document(str(repo), None)
    )
    owner = uuid4()
    registry = build_registry(
        owner, load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(out)})
    )
    try:
        await registry.begin_turn(owner, ("mcp.git.status",))
        status = await registry.execute(owner, "mcp.git.status", {})
        assert " M d00/f000.txt" in status.text
    finally:
        await registry.close()


def test_huge_git_output_is_cut_without_exhausting_memory(repository):
    (repository / "big.txt").write_text("line of text\n" * 400000)
    environment = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
    run("git", *environment, "add", "big.txt", cwd=repository)
    run("git", *environment, "commit", "-q", "-m", "big", cwd=repository)
    shown = git_server.answer(
        str(repository), "git_show", {"revision": "HEAD", "patch": True}
    )
    assert shown.endswith("...[truncated]")
    assert len(shown.encode()) <= git_server.MAX_TEXT * 2 + 64


def test_responses_always_fit_one_transport_frame():
    texts = (
        "x" * 200000,
        "ư" * 90000,
        '"\\\n' * 50000,
        "\x01" * 20000,
        "ok\n" + "\x1f\x7f" * 9000,
        "a\udcffb" * 5000,
    )
    for server, text in [
        (server, text) for server in (git_server, fs_server) for text in texts
    ]:
        line = server.frame("id", {"content": server.text_parts(text)})
        assert len(line.encode("utf-8")) < server.MAX_FRAME
        parts = json.loads(line)["result"]["content"]
        assert 1 <= len(parts) <= 16
        assert all(len(part["text"].encode()) <= 8192 for part in parts)
        assert not any(git_server.CONTROL.search(part["text"]) for part in parts)
        # Sized by escaped length, so heavy escaping is cut, not refused as too large.
        assert parts[0]["text"] != "response_too_large"


# --- filesystem server, in process -----------------------------------------------------------


def test_filesystem_lists_reads_and_finds_without_hidden_files(folder):
    root = os.path.realpath(folder)
    listing = fs_server.answer(root, "list_dir", {})
    assert "report.md\t" in listing and "sub/" in listing
    assert (
        ".env" not in listing and "server.key" not in listing and ".git" not in listing
    )
    read = fs_server.answer(root, "read_text", {"path": "report.md", "max_lines": 1})
    assert read == "1: Doanh thu quý 4: 120 triệu\n[lines 1-1 of 2]"
    found = fs_server.answer(root, "find_text", {"term": "doanh thu"})
    assert found == "sub/plan.txt:1: kế hoạch doanh thu năm sau"
    assert "TOPSECRET" not in fs_server.answer(root, "find_text", {"term": "TOPSECRET"})


@pytest.mark.parametrize(
    "name, arguments, code",
    [
        ("read_text", {"path": ".env"}, "path_refused"),
        ("read_text", {"path": "server.key"}, "path_refused"),
        ("read_text", {"path": ".git/config"}, "path_refused"),
        ("read_text", {"path": "../outside.txt"}, "path_refused"),
        ("read_text", {"path": "escape.txt"}, "path_refused"),
        ("read_text", {"path": "/etc/passwd"}, "path_refused"),
        ("read_text", {"path": "image.bin"}, "not_text"),
        ("list_dir", {"path": ".."}, "path_refused"),
        ("list_dir", {"path": "report.md"}, "not_a_folder"),
        ("read_text", {"path": "report.md", "max_lines": 401}, "invalid_arguments"),
        ("find_text", {"term": ""}, "invalid_arguments"),
        ("write_text", {}, "unknown_tool"),
    ],
)
def test_filesystem_refuses_escapes_secrets_and_bad_arguments(
    folder, name, arguments, code
):
    with pytest.raises(fs_server.Refused) as refused:
        fs_server.answer(os.path.realpath(folder), name, arguments)
    assert str(refused.value) == code


def test_hidden_names_are_refused_in_any_letter_case(folder):
    root = os.path.realpath(folder)
    (folder / ".ENV").write_text("TOPSECRET\n")
    (folder / "ID_ECDSA").write_text("TOPSECRET\n")
    (folder / ".ssh").mkdir()
    (folder / ".ssh" / "config").write_text("TOPSECRET\n")
    for path in (".ENV", "ID_ECDSA", ".ssh/config", "Server.KEY"):
        with pytest.raises(fs_server.Refused):
            fs_server.answer(root, "read_text", {"path": path})
    listing = fs_server.answer(root, "list_dir", {})
    assert ".ENV" not in listing and "ID_ECDSA" not in listing and ".ssh" not in listing
    assert "TOPSECRET" not in fs_server.answer(root, "find_text", {"term": "TOPSECRET"})


def test_non_utf8_names_are_listed_and_framed_without_crashing(folder):
    root = os.path.realpath(folder)
    (Path(os.fsdecode(bytes(folder) + b"/r\xffport.txt"))).write_text("needle\n")
    for name, arguments in (("list_dir", {}), ("find_text", {"term": "needle"})):
        text = fs_server.answer(root, name, arguments)
        line = fs_server.frame(1, {"content": fs_server.text_parts(text)})
        assert "r\ufffdport.txt" in json.loads(line)["result"]["content"][0]["text"]


def test_find_text_says_when_it_stopped_at_the_scan_limit(folder, monkeypatch):
    monkeypatch.setattr(fs_server, "MAX_SCANNED", 1)
    found = fs_server.answer(os.path.realpath(folder), "find_text", {"term": "doanh"})
    assert "...[scan limit 1 files] stopped in" in found


@pytest.mark.parametrize("server", [git_server, fs_server])
def test_an_unexpected_error_answers_one_error_frame(server, monkeypatch, capsys):
    def explode(*_):
        raise RuntimeError("boom")

    monkeypatch.setattr(server, "answer", explode)
    meta = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    request = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"_meta": meta, "name": "x"},
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(request) + "\n"))
    server.serve("/nonexistent")
    reply = json.loads(capsys.readouterr().out)
    assert reply["id"] == 7 and reply["result"]["isError"] is True
    assert reply["result"]["content"] == [{"type": "text", "text": "server_error"}]


@pytest.mark.parametrize(
    "name",
    [
        ".awſ",
        ".ſſh",
        ".git-credentialſ",
        "ＩＤ_ＲＳＡ",
        "prod.env",
        ".envrc",
        "key.ppk",
        "store.jks",
        "credentials.json",
        ".bash_history",
    ],
)
def test_names_a_folding_filesystem_or_common_tools_treat_as_secret_are_hidden(name):
    assert fs_server.hidden(name)


def test_line_numbers_count_newlines_only(folder):
    (folder / "ff.txt").write_bytes("a\x0cb\x1cc\u2028d\r\ne\n".encode())
    read = fs_server.answer(os.path.realpath(folder), "read_text", {"path": "ff.txt"})
    assert read.endswith("[lines 1-2 of 2]") and read.startswith("1: a")
    assert "\n2: e\n" in read


def test_find_text_stops_at_the_cpu_ceiling(folder, monkeypatch):
    monkeypatch.setattr(fs_server, "CPU_CEILING", -1.0)
    root = os.path.realpath(folder)
    found = fs_server.answer(root, "find_text", {"term": "doanh"})
    assert found.startswith("...[search time limit] stopped in .")


def serve_lines(server, monkeypatch, capsys, requests):
    meta = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    lines = [
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": index,
                "method": method,
                "params": {"_meta": meta, **params},
            }
        )
        for index, (method, params) in enumerate(requests, start=1)
    ]
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(lines) + "\n"))
    server.serve("/nonexistent")
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


@pytest.mark.parametrize("server", [git_server, fs_server])
def test_each_call_runs_in_a_fresh_child_process(server, monkeypatch, capsys):
    """CPU never adds up across calls, so the server never retires mid-turn."""
    monkeypatch.setattr(server, "answer", lambda *_: str(os.getpid()))
    call = ("tools/call", {"name": "x", "arguments": {}})
    replies = serve_lines(server, monkeypatch, capsys, [call, ("tools/list", {}), call])
    assert len(replies) == 3
    pids = [reply["result"]["content"][0]["text"] for reply in (replies[0], replies[2])]
    assert len(set(pids)) == 2 and str(os.getpid()) not in pids


@pytest.mark.parametrize("server", [git_server, fs_server])
def test_the_parent_leaves_after_a_reply_once_its_own_cpu_is_spent(
    server, monkeypatch, capsys
):
    monkeypatch.setattr(server, "CPU_CEILING", -1.0)
    replies = serve_lines(
        server, monkeypatch, capsys, [("tools/list", {}), ("tools/list", {})]
    )
    assert len(replies) == 1 and "tools" in replies[0]["result"]


@pytest.mark.parametrize("server", [git_server, fs_server])
def test_a_call_whose_child_dies_answers_server_error(server, monkeypatch, capsys):
    calls = []

    def dying(*_):
        calls.append(1)
        os.kill(os.getpid(), signal.SIGKILL)

    monkeypatch.setattr(server, "answer", dying)
    call = ("tools/call", {"name": "x", "arguments": {}})
    replies = serve_lines(server, monkeypatch, capsys, [call, ("tools/list", {})])
    assert replies[0]["result"]["isError"] is True
    assert replies[0]["result"]["content"][0]["text"] == "server_error"
    assert "tools" in replies[1]["result"] and calls == []


def test_only_names_the_folder_itself_lists_are_accepted(folder):
    root = os.path.realpath(folder)
    later = fs_server.time.monotonic() + 5
    assert fs_server.on_disk(root, "report.md", later)
    assert not fs_server.on_disk(root, "REPORT.md", later)
    # A folding filesystem would open these; here they simply are not listed.
    for alias in ("ENV~1", "report.md.", "sub./plan.txt"):
        with pytest.raises(fs_server.Refused) as refused:
            fs_server.answer(root, "read_text", {"path": alias})
        assert str(refused.value) == "path_refused"


def test_hidden_names_never_count_toward_the_entry_limit(folder, monkeypatch):
    monkeypatch.setattr(fs_server, "MAX_VISITED", 40)
    crowd = folder / "crowd"
    crowd.mkdir()
    for index in range(100):
        (crowd / f"x{index:03d}.pem").write_text("doanh\n")
    root = os.path.realpath(folder)
    found = fs_server.answer(root, "find_text", {"term": "doanh", "path": "crowd"})
    assert found == "no_match"
    assert fs_server.answer(root, "list_dir", {"path": "crowd"}) == "empty_folder"
    # The totals of a capped listing are the same with or without hidden names.
    plain, mixed = folder / "plain", folder / "mixed"
    for target, secrets in ((plain, ()), (mixed, (".env", "id_rsa", "x.pem"))):
        target.mkdir()
        for index in range(45):
            (target / f"f{index:02d}.txt").write_text("")
        for name in secrets:
            (target / name).write_text("SECRET\n")
    listings = [
        fs_server.answer(root, "list_dir", {"path": name}).splitlines()
        for name in ("plain", "mixed")
    ]
    assert [len(rows) for rows in listings] == [41, 41]
    assert {rows[-1] for rows in listings} == {"...[entry limit] (listing incomplete)"}


def test_the_time_budget_is_checked_while_skipping_hidden_names(folder, monkeypatch):
    spent = fs_server.Budget
    # The scan's own budget is already over; resolving the path still has time.
    monkeypatch.setattr(fs_server, "Budget", lambda seconds: spent(-1.0))
    crowd = folder / "crowd"
    crowd.mkdir()
    for index in range(10):
        (crowd / f"x{index}.key").write_text("doanh\n")
    root = os.path.realpath(folder)
    found = fs_server.answer(root, "find_text", {"term": "doanh", "path": "crowd"})
    assert found.startswith("...[search time limit] stopped in crowd")


def test_list_dir_pages_through_every_name_in_order(folder):
    big = folder / "big"
    big.mkdir()
    for index in range(300):
        (big / f"f{index:03d}.txt").write_text("x")
    root, seen, offset = os.path.realpath(folder), [], 0
    while True:
        page = fs_server.answer(root, "list_dir", {"path": "big", "offset": offset})
        rows = page.splitlines()
        names = [row.split("\t")[0] for row in rows if not row.startswith("...[")]
        seen += names
        if not rows[-1].startswith("...[300 entries"):
            break
        offset = int(rows[-1].rsplit("next offset=", 1)[1].rstrip("]"))
    assert seen == [f"f{index:03d}.txt" for index in range(300)]


def test_large_text_files_are_read_and_searched_in_their_first_mebibyte(folder):
    (folder / "big.log").write_text("needle at the top\n" + "line\n" * 300000)
    root = os.path.realpath(folder)
    read = fs_server.answer(root, "read_text", {"path": "big.log", "max_lines": 1})
    assert read.startswith("1: needle at the top\n[lines 1-1 of >")
    assert "only the first 1 MiB is read" in read
    assert "big.log:1: needle at the top" in fs_server.answer(
        root, "find_text", {"term": "needle"}
    )


def test_files_deep_in_a_big_folder_are_readable(folder, monkeypatch):
    monkeypatch.setattr(fs_server, "MAX_VISITED", 10)
    big = folder / "big"
    big.mkdir()
    for index in range(50):
        (big / f"f{index:02d}.txt").write_text(f"row {index}\n")
    root = os.path.realpath(folder)
    for index in range(50):
        text = fs_server.answer(root, "read_text", {"path": f"big/f{index:02d}.txt"})
        assert text.startswith(f"1: row {index}")
    monkeypatch.setattr(fs_server, "MAX_NAME_SCAN", 5)
    with pytest.raises(fs_server.Refused) as refused:
        for index in range(50):
            fs_server.answer(root, "read_text", {"path": f"big/f{index:02d}.txt"})
    assert str(refused.value) == "folder_too_large"


def test_names_that_could_forge_rows_are_never_shown_or_read(folder):
    (folder / "a.txt\t1\nFAKE.md\t999").write_text("needle\n")
    (folder / "b.txt:1: needle FAKE\nother").write_text("needle\n")
    root = os.path.realpath(folder)
    listing = fs_server.answer(root, "list_dir", {})
    found = fs_server.answer(root, "find_text", {"term": "needle"})
    assert "FAKE" not in listing and "FAKE" not in found
    with pytest.raises(fs_server.Refused):
        fs_server.answer(root, "read_text", {"path": "a.txt\t1\nFAKE.md\t999"})


def test_symlinks_inside_the_root_are_listed_but_not_ones_to_hidden_files(folder):
    (folder / "readme.md").symlink_to(folder / "report.md")
    (folder / "manual").symlink_to(folder / "sub")
    (folder / "innocent.txt").symlink_to(folder / ".env")
    listing = fs_server.answer(os.path.realpath(folder), "list_dir", {})
    assert "readme.md@" in listing and "manual/@" in listing
    assert "innocent" not in listing and "escape" not in listing


def test_find_text_goes_breadth_first_and_skips_tool_caches(folder, monkeypatch):
    (folder / ".ruff_cache").mkdir()
    (folder / ".ruff_cache" / "c.txt").write_text("doanh cache\n")
    # Last in name order: a depth-first walk would reach it before sub/.
    deep = folder / "z" / "y" / "x"
    deep.mkdir(parents=True)
    (deep / "deep.txt").write_text("doanh deep\n")
    found = fs_server.answer(os.path.realpath(folder), "find_text", {"term": "doanh"})
    assert "cache" not in found
    lines = found.splitlines()
    assert lines.index("sub/plan.txt:1: kế hoạch doanh thu năm sau") < lines.index(
        "z/y/x/deep.txt:1: doanh deep"
    )


def test_the_time_budget_is_checked_on_every_visit():
    budget = fs_server.Budget(-1.0)
    budget.visited = 100
    assert budget.spent() == "...[search time limit]"


def test_a_large_file_without_newlines_is_still_read_and_searched(folder):
    (folder / "data.min.json").write_text('{"item": "ư"}, ' * 200000)
    root = os.path.realpath(folder)
    read = fs_server.answer(root, "read_text", {"path": "data.min.json"})
    assert read.startswith('1: {"item": "ư"}') and "...[line cut]" in read
    assert "[lines 1-1 of >1 (only the first 1 MiB is read)]" in read
    found = fs_server.answer(root, "find_text", {"term": '"item"'})
    assert found.startswith("data.min.json:1:")


def test_pages_of_wide_names_keep_their_footer(folder):
    wide = folder / "jp"
    wide.mkdir()
    for index in range(300):
        (wide / f"{index:03d}_売上報告書第四四半期の資料.txt").write_text("x")
    root, seen, offset = os.path.realpath(folder), 0, 0
    while True:
        page = fs_server.answer(root, "list_dir", {"path": "jp", "offset": offset})
        sent = fs_server.frame(1, {"content": fs_server.text_parts(page)})
        text = "".join(part["text"] for part in json.loads(sent)["result"]["content"])
        assert "...[truncated]" not in text
        rows = text.splitlines()
        seen += sum(1 for row in rows if not row.startswith("...["))
        if not rows[-1].startswith("...[300 entries"):
            break
        offset = int(rows[-1].rsplit("next offset=", 1)[1].rstrip("]"))
    assert seen == 300
    past = fs_server.answer(root, "list_dir", {"path": "jp", "offset": 999})
    assert past == "...[300 entries; offset 999 is past the end]"


def test_read_text_keeps_its_footer_for_long_lines(folder):
    (folder / "wide.txt").write_text(("ư" * 500 + "\n") * 300)
    read = fs_server.answer(os.path.realpath(folder), "read_text", {"path": "wide.txt"})
    sent = fs_server.frame(1, {"content": fs_server.text_parts(read)})
    text = "".join(part["text"] for part in json.loads(sent)["result"]["content"])
    assert "...[truncated]" not in text
    assert text.splitlines()[-1].startswith("[lines 1-") and text.endswith(" of 300]")


def test_symlinks_beyond_a_page_cap_are_reached_on_later_pages(folder):
    links = folder / "links"
    links.mkdir()
    for index in range(40):
        (links / f"l{index:02d}").symlink_to(folder / "report.md")
    root, seen, offset = os.path.realpath(folder), [], 0
    while True:
        page = fs_server.answer(root, "list_dir", {"path": "links", "offset": offset})
        rows = page.splitlines()
        assert sum(row.endswith("@") for row in rows) <= fs_server.MAX_LINKS
        seen += [row for row in rows if row.endswith("@")]
        if not rows[-1].startswith("...[40 entries"):
            break
        offset = int(rows[-1].rsplit("next offset=", 1)[1].rstrip("]"))
    assert seen == [f"l{index:02d}@" for index in range(40)]


def test_nested_symlink_farms_are_refused_quickly(folder):
    farm = folder / "farm"
    (farm / "d").mkdir(parents=True)
    (farm / "notes.txt").write_text("x\n")
    # A chain longer than the kernel-style hop limit.
    for index in range(60):
        (farm / f"h{index:02d}").symlink_to(f"h{index + 1:02d}")
    (farm / "h60").symlink_to("notes.txt")
    # Links whose targets are ~1600 d/.. steps each, and one link through several.
    detour = "/".join(["d", ".."] * 790) + "/notes.txt"
    for index in range(4):
        (farm / f"c{index}").symlink_to(detour)
    (farm / "b").symlink_to("c0/../c1/../c2/../c3")
    root = os.path.realpath(folder)
    started = fs_server.time.monotonic()
    assert (
        fs_server.answer(root, "read_text", {"path": "farm/c0"})
        == "1: x\n[lines 1-1 of 1]"
    )
    for path in ("farm/h00", "farm/b"):
        with pytest.raises(fs_server.Refused):
            fs_server.answer(root, "read_text", {"path": path})
    listing, offset = "", 0
    while True:
        page = fs_server.answer(root, "list_dir", {"path": "farm", "offset": offset})
        listing += page + "\n"
        last = page.splitlines()[-1]
        if "next offset=" not in last:
            break
        offset = int(last.rsplit("next offset=", 1)[1].rstrip("]"))
    rows = listing.splitlines()
    assert "c0@" in rows and "h60@" in rows and "notes.txt\t2" in rows
    assert "h00@" not in rows and "b@" not in rows
    assert fs_server.time.monotonic() - started < 2


def test_symlinks_with_absolute_targets_inside_the_root_resolve(folder):
    (folder / "abs.md").symlink_to(os.path.realpath(folder / "report.md"))
    root = os.path.realpath(folder)
    read = fs_server.answer(root, "read_text", {"path": "abs.md", "max_lines": 1})
    assert read.startswith("1: Doanh thu")


def test_classic_mac_line_endings_count_as_lines(folder):
    (folder / "mac.csv").write_text(
        "".join(f"row{i},name{i},value{i}\r" for i in range(3000))
    )
    (folder / "long.txt").write_text("x" * 5000 + "row2500 needle\n")
    root = os.path.realpath(folder)
    read = fs_server.answer(
        root, "read_text", {"path": "mac.csv", "start_line": 2, "max_lines": 1}
    )
    assert read == "2: row1,name1,value1\n[lines 2-2 of 3000]"
    found = fs_server.answer(root, "find_text", {"term": "row2500"})
    assert "mac.csv:2501: row2500,name2500,value2500" in found
    assert "long.txt:1: ...xxx" in found and "row2500 needle" in found


@pytest.mark.parametrize("name", ["chat_history", "order_history.csv", "price_history"])
def test_ordinary_history_named_data_stays_visible(name):
    assert not fs_server.hidden(name) and not git_server.hidden(name)
    assert fs_server.hidden(".bash_history") and fs_server.hidden(".sqlite_history")


@pytest.mark.parametrize("mark", ["\x85", "\u2028", "\u2029", "\u202e", "\x9b"])
def test_unicode_separators_and_bidi_controls_cannot_forge_rows(folder, mark):
    (folder / f"a{mark}FAKE.txt").write_text("needle\n")
    (folder / "body.txt").write_text(f"needle{mark}FORGED\n")
    root = os.path.realpath(folder)
    assert "FAKE" not in fs_server.answer(root, "list_dir", {})
    found = fs_server.answer(root, "find_text", {"term": "needle"})
    assert "FAKE" not in found
    sent = fs_server.frame(1, {"content": fs_server.text_parts(found)})
    assert mark not in json.loads(sent)["result"]["content"][0]["text"]


@pytest.mark.parametrize(
    "name",
    [
        ".credentials.json",
        "auth.json",
        ".my.cnf",
        ".mysql_history",
        ".terraformrc",
        ".yarnrc.yml",
        ".codex",
    ],
)
def test_more_credential_files_are_hidden(name):
    assert fs_server.hidden(name) and git_server.hidden(name)


def test_refusals_never_tell_whether_a_hidden_name_exists(folder):
    (folder / ".ssh").mkdir()
    (folder / ".ssh" / "id_ed25519").write_text("KEY\n")
    root = os.path.realpath(folder)
    answers = set()
    for path in (
        ".ssh/id_ed25519/../..",
        ".ssh/missing/../..",
        ".ssh/id_ed25519/x/../../..",
        ".env/..",
        ".nothing/..",
    ):
        with pytest.raises(fs_server.Refused) as refused:
            fs_server.answer(root, "list_dir", {"path": path})
        answers.add(str(refused.value))
    assert answers == {"path_refused"}


def test_a_file_cannot_be_walked_through_like_a_folder(folder):
    root = os.path.realpath(folder)
    for path in ("report.md/..", "report.md/x", "sub/plan.txt/../plan.txt"):
        with pytest.raises(fs_server.Refused):
            fs_server.answer(root, "read_text", {"path": path})


def test_every_name_check_starts_inside_the_call_deadline(folder):
    root = os.path.realpath(folder)
    past = fs_server.time.monotonic() - 1
    with pytest.raises(fs_server.Refused) as refused:
        fs_server.on_disk(root, "report.md", past)
    assert str(refused.value) == "path_timeout"
    with pytest.raises(fs_server.Refused) as refused:
        fs_server.inside(root, "report.md", past)
    assert str(refused.value) == "path_timeout"


def test_a_name_scan_stops_when_the_deadline_passes_mid_folder(folder, monkeypatch):
    many = folder / "many"
    many.mkdir()
    for index in range(600):
        (many / f"n{index:04d}").write_text("")
    calls = []

    def over(deadline):
        calls.append(deadline)
        return len(calls) > 1

    monkeypatch.setattr(fs_server, "over", over)
    with pytest.raises(fs_server.Refused) as refused:
        fs_server.on_disk(str(many), "missing", 0)
    assert str(refused.value) == "path_timeout" and len(calls) == 2


def test_surrogate_spellings_of_hidden_names_are_refused(folder):
    (folder / ".\u017fsh").mkdir()
    (folder / ".\u017fsh" / "config").write_text("Host prod\n")
    (folder / "\uff49\uff44_rsa").write_text("KEY\n")
    (folder / "x\u202ey.txt").write_text("x\n")
    root = os.path.realpath(folder)
    for path in (
        ".\udcc5\udcbfsh",
        ".\udcc5\udcbfsh/config",
        "\udcef\udcbd\udc89\udcef\udcbd\udc84_rsa",
        "x\udce2\udc80\udcaey.txt",
        "\ud800",
        "report\udcff.md",
    ):
        for tool in ("list_dir", "read_text"):
            with pytest.raises(fs_server.Refused) as refused:
                fs_server.answer(root, tool, {"path": path})
            assert str(refused.value) == "path_refused", (tool, path)
    with pytest.raises(fs_server.Refused):
        fs_server.answer(root, "find_text", {"term": "Host", "path": ".\udcc5\udcbfsh"})


def test_non_utf8_names_are_still_reached_by_their_escaped_spelling(folder):
    root = os.path.realpath(folder)
    with open(os.path.join(os.fsencode(root), b"caf\xe9.txt"), "wb") as handle:
        handle.write(b"latin\n")
    read = fs_server.answer(root, "read_text", {"path": "caf\udce9.txt"})
    assert read.startswith("1: latin")


def test_links_never_climb_above_the_root_even_to_come_back(folder):
    root = os.path.realpath(folder)
    name = os.path.basename(root)
    (folder / "inner").mkdir()
    (folder / "inner" / "q.txt").write_text("q\n")
    (folder / "reenter").symlink_to(f"../{name}/inner")
    (folder / "around").symlink_to(
        f"../../{os.path.basename(os.path.dirname(root))}/{name}/inner"
    )
    (folder / "up").symlink_to("..")
    for path in (
        "reenter/q.txt",
        "around/q.txt",
        "up",
        f"../{name}/inner/q.txt",
        "inner/../../x",
    ):
        with pytest.raises(fs_server.Refused):
            fs_server.answer(root, "read_text", {"path": path})
    listing = fs_server.answer(root, "list_dir", {"path": "."}).splitlines()
    assert "inner/" in listing
    assert not any(row.startswith(("reenter", "around", "up")) for row in listing)


def test_a_time_stopped_listing_is_never_paged(folder, monkeypatch):
    many = folder / "many"
    many.mkdir()
    for index in range(30):
        (many / f"n{index:02d}").write_text("")

    class Hurried(fs_server.Budget):
        def late(self):
            return fs_server.TIME_LIMIT if self.visited >= 10 else None

    monkeypatch.setattr(fs_server, "Budget", Hurried)
    root = os.path.realpath(folder)
    rows = fs_server.answer(root, "list_dir", {"path": "many"}).splitlines()
    assert rows[-1] == "...[search time limit] (partial listing; not paged)"
    assert not any("next offset" in row for row in rows) and len(rows) == 10
    with pytest.raises(fs_server.Refused) as refused:
        fs_server.answer(root, "list_dir", {"path": "many", "offset": 10})
    assert str(refused.value) == "listing_timeout"


def test_nfc_paths_open_names_stored_in_another_normal_form(folder):
    import unicodedata

    stored = unicodedata.normalize("NFD", "Hợp đồng thuê nhà.txt")
    (folder / stored).write_text("hợp đồng\n")
    nfd_dir = unicodedata.normalize("NFD", "Ảnh kỷ niệm")
    (folder / nfd_dir).mkdir()
    (folder / nfd_dir / "a.txt").write_text("a\n")
    root = os.path.realpath(folder)
    typed = unicodedata.normalize("NFC", "Hợp đồng thuê nhà.txt")
    assert fs_server.answer(root, "read_text", {"path": typed}).startswith(
        "1: hợp đồng"
    )
    listing = fs_server.answer(
        root, "list_dir", {"path": unicodedata.normalize("NFC", nfd_dir)}
    )
    assert listing.splitlines()[0] == "a.txt\t2"
    # Two spellings of one name: only the exact one is chosen, never a guess.
    (folder / typed).write_text("nfc\n")
    assert fs_server.answer(root, "read_text", {"path": typed}).startswith("1: nfc")
    assert fs_server.answer(root, "read_text", {"path": stored}).startswith(
        "1: hợp đồng"
    )
    # Two other spellings and no exact one: ambiguous, refused rather than guessed.
    (folder / "l\u0065\u0323\u0302.txt").write_text("one\n")
    (folder / "l\u0065\u0302\u0323.txt").write_text("two\n")
    with pytest.raises(fs_server.Refused):
        fs_server.answer(root, "read_text", {"path": "l\u1ec7.txt"})


def test_names_that_are_not_utf8_are_marked_unopenable(folder):
    root = os.path.realpath(folder)
    with open(os.path.join(os.fsencode(root), b"caf\xe9.txt"), "wb") as handle:
        handle.write(b"latin\n")
    os.mkdir(os.path.join(os.fsencode(root), b"d\xe9p\xf4t"))
    rows = fs_server.answer(root, "list_dir", {"path": "."}).splitlines()
    assert "caf\udce9.txt\t(name is not UTF-8; cannot be opened)" in rows
    assert "d\udce9p\udcf4t\t(name is not UTF-8; cannot be opened)" in rows


def test_a_symlink_checked_too_late_starts_the_next_page(folder, monkeypatch):
    links = folder / "late"
    links.mkdir()
    (links / "a.txt").write_text("a\n")
    for index in range(3):
        (links / f"l{index}").symlink_to("a.txt")
    real_inside = fs_server.inside

    def slow_inside(root, value, deadline=None):
        if value.endswith("l1"):
            raise fs_server.Refused("path_timeout")
        return real_inside(root, value, deadline)

    monkeypatch.setattr(fs_server, "inside", slow_inside)
    root = os.path.realpath(folder)
    page = fs_server.answer(root, "list_dir", {"path": "late"})
    assert page.splitlines() == [
        "a.txt\t2",
        "l0@",
        "...[4 entries; shown 0-1; next offset=2]",
    ]
    page = fs_server.answer(root, "list_dir", {"path": "late", "offset": 2})
    assert page.splitlines() == [
        "l2@",
        "...[1 symlink not checked in time; not shown]",
    ]


def test_absolute_link_targets_resolve_as_the_kernel_does(folder):
    root = os.path.realpath(folder)
    (folder / "deep").mkdir()
    (folder / "x.txt").write_text("top\n")
    (folder / "deep" / "x.txt").write_text("deep\n")
    (folder / "inner").mkdir()
    (folder / "link").symlink_to("deep/inner_missing_parent")
    (folder / "deep" / "inner_missing_parent").mkdir()
    (folder / "via").symlink_to(f"{root}/link/../x.txt")
    (folder / "double").symlink_to(f"/{root}/x.txt")
    (folder / "dotted").symlink_to(f"{root}/./x.txt")
    for path, first in (("via", "deep"), ("double", "top"), ("dotted", "top")):
        read = fs_server.answer(root, "read_text", {"path": path, "max_lines": 1})
        assert read.startswith(f"1: {first}"), path
        assert read.startswith(f"1: {first}") == (
            pathlib.Path(folder / path).read_text().startswith(first)
        )


def test_find_text_stops_at_its_time_budget(folder, monkeypatch):
    monkeypatch.setattr(fs_server, "SEARCH_SECONDS", -1.0)
    found = fs_server.answer(os.path.realpath(folder), "find_text", {"term": "doanh"})
    assert found.startswith("...[search time limit] stopped in .")


# --- config script and the real sandbox ------------------------------------------------------


def test_every_path_argument_is_described_as_relative_to_the_approved_root(
    repository, folder
):
    """The model only sees descriptions: an absolute path is refused with a bare
    peer_error, so the description must say what a path is before the first call."""
    document = mcp_config.build_document(str(repository), str(folder))
    described = 0
    for server in document["servers"]:
        for binding in server["bindings"]:
            text = binding["description"]
            assert len(text.encode("utf-8")) <= MAX_DESCRIPTION_BYTES
            if "path" in binding["schema"]["properties"]:
                described += 1
                assert "relative to" in text, binding["name"]
                assert "absolute paths and ~ are refused" in text, binding["name"]
    assert described == 5
    list_dir = [
        binding["description"]
        for server in document["servers"]
        for binding in server["bindings"]
        if binding["name"] == "mcp.filesystem.list_dir"
    ]
    assert 'Start with "." when the folder is unknown.' in list_dir[0]


def test_the_config_script_pins_hashes_and_schemas_verbatim(
    repository, folder, tmp_path
):
    out = mcp_config.write_private(
        tmp_path / "cfg" / "mcp.json",
        mcp_config.build_document(str(repository), str(folder)),
    )
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    document = json.loads(out.read_text())
    published = {
        "git": {tool["name"]: tool["inputSchema"] for tool in git_server.TOOLS},
        "filesystem": {tool["name"]: tool["inputSchema"] for tool in fs_server.TOOLS},
    }
    for row in document["servers"]:
        for binding in row["bindings"]:
            assert binding["effect"] == "R"
            assert (
                binding["schema"] == published[row["identifier"]][binding["operation"]]
            )
    specs = load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(out)})
    assert [spec.identifier for spec in specs] == ["git", "filesystem"]
    with pytest.raises(SystemExit):
        mcp_config.build_document(str(folder / "sub"), None)


@pytest.mark.asyncio
async def test_both_servers_answer_through_the_sandboxed_registry(
    repository, folder, tmp_path
):
    out = mcp_config.write_private(
        tmp_path / "mcp.json", mcp_config.build_document(str(repository), str(folder))
    )
    owner = uuid4()
    registry = build_registry(
        owner, load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(out)})
    )
    try:
        names = registry.signaled("xem lịch sử git của repo", 3)
        assert names == ("mcp.git.status", "mcp.git.log", "mcp.git.show")
        await registry.begin_turn(owner, names)
        log = await registry.execute(owner, "mcp.git.log", {"limit": 1})
        assert log.text.endswith("Test: extend notes\n")
        status = await registry.execute(owner, "mcp.git.status", {})
        assert " M notes.txt" in status.text
        names = registry.signaled("tìm trong thư mục báo cáo", 3)
        assert registry.signaled("tóm tắt tệp PDF tôi vừa tải lên", 3) == ()
        assert registry.signaled("đọc file hợp đồng tôi đã gửi", 3) == ()
        assert registry.signaled("Đọc file notes.txt trên máy giúp tôi", 3) == (
            "mcp.filesystem.list_dir",
            "mcp.filesystem.read_text",
            "mcp.filesystem.find_text",
        )
        # find_text's own keyword ranks it first.
        assert names == (
            "mcp.filesystem.find_text",
            "mcp.filesystem.list_dir",
            "mcp.filesystem.read_text",
        )
        await registry.begin_turn(owner, names)
        found = await registry.execute(
            owner, "mcp.filesystem.find_text", {"term": "doanh thu"}
        )
        assert "sub/plan.txt:1:" in found.text
        for path in (".env", "../outside.txt", "escape.txt"):
            with pytest.raises(McpError) as refused:
                await registry.execute(
                    owner, "mcp.filesystem.read_text", {"path": path}
                )
            assert refused.value.code == "peer_error"
    finally:
        await registry.close()
