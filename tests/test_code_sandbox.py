"""Pin the code.run sandbox contract: policy, command, framing, statuses and readiness (ADR-209 §5)."""

import asyncio
import hashlib
import json
import os
from dataclasses import asdict

import pytest

from scripts import setup_code_venv
from src.infrastructure import code_sandbox
from src.infrastructure.code_sandbox import (
    CodePolicy,
    CodeRunError,
    CodeRunner,
    check_inputs,
    exit_status,
    parse_results,
    readiness,
    sandbox_command,
    venv_reason,
)
from tests.code_run_support import make_minimal_venv, requires_sandbox

MIB = 1024 * 1024


def test_policy_values_are_pinned():
    assert asdict(CodePolicy()) == {
        "code_chars": 12000,
        "code_bytes": 49152,
        "max_input_files": 10,
        "max_input_file_bytes": 50 * MIB,
        "max_input_total_bytes": 52 * MIB,
        "wall_seconds": 30,
        "cpu_soft_seconds": 20,
        "cpu_hard_seconds": 25,
        "address_space_bytes": 2147483648,
        "file_size_bytes": 52 * MIB,
        "file_descriptors": 128,
        "threads": 64,
        "work_tmpfs_bytes": 100663296,
        "stdout_capture": 65536,
        "stderr_capture": 16384,
        "max_output_files": 4,
        "max_output_file_bytes": 50 * MIB,
        "max_output_total_bytes": 52 * MIB,
        "max_out_entries": 64,
        "slot_wait_seconds": 35,
        "probe_seconds": 15,
    }
    from src.infrastructure.artifact_store import MAX_RUN_ARTIFACTS

    assert CodePolicy().max_output_files == MAX_RUN_ARTIFACTS
    # Two turns may run a program at once: the second waits for the whole first one.
    assert CodePolicy().slot_wait_seconds > CodePolicy().wall_seconds


def test_worker_limits_match_the_policy():
    from scripts import code_sandbox_worker as worker

    policy = CodePolicy()
    assert worker.MAX_OUTPUT_FILES == policy.max_output_files
    assert worker.MAX_OUTPUT_FILE_BYTES == policy.max_output_file_bytes
    assert worker.MAX_OUT_ENTRIES == policy.max_out_entries


def test_command_is_pinned(tmp_path):
    venv = tmp_path / "venv"
    (venv / "share" / "mpl").mkdir(parents=True)
    (venv / "share" / "mpl" / "fontlist-v1.json").write_text("{}")
    real = os.path.realpath(venv)
    command = sandbox_command(
        CodePolicy(),
        venv,
        code_fd=10,
        worker_fd=11,
        filter_fd=12,
        results_fd=13,
        inputs=((14, "a.csv"), (15, "b.xlsx")),
    )
    fonts = (
        ["--ro-bind", "/etc/fonts", "/etc/fonts"] if os.path.isdir("/etc/fonts") else []
    )
    expected = [
        "/usr/bin/bwrap",
        "--unshare-all", "--unshare-user", "--disable-userns", "--assert-userns-disabled",
        "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--clearenv",
        "--uid", "65534", "--gid", "65534",
        "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
        "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
        "--dir", "/etc", *fonts,
        "--ro-bind", real, "/opt/venv",
        "--ro-bind-data", "11", "/opt/aevra/worker.py",
        "--proc", "/proc", "--dev", "/dev", "--remount-ro", "/dev",
        "--size", "100663296", "--perms", "0777", "--tmpfs", "/work",
        "--perms", "0777", "--dir", "/work/out", "--perms", "0777", "--dir", "/work/tmp",
        "--dir", "/work/in",
        "--perms", "0777", "--dir", "/work/tmp/mpl",
        "--ro-bind", f"{real}/share/mpl/fontlist-v1.json", "/work/tmp/mpl/fontlist-v1.json",
        "--ro-bind-data", "10", "/work/main.py",
        "--ro-bind-data", "14", "/work/in/a.csv",
        "--ro-bind-data", "15", "/work/in/b.xlsx",
        "--remount-ro", "/", "--chdir", "/work",
        "--setenv", "PATH", "/opt/venv/bin:/usr/bin", "--setenv", "LANG", "C.UTF-8",
        "--setenv", "HOME", "/work/tmp", "--setenv", "TMPDIR", "/work/tmp",
        "--setenv", "MPLBACKEND", "Agg", "--setenv", "MPLCONFIGDIR", "/work/tmp/mpl",
        "--setenv", "XDG_CACHE_HOME", "/work/tmp/cache",
        "--setenv", "OPENBLAS_NUM_THREADS", "1", "--setenv", "OMP_NUM_THREADS", "1",
        "--setenv", "MKL_NUM_THREADS", "1", "--setenv", "NUMEXPR_MAX_THREADS", "1",
        "--setenv", "PYTHONHASHSEED", "0", "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
        "--setenv", "MALLOC_ARENA_MAX", "2",
        "--seccomp", "12",
        "--",
        "/usr/bin/prlimit", "--as=2147483648", "--cpu=20:25", "--fsize=54525952",
        "--nofile=128", "--nproc=64", "--core=0",
        "--",
        "/opt/venv/bin/python", "-I", "-B", "-X", "utf8", "/opt/aevra/worker.py",
        "--results-fd", "13",
    ]  # fmt: skip
    assert command == expected
    # No host path but the venv and its font cache, and no network or home mount.
    assert not any(item.startswith("/home") for item in command if real not in item)
    assert "--share-net" not in command and "--bind" not in command


