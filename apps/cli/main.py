"""Implement the Aevra CLI for local chat, chat tools, artifacts, bounded tasks, skills and native desktop access."""

import argparse
import getpass
import json
import logging
import os
import shutil
import sys
import time
import webbrowser
import tarfile
from pathlib import Path
from uuid import UUID

import httpx

from apps.cli.client import (
    ApiClient,
    ClientError,
    DEFAULT_TOKEN,
    DEFAULT_AUTH,
    initialize_auth,
    read_token,
    save_token,
)
from apps.cli.tools import (
    MAX_TOOL_ATTACHMENTS,
    NEEDS_ARGUMENT,
    TOOL_HELP,
    TOOL_SECONDS,
    artifact_notes,
    chat_seconds,
    cut_note,
)

LOGGER = logging.getLogger(__name__)
PREFIX = "/api/v1/harness"


def chat_policy(args):
    """Validate opt-in history flags locally while retaining the exact legacy request when absent."""
    from pydantic import ValidationError
    from src.application.services.context_reduction import HistoryPolicy

    if args.history_policy is None:
        if (
            args.history_window is not None
            or args.pin_turn
            or args.recall
            or args.compact_trigger is not None
            or args.working_state
            or args.evicted_summary
        ):
            raise ClientError("history_policy_required", 2)
        return None
    if args.history_policy == "token-budget" and args.history_window is not None:
        raise ClientError("invalid_history_policy", 2)
    values = dict(
        mode=args.history_policy, pinned_turns=args.pin_turn, recall_ids=args.recall
    )
    if args.history_window is not None:
        values["window_turns"] = args.history_window
    if args.compact_trigger is not None:
        values["trigger_ratio"] = args.compact_trigger
    if args.working_state:
        values["working_state"] = True
    if args.evicted_summary:
        values["evicted_summary"] = True
    try:
        result = HistoryPolicy.model_validate(values).model_dump(mode="json")
        if not result["working_state"]:
            result.pop("working_state")
            result.pop("carried_state")
        if not result["evicted_summary"]:
            result.pop("evicted_summary")
        if not (args.working_state or args.evicted_summary):
            result.pop("history_offset")
    except ValidationError:
        raise ClientError("invalid_history_policy", 2) from None
    LOGGER.info("cli_history_policy_selected mode=%s", result["mode"])
    return result


