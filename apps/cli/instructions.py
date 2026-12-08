"""CLI commands for the AEVRA.md custom instructions and a read-only memory view (ADR-207)."""

import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import UUID

from apps.cli.client import ClientError

PREFIX = "/api/v1/harness"
MAX_INSTRUCTIONS_BYTES = 8192
KIND_TITLES = {
    "about_user": "Về bạn",
    "preference": "Sở thích",
    "project": "Dự án",
    "fact": "Ghi chú",
}
ORIGIN_TITLES = {
    "auto": "tự lưu",
    "explicit": "bạn yêu cầu",
    "owner_edit": "bạn thêm/sửa",
}


def add_parsers(sub):
    """Declare ``aevra instructions ...`` and ``aevra memory show``."""
    instructions = sub.add_parser(
        "instructions", help="show or edit the global AEVRA.md custom instructions"
    ).add_subparsers(dest="action", required=True)
    show = instructions.add_parser("show")
    show.add_argument(
        "--workspace", type=UUID, help="also show that workspace's AEVRA.md"
    )
    instructions.add_parser("edit", help="edit in $VISUAL or $EDITOR, then save")
    replace = instructions.add_parser(
        "set", help="replace from --file PATH or - (stdin)"
    )
    source = replace.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", metavar="PATH")
    source.add_argument("stdin", nargs="?", choices=["-"], default=None)
    instructions.add_parser("path")
    instructions.add_parser("clear")
    memory = sub.add_parser("memory", help="show Aevra's memory (read-only)")
    memory.add_subparsers(dest="action", required=True).add_parser("show")


def read_instructions(path, stdin=None):
    """Read new instructions as UTF-8 from a file or stdin, refusing more than 8 KiB."""
    if path == "-":
        stream = (stdin or sys.stdin).buffer
        raw = stream.read(MAX_INSTRUCTIONS_BYTES + 1)
    else:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_INSTRUCTIONS_BYTES + 1)
    if len(raw) > MAX_INSTRUCTIONS_BYTES:
        raise ClientError("instructions_too_large", 2)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ClientError("instructions_input_invalid", 2) from None


def instructions_text(body):
    """Human-readable view of GET /instructions."""
    current = body.get("global") or {}
    lines = [
        f"# AEVRA.md toàn cục ({current.get('path')}): {current.get('state')}, "
        f"{current.get('bytes', 0)}/{MAX_INSTRUCTIONS_BYTES} byte"
        + (", đã cắt" if current.get("truncated") else "")
    ]
    if current.get("text"):
        lines.append(current["text"])
    workspace = body.get("workspace")
    if workspace:
        lines.append(
            f"# AEVRA.md của workspace {workspace.get('name') or workspace.get('workspace_id')}"
            f": {workspace.get('state')}, {workspace.get('bytes', 0)} byte"
            + (", đã cắt" if workspace.get("truncated") else "")
        )
        if workspace.get("text"):
            lines.append(workspace["text"])
    return "\n".join(lines)


def editor_command():
    value = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    command = shlex.split(value)
    if not command:
        raise ClientError("editor_unavailable", 2)
    return command


def edit_instructions(client, *, run=subprocess.run):
    """Edit a private temporary copy, then save it only if the file did not change meanwhile."""
    body = client.request("GET", PREFIX + "/instructions")
    current = body.get("global") if isinstance(body, dict) else None
    if not isinstance(current, dict) or current.get("state") not in {"ok", "absent"}:
        raise ClientError("instructions_unsafe", 5)
    if current.get("truncated"):
        # Saving the 8 KiB view would silently drop the rest of the file.
        raise ClientError("instructions_too_large", 2)
    directory = tempfile.mkdtemp(prefix="aevra-instructions-")
    path = Path(directory) / "AEVRA.md"
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write((current.get("text") or "").encode("utf-8"))
        result = run([*editor_command(), str(path)], check=False)
        if getattr(result, "returncode", 1) != 0:
            raise ClientError("editor_failed", 1)
        text = read_instructions(path)
    finally:
        path.unlink(missing_ok=True)
        os.rmdir(directory)
    if text == (current.get("text") or ""):
        return {"changed": False}
    saved = client.request(
        "PUT",
        PREFIX + "/instructions",
        {"text": text, "sha256_base": current.get("sha256")},
    )
    return {"changed": True, "bytes": saved.get("bytes"), "state": saved.get("state")}


def instructions_command(client, args, *, stdin=None, run=subprocess.run):
    if args.action == "show":
        path = PREFIX + "/instructions"
        if args.workspace is not None:
            path += f"?workspace_id={args.workspace}"
        body = client.request("GET", path)
        if args.json or not isinstance(body, dict):
            return body
        return instructions_text(body)
    if args.action == "path":
        body = client.request("GET", PREFIX + "/instructions")
        return ((body or {}).get("global") or {}).get("path")
    if args.action == "edit":
        return edit_instructions(client, run=run)
    text = (
        ""
        if args.action == "clear"
        else read_instructions(args.file or args.stdin, stdin)
    )
    saved = client.request(
        "PUT", PREFIX + "/instructions", {"text": text, "sha256_base": None}
    )
    return {"bytes": saved.get("bytes"), "state": saved.get("state")}


def memory_text(body):
    """Human-readable view of GET /memory."""
    if not body.get("enabled"):
        return "Bộ nhớ chưa bật trên máy chủ này."
    settings = body.get("settings") or {}
    usage = body.get("usage") or {}
    limits = body.get("limits") or {}
    lines = [
        f"Dùng bộ nhớ: {'bật' if settings.get('use_memory') else 'tắt'}; "
        f"tự lưu: {'bật' if settings.get('auto_save') else 'tắt'}; "
        f"{usage.get('entries', 0)}/{limits.get('max_entries', 200)} ghi nhớ"
    ]
    summary = (body.get("summary") or {}).get("text")
    if summary:
        lines += ["", "Tóm tắt bộ nhớ:", summary]
    entries = body.get("entries") or []
    for kind, title in KIND_TITLES.items():
        rows = [entry for entry in entries if entry.get("kind") == kind]
        if rows:
            lines += ["", title + ":"]
            lines += [
                f"- {entry.get('text')} ({ORIGIN_TITLES.get(entry.get('origin'), '')})"
                for entry in rows
            ]
    proposals = body.get("proposals") or []
    if proposals:
        lines += ["", f"Chờ bạn xác nhận: {len(proposals)}"]
    return "\n".join(lines)


def memory_command(client, args):
    body = client.request("GET", PREFIX + "/memory")
    if args.json or not isinstance(body, dict):
        return body
    return memory_text(body)
