"""Own the terminal while the interface runs: raw mode, size, signals, and the way back."""

import contextlib
import os
import select
import shutil
import signal
import sys
import time

from apps.cli.ui.theme import Theme, background_reply, colour_depth

PASTE_ON, PASTE_OFF = "\x1b[?2004h", "\x1b[?2004l"
SHOW_CURSOR = "\x1b[?25h"
SYNC_OFF = "\x1b[?2026l"
# Ask for the background colour, then for the device attributes, which every terminal answers.
ASK_BACKGROUND = "\x1b]11;?\x1b\\\x1b[c"
REPLY_SECONDS = 0.25
MIN_COLUMNS = 20


class Terminated(BaseException):
    """SIGTERM or SIGHUP arrived: unwind so that the terminal is given back."""


def is_utf8(stream):
    """Whether a text stream writes UTF-8."""
    return (getattr(stream, "encoding", "") or "").lower().replace("-", "") == "utf8"


def colour_output(stream):
    """Whether a stream is a screen that understands escape codes and Unicode."""
    return (
        stream.isatty()
        and os.environ.get("TERM") not in {None, "", "dumb"}
        and is_utf8(stream)
    )


def capable(stdin, stdout):
    """Whether the full interface can run here; anything else keeps the plain prompt."""
    try:
        import termios  # noqa: F401 -- absent on Windows
    except ImportError:
        return False
    return bool(stdin) and stdin.isatty() and colour_output(stdout)


def size_of(stream):
    """Columns and rows of the screen."""
    try:
        columns, rows = os.get_terminal_size(stream.fileno())
    except (OSError, ValueError):
        columns, rows = shutil.get_terminal_size((80, 24))
    return max(columns or 80, MIN_COLUMNS), max(rows or 24, 6)


class Terminal:
    """Raw input and output of one screen; used as a context manager."""

    def __init__(self, stdin=None, stdout=None):
        """Remember the streams; nothing changes before __enter__."""
        self.stdin, self.stdout = stdin or sys.stdin, stdout or sys.stdout
        self.input = self.stdin.fileno()
        self.saved, self.handlers = None, {}
        self.early = b""
        self.wake_read, self.wake_write = os.pipe()
        for descriptor in (self.wake_read, self.wake_write):
            os.set_blocking(descriptor, False)
        self.resized = False

    def __enter__(self):
        """Switch to raw mode and listen for a new size, the end and the way back from a stop."""
        import termios

        self.saved = termios.tcgetattr(self.input)
        for number in (signal.SIGTERM, signal.SIGHUP):
            self.handlers[number] = signal.signal(number, self.end)
        for number in (signal.SIGWINCH, signal.SIGCONT):
            self.handlers[number] = signal.signal(number, self.changed)
        try:
            self.raw()
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        """Give the terminal back exactly as it was, whatever happened."""
        try:
            self.cooked()
        finally:
            for number, handler in self.handlers.items():
                signal.signal(number, handler)
            self.handlers = {}
            for descriptor in (self.wake_read, self.wake_write):
                with contextlib.suppress(OSError):
                    os.close(descriptor)
            # A job that ends later must not write into another file with the same number.
            self.wake_read = self.wake_write = -1

    def raw(self):
        """Every key reaches the program at once and nothing is echoed."""
        import termios

        mode = termios.tcgetattr(self.input)
        mode[0] &= ~(termios.ICRNL | termios.IXON | termios.INLCR | termios.IGNCR)
        mode[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG | termios.IEXTEN)
        mode[6][termios.VMIN], mode[6][termios.VTIME] = 1, 0
        termios.tcsetattr(self.input, termios.TCSADRAIN, mode)
        self.write(PASTE_ON)

    def cooked(self):
        """Back to the mode the shell left."""
        import termios

        if self.saved is None:
            return
        with contextlib.suppress(OSError, ValueError):
            self.write(SYNC_OFF + PASTE_OFF + SHOW_CURSOR + "\x1b[0m")
        with contextlib.suppress(termios.error, OSError):
            termios.tcsetattr(self.input, termios.TCSADRAIN, self.saved)

    def end(self, *_):
        """Signal handler: leave through the normal way out."""
        raise Terminated()

    def changed(self, *_):
        """Signal handler: the size may be another one; wake the loop."""
        self.resized = True
        self.wake()

    def wake(self):
        """Make a waiting read() return; safe from other threads."""
        with contextlib.suppress(OSError, ValueError):
            os.write(self.wake_write, b"x")

    def suspend(self):
        """Ctrl+Z: give the terminal back, stop, and take it again when continued."""
        self.cooked()
        os.killpg(os.getpgrp(), signal.SIGTSTP)
        self.raw()
        self.resized = True

    def size(self):
        """Columns and rows now."""
        return size_of(self.stdout)

    def write(self, text):
        """Write and flush."""
        self.stdout.write(text)
        self.stdout.flush()

    def read(self, seconds):
        """Wait for input or a wake-up; return the bytes typed, b"" for none, None at the end."""
        if self.early:
            raw, self.early = self.early, b""
            return raw
        ready, _, _ = select.select([self.input, self.wake_read], [], [], seconds)
        if self.wake_read in ready:
            with contextlib.suppress(OSError):
                os.read(self.wake_read, 4096)
        if self.input not in ready:
            return b""
        try:
            return os.read(self.input, 65536) or None
        except OSError:
            return None

    def theme(self):
        """Ask the terminal for its background and choose the colours for it."""
        depth = colour_depth(os.environ)
        if depth == 0:
            return Theme(0)
        self.write(ASK_BACKGROUND)
        raw, until = b"", time.monotonic() + REPLY_SECONDS
        while (left := until - time.monotonic()) > 0 and not answered(raw):
            ready, _, _ = select.select([self.input], [], [], left)
            if not ready:
                break
            raw += os.read(self.input, 4096)
        # Keys typed meanwhile are kept; the key decoder drops the replies among them.
        self.early = raw
        return Theme(depth, background_reply(raw), guess_dark(os.environ))


def answered(raw):
    """Whether the device attributes, the last of the two replies, are complete."""
    start = raw.find(b"\x1b[?")
    return start >= 0 and b"c" in raw[start:]


def guess_dark(environ):
    """Dark or light from COLORFGBG ("15;0"), or None when nothing tells."""
    last = environ.get("COLORFGBG", "").rpartition(";")[2]
    return int(last) < 7 or int(last) == 8 if last.isdigit() else None
