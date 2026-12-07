"""Verify `aevra stack status|switch|stop` run the host guard directly with exact argv and exit codes."""

import json
import sys

import pytest

from apps.cli import main as cli
from apps.cli import stack

FAKE = """\
import json, os, signal, sys
from pathlib import Path

state = Path(os.environ["FAKE_STACK_DIR"])
with open(state / "calls.jsonl", "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if args[:2] == ["status", "--json"] and (state / "status.json").exists():
    sys.stdout.write((state / "status.json").read_text() + "\\n")
    sys.stdout.flush()
codes = json.loads((state / "codes.json").read_text()) if (state / "codes.json").exists() else {}
code = codes.get(" ".join(args), codes.get(args[0], 0))
if code == "sigterm":
    os.kill(os.getpid(), signal.SIGTERM)
sys.exit(code)
"""


@pytest.fixture
def fake_stack(tmp_path, monkeypatch):
    """Install a fake aevra-stack that records argv and answers from files in a temp dir."""
    state = tmp_path / "fake"
    state.mkdir()
    tool = tmp_path / "aevra-stack"
    tool.write_text(f"#!{sys.executable}\n" + FAKE)
    tool.chmod(0o700)
    monkeypatch.setenv(stack.STACK_BIN_ENV, str(tool))
    monkeypatch.setenv("FAKE_STACK_DIR", str(state))

    class Fake:
        """Read the recorded calls and set the answers."""

        def calls(self):
            """Every argv the CLI passed, in order."""
            path = state / "calls.jsonl"
            if not path.exists():
                return []
            return [json.loads(line) for line in path.read_text().splitlines()]

        def codes(self, **mapping):
            """Exit code per full command ("down core") or per subcommand."""
            (state / "codes.json").write_text(
                json.dumps(
                    {key.replace("_", " "): value for key, value in mapping.items()}
                )
            )

        def status(self, value):
            """What `status --json` prints."""
            text = value if isinstance(value, str) else json.dumps(value)
            (state / "status.json").write_text(text)

    return Fake()


def run(tmp_path, *argv):
    """Run the CLI without any token file: stack commands never talk to the app."""
    return cli.main(["--token-file", str(tmp_path / "absent-token"), *argv])


def report(core=None, unrestricted=None):
    """A `status --json` report with the given per-stack entries."""
    empty = {"containers": [], "app_unit": "inactive"}
    return {
        "active": "none",
        "stacks": {"core": core or empty, "unrestricted": unrestricted or empty},
        "host": {},
    }


def test_status_runs_the_guard_and_passes_its_exit_code(tmp_path, fake_stack):
    """`aevra stack status` is `aevra-stack status`; its exit code is the CLI's."""
    assert run(tmp_path, "stack", "status") == 0
    fake_stack.codes(status=3)
    assert run(tmp_path, "stack", "status") == 3
    assert fake_stack.calls() == [["status"], ["status"]]


def test_status_json_from_either_flag(tmp_path, fake_stack, capfd):
    """`stack status --json` and `--json stack status` both ask the guard for JSON on stdout."""
    fake_stack.status(report())
    assert run(tmp_path, "stack", "status", "--json") == 0
    assert run(tmp_path, "--json", "stack", "status") == 0
    assert fake_stack.calls() == [["status", "--json"], ["status", "--json"]]
    out = capfd.readouterr().out
    assert [json.loads(line)["active"] for line in out.splitlines()] == ["none", "none"]


@pytest.mark.parametrize(
    "argv, expected",
    [
        (["core"], ["switch", "core", "--features"]),
        (["unrestricted"], ["switch", "unrestricted", "--features"]),
        (
            ["unrestricted", "--no-voice"],
            ["switch", "unrestricted", "--features", "--no-voice"],
        ),
    ],
)
def test_switch_passes_profile_and_flags(tmp_path, fake_stack, argv, expected):
    """`aevra stack switch` runs the guard's single-lock switch with the same features as the web."""
    assert run(tmp_path, "stack", "switch", *argv) == 0
    assert fake_stack.calls() == [expected]