def parser():
    """Declare the implemented command surface without advertising unsupported model operations."""
    root = argparse.ArgumentParser(
        prog="aevra", description="Aevra — local assistant CLI and native desktop"
    )
    root.add_argument("--url", default="http://127.0.0.1:7090")
    root.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN)
    root.add_argument("--json", action="store_true")
    sub = root.add_subparsers(dest="command", required=True)
    initialize = sub.add_parser("init")
    initialize.add_argument("--auth-file", type=Path, default=DEFAULT_AUTH)
    sub.add_parser("doctor")
    sub.add_parser("status")
    sub.add_parser("logo")
    serve = sub.add_parser("serve")
    serve.add_argument("--port", type=int, default=7090)
    serve.add_argument("--auth-file", type=Path)
    serve.add_argument("--state-dir", type=Path)
    auth = sub.add_parser("auth").add_subparsers(dest="action", required=True)
    auth.add_parser("login")
    auth.add_parser("logout")
    chat = sub.add_parser("chat")
    chat.add_argument("--message")
    chat.add_argument(
        "--attach",
        action="append",
        type=Path,
        default=[],
        metavar="FILE",
        help="text/code file, PDF or PNG/JPG/WEBP image; repeat up to 10 times",
    )
    chat.add_argument(
        "--history-policy",
        choices=["sliding-window", "extractive-compact", "token-budget"],
    )
    chat.add_argument("--history-window", type=int)
    chat.add_argument("--pin-turn", action="append", type=int, default=[])
    chat.add_argument("--recall", action="append", type=UUID, default=[])
    chat.add_argument("--working-state", action="store_true")
    chat.add_argument("--evicted-summary", action="store_true")
    chat.add_argument(
        "--compact-trigger",
        "--history-budget-ratio",
        dest="compact_trigger",
        type=float,
    )
    chat.add_argument(
        "--context-strategy",
        choices=["evidence-first", "recent-turns", "strict"],
        default="evidence-first",
    )
    chat.add_argument(
        "--preset",
        choices=["fast", "balanced", "deep", "auto", "unlimited"],
        default="fast",
    )
    chat.add_argument(
        "--skill",
        metavar="NAME|SCOPE:NAME",
        help="apply one SKILL.md skill to every turn (scope user or workspace)",
    )
    chat.add_argument("--workspace", type=UUID, help="workspace of a workspace skill")
    run = sub.add_parser("run")
    run.add_argument("--workspace", type=UUID, required=True)
    run.add_argument("--task-file", type=Path, required=True)
    run.add_argument("--skill")
    run.add_argument(
        "--preset",
        choices=["fast", "balanced", "deep", "auto", "unlimited"],
        default="fast",
    )
    run.add_argument("--max-tokens", type=int)
    run.add_argument(
        "--output-contract",
        choices=[
            "text",
            "source-value-quote-v1",
            "review-line-quote-v1",
            "review-quote-line-v1",
        ],
        default="text",
    )
    run.add_argument("--review-target")
    run.add_argument(
        "--context-strategy",
        choices=["evidence-first", "recent-turns", "strict"],
        default="evidence-first",
    )
    run.add_argument("--tools-file", type=Path)
    run.add_argument("--wait", action="store_true")
    runs = sub.add_parser("runs").add_subparsers(dest="action", required=True)
    runs.add_parser("list")
    for action in ("show", "cancel", "remove"):
        runs.add_parser(action).add_argument("id", type=UUID)
    context = sub.add_parser("context").add_subparsers(dest="action", required=True)
    context.add_parser("inspect").add_argument("id", type=UUID)
    context.add_parser("archives")
    for action in ("recall", "forget"):
        context.add_parser(action).add_argument("id", type=UUID)
    from apps.cli.skills import add_parsers as add_skill_parsers

    add_skill_parsers(sub)
    from apps.cli.keys import add_parsers as add_key_parsers

    add_key_parsers(sub)
    stack = sub.add_parser(
        "stack", help="status, switch or stop the Aevra stack on this machine"
    ).add_subparsers(dest="action", required=True)
    stack.add_parser("status").add_argument(
        "--json", dest="stack_json", action="store_true"
    )
    stack_switch = stack.add_parser("switch")
    stack_switch.add_argument("profile", choices=["core", "unrestricted"])
    stack_switch.add_argument("--no-voice", action="store_true")
    stack.add_parser("stop")
    ui = sub.add_parser("ui").add_subparsers(dest="action", required=True)
    ui.add_parser("prepare")
    ui.add_parser("open")
    desktop = sub.add_parser("desktop")
    desktop.add_argument("--write-launcher", type=Path)
    desktop.add_argument("--auth-file", type=Path, default=DEFAULT_AUTH)
    generate = sub.add_parser("generate").add_subparsers(dest="kind", required=True)
    for kind in ("image", "video"):
        media = generate.add_parser(kind)
        media.add_argument("--prompt-file", type=Path, required=True)
        media.add_argument("--width", type=int, default=512)
        media.add_argument("--height", type=int, default=512)
        media.add_argument("--seed", type=int)
        if kind == "video":
            media.add_argument("--seconds", type=int, required=True)
            media.add_argument("--fps", type=int, required=True)
    approvals = sub.add_parser("approvals").add_subparsers(dest="action", required=True)
    approvals.add_parser("show").add_argument("id", type=UUID)
    decide = approvals.add_parser("decide")
    decide.add_argument("id", type=UUID)
    decide.add_argument("decision", choices=["approve", "reject"])
    jobs = sub.add_parser("jobs").add_subparsers(dest="action", required=True)
    jobs.add_parser("list")
    for action in ("show", "cancel", "remove"):
        jobs.add_parser(action).add_argument("id", type=UUID)
    voice = sub.add_parser("voice").add_subparsers(dest="action", required=True)
    for action in ("status", "prepare", "release"):
        voice.add_parser(action)
    transcribe = voice.add_parser("transcribe")
    transcribe.add_argument(
        "file", type=Path, help="16 kHz mono 16-bit PCM WAV, 1-20 s"
    )
    transcribe.add_argument("--release", action="store_true")
    speak = voice.add_parser("speak")
    speak.add_argument("text", help="text or Markdown to read; - reads stdin")
    speak.add_argument("-o", "--output", type=Path)
    speak.add_argument("--play", action="store_true")
    speak.add_argument("--release", action="store_true")
    attach = sub.add_parser("attach")
    attach.add_argument(
        "file",
        type=Path,
        help="PDF, PNG/JPG/WEBP image, DOCX/XLSX/PPTX, text or code file",
    )
    attach.add_argument("-o", "--output", type=Path)
    assets = sub.add_parser(
        "assets", help="list, show or download stored artifacts"
    ).add_subparsers(dest="action", required=True)
    listing = assets.add_parser("list")
    listing.add_argument("--files", action="store_true", help="kept uploads")
    manifest = assets.add_parser("show")
    manifest.add_argument("id", type=UUID)
    manifest.add_argument("--files", action="store_true", help="kept uploads")
    fetch_asset = assets.add_parser("get")
    fetch_asset.add_argument("id", type=UUID)
    fetch_asset.add_argument(
        "-o", "--output", type=Path, required=True, help="new file or existing folder"
    )
    from apps.cli.instructions import add_parsers

    add_parsers(sub)
    for name in TOOL_SECONDS:
        tool = sub.add_parser(
            name,
            help=TOOL_HELP.get(name, f"run /{name} as one chat turn, like the web"),
        )
        tool.add_argument(
            "words",
            nargs="+" if name in NEEDS_ARGUMENT else "*",
            metavar="ARGUMENT",
            help="the text after /" + name + " on the command line",
        )
        tool.add_argument("--question", help="lines sent after the command line")
        tool.add_argument(
            "--attach",
            action="append",
            type=Path,
            default=[],
            metavar="FILE",
            help=f"file attached to the turn; repeat up to {MAX_TOOL_ATTACHMENTS} times",
        )
        tool.add_argument(
            "--preset",
            choices=["fast", "balanced", "deep", "auto", "unlimited"],
            default="fast",
        )
        tool.add_argument(
            "--save-to", type=Path, metavar="DIR", help="download new artifacts here"
        )
    return root


