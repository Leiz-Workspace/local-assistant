"""Decode the bytes of a raw terminal into keys, text and pastes."""

import codecs
import re
from typing import NamedTuple

PASTE_START, PASTE_END = b"\x1b[200~", b"\x1b[201~"
CONTROL = {
    0x01: "home", 0x02: "left", 0x03: "ctrl-c", 0x04: "ctrl-d", 0x05: "end", 0x06: "right",
    0x08: "backspace", 0x09: "tab", 0x0A: "newline", 0x0B: "ctrl-k", 0x0C: "ctrl-l", 0x0D: "enter",
    0x0E: "down", 0x10: "up", 0x15: "ctrl-u", 0x17: "ctrl-w", 0x19: "ctrl-y", 0x1A: "ctrl-z",
    0x7F: "backspace",
}  # fmt: skip
FINAL = {
    "A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end", "Z": "shift-tab",
}  # fmt: skip
TILDE = {
    "1": "home", "3": "delete", "4": "end", "5": "pageup", "6": "pagedown", "7": "home", "8": "end",
}  # fmt: skip
ALT = {
    b"\r": "newline", b"\n": "newline", b"b": "word-left", b"f": "word-right", b"d": "word-delete",
    b"\x7f": "ctrl-w", b"\x08": "ctrl-w",
}  # fmt: skip
CSI = re.compile(rb"\x1b\[([0-?]*)[ -/]*([@-~])")
# Replies of the terminal (colours, device attributes) that may arrive late: never typed text.
REPLY = re.compile(rb"\x1b[\]P_^X].*?(?:\x07|\x1b\\)", re.S)
REPLY_START = re.compile(rb"\x1b[\]P_^X]")


class Key(NamedTuple):
    """One input event: a named key, typed text or a paste."""

    name: str
    text: str = ""


class Decoder:
    """Hold back incomplete sequences until the rest of their bytes arrive."""

    def __init__(self):
        """Start with an empty buffer."""
        self.buffer = b""
        self.utf8 = codecs.getincrementaldecoder("utf-8")("ignore")

    @property
    def waiting(self):
        """Whether a lone Esc or a cut sequence is held back."""
        return bool(self.buffer) and not self.buffer.startswith(PASTE_START)

    def feed(self, raw):
        """Return the keys completed by these bytes."""
        self.buffer += raw
        keys = []
        while self.buffer:
            key = self.take()
            if key is None:
                break
            if key.name != "none":
                keys.append(key)
        return keys

    def flush(self):
        """No more bytes came: a held back Esc was the key itself."""
        held, self.buffer = self.buffer, b""
        if not held:
            return []
        return [Key("esc"), *(self.feed(held[1:]) if len(held) > 2 else [])]

    def take(self):
        """Remove and return the first key, or None while it is incomplete."""
        data = self.buffer
        if data[0] == 0x1B:
            return self.escape()
        if data[0] in CONTROL:
            self.buffer = data[1:]
            return Key(CONTROL[data[0]])
        if data[0] < 0x20:
            self.buffer = data[1:]
            return Key("none")
        end = next(
            (n for n, byte in enumerate(data) if byte < 0x20 or byte == 0x7F), len(data)
        )
        self.buffer = data[end:]
        text = self.utf8.decode(data[:end])
        return Key("text", text) if text else Key("none")

    def escape(self):
        """One sequence that starts with Esc."""
        data = self.buffer
        if data.startswith(PASTE_START):
            end = data.find(PASTE_END)
            if end < 0:
                return None
            self.buffer = data[end + len(PASTE_END) :]
            text = data[len(PASTE_START) : end].decode("utf-8", "ignore")
            return Key("paste", text.replace("\r\n", "\n").replace("\r", "\n"))
        if len(data) == 1:
            return None
        if data[1:2] == b"[":
            return self.control_sequence()
        if REPLY_START.match(data):
            match = REPLY.match(data)
            if match is None:
                # Alt+] and friends are no reply; a real one ends soon.
                return None if len(data) < 256 else self.drop(2)
            self.buffer = data[match.end() :]
            return Key("none")
        if data[1:2] == b"O":
            return None if len(data) < 3 else self.drop(3, FINAL.get(chr(data[2])))
        if data[1:2] == b"\x1b":
            return self.drop(1, "esc")
        return self.drop(2, ALT.get(data[1:2]))

    def drop(self, count, name=None):
        """Use up some bytes as one key."""
        self.buffer = self.buffer[count:]
        return Key(name or "none")

    def control_sequence(self):
        """A CSI sequence: arrows and editing keys with their modifiers."""
        match = CSI.match(self.buffer)
        if match is None:
            return None if len(self.buffer) < 32 else self.drop(2)
        self.buffer = self.buffer[match.end() :]
        values, final = match[1].decode("ascii"), match[2].decode("ascii")
        first, _, rest = values.partition(";")
        modifier = int(rest) - 1 if rest.isdigit() else 0
        if final == "u" or (final == "~" and first == "27"):
            return self.extended(values, final)
        name = TILDE.get(first) if final == "~" else FINAL.get(final)
        # Ctrl or Alt with an arrow jumps over a word.
        if modifier & 6 and name in {"left", "right"}:
            name = f"word-{name}"
        if modifier & 6 and name == "delete":
            name = "word-delete"
        return Key(name or "none")

    def extended(self, values, final):
        """Enter with a modifier as newer terminals report it (CSI 13;2u, CSI 27;2;13~)."""
        numbers = [int(part) for part in values.split(";") if part.isdigit()]
        if final == "~":
            numbers = [numbers[2], numbers[1]] if len(numbers) == 3 else []
        if numbers[:1] == [13]:
            return Key("newline" if len(numbers) > 1 and numbers[1] > 1 else "enter")
        return Key("esc" if numbers[:1] == [27] else "none")
