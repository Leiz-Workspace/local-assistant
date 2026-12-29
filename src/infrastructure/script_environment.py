"""Find the locked uv environment of one worker script (PEP 723) without installing anything.

uv names an environment after the path of its script, so one made in another checkout does not
count. Asked for a script without one, ``uv python find`` names the interpreter of the project
instead, which also looks like an environment; ``uv sync --check`` tells them apart.
"""

import subprocess
from pathlib import Path

ENV_SECONDS = 20


def script_environment(command, script):
    """Return the complete environment of ``script``, or None before it was installed."""
    if not command:
        return None

    def ask(*words):
        """Run one offline uv question about the script."""
        return subprocess.run(
            [command, *words, "--offline", "--script", str(script)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=ENV_SECONDS,
            check=False,
        )

    try:
        # An install that stopped half way also leaves an environment behind.
        if ask("sync", "--check", "--frozen").returncode != 0:
            return None
        result = ask("python", "find")
    except (OSError, subprocess.TimeoutExpired):
        return None
    root = Path(result.stdout.strip()).parent.parent
    return root if (root / "pyvenv.cfg").is_file() else None