def read_text(path, limit):
    """Read finite UTF-8 task input without executing or importing its contents."""
    with Path(path).open("rb") as stream:
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise ClientError("input_too_large", 2)
    return value.decode("utf-8")


def yes_no(value):
    """Vietnamese yes/no for the status summary."""
    return "có" if value is True else "không"


def status_text(status, voice_state=None):
    """Summarize /status for a person: profile, model, attachments, voice and other capabilities."""
    attachments = status.get("attachments") or {}
    voice = status.get("voice") or {}
    lines = [
        f"Aevra · profile {status.get('profile')} · model {status.get('model_status')}",
    ]
    if attachments.get("pdf") is True:
        size = attachments.get("max_upload_bytes")
        megabytes = size // (1024 * 1024) if type(size) is int else "?"
        pages = attachments.get("background_pages") or attachments.get(
            "max_vlm_pages", 0
        )
        lines.append(
            f"Tệp đính kèm: PDF có, ảnh {yes_no(attachments.get('image'))}"
            f" (tối đa {megabytes} MB, {pages} trang quét)"
        )
    else:
        lines.append("Tệp đính kèm: chỉ tệp văn bản (máy chủ chưa bật trích PDF/ảnh)")
    if voice.get("enabled") is True:
        modes = [
            label
            for key, label in (("dictation", "đọc chính tả"), ("read_aloud", "đọc to"))
            if voice.get(key) is True
        ]
        line = f"Giọng nói: bật ({', '.join(modes) or 'không có chế độ'})"
        if voice_state:
            line += f" · {voice_state}"
        lines.append(line)
    else:
        reason = voice.get("reason")
        lines.append("Giọng nói: tắt" + (f" ({reason})" if reason else ""))
    lines.append(
        f"Công cụ workspace: {yes_no(status.get('workspace_tools'))}"
        f" · tạo ảnh: {yes_no(status.get('image_generation'))}"
        f" · tạo video: {yes_no(status.get('video_generation'))}"
    )
    return "\n".join(lines)


def voice_command(client, args, *, stdin=None):
    """Run one voice action over the harness voice routes, like the web client."""
    from apps.cli.voice import (
        MAX_SPEAK_INPUT_BYTES,
        MAX_RECORD_SECONDS,
        MAX_WAV_BYTES,
        MAX_WAV_INPUT_BYTES,
        VoiceClient,
        canonical_wav,
        play_wav,
        read_bounded,
        speech_chunks,
        speech_text,
        write_exclusive,
    )

    voice = VoiceClient(client)
    if args.action == "status":
        capabilities = voice.capabilities()
        if capabilities.get("enabled") is not True:
            return dict(capabilities, state="unavailable")
        return voice.status()
    mode = {"transcribe": "dictation", "speak": "read_aloud"}.get(args.action)
    if args.action == "speak":
        if args.output is None and not args.play:
            raise ClientError("output_required", 2)
        if args.output is not None and (
            args.output.exists() or args.output.is_symlink()
        ):
            raise ClientError("output_exists", 5)
        if args.output is not None and not args.output.parent.is_dir():
            raise ClientError("output_dir_missing", 2)
        if args.text == "-":
            raw = (stdin or sys.stdin).buffer.read(MAX_SPEAK_INPUT_BYTES + 1)
            if len(raw) > MAX_SPEAK_INPUT_BYTES:
                raise ClientError("voice_text_too_large", 2)
            text = raw.decode("utf-8")
        else:
            text = args.text
        if len(text.encode("utf-8")) > MAX_SPEAK_INPUT_BYTES:
            raise ClientError("voice_text_too_large", 2)
        chunks = speech_chunks(speech_text(text))
        if not chunks:
            raise ClientError("voice_nothing_to_read", 2)
    elif args.action == "transcribe":
        raw = read_bounded(args.file, MAX_WAV_INPUT_BYTES, "voice_audio_too_large")
    capabilities = voice.require(mode)
    if args.action == "prepare":
        return voice.ensure_ready()
    if args.action == "release":
        return voice.release()
    try:
        if args.action == "transcribe":
            seconds = capabilities.get("max_record_seconds")
            size = capabilities.get("max_wav_bytes")
            wav = canonical_wav(
                raw,
                min(seconds, MAX_RECORD_SECONDS)
                if type(seconds) is int and seconds > 0
                else MAX_RECORD_SECONDS,
                min(size, MAX_WAV_BYTES)
                if type(size) is int and size > 0
                else MAX_WAV_BYTES,
            )
            result = voice.transcribe(wav)
            return result if args.json else result["transcript"]
        result = voice.speak(chunks)
        wav = result.pop("wav")
        if args.output is not None:
            write_exclusive(args.output, wav)
            result["output"] = str(args.output.absolute())
        if result["truncated"]:
            print(
                "Giọng nói: phiên hết lượt đọc nên chỉ đọc "
                f"{result['chunks_spoken']}/{result['chunks_total']} đoạn.",
                file=sys.stderr,
            )
        if args.play:
            play_wav(wav)
            result["played"] = True
        return result
    finally:
        if args.release:
            try:
                voice.release()
            except ClientError as error:
                LOGGER.warning("cli_voice_release_failed code=%s", error.code)


