"""Run the office creation worker in a networkless, credential-free bwrap namespace (ADR-202 D9).

The same worker verifies office, PDF, SVG and JSON files a code.run program wrote (ADR-209
§8.4); untrusted packages are only ever parsed inside the namespace.

The command is derived from the shared document sandbox: read-only root and code, cleared
environment, all namespaces unshared (no network), uid/gid 65534, and a private bounded
writable /tmp for LibreOffice's profile. Input goes in through the sandbox payload, one JSON
result comes back through a host temporary file. Cancellation stops the namespace at once and
joins it before returning.
"""

import asyncio
import base64
import binascii
import hashlib
import importlib.util
import json
import logging
import os
import re
import struct
import subprocess
import tempfile
from pathlib import Path
import threading
import time

from src.application.services.office_plan_contract import (
    SUFFIX,
    OfficePlanError,
    reject_constant,
    unique_pairs,
    worker_payload,
)
from src.application.services.web_fetch_tasks import finish_owned, spawn_owned
from src.infrastructure.file_verifier import sandbox_command
from src.infrastructure.office_create_worker import (
    FRAME_MAGIC,
    MAX_COMPARE_INPUTS,
    MAX_FRAME_BYTES,
    MAX_OUTPUT_BYTES,
    MAX_SOURCE_BYTES,
    OPEN_SUFFIXES,
)
from src.infrastructure.sandbox_process import Sandbox

LOGGER = logging.getLogger(__name__)
CREATE_SECONDS = 45
CONVERT_SECONDS = 60
VERIFY_SECONDS = 30
TMPFS_BYTES = 512 * 1024 * 1024
MAX_RESULT_BYTES = (MAX_OUTPUT_BYTES + 2) // 3 * 4 + 65536
BWRAP = "/usr/bin/bwrap"
LIBREOFFICE = "/usr/bin/libreoffice"
MAGIC = {
    "docx": b"PK\x03\x04",
    "xlsx": b"PK\x03\x04",
    "pdf": b"%PDF-",
    "pptx": b"PK\x03\x04",
}
VERIFY_SUFFIXES = ("docx", "xlsx", "pptx", "pdf", "svg", "json")
# How long a chat tool waits for a preview conversion to free the single worker slot.
SLOT_WAIT_SECONDS = 65
# Worker codes the host passes on, with their HTTP status.
STATUS = {
    "plan_invalid": 502,
    "plan_image_invalid": 422,
    "plan_too_large": 413,
    "formula_refused": 422,
    "output_rejected": 502,
    "output_formula_refused": 422,
    "output_limits_exceeded": 413,
    "create_failed": 502,
    "create_timeout": 504,
    "create_busy": 429,
    "create_unavailable": 503,
    "create_cleanup_uncertain": 503,
    "convert_failed": 502,
    "convert_timeout": 504,
    "convert_pair_unsupported": 415,
}
# ADR-222 §12.9: worker codes of the open mode (a files-layout output that does not open, H7,
# or equals an input, S5b), and of a copy that holds a link or chart data its source does not
# (ADR-202 D13). They surface as output_rejected with this reason, so no public status code
# is added.
OPEN_REFUSALS = {
    "output_unreadable": "unreadable",
    "output_no_change": "no_change",
    "output_active_content": "active_content",
}


class OfficeWorkerError(Exception):
    """Carry one finite creation or conversion code and its HTTP status."""

    def __init__(self, code):
        """Keep the public code and status."""
        self.code = code if code in STATUS else "create_failed"
        self.status = STATUS[self.code]
        super().__init__(self.code)


class OfficeOutputRefused(OfficeWorkerError):
    """An open-mode refusal: code output_rejected with a finite reason (ADR-222 §12.9)."""

    def __init__(self, reason):
        """Keep output_rejected and the reason."""
        super().__init__("output_rejected")
        self.reason = reason


