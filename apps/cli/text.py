"""Escape untrusted text so that no server, model or file content can drive the terminal."""

import json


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