def attach_command(client, args):
    """Extract one PDF, image, Office or text file through the server and print or save the text."""
    from apps.cli.attachments import document_notes, extract_document
    from apps.cli.voice import write_exclusive

    if args.output is not None and (args.output.exists() or args.output.is_symlink()):
        raise ClientError("output_exists", 5)
    if args.output is not None and not args.output.parent.is_dir():
        raise ClientError("output_dir_missing", 2)
    result = extract_document(client, args.file)
    notes = document_notes(result)
    if notes:
        print(f"{result['name']}: " + ", ".join(notes), file=sys.stderr)
    if args.output is not None:
        write_exclusive(args.output, result["content"].encode("utf-8"))
        summary = {key: value for key, value in result.items() if key != "content"}
        return dict(summary, output=str(args.output.absolute()))
    return result if args.json else result["content"]


def assets_command(client, args):
    """List, show or download stored artifacts over the same harness routes as the web."""
    from apps.cli.assets import asset_lines, download_artifact, list_assets, show_asset

    if args.action == "list":
        listing = list_assets(client, files=args.files)
        return listing if args.json else asset_lines(listing, files=args.files)
    if args.action == "show":
        return show_asset(client, args.id, files=args.files)
    return download_artifact(client, args.id, args.output)


def tool_command(client, args):
    """Run one explicit /tool turn through /chat; print the answer, the tool card on stderr, and save new files."""
    from apps.cli.assets import download_artifact
    from apps.cli.tools import answer_text, artifact_notes, run_tool, tool_notes

    save_to = args.save_to
    if save_to is not None and (not save_to.is_dir() or save_to.is_symlink()):
        raise ClientError("output_dir_missing", 2)
    if len(args.attach) > MAX_TOOL_ATTACHMENTS:
        raise ClientError("too_many_attachments", 2)
    attachments = []
    if args.attach:
        from apps.cli.attachments import collect

        attachments = collect(
            client, args.attach, notify=lambda note: print(note, file=sys.stderr)
        )
    try:
        reply = run_tool(
            client,
            args.command,
            args.words,
            question=args.question,
            attachments=attachments,
            preset=args.preset,
        )
    except ClientError as error:
        # The answer failed after the tool stored files; name them so they are not lost.
        for note in artifact_notes(error.artifacts):
            print(terminal_text(note), file=sys.stderr)
        raise
    saved, failed = [], []
    if save_to is not None:
        for row in reply.get("artifacts") or []:
            try:
                identifier = UUID(row["id"])
            except (KeyError, TypeError, ValueError, AttributeError):
                raise ClientError("invalid_server_response", 6) from None
            try:
                saved.append(
                    download_artifact(client, identifier, save_to, exact=False)
                )
            except ClientError as error:
                # One failed download never hides the answer or the other files.
                failed.append((str(identifier), error))
    if args.json:
        result = dict(reply, saved=saved) if save_to is not None else reply
        if failed:
            result["save_failed"] = [
                dict(id=identifier, error=error.code) for identifier, error in failed
            ]
    else:
        for note in tool_notes(reply):
            print(terminal_text(note), file=sys.stderr)
        for item in saved:
            print(terminal_text("Đã lưu: " + item["output"]), file=sys.stderr)
        for identifier, error in failed:
            print(
                terminal_text(f"Không tải được tệp {identifier}: {error.code}"),
                file=sys.stderr,
            )
        result = answer_text(reply)
        if note := cut_note(reply):
            print(note, file=sys.stderr)
    if failed:
        error = ClientError(failed[0][1].code, failed[0][1].exit_code)
        error.output = result
        raise error
    return result


# Vietnamese text for the codes an interactive chat turn most often fails with.
CHAT_FAILURES = {
    "server_unavailable": "Không kết nối được máy chủ Aevra.",
    "invalid_server_response": "Máy chủ trả lời không hợp lệ.",
    "inference_busy": "Model đang bận trả lời yêu cầu khác.",
    "attachment_busy": "Máy đang nhận nhiều tệp cùng lúc. Hãy thử lại sau ít phút.",
    "stream_timeout": "Model trả lời quá lâu nên lượt này đã dừng.",
    "agent_timeout": "Lượt này chạy quá thời gian cho phép.",
    "context_overflow": "Hội thoại quá dài so với cửa sổ ngữ cảnh của model.",
    "empty_message": "Tin nhắn trống.",
}


# Failures that say nothing about the attached files: the same files may succeed next turn.
# Any other refusal (for example context_overflow from a large extracted file) would repeat
# with the same files, so they are dropped instead of being re-sent forever.
TRANSIENT_CHAT_FAILURES = frozenset(
    {"server_unavailable", "inference_busy", "stream_timeout", "agent_timeout"}
)
DETACH_COMMAND = "/detach"