def test_command_without_font_cache_has_no_mpl_bind(tmp_path):
    command = sandbox_command(
        CodePolicy(), tmp_path, code_fd=3, worker_fd=4, filter_fd=5, results_fd=6
    )
    # Only the MPLCONFIGDIR value names the folder; no font cache is bound into it.
    assert command.count("/work/tmp/mpl") == 1
    assert command.count("--ro-bind-data") == 2


def frame(name, data):
    return json.dumps({"name": name, "size": len(data)}).encode() + b"\n" + data


END = b'{"end": true, "skipped": 0}\n'


def test_parse_results_accepts_strict_frames():
    files, skipped, opened = parse_results(
        frame("a.png", b"\x89PNG") + frame("b.csv", b"x\n") + END, CodePolicy()
    )
    assert files == (("a.png", b"\x89PNG"), ("b.csv", b"x\n"))
    assert skipped == 0 and opened is None
    assert parse_results(b'{"end": true, "skipped": 3}\n', CodePolicy())[:2] == ((), 3)
    told = b'{"end": true, "skipped": 0, "opened": ["a.csv"]}\n'
    assert parse_results(told, CodePolicy()) == ((), 0, ("a.csv",))


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        frame("a.png", b"x"),
        END + END,
        END + b"x",
        frame("a.png", b"x") + END + frame("b.png", b"y"),
        b'{"name": "a", "size": 0}\n' + END,
        b'{"name": "a", "size": -1}\n' + END,
        b'{"name": "a", "size": 5}\nab' + END,
        b'{"name": "a", "size": 1, "x": 1}\na' + END,
        b'{"name": 1, "size": 1}\na' + END,
        b'{"name": "", "size": 1}\na' + END,
        json.dumps({"name": "a" * 256, "size": 1}).encode() + b"\na" + END,
        b'{"end": false, "skipped": 0}\n',
        b'{"end": true, "skipped": -1}\n',
        b'{"end": true}\n',
        b'{"end": true, "skipped": 0, "opened": "a"}\n',
        b'{"end": true, "skipped": 0, "opened": [1]}\n',
        b"[1]\n" + END,
        b"\xff\n" + END,
        b'{"name": "a", "size": 20971521}\n' + END,
        b"".join(frame(f"{n}.txt", b"x") for n in range(5)) + END,
    ],
    ids=lambda raw: hashlib.sha256(raw).hexdigest()[:12],
)
def test_parse_results_refuses_everything_else(raw):
    with pytest.raises(CodeRunError) as error:
        parse_results(raw, CodePolicy())
    assert error.value.code == "code_output_invalid"


def test_parse_results_enforces_the_total():
    policy = CodePolicy(max_output_total_bytes=10, max_output_file_bytes=8)
    with pytest.raises(CodeRunError):
        parse_results(frame("a", b"x" * 6) + frame("b", b"y" * 6) + END, policy)
    assert len(parse_results(frame("a", b"x" * 6) + END, policy)[0]) == 1


@pytest.mark.parametrize(
    ("code", "status"),
    [
        (0, ("completed", None)),
        (1, ("error", None)),
        (3, ("memory_limit", None)),
        (4, ("error", "code_worker_protocol")),
        (152, ("cpu_limit", None)),
        (-24, ("cpu_limit", None)),
        (137, ("cpu_limit", None)),
        (2, ("error", None)),
        (139, ("error", None)),
    ],
)
def test_exit_status_mapping(code, status):
    assert exit_status(code) == status


def test_check_inputs_bounds_and_names():
    policy = CodePolicy(max_input_file_bytes=4, max_input_total_bytes=6)
    assert check_inputs(policy, [("a.csv", b"1")]) == (("a.csv", b"1"),)
    for inputs, code in [
        ([("a.csv", b"12345")], "code_input_too_large"),
        ([("a.csv", b"1234"), ("b.csv", b"123")], "code_input_too_large"),
        ([("a.csv", b"1"), ("a.csv", b"2")], "code_input_invalid"),
        ([("../a.csv", b"1")], "code_input_invalid"),
        ([("a\x00.csv", b"1")], "code_input_invalid"),
        ([("CON.txt", b"1")], "code_input_invalid"),
        ([("noext", b"1")], "code_input_invalid"),
        ([("a.csv", "text")], "code_input_invalid"),
        ([(f"{n}.csv", b"1") for n in range(11)], "code_input_invalid"),
    ]:
        with pytest.raises(CodeRunError) as error:
            check_inputs(policy, inputs)
        assert error.value.code == code, inputs


