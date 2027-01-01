"""Keep log lines off the interactive screen: a private, bounded file instead of stderr.

Every record of the CLI carries codes and counts only, never prompts, answers or credentials.
"""

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from apps.cli.client import DEFAULT_TOKEN

LOG_FILE = DEFAULT_TOKEN.with_name("cli.log")
LOG_BYTES = 256 * 1024
FORMAT = "%(levelname)s %(name)s %(message)s"
VERBOSE = "AEVRA_CLI_VERBOSE"
# Long-running commands whose log is their screen.
SCREEN_COMMANDS = frozenset({"serve", "desktop"})


class PrivateFile(RotatingFileHandler):
    """A rotating log that only its owner can read; a symlink in its place is refused."""

    def _open(self):
        """Open or create the file with mode 0600."""
        descriptor = os.open(
            self.baseFilename,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        os.fchmod(descriptor, 0o600)
        return os.fdopen(descriptor, "a", encoding="utf-8")


def private_handler(path=None):
    """The file handler, or one that drops records when the file cannot be written."""
    path = Path(path or LOG_FILE)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        handler = PrivateFile(path, maxBytes=LOG_BYTES, backupCount=1)
    except OSError:
        return logging.NullHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s " + FORMAT))
    return handler


def on_screen(args):
    """Whether log lines go to stderr as before: pipes, --json, --verbose and the servers."""
    if args.verbose or os.environ.get(VERBOSE) or args.json:
        return True
    if args.command in SCREEN_COMMANDS:
        return True
    return not (sys.stdout.isatty() and sys.stderr.isatty())


def configure(args, *, interactive=False):
    """Send log lines to stderr, or to the private file when a person is looking at the screen."""
    if interactive or not on_screen(args):
        logging.basicConfig(level=logging.INFO, handlers=[private_handler()])
    else:
        logging.basicConfig(level=logging.INFO, format=FORMAT, stream=sys.stderr)
    logging.getLogger("httpx").setLevel(logging.WARNING)