def failed_turn_text(code):
    """One stderr line for a failed interactive turn: what failed and that the chat goes on."""
    reason = CHAT_FAILURES.get(code, "Lượt này không chạy được.")
    return (
        f"{reason} ({code}) Hội thoại vẫn được giữ; hãy gửi lại câu hỏi "
        "hoặc nhập /exit để thoát."
    )


def approval_view(review):
    """Return the owner-only review without its one-time nonce, so output cannot be replayed as a decision."""
    return {key: value for key, value in review.items() if key != "review_nonce"}


def escape_char(char):
    """Return a fixed-width Python-style escape for one code point."""
    code = ord(char)
    return f"\\U{code:08x}" if code > 0xFFFF else f"\\u{code:04x}"


def terminal_text(value, *, review=False):
    """Escape non-printable characters so text cannot drive the terminal; review mode also doubles backslashes, so literal escapes stay distinguishable."""
    return "".join(
        "\\\\"
        if review and char == "\\"
        else char
        if char in "\n\t" or char.isprintable()
        else escape_char(char)
        for char in str(value)
    )


def terminal_json(value, **options):
    """Dump JSON with non-printable characters as JSON escapes; the parsed value is unchanged but cannot drive the terminal."""
    text = json.dumps(value, ensure_ascii=False, **options)
    return "".join(
        char if char == "\n" or char.isprintable() else json.dumps(char)[1:-1]
        for char in text
    )


def discard_typeahead(stdin):
    """Drop input queued before the review was shown, so only a reply typed after it can confirm."""
    try:
        import termios
    except ImportError:
        return
    try:
        termios.tcflush(stdin.fileno(), termios.TCIFLUSH)
    except (termios.error, AttributeError, OSError, ValueError):
        return


def decide_approval(client, identifier, decision, review, *, stdin=None):
    """Send one explicit human decision only after the exact scope is shown and confirmed on a terminal."""
    stdin = stdin or sys.stdin
    if review.get("state") != "pending":
        raise ClientError("approval_not_pending", 5)
    if stdin is None or not stdin.isatty():
        raise ClientError("approval_requires_terminal", 2)
    digest = review["scope_digest"]
    lines = [
        f"Approval request {identifier}",
        "Kind: " + terminal_text(review.get("kind"), review=True),
        "Workspace: " + terminal_text(review.get("workspace_id"), review=True),
        "Expires: " + terminal_text(review.get("expires_at"), review=True),
        "Scope digest: " + terminal_text(digest, review=True),
        "--- artifact ---",
        terminal_text(review.get("artifact"), review=True),
        "--- end ---",
        f"Type the first 8 characters of the scope digest to {decision}: ",
    ]
    print("\n".join(lines), end="", file=sys.stderr, flush=True)
    discard_typeahead(stdin)
    if stdin.readline().strip() != digest[:8]:
        raise ClientError("approval_confirmation_mismatch", 2)
    LOGGER.info("cli_approval_decision_sent decision=%s", decision)
    return client.request(
        "POST",
        f"/api/v1/approvals/{identifier}/decision",
        dict(
            decision=decision, scope_digest=digest, review_nonce=review["review_nonce"]
        ),
    )


def open_ui(client, *, desktop=False, auth_file=DEFAULT_AUTH):
    """Open the authenticated web UI or run Aevra's independent native application without a browser fallback."""
    if desktop:
        from apps.desktop.launcher import launch

        return launch(client, auth_file=auth_file)
    pairing = client.request("POST", PREFIX + "/ui-pairings", {})
    url = client.url + "/pair/#" + pairing["code"]
    if not webbrowser.open(url):
        raise ClientError("browser_open_failed", 6)
    LOGGER.info("cli_ui_opened desktop=False")
    return {
        "product": "Aevra",
        "opened": True,
        "desktop": False,
        "pairing_expires_in_seconds": 60,
    }


def write_launcher(
    path, url, token_path, auth_file=DEFAULT_AUTH, *, icon_directory=None
):
    """Write an exclusive Linux shortcut and its versioned transparent theme icon without embedding credentials."""
    from apps.branding.identity import install_desktop_icon
    from apps.desktop.identity import APPLICATION_ID

    ApiClient(url)
    if Path(path).exists() or Path(path).is_symlink():
        raise FileExistsError(path)
    uv = shutil.which("uv")
    if uv is None:
        raise ClientError("uv_required", 6)
    arguments = [
        uv,
        "run",
        "--project",
        str(Path(__file__).resolve().parents[2]),
        "--no-sync",
        "aevra",
        "--url",
        url,
        "--token-file",
        str(token_path.absolute()),
        "desktop",
        "--auth-file",
        str(Path(auth_file).absolute()),
    ]
    quoted = []
    for value in arguments:
        if any(character in value for character in "\n\r\x00"):
            raise ClientError("invalid_launcher_argument", 2)
        quoted.append(
            '"'
            + value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("`", "\\`")
            .replace("$", "\\$")
            .replace("%", "%%")
            + '"'
        )
    icon = install_desktop_icon(icon_directory)
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o700
    )
    with os.fdopen(descriptor, "w") as output:
        output.write(
            "[Desktop Entry]\nType=Application\nName=Aevra\nComment=Open Aevra native desktop\nTerminal=false\nExec="
            + " ".join(quoted)
            + "\nIcon="
            + icon["path"]
            + "\nStartupWMClass=aevra\nCategories=Utility;\n"
        )
    LOGGER.info("cli_desktop_launcher_written")
    return {
        "product": "Aevra",
        "launcher": str(path.absolute()),
        "backend_managed_when_missing": True,
        "external_browser": False,
        "icon_name": icon["name"],
        "application_id": APPLICATION_ID,
    }