def ready(kind):
    """Report whether this process can run the worker for one output kind or for conversion."""
    if not (os.path.isfile(BWRAP) and os.access(BWRAP, os.X_OK)):
        return False
    if kind in ("docx", "form"):
        return importlib.util.find_spec("docx") is not None
    if kind == "xlsx":
        return importlib.util.find_spec("openpyxl") is not None
    if kind == "pptx":
        return importlib.util.find_spec("pptx") is not None
    if kind == "convert":
        return os.path.isfile(LIBREOFFICE) and os.access(LIBREOFFICE, os.X_OK)
    return True


def worker_command(arguments):
    """Derive the worker command: shared sandbox plus a private writable /tmp, nobody uid and fonts."""
    command = sandbox_command(
        [
            "/venv/bin/python",
            "-m",
            "src.infrastructure.office_create_worker",
            *arguments,
        ]
    )
    index = command.index("--tmpfs")
    assert command[index + 1] == "/tmp"
    command[index:index] = ["--size", str(TMPFS_BYTES), "--perms", "1777"]
    index = command.index("--remount-ro")
    assert command[index + 1] == "/tmp"
    del command[index : index + 2]
    index = command.index("--remount-ro")
    assert command[index + 1] == "/"
    # The outlines of the icons of a deck: public data, the one file beside the code it needs.
    icons = "configs/deck_icons.json"
    extra = ["--dir", "/app/configs", "--ro-bind"]
    extra += [str(Path(__file__).resolve().parents[2] / icons), f"/app/{icons}"]
    extra += ["--dir", "/etc"]
    for path in ("/etc/fonts", "/etc/libreoffice"):
        if os.path.isdir(path):
            extra += ["--ro-bind", path, path]
    extra += [
        "--uid",
        "65534",
        "--gid",
        "65534",
        "--setenv",
        "HOME",
        "/tmp",
        "--setenv",
        "SAL_USE_VCLPLUGIN",
        "svp",
        "--setenv",
        "XDG_CACHE_HOME",
        "/tmp/cache",
        "--setenv",
        "XDG_CONFIG_HOME",
        "/tmp/config",
        "--setenv",
        "TMPDIR",
        "/tmp",
    ]
    command[index:index] = extra
    return command


