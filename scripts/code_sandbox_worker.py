"""Run one model-written program inside the code.run sandbox and frame its output files (ADR-209 §5.5).

Trusted but not a security boundary: the program runs in this same process and may tamper
with the collector. The host trusts nothing it receives; the namespace, seccomp, rlimits and
the host verifier are the boundary. This module never configures logging, so the only text
on stderr is the program's own output or its traceback.
"""

import json
import os
import runpy
import stat
import sys
import traceback

MAIN = "/work/main.py"
# ADR-222 §10: the host binds the office helper library here in the files layout only.
LIB = "/opt/aevra/lib"
OUT = "/work/out"
WORK = "/work"
IN = "/work/in"
# The name of a chart the program drew but never saved (ADR-230 §18).
CHART = "bieu-do"
MAX_OUT_ENTRIES = 64
MAX_OUTPUT_FILES = 4
MAX_OUTPUT_FILE_BYTES = 20 * 1024 * 1024
CHUNK = 1 << 16


def write_all(descriptor, data):
    """Write every byte or raise OSError."""
    view = memoryview(data)
    while view:
        count = os.write(descriptor, view)
        if count <= 0:
            raise OSError("short write")
        view = view[count:]


def read_regular(name):
    """Return the bytes of one regular file directly in OUT, or None to skip it."""
    path = os.path.join(OUT, name)
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_OUTPUT_FILE_BYTES:
        return None
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
            or opened.st_size != info.st_size
        ):
            return None
        chunks, total = [], 0
        while total <= opened.st_size:
            chunk = os.read(descriptor, CHUNK)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        data = b"".join(chunks)
        return data if len(data) == opened.st_size else None
    except OSError:
        return None
    finally:
        os.close(descriptor)


def host_input(name, device):
    """True for an entry of OUT on another device: a host input bound there read-only (ADR-222)."""
    try:
        return os.lstat(os.path.join(OUT, name)).st_dev != device
    except OSError:
        return False


def collect(results):
    """Frame at most MAX_OUTPUT_FILES regular files of OUT onto the results descriptor.

    Host inputs bound read-only into OUT (the files layout) are not outputs and not counted.
    """
    skipped = 0
    try:
        device = os.lstat(OUT).st_dev
        names = sorted(name for name in os.listdir(OUT) if not host_input(name, device))
    except OSError:
        names = []
    if len(names) > MAX_OUT_ENTRIES:
        skipped += len(names) - MAX_OUT_ENTRIES
        names = names[:MAX_OUT_ENTRIES]
    kept = 0
    for name in names:
        if kept >= MAX_OUTPUT_FILES:
            skipped += 1
            continue
        try:
            name.encode("utf-8")
        except UnicodeEncodeError:
            skipped += 1
            continue
        data = read_regular(name)
        if not data:
            skipped += 1
            continue
        header = json.dumps({"name": name, "size": len(data)})
        write_all(results, header.encode("ascii") + b"\n")
        write_all(results, data)
        kept += 1
    write_all(results, json.dumps({"end": True, "skipped": skipped}).encode() + b"\n")


def link_inputs():
    """Let the program open an input by its plain name in the data layout's working directory."""
    for name in os.listdir(IN):
        try:
            os.symlink(os.path.join(IN, name), os.path.join(WORK, name))
        except OSError:
            continue


def keep_work_files():
    """Move files the program saved by plain name from its working directory to OUT."""
    device = os.lstat(OUT).st_dev
    for name in sorted(os.listdir(WORK))[:MAX_OUT_ENTRIES]:
        path, target = os.path.join(WORK, name), os.path.join(OUT, name)
        info = os.lstat(path)
        # The program itself is a read-only mount on another device.
        if not stat.S_ISREG(info.st_mode) or info.st_dev != device:
            continue
        if not os.path.lexists(target):
            os.rename(path, target)


def keep_figures():
    """Save the figures still open when a program drew charts and saved no file at all."""
    pyplot = sys.modules.get("matplotlib.pyplot")
    if pyplot is None or os.listdir(OUT):
        return
    for position, number in enumerate(pyplot.get_fignums()[:MAX_OUTPUT_FILES], start=1):
        name = CHART if position == 1 else f"{CHART}-{position}"
        pyplot.figure(number).savefig(
            os.path.join(OUT, name + ".png"), dpi=150, bbox_inches="tight"
        )


def quietly(step):
    """Run one convenience step; a failure never changes the program's own result."""
    try:
        step()
    except BaseException:
        pass


def main(argv):
    """Run the program, then collect its output files; return the worker exit code."""
    os.umask(0o077)
    if len(argv) != 3 or argv[1] != "--results-fd":
        return 4
    try:
        results = int(argv[2])
    except ValueError:
        return 4
    try:
        # Line-buffered, so output printed before a timeout or a kill still reaches the host.
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass
    if os.path.isdir(LIB):
        sys.path.append(LIB)
    # The files layout starts in OUT and already has its inputs and outputs there.
    data_layout = os.getcwd() == WORK
    if data_layout:
        quietly(link_inputs)
    status = 0
    try:
        try:
            runpy.run_path(MAIN, run_name="__main__")
        except SystemExit as error:
            if error.code not in (None, 0):
                status = 1
                if isinstance(error.code, str):
                    print(error.code, file=sys.stderr)
        except MemoryError:
            status = 3
            print("MemoryError", file=sys.stderr)
        except BaseException as error:
            status = 1
            # Start the traceback at the program's own frame, past runpy and this worker.
            frame = error.__traceback__
            while frame is not None and frame.tb_frame.f_code.co_filename != MAIN:
                frame = frame.tb_next
            traceback.print_exception(type(error), error, frame, limit=8)
    finally:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except BaseException:
            pass
        if data_layout:
            quietly(keep_work_files)
            if status == 0:
                quietly(keep_figures)
        try:
            collect(results)
        except BaseException:
            pass
    return status


if __name__ == "__main__":
    code = main(sys.argv)
    # Skip interpreter teardown: the program may have left threads or handlers behind.
    os._exit(code)