@pytest.mark.parametrize("exit_code", [2, 3, 4, 130])
def test_switch_exit_codes_pass_through(tmp_path, fake_stack, exit_code):
    """Refused (3), failed (4), usage (2) and interrupted (130) reach the caller unchanged."""
    fake_stack.codes(switch=exit_code)
    assert run(tmp_path, "stack", "switch", "unrestricted") == exit_code


def test_a_guard_killed_by_a_signal_exits_128_plus_signal(tmp_path, fake_stack):
    """A guard killed by SIGTERM is reported as 143, never as success."""
    fake_stack.codes(switch="sigterm")
    assert run(tmp_path, "stack", "switch", "core") == 143


def test_switch_refuses_unknown_profiles(tmp_path, fake_stack):
    """Only core and unrestricted are accepted; the guard is never called."""
    with pytest.raises(SystemExit) as error:
        run(tmp_path, "stack", "switch", "other")
    assert error.value.code == 2
    assert fake_stack.calls() == []


def test_stop_downs_only_stacks_that_have_something_left(tmp_path, fake_stack):
    """`stop` runs `down` for a stack with a container in any state or a unit."""
    fake_stack.status(
        report(core={"containers": [{"name": "aevra-llama", "state": "exited"}]})
    )
    assert run(tmp_path, "stack", "stop") == 0
    assert fake_stack.calls() == [["status", "--json"], ["down", "core"]]


def test_stop_downs_both_stacks_and_reports_the_first_failure(tmp_path, fake_stack):
    """Both stacks are brought down even when the first down fails; its code is returned."""
    fake_stack.status(
        report(
            core={"containers": [], "app_unit": "failed"},
            unrestricted={
                "containers": [{"name": "aevra-llama"}],
                "app_unit": "active",
            },
        )
    )
    fake_stack.codes(down_core=4)
    assert run(tmp_path, "stack", "stop") == 4
    assert fake_stack.calls() == [
        ["status", "--json"],
        ["down", "core"],
        ["down", "unrestricted"],
    ]


def test_stop_with_nothing_running_changes_nothing(tmp_path, fake_stack, capfd):
    """Nothing to stop: exit 0 and no down."""
    fake_stack.status(report())
    assert run(tmp_path, "stack", "stop") == 0
    assert fake_stack.calls() == [["status", "--json"]]
    assert "Không có stack Aevra nào đang chạy." in capfd.readouterr().out


def test_stop_never_downs_on_a_failed_or_invalid_status(tmp_path, fake_stack, capfd):
    """A failing status passes its code through; unreadable JSON is a failure (4)."""
    fake_stack.codes(status=3)
    assert run(tmp_path, "stack", "stop") == 3
    fake_stack.codes()
    fake_stack.status("not json")
    assert run(tmp_path, "stack", "stop") == 4
    fake_stack.status({"stacks": []})
    assert run(tmp_path, "stack", "stop") == 4
    assert all(call[0] == "status" for call in fake_stack.calls())
    assert "stack_status_invalid" in capfd.readouterr().err


def test_a_missing_guard_is_refused(tmp_path, monkeypatch, capfd):
    """Without an executable aevra-stack the command refuses with exit 3."""
    monkeypatch.setenv(stack.STACK_BIN_ENV, str(tmp_path / "missing"))
    assert run(tmp_path, "stack", "status") == 3
    plain = tmp_path / "plain"
    plain.write_text("")
    plain.chmod(0o600)
    monkeypatch.setenv(stack.STACK_BIN_ENV, str(plain))
    assert run(tmp_path, "stack", "switch", "core") == 3
    assert "stack_tool_missing" in capfd.readouterr().err


def test_the_default_guard_is_this_checkouts_wrapper(monkeypatch):
    """Without an override the CLI uses stacks/bin/aevra-stack of the repository."""
    monkeypatch.delenv(stack.STACK_BIN_ENV, raising=False)
    tool = stack.stack_tool()
    assert tool.parts[-3:] == ("stacks", "bin", "aevra-stack")
    assert tool.is_file()
