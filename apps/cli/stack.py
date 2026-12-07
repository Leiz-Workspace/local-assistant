"""Run `aevra stack status|switch|stop` through the host guard stacks/bin/aevra-stack (ADR-205).

These commands run the guard in the caller's own process, never through the app: stopping the
running stack stops the app too. Exit codes are the guard's: 0 done or already active, 2 usage,
3 refused with nothing stopped, 4 failed after the stack started changing (the guard restarts the
previous stack when it can; check `aevra-shell status`), 130 interrupted: the guard cleans up the
new stack but does not restart the previous one, so check `aevra stack status` afterwards.

`status --json` may report `"docker": "unavailable"` with `containers: null` per stack. That
means the containers are unknown, never that there are none: the plain status says so and exits
4 like the guard's plain status, and `stop` still runs `down` for both stacks.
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
INTERRUPTED = 130
INTERRUPTED_TEXT = (
    "Chuyển stack bị ngắt: stack mới đã được dọn, nhưng stack trước có thể không còn chạy. "
    "Hãy chạy aevra stack status hoặc aevra-shell status để kiểm tra."
)
# App unit states that mean no unit is left for `down` to stop or reset.
NO_UNIT = frozenset({"", "inactive"})
DOCKER_UNKNOWN_TEXT = "không rõ (docker không phản hồi)"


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

    Ctrl-C reaches the guard too (same process group); it cleans up the new stack on its own, so
    the CLI keeps waiting instead of abandoning it halfway.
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


def docker_unknown(report):
    """Whether `status --json` could not list containers: docker unavailable or containers null."""
    if report.get("docker") == "unavailable":
        return True
    stacks = report["stacks"]
    return any(
        isinstance(stacks.get(name), dict) and stacks[name].get("containers") is None
        for name in PROFILES
    )


def present(entry):
    """Whether one stack in `status --json` has any container (any state) or app unit.

    Unknown containers (null) count as present, so nothing is skipped on a guess.
    """
    if not isinstance(entry, dict):
        return False
    containers = entry.get("containers")
    unit = entry.get("app_unit")
    return (
        containers is None
        or bool(containers)
        or (unit is not None and str(unit) not in NO_UNIT)
    )


def read_report(tool):
    """Run `status --json` and return (exit code, report or None); invalid JSON is FAILED."""
    code, output = run([tool, "status", "--json"], capture=True)
    if code != 0:
        return code, None
    try:
        report = json.loads(output)
        if not isinstance(report, dict) or not isinstance(report["stacks"], dict):
            raise TypeError("stacks")
    except (ValueError, KeyError, TypeError):
        print('{"error":"stack_status_invalid"}', file=sys.stderr)
        return FAILED, None
    return 0, report


def container_text(entry):
    """Describe one stack's containers in Vietnamese; null means docker did not answer."""
    containers = entry.get("containers") if isinstance(entry, dict) else None
    if containers is None:
        return DOCKER_UNKNOWN_TEXT
    if not containers:
        return "không có"
    parts = []
    for row in containers:
        row = row if isinstance(row, dict) else {}
        details = ", ".join(
            str(row[key])
            for key in ("state", "health")
            if row.get(key) not in (None, "")
        )
        name = str(row.get("name") or "?")
        parts.append(f"{name} ({details})" if details else name)
    return "; ".join(parts)


def mib(value):
    """A MiB figure, or "không rõ" when the guard could not read it."""
    return "không rõ" if value is None else f"{value} MiB"


def render(report):
    """The plain `aevra stack status` text from one `status --json` report."""
    active = report.get("active")
    shown = {
        "none": "không có",
        "conflict": "xung đột (cả hai stack cùng chạy)",
    }.get(active, str(active).upper() if active else "không rõ")
    lines = [f"Stack đang chạy: {shown}"]
    for name in PROFILES:
        entry = report["stacks"].get(name)
        unit = entry.get("app_unit") if isinstance(entry, dict) else None
        lines.append(
            f"- {name}: container: {container_text(entry)}; "
            f"app unit: {unit if unit not in (None, '') else 'không rõ'}"
        )
    host = report.get("host") if isinstance(report.get("host"), dict) else {}
    ports = ", ".join(
        f"cổng {key.removeprefix('port_')} {'trống' if value == 'free' else 'đang bận'}"
        for key, value in sorted(host.items())
        if key.startswith("port_")
    )
    gpu = (
        "không rõ"
        if host.get("gpu_total_mib") is None
        else f"trống {mib(host.get('gpu_free_mib'))} / {mib(host.get('gpu_total_mib'))}"
    )
    lines.append(
        f"Máy: {ports or 'cổng không rõ'}; GPU: {gpu}; "
        f"RAM khả dụng: {mib(host.get('mem_available_mib'))}"
    )
    if docker_unknown(report):
        lines.append(
            "Docker không phản hồi: không biết container nào còn chạy. "
            "Hãy kiểm tra docker rồi chạy lại aevra stack status."
        )
    return "\n".join(lines)


def status(tool):
    """Print the guard's report in Vietnamese; exit 4 when docker did not answer, like the guard."""
    code, report = read_report(tool)
    if report is None:
        return code
    print(render(report))
    if docker_unknown(report):
        LOGGER.warning("cli_stack_status docker=unavailable")
        return FAILED
    return 0


def stop(tool):
    """Run `down` for every stack that still has a container or app unit.

    When docker does not answer, the containers are unknown: `down` runs for both stacks and the
    first failing exit code is returned.
    """
    code, report = read_report(tool)
    if report is None:
        return code
    stacks = report["stacks"]
    if docker_unknown(report):
        LOGGER.warning("cli_stack_stop docker=unavailable")
        print(
            "Docker không phản hồi: không biết container nào còn chạy, "
            "vẫn thử aevra-stack down cho cả hai stack.",
            file=sys.stderr,
        )
        targets = list(PROFILES)
    else:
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
    if args.action == "status" and (args.json or args.stack_json):
        code, _ = run([tool, "status", "--json"])
    elif args.action == "status":
        code = status(tool)
    elif args.action == "switch":
        argv = [tool, "switch", args.profile, "--features"]
        if args.no_voice:
            argv.append("--no-voice")
        code, _ = run(argv)
        if code == INTERRUPTED:
            print(INTERRUPTED_TEXT, file=sys.stderr)
    else:
        code = stop(tool)
    LOGGER.info(
        "cli_stack_command action=%s profile=%s exit=%d",
        args.action,
        getattr(args, "profile", None) or "-",
        code,
    )
    return code
