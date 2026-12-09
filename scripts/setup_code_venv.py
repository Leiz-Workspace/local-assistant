"""Build the pinned read-only code.run venv from the committed lock (ADR-209 §5.6).

Stdlib only; calls ``uv``. The target is ``$ASSISTANT_CODE_VENV`` or
``~/.local/share/aevra/code-venv``. A new venv is built next to the target, bound to the
lock's SHA-256 by a manifest, made read-only, then swapped in; the previous one is kept as
``<target>.previous`` for rollback. Never prints environment values; refuses to run as root.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "configs" / "code-venv" / "requirements.lock"
MANIFEST = "aevra-code-venv.json"
PYTHON = "/usr/bin/python3.12"
DEFAULT_TARGET = Path.home() / ".local" / "share" / "aevra" / "code-venv"


def lock_sha256(path=LOCK):
    """Return the SHA-256 of the committed lock file."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def target_path(argument=None):
    """Resolve the venv target from the argument, the environment, or the default."""
    value = argument or os.environ.get("ASSISTANT_CODE_VENV") or str(DEFAULT_TARGET)
    return Path(value).expanduser().absolute()


def run(command):
    """Run one setup command with a minimal environment; output goes to the terminal."""
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(Path.home()),
        "UV_PYTHON_DOWNLOADS": "never",
        "LANG": "C.UTF-8",
    }
    subprocess.run([str(item) for item in command], check=True, env=environment)


def make_read_only(root):
    """Remove every write bit below ``root``; directories become 0555."""
    for directory, names, files in os.walk(root, topdown=False):
        for name in files:
            path = os.path.join(directory, name)
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                continue
            os.chmod(path, stat.S_IMODE(info.st_mode) & ~0o222)
        for name in names:
            path = os.path.join(directory, name)
            if not os.path.islink(path):
                os.chmod(path, 0o555)
    os.chmod(root, 0o555)


def make_writable(root):
    """Give the owner write access again so an old venv can be removed."""
    for directory, names, _ in os.walk(root):
        os.chmod(directory, 0o755)
        for name in names:
            path = os.path.join(directory, name)
            if not os.path.islink(path):
                os.chmod(path, 0o755)


def remove_tree(path):
    """Remove a (possibly read-only) venv tree."""
    if not os.path.lexists(path):
        return
    make_writable(path)
    shutil.rmtree(path)


def python_version(python):
    """Return the venv interpreter's version as x.y.z."""
    result = subprocess.run(
        [
            str(python),
            "-I",
            "-c",
            "import sys;print('.'.join(map(str,sys.version_info[:3])))",
        ],
        check=True,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin"},
    )
    return result.stdout.strip()


def build(target, *, lock=LOCK, python=PYTHON, uv="uv"):
    """Build, verify and swap in a new venv; return the manifest written."""
    if os.geteuid() == 0:
        raise SystemExit("refusing to run as root")
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_name(f"{target.name}.new-{os.getpid()}")
    remove_tree(staging)
    try:
        run([uv, "venv", "--python", python, "--no-python-downloads", staging])
        interpreter = staging / "bin" / "python"
        run(
            [
                uv,
                "pip",
                "sync",
                "--python",
                interpreter,
                "--require-hashes",
                "--only-binary",
                ":all:",
                lock,
            ]
        )
        run([interpreter, "-I", "-m", "compileall", "-q", staging / "lib"])
        # Build the matplotlib font cache once, so a run does not rebuild it every time.
        cache = staging / "share" / "mpl"
        cache.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                str(interpreter),
                "-I",
                "-c",
                "import matplotlib; matplotlib.use('Agg'); import matplotlib.pyplot",
            ],
            check=True,
            env={"PATH": "/usr/bin", "MPLCONFIGDIR": str(cache), "HOME": str(cache)},
        )
        manifest = {
            "schema": 1,
            "lock_sha256": lock_sha256(lock),
            "python": python_version(interpreter),
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        (staging / MANIFEST).write_text(
            json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8"
        )
        make_read_only(staging)
    except BaseException:
        remove_tree(staging)
        raise
    previous = target.with_name(target.name + ".previous")
    if os.path.lexists(target):
        remove_tree(previous)
        os.rename(target, previous)
    os.rename(staging, target)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--target", help="venv directory (default: see module doc)")
    parser.add_argument("--uv", default=shutil.which("uv") or "uv")
    args = parser.parse_args(argv)
    target = target_path(args.target)
    manifest = build(target, uv=args.uv)
    print(
        f"code venv ready: python={manifest['python']} lock_sha256={manifest['lock_sha256'][:12]}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