def execute(args):
    """Dispatch explicit user commands while keeping startup read-only and credentials out of output."""
    if args.command == "logo":
        from apps.branding.identity import metadata, terminal_logo

        return metadata() if args.json else terminal_logo()
    if args.command == "init":
        return initialize_auth(args.token_file, args.auth_file)
    if args.command == "doctor":
        from apps.harness.assets import asset_status

        return dict(
            schema_version=1,
            python=sys.version.split()[0],
            ui=asset_status(),
            models_changed=False,
            services_started=False,
        )
    if args.command == "serve":
        import uvicorn

        if not 1024 <= args.port <= 65535:
            raise ClientError("invalid_port", 2)
        if args.state_dir is not None:
            os.environ["ASSISTANT_HARNESS_STATE_DIR"] = str(args.state_dir.absolute())
        if args.auth_file is not None:
            os.environ["ASSISTANT_AUTH_FILE"] = str(args.auth_file.absolute())
        elif not os.environ.get("ASSISTANT_AUTH_FILE"):
            os.environ["ASSISTANT_AUTH_FILE"] = str(DEFAULT_AUTH)
        uvicorn.run(
            "apps.harness.main:create_app",
            factory=True,
            host="127.0.0.1",
            port=args.port,
            proxy_headers=False,
            access_log=False,
        )
        return {"stopped": True}
    if args.command == "skills" and args.action in {"path", "migrate"}:
        # Local file operations: no server and no token needed.
        from apps.cli.skills import skills_command

        return skills_command(None, args)
    if args.command == "ui" and args.action == "prepare":
        from apps.harness.assets import prepare_assets

        return prepare_assets()
    if args.command == "auth":
        if args.action == "logout":
            if args.token_file.exists():
                read_token(args.token_file)
            args.token_file.unlink(missing_ok=True)
            LOGGER.info("cli_local_credential_removed")
            return {"local_credential_removed": True, "server_sessions_revoked": False}
        value = getpass.getpass("Token API (không hiển thị): ")
        ApiClient(args.url, value).request("GET", PREFIX + "/status")
        save_token(args.token_file, value)
        return {"authenticated": True}
    if args.command == "desktop" and args.write_launcher is not None:
        return write_launcher(
            args.write_launcher, args.url, args.token_file, args.auth_file
        )
    client = ApiClient(args.url, read_token(args.token_file))
    if args.command == "status":
        status = client.request("GET", PREFIX + "/status")
        if args.json or not isinstance(status, dict):
            return status
        state = None
        if (status.get("voice") or {}).get("enabled") is True:
            try:
                state = client.request("GET", PREFIX + "/voice/status").get("state")
            except (ClientError, AttributeError) as error:
                state = getattr(error, "code", "invalid_server_response")
        return status_text(status, state)
    if args.command in {"instructions", "memory"}:
        from apps.cli.instructions import instructions_command, memory_command

        if args.command == "memory":
            return memory_command(client, args)
        return instructions_command(client, args)
    if args.command == "voice":
        return voice_command(client, args)
    if args.command == "attach":
        return attach_command(client, args)
    if args.command == "assets":
        return assets_command(client, args)
    if args.command in TOOL_SECONDS:
        return tool_command(client, args)
    if args.command == "generate":
        body = dict(
            kind=args.kind,
            prompt=read_text(args.prompt_file, 24000),
            width=args.width,
            height=args.height,
            seed=args.seed,
        )
        if args.kind == "video":
            body.update(seconds=args.seconds, fps=args.fps)
        return client.request("POST", PREFIX + "/generations", body)
    if args.command == "jobs":
        if args.action == "list":
            return client.request("GET", PREFIX + "/generations")
        if args.action == "cancel":
            return client.request("POST", PREFIX + f"/generations/{args.id}/cancel", {})
        return client.request(
            "DELETE" if args.action == "remove" else "GET",
            PREFIX + f"/generations/{args.id}",
        )
    if args.command == "desktop" or args.command == "ui":
        return open_ui(
            client,
            desktop=args.command == "desktop",
            auth_file=getattr(args, "auth_file", DEFAULT_AUTH),
        )
    if args.command == "chat":
        if args.json and args.message is None:
            raise ClientError("json_chat_requires_message", 2)
        policy = chat_policy(args)
        selected_skill = None
        if args.skill:
            from apps.cli.skills import skill_selector

            selected_skill = skill_selector(args.skill)
        attachments = []
        if args.attach:
            from apps.cli.attachments import collect

            attachments = collect(
                client, args.attach, notify=lambda note: print(note, file=sys.stderr)
            )
        if args.message is None and not args.json and sys.stdout.isatty():
            from apps.branding.identity import terminal_logo

            print(terminal_logo())
        messages, carried, offset = [], [], 0
        # The files of the turns answered so far; they stay with the conversation (ADR-252).
        sent_files, told_files = [], set()
        while True:
            text = (
                args.message
                if args.message is not None
                else input("Bạn (/exit để thoát, /detach để bỏ tệp đính kèm): ")
            )
            if text.strip() == "/exit":
                return {"closed": True}
            if args.message is None and text.strip() == DETACH_COMMAND:
                # A local command: it never reaches the server or the conversation.
                if attachments:
                    print(
                        f"Đã bỏ {len(attachments)} tệp đính kèm; lượt sau sẽ không gửi chúng.",
                        file=sys.stderr,
                    )
                    attachments = []
                else:
                    print("Không có tệp đính kèm nào đang chờ gửi.", file=sys.stderr)
                continue
            if args.message is None and not text.strip():
                # An accidental Enter sends nothing; the server would refuse an empty turn.
                continue
            if policy is not None and len(messages) >= 256:
                droppable = policy.get("working_state") or policy.get("evicted_summary")
                if not droppable or policy["pinned_turns"]:
                    raise ClientError("client_history_capacity", 2)
                messages, offset = messages[64:], offset + 32
                LOGGER.info("cli_history_window_dropped pairs=32 offset=%d", offset)
            messages.append(dict(role="user", content=text))
            body = dict(
                messages=messages,
                preset=args.preset,
                context_strategy=args.context_strategy,
            )
            if attachments:
                # Like the web composer, files belong to the turn they were attached to.
                body["attachments"], attachments = attachments, []
            if selected_skill is not None:
                body["skill"] = selected_skill
            if args.workspace is not None:
                body["workspace_id"] = str(args.workspace)
            if policy is not None:
                body["history_policy"] = {
                    **policy,
                    "pinned_turns": [
                        number
                        for number in policy["pinned_turns"]
                        if number <= (len(messages) - 1) // 2
                    ],
                }
                if policy.get("working_state"):
                    body["history_policy"].update(
                        carried_state=[
                            item for item in carried if item["turn"] <= offset
                        ],
                        history_offset=offset,
                    )
                elif policy.get("evicted_summary"):
                    body["history_policy"]["history_offset"] = offset
            again = []
            if sent_files:
                from apps.cli.attachments import earlier_files, json_bytes

                own = body.get("attachments") or []
                again = earlier_files(
                    sent_files, own, text, json_bytes(body), told_files
                )
                if again:
                    body["earlier_files"] = again
            try:
                # A /tool turn gets the tool's bound on top of the answer's, like `aevra <tool>`;
                # a plain turn gets the agent loop's bound, which covers its creation tools.
                result = client.request(
                    "POST", PREFIX + "/chat", body, timeout=chat_seconds(text)
                )
            except ClientError as error:
                for note in artifact_notes(error.artifacts):
                    print(terminal_text(note), file=sys.stderr)
                if args.message is not None:
                    raise
                # Interactive: keep the conversation, drop only the failed turn, like the web.
                messages.pop()
                failed_files = body.get("attachments") or []
                carry = bool(failed_files) and error.code in TRANSIENT_CHAT_FAILURES
                attachments = failed_files if carry else []
                LOGGER.warning(
                    "cli_chat_turn_failed code=%s attachments=%d carried=%s",
                    error.code,
                    len(failed_files),
                    carry,
                )
                print(terminal_text(failed_turn_text(error.code)), file=sys.stderr)
                if carry:
                    print(
                        "Tệp đính kèm của lượt này sẽ được gửi lại ở lượt sau "
                        f"(nhập {DETACH_COMMAND} để bỏ chúng).",
                        file=sys.stderr,
                    )
                elif failed_files:
                    print(
                        f"Đã bỏ {len(failed_files)} tệp đính kèm khỏi hội thoại vì lượt "
                        "này bị từ chối; lượt sau sẽ không gửi chúng. Mở lại với --attach "
                        "nếu cần.",
                        file=sys.stderr,
                    )
                continue
            if args.message is not None:
                if note := cut_note(result):
                    print(note, file=sys.stderr)
                return result
            sent_files += body.get("attachments") or []
            answer = result["result"]["choices"][0]["message"]["content"]
            # Model text may quote fetched pages or files, so it must not drive the terminal.
            print(terminal_text(answer))
            if note := cut_note(result, chat=True):
                print(note, file=sys.stderr)
            # Files an agent step or a /tool command stored this turn, as `aevra <tool>` names them.
            for note in artifact_notes(result.get("artifacts") or []):
                print(terminal_text(note), file=sys.stderr)
            from apps.cli.attachments import unread_note

            if note := unread_note(result.get("context"), again, told_files):
                print(terminal_text(note), file=sys.stderr)
            if policy is not None:
                receipt = result.get("context", {}).get("history_policy", {})
                if policy.get("working_state"):
                    carried = receipt.get("working_state", {}).get("items", carried)
                if receipt.get("evicted_turns"):
                    print(
                        "Context: đã đưa ra ngoài cửa sổ các lượt "
                        + ", ".join(str(n + offset) for n in receipt["evicted_turns"]),
                        file=sys.stderr,
                    )
                dropped = receipt.get("working_state_summary", {}).get("dropped_active")
                if dropped:
                    print(
                        "Working state: đã bỏ các mục ở lượt "
                        + ", ".join(map(str, dropped))
                        + " vì vượt giới hạn 64 mục/32 KiB",
                        file=sys.stderr,
                    )
                if receipt.get("archive"):
                    print(
                        "Context archive (tạm thời): " + receipt["archive"]["id"],
                        file=sys.stderr,
                    )
            messages.append(dict(role="assistant", content=answer))
            if policy is None:
                messages = messages[-22:]
    if args.command == "run":
        from src.application.services.review_output_contract import validate_target

        try:
            validate_target(args.output_contract, args.review_target)
        except ValueError:
            raise ClientError("invalid_review_contract_options", 2) from None
        skill = args.skill
        if skill:
            # Legacy JSON installations only (ADR-210 §5.7): /runs never takes SKILL.md skills.
            rows = client.request("GET", PREFIX + "/skills/installations")
            matches = [
                row["installation_id"]
                for row in rows
                if row["workspace_id"] == str(args.workspace)
                and (row["id"] == skill or row["installation_id"] == skill)
            ]
            if len(matches) != 1:
                raise ClientError("skill_not_found_or_ambiguous", 2)
            skill = matches[0]
        tools = json.loads(read_text(args.tools_file, 32768)) if args.tools_file else []
        payload = dict(
            workspace_id=str(args.workspace),
            task=read_text(args.task_file, 24000),
            skill=skill,
            tools=tools,
            context_strategy=args.context_strategy,
            preset=args.preset,
            max_tokens=args.max_tokens,
        )
        if args.output_contract != "text":
            payload["output_contract"] = args.output_contract
        if args.review_target is not None:
            payload["review_target"] = args.review_target
        result = client.request(
            "POST",
            PREFIX + "/runs",
            payload,
        )
        if args.wait:
            try:
                deadline = time.monotonic() + 125
                while result["state"] not in {
                    "succeeded",
                    "failed",
                    "cancelled",
                    "interrupted",
                }:
                    if time.monotonic() > deadline:
                        client.request(
                            "POST", PREFIX + "/runs/" + result["id"] + "/cancel", {}
                        )
                        raise ClientError("wait_timeout", 7)
                    time.sleep(0.2)
                    result = client.request("GET", PREFIX + "/runs/" + result["id"])
            except KeyboardInterrupt:
                client.request("POST", PREFIX + "/runs/" + result["id"] + "/cancel", {})
                raise
            if result["state"] != "succeeded":
                raise ClientError("task_" + result["state"], 1)
        return result
    if args.command == "context":
        if args.action == "archives":
            return client.request("GET", PREFIX + "/context/archives")
        if args.action in {"recall", "forget"}:
            return client.request(
                "GET" if args.action == "recall" else "DELETE",
                PREFIX + f"/context/archives/{args.id}",
            )
        return client.request("GET", PREFIX + f"/runs/{args.id}").get(
            "context", {"available": False}
        )
    if args.command == "approvals":
        review = client.request("GET", f"/api/v1/approvals/{args.id}")
        if not isinstance(review, dict) or not all(
            isinstance(review.get(key), str) for key in ("state", "scope_digest")
        ):
            raise ClientError("invalid_server_response", 6)
        if args.action == "show":
            return approval_view(review)
        return decide_approval(client, args.id, args.decision, review)
    if args.command == "runs":
        if args.action == "list":
            return client.request("GET", PREFIX + "/runs")
        if args.action == "cancel":
            return client.request("POST", PREFIX + f"/runs/{args.id}/cancel", {})
        return client.request(
            "DELETE" if args.action == "remove" else "GET", PREFIX + f"/runs/{args.id}"
        )
    if args.command == "skills":
        from apps.cli.skills import skills_command

        return skills_command(client, args)
    raise ClientError("unsupported_command", 2)