def test_code_bounds():
    policy = CodePolicy()
    with pytest.raises(ValueError):
        code_sandbox.check_code(policy, "   ")
    with pytest.raises(ValueError):
        code_sandbox.check_code(policy, "x" * 12001)
    with pytest.raises(ValueError):
        code_sandbox.check_code(policy, "\U0001f600" * 6001)
    with pytest.raises(ValueError):
        code_sandbox.check_code(policy, "print('\ud800')")
    assert code_sandbox.check_code(policy, "print(1)") == b"print(1)"


# --- E15 readiness ---------------------------------------------------------------------------


@requires_sandbox
def test_readiness_reasons(tmp_path):
    lock = tmp_path / "requirements.lock"
    lock.write_text("numpy==1\n")
    assert readiness(tmp_path / "absent", lock=lock) == (False, "venv_missing")
    venv = make_minimal_venv(tmp_path / "venv")
    assert readiness(venv, lock=lock) == (False, "venv_stale")
    assert readiness(venv, verify_manifest=False, lock=lock) == (True, "ready")
    manifest = venv / "aevra-code-venv.json"
    manifest.write_text(
        json.dumps({"schema": 1, "lock_sha256": hashlib.sha256(b"other").hexdigest()})
    )
    os.chmod(manifest, 0o644)
    assert readiness(venv, lock=lock) == (False, "venv_stale")
    manifest.write_text(
        json.dumps(
            {"schema": 1, "lock_sha256": hashlib.sha256(lock.read_bytes()).hexdigest()}
        )
    )
    assert readiness(venv, lock=lock) == (True, "ready")
    os.chmod(venv / "lib", 0o777)
    assert readiness(venv, lock=lock) == (False, "venv_unsafe")
    os.chmod(venv / "lib", 0o755)
    os.chmod(manifest, 0o666)
    assert venv_reason(venv, lock=lock) == "venv_unsafe"
    os.chmod(manifest, 0o644)
    python = venv / "bin" / "python"
    python.unlink()
    python.symlink_to("/bin/sh")
    assert readiness(venv, lock=lock) == (False, "venv_unsafe")


def test_readiness_platform_and_tools(monkeypatch, tmp_path):
    monkeypatch.setattr(code_sandbox.platform, "machine", lambda: "aarch64")
    assert readiness(tmp_path) == (False, "platform_unsupported")
    monkeypatch.setattr(code_sandbox.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(code_sandbox, "BWRAP", str(tmp_path / "bwrap"))
    assert readiness(tmp_path) == (False, "bwrap_missing")


def test_runner_refuses_until_probed_and_after_close(tmp_path):
    async def scenario():
        runner = CodeRunner(tmp_path / "absent", verify_manifest=False)
        assert (runner.ready, runner.reason) == (False, "probe_pending")
        with pytest.raises(CodeRunError) as error:
            await runner.run("print(1)")
        assert error.value.code == "code_run_unavailable"
        assert await runner.probe() is False
        assert runner.reason == "venv_missing"
        await runner.close()
        assert (runner.ready, runner.reason) == (False, "disabled")

    asyncio.run(scenario())


def test_reasons_are_finite():
    assert code_sandbox.REASONS >= {
        "disabled",
        "platform_unsupported",
        "bwrap_missing",
        "prlimit_missing",
        "venv_missing",
        "venv_unsafe",
        "venv_stale",
        "seccomp_unsupported",
        "probe_failed",
    }


# --- setup script ----------------------------------------------------------------------------


def test_setup_helpers(tmp_path, monkeypatch):
    lock = tmp_path / "lock"
    lock.write_bytes(b"pinned\n")
    assert setup_code_venv.lock_sha256(lock) == hashlib.sha256(b"pinned\n").hexdigest()
    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "sub" / "f").write_text("x")
    (tree / "link").symlink_to("sub")
    setup_code_venv.make_read_only(tree)
    assert oct(os.stat(tree / "sub").st_mode & 0o777) == "0o555"
    assert os.stat(tree / "sub" / "f").st_mode & 0o222 == 0
    setup_code_venv.remove_tree(tree)
    assert not tree.exists()
    monkeypatch.setenv("ASSISTANT_CODE_VENV", str(tmp_path / "v"))
    assert setup_code_venv.target_path() == tmp_path / "v"
    assert setup_code_venv.target_path(str(tmp_path / "w")) == tmp_path / "w"


def test_setup_refuses_root(monkeypatch, tmp_path):
    monkeypatch.setattr(setup_code_venv.os, "geteuid", lambda: 0)
    with pytest.raises(SystemExit):
        setup_code_venv.build(tmp_path / "v")


def test_committed_lock_pins_every_package_with_hashes():
    text = setup_code_venv.LOCK.read_text()
    pins = [
        line for line in text.splitlines() if "==" in line and not line.startswith("#")
    ]
    names = {line.split("==")[0] for line in pins}
    assert {
        "numpy",
        "pandas",
        "sympy",
        "openpyxl",
        "python-docx",
        "python-pptx",
        "reportlab",
        "matplotlib",
    } <= names
    assert all(line.rstrip().endswith("\\") for line in pins)
    assert text.count("--hash=sha256:") >= len(pins)