def supervise(command, source, seconds, stop, timeout_code):
    """Own one sandbox until its namespace is gone; return its bounded stdout bytes."""
    deadline = time.monotonic() + seconds
    status = "abort"
    with tempfile.TemporaryFile() as output:
        try:
            sandbox = Sandbox(
                command,
                stdin=source,
                stdout=output,
                stderr=subprocess.DEVNULL,
                env={},
                close_fds=True,
                start_new_session=True,
            )
        except OSError:
            raise OfficeWorkerError("create_unavailable") from None
        try:
            while True:
                if stop.is_set():
                    status = "cancelled"
                    raise OfficeWorkerError("create_failed")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    status = "timeout"
                    raise OfficeWorkerError(timeout_code)
                try:
                    code = sandbox.process.wait(timeout=min(0.05, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
            status = "exit"
        finally:
            retired = sandbox.retire(status)
            LOGGER.info("office_worker_namespace_joined status=%s", status)
        if not retired:
            raise OfficeWorkerError("create_cleanup_uncertain")
        if code != 0:
            raise OfficeWorkerError("create_failed")
        output.seek(0)
        data = output.read(MAX_RESULT_BYTES + 1)
    if len(data) > MAX_RESULT_BYTES:
        raise OfficeWorkerError("output_limits_exceeded")
    return data


def parse_result(raw, suffix):
    """Accept one worker result: an allowed error code, or content bound to its digest and namespace."""
    try:
        value = json.loads(
            raw, object_pairs_hook=unique_pairs, parse_constant=reject_constant
        )
    except (ValueError, UnicodeError, RecursionError):
        raise OfficeWorkerError("create_failed") from None
    if type(value) is dict and set(value) == {"error"}:
        raise OfficeWorkerError(value["error"] if type(value["error"]) is str else "")
    if type(value) is not dict or set(value) != {
        "content",
        "sha256",
        "checks",
        "uid",
        "gid",
        "effective_capabilities",
        "network_routes",
    }:
        raise OfficeWorkerError("create_failed")
    if (
        value["uid"] != 65534
        or value["gid"] != 65534
        or value["effective_capabilities"] != "0000000000000000"
        or value["network_routes"] != 0
        or type(value["checks"]) is not dict
        or type(value["content"]) is not str
        or len(value["content"]) > MAX_RESULT_BYTES
    ):
        raise OfficeWorkerError("create_failed")
    try:
        content = base64.b64decode(value["content"], validate=True)
    except (ValueError, binascii.Error):
        raise OfficeWorkerError("create_failed") from None
    if (
        not 1 <= len(content) <= MAX_OUTPUT_BYTES
        or hashlib.sha256(content).hexdigest() != value["sha256"]
        or not content.startswith(MAGIC.get(suffix, b""))
    ):
        raise OfficeWorkerError("create_failed")
    checks = {
        key: item
        for key, item in value["checks"].items()
        if type(key) is str and re.fullmatch(r"[a-z_]{1,32}", key) and type(item) is int
    }
    return content, checks


def parse_verify_result(raw, suffix):
    """Accept one verify result: an allowed error code, or the checks of the named suffix."""
    try:
        value = json.loads(
            raw, object_pairs_hook=unique_pairs, parse_constant=reject_constant
        )
    except (ValueError, UnicodeError, RecursionError):
        raise OfficeWorkerError("create_failed") from None
    if type(value) is dict and set(value) == {"error"}:
        if value["error"] in OPEN_REFUSALS:
            raise OfficeOutputRefused(OPEN_REFUSALS[value["error"]])
        raise OfficeWorkerError(value["error"] if type(value["error"]) is str else "")
    if type(value) is not dict or set(value) != {
        "verified",
        "checks",
        "uid",
        "gid",
        "effective_capabilities",
        "network_routes",
    }:
        raise OfficeWorkerError("create_failed")
    if (
        value["verified"] != suffix
        or value["uid"] != 65534
        or value["gid"] != 65534
        or value["effective_capabilities"] != "0000000000000000"
        or value["network_routes"] != 0
        or type(value["checks"]) is not dict
    ):
        raise OfficeWorkerError("create_failed")
    return {
        key: item
        for key, item in value["checks"].items()
        if type(key) is str and re.fullmatch(r"[a-z_]{1,32}", key) and type(item) is int
    }


def open_payload(content, inputs):
    """Frame the output and the inputs it is compared with (office_create_worker.read_frames).

    Inputs that are not bytes, are empty, or would pass the worker's total cap are left
    out (they are then never reported as unchanged), at most MAX_COMPARE_INPUTS of them.
    """
    bodies, total = [content], len(content)
    for item in inputs or ():
        if len(bodies) > MAX_COMPARE_INPUTS:
            break
        if type(item) is not bytes or not item or total + len(item) > MAX_FRAME_BYTES:
            continue
        bodies.append(item)
        total += len(item)
    return (
        FRAME_MAGIC
        + bytes([len(bodies)])
        + struct.pack(f"<{len(bodies)}Q", *(len(body) for body in bodies))
        + b"".join(bodies)
    )


class OfficeWorker:
    """Run one creation or conversion at a time and join its namespace on cancellation.

    A held slot is waited for at most ``slot_wait`` seconds: chat tools are already serialized
    by the CORE admission, so the only other holder is a short preview conversion, which never
    waits for admission; waiting therefore cannot deadlock and a plan already written is not
    thrown away. The preview itself checks the slot first and refuses at once.
    """

    def __init__(self, command=worker_command, slot_wait=SLOT_WAIT_SECONDS):
        """Keep the command builder (tests replace it), an idle slot and the wait bound."""
        self.command = command
        self.slot = asyncio.Lock()
        self.slot_wait = slot_wait

    async def acquire(self):
        """Take the slot, waiting a bounded time for a preview conversion to finish."""
        if self.slot.locked() and self.slot_wait <= 0:
            raise OfficeWorkerError("create_busy")
        try:
            async with asyncio.timeout(max(self.slot_wait, 0.001)):
                await self.slot.acquire()
        except TimeoutError:
            raise OfficeWorkerError("create_busy") from None

    async def run(
        self, arguments, source, seconds, suffix, timeout_code, parse=parse_result
    ):
        """Run the worker in a thread; a cancelled caller stops and joins it before re-raising."""
        await self.acquire()
        try:
            stop = threading.Event()
            task = spawn_owned(
                asyncio.to_thread(
                    supervise,
                    self.command(arguments),
                    source,
                    seconds,
                    stop,
                    timeout_code,
                )
            )
            try:
                raw = await asyncio.shield(task)
            except asyncio.CancelledError:
                stop.set()
                try:
                    await finish_owned(task)
                except Exception:
                    pass
                LOGGER.info("office_worker_cancelled_joined")
                raise
        finally:
            self.slot.release()
        return parse(raw, suffix)

    async def create(self, kind, plan, images=()):
        """Render one decoded plan (as CORE wrote it; the worker validates it again) to verified bytes."""
        try:
            payload = worker_payload(kind, plan, images)
        except OfficePlanError as error:
            raise OfficeWorkerError(error.code) from None
        with tempfile.TemporaryFile() as source:
            source.write(payload)
            source.seek(0)
            content, checks = await self.run(
                ["create"], source, CREATE_SECONDS, SUFFIX[kind], "create_timeout"
            )
        LOGGER.info("office_create_completed kind=%s bytes=%d", kind, len(content))
        return content, checks

    async def verify(self, content, suffix, *, open_check=False, inputs=()):
        """Verify untrusted bytes as one file type inside the sandbox; return the checks record.

        ``open_check`` (ADR-222 §12.9, docx/xlsx/pptx only): the worker also opens the file
        with its library (``output_unreadable``) and compares it with ``inputs``, the user's
        files of that type (``output_no_change``); ``"copy"``: the file is an edited copy, so
        what of its one input it lost is always counted. ``inputs`` alone only say what the output
        may keep of them (ADR-202 D13). Without either the argv and stdin are as before.
        """
        if suffix not in VERIFY_SUFFIXES or type(content) is not bytes or not content:
            raise OfficeWorkerError("output_rejected")
        if len(content) > MAX_SOURCE_BYTES:
            raise OfficeWorkerError("output_limits_exceeded")
        arguments, payload = ["verify", suffix], content
        framed = suffix in OPEN_SUFFIXES and (open_check or bool(inputs))
        if framed:
            mode = "copy" if open_check == "copy" else "open"
            arguments.append(mode if open_check else "sources")
            payload = open_payload(content, inputs)
        with tempfile.TemporaryFile() as source:
            source.write(payload)
            source.seek(0)
            checks = await self.run(
                arguments,
                source,
                VERIFY_SECONDS,
                suffix,
                "create_timeout",
                parse=parse_verify_result,
            )
        if framed:
            LOGGER.info(
                "office_verify_completed suffix=%s bytes=%d open=%d compared=%d",
                suffix,
                len(content),
                bool(open_check),
                payload[len(FRAME_MAGIC)] - 1,
            )
        else:
            LOGGER.info(
                "office_verify_completed suffix=%s bytes=%d", suffix, len(content)
            )
        return checks

    async def convert(self, source, source_suffix, target):
        """Convert one verified file (an open regular file) to the target suffix."""
        content, checks = await self.run(
            ["convert", source_suffix, target],
            source,
            CONVERT_SECONDS,
            target,
            "convert_timeout",
        )
        LOGGER.info(
            "office_convert_completed source=%s target=%s bytes=%d",
            source_suffix,
            target,
            len(content),
        )
        return content, checks