def main(argv=None):
    """Print reusable output and stable exit codes while suppressing credential-bearing exception details."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    args = parser().parse_args(argv)
    if args.command == "stack":
        from apps.cli.stack import stack_command

        return stack_command(args)
    if args.command == "keys":
        from apps.cli.keys import keys_command

        return keys_command(args)
    try:
        result = execute(args)
        if isinstance(result, str) and not args.json:
            print(terminal_text(result))
        else:
            print(terminal_json(result, indent=None if args.json else 2))
        return 0
    except ClientError as error:
        LOGGER.warning("cli_command_failed code=%s", error.code)
        if isinstance(error.output, str) and not args.json:
            print(terminal_text(error.output))
        elif error.output is not None:
            print(terminal_json(error.output, indent=None if args.json else 2))
        failure = {"error": error.code}
        if error.reason is not None:
            failure["reason"] = error.reason
        print(json.dumps(failure), file=sys.stderr)
        return error.exit_code
    except (httpx.HTTPError, tarfile.TarError):
        LOGGER.warning("cli_asset_dependency_unavailable")
        print('{"error":"asset_dependency_unavailable"}', file=sys.stderr)
        return 6
    except (OSError, ValueError):
        LOGGER.warning("cli_input_or_configuration_failed")
        print('{"error":"invalid_input_or_configuration"}', file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        LOGGER.info("cli_interrupted")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
