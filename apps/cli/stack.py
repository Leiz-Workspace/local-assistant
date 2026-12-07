"""Run `aevra stack status|switch|stop` through the host guard stacks/bin/aevra-stack (ADR-205).

These commands run the guard in the caller's own process, never through the app: stopping the
running stack stops the app too. Exit codes are the guard's (0 ok, 2 usage, 3 refused, 4 failed,
130 interrupted).
"""

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

LOGGER = logging.getLogger(__name__)
PROFILES = ("core", "unrestricted")
STACK_BIN_ENV = "AEVRA_STACK_BIN"
REFUSED = 3
FAILED = 4
# App unit states that mean no unit is left for `down` to stop or reset.
NO_UNIT = frozenset({"", "inactive"})


def stack_tool():
    """Return the guard: $AEVRA_STACK_BIN, else stacks/bin/aevra-stack of this checkout."""
    configured = os.environ.get(STACK_BIN_ENV)
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[2] / "stacks" / "bin" / "aevra-stack"


def exit_code(value):
    """Map a child's return code to a shell exit code; a signal N becomes 128 + N."""
    return 128 - value if value < 0 else value


def run(argv, capture=False):
    """Run the guard to completion and return (exit code, captured stdout or None).

    Ctrl-C reaches the guard too (same process group); it rolls back on its own, so the CLI keeps
    waiting instead of abandoning it halfway.
    """
    process = subprocess.Popen(
        [str(part) for part in argv],
        stdin=subprocess.DEVNULL if capture else None,
        stdout=subprocess.PIPE if capture else None,
    )
    while True:
        try:
            output, _ = process.communicate()
            return exit_code(process.returncode), output
        except KeyboardInterrupt:
            LOGGER.info("cli_stack_waiting_for_guard_after_interrupt")


def present(entry):
    """Whether one stack in `status --json` has any container (any state) or app unit."""
    if not isinstance(entry, dict):
        return False
    containers = entry.get("containers")
    unit = entry.get("app_unit")
    return bool(containers) or (unit is not None and str(unit) not in NO_UNIT)


def stop(tool):
    """Run `down` for every stack that still has a container or app unit."""
    code, output = run([tool, "status", "--json"], capture=True)
    if code != 0:
        return code
    try:
        stacks = json.loads(output)["stacks"]
        if not isinstance(stacks, dict):
            raise TypeError("stacks")
    except (ValueError, KeyError, TypeError):
        print('{"error":"stack_status_invalid"}', file=sys.stderr)
        return FAILED
    targets = [name for name in PROFILES if present(stacks.get(name))]
    if not targets:
        print("Không có stack Aevra nào đang chạy.")
        return 0
    result = 0
    for name in targets:
        code, _ = run([tool, "down", name])
        LOGGER.info("cli_stack_down stack=%s exit=%d", name, code)
        result = result or code
    return result


def stack_command(args):
    """Dispatch one `aevra stack` action and return the guard's exit code."""
    tool = stack_tool()
    if not tool.is_file() or not os.access(tool, os.X_OK):
        LOGGER.warning("cli_stack_tool_missing")
        print('{"error":"stack_tool_missing"}', file=sys.stderr)
        return REFUSED
    if args.action == "status":
        argv = [tool, "status"] + (["--json"] if args.json or args.stack_json else [])
        code, _ = run(argv)
    elif args.action == "switch":
        argv = [tool, "switch", args.profile, "--features"]
        if args.no_voice:
            argv.append("--no-voice")
        code, _ = run(argv)
    else:
        code = stop(tool)
    LOGGER.info(
        "cli_stack_command action=%s profile=%s exit=%d",
        args.action,
        getattr(args, "profile", None) or "-",
        code,
    )
    return code
