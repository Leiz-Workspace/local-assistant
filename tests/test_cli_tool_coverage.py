"""Every explicit /command is a CLI subcommand with the server's bound (ADR-210 D1)."""

import pytest

from apps.cli import main as cli
from apps.cli import tools as cli_tools
from apps.cli.client import ClientError
from apps.harness import chat_tools

# The seven commands the CLI lacked before the capability registry.
ADDED = ("time", "calc", "md", "csv", "convert", "pdf", "pptx")


def test_every_server_command_is_a_cli_subcommand():
    assert list(cli_tools.TOOL_SECONDS) == list(chat_tools.TOOLS)
    for name, spec in chat_tools.TOOLS.items():
        assert cli_tools.TOOL_SECONDS[name] == spec.seconds
        assert cli_tools.CHAT_TOOL_SECONDS[name] == spec.seconds
    parser = cli.parser()
    for name in ADDED:
        words = [] if name == "time" else ["x"]
        assert parser.parse_args([name, *words]).command == name


@pytest.mark.parametrize("name", list(chat_tools.TOOLS))
def test_argument_rules_match_the_server(name):
    needs = chat_tools.TOOLS[name].needs_argument
    assert (name in cli_tools.NEEDS_ARGUMENT) is needs
    if needs:
        with pytest.raises(SystemExit):
            cli.parser().parse_args([name])
        with pytest.raises(ClientError):
            cli_tools.command_text(name, [])
    else:
        assert cli.parser().parse_args([name]).words == []
        assert cli_tools.command_text(name, []) == f"/{name}"


@pytest.mark.parametrize("name", ADDED)
def test_added_commands_build_the_web_command_line_and_timeout(name):
    assert cli_tools.command_text(name, ["a", "b"]) == f"/{name} a b"
    assert cli_tools.request_seconds(name) == (
        cli_tools.ADMISSION_SECONDS
        + cli_tools.PAGES_SECONDS
        + cli_tools.ROOM_SECONDS
        + cli_tools.ANSWER_SECONDS
        + chat_tools.TOOLS[name].seconds
        + cli_tools.SLACK_SECONDS
    )


def test_unknown_commands_are_still_refused():
    with pytest.raises(ClientError, match="unsupported_command"):
        cli_tools.command_text("skill.load", ["x"])
