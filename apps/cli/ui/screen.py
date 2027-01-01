"""Print finished lines once and keep a small live area below them that is drawn again in place."""

from apps.cli.ui.cells import cut_line, merge, visible

HIDE, SHOW = "\x1b[?25l", "\x1b[?25h"
SYNC_ON, SYNC_OFF = "\x1b[?2026h", "\x1b[?2026l"
CLEAR_LINE, CLEAR_BELOW = "\x1b[K", "\x1b[J"


class Screen:
    """The bottom of the terminal. Finished lines go up into the normal scrollback."""

    def __init__(self, write, theme, columns, rows):
        """Draw through ``write`` with one theme."""
        self.write, self.theme = write, theme
        self.columns, self.rows = columns, rows
        self.live, self.row = [], 0

    def paint(self, line):
        """One line, cut so that it never wraps by itself.

        Escaping makes a text longer, so it comes before the cut.
        """
        line = [
            (visible(text).replace("\n", " ").replace("\t", " "), style)
            for text, style in merge(line)
        ]
        return self.theme.paint(cut_line(line, self.columns - 1))

    def draw(self, live, cursor, finished=()):
        """Print ``finished`` lines for good, then the live lines, and put the cursor at (row, cell).

        Only changed live lines are written, in one synchronized update, so nothing flickers.
        """
        # What does not fit is left out from the top, but never the line of the cursor.
        room = self.rows - 1
        first = max(0, min(len(live) - room, cursor[0]))
        live, cursor = live[first : first + room], (cursor[0] - first, cursor[1])
        painted = [self.paint(line) for line in live]
        same = not finished and len(painted) == len(self.live)
        out = [SYNC_ON, HIDE, "\r"]
        if self.row:
            out.append(f"\x1b[{self.row}A")
        out += [self.paint(line) + CLEAR_LINE + "\r\n" for line in finished]
        for number, line in enumerate(painted):
            if number:
                out.append("\r\n")
            if not (same and line == self.live[number]):
                out.append(line + CLEAR_LINE)
        if not same:
            out.append(CLEAR_BELOW)
        row, cell = min(max(cursor[0], 0), max(len(painted) - 1, 0)), cursor[1]
        if up := len(painted) - 1 - row:
            out.append(f"\x1b[{up}A")
        out.append("\r")
        if cell:
            out.append(f"\x1b[{min(cell, self.columns - 1)}C")
        self.live, self.row = painted, row
        self.write("".join([*out, SHOW, SYNC_OFF]))

    def restart(self, columns, rows, history):
        """After a new size or Ctrl+L: clear the visible part and print the last lines again.

        The scrollback is left alone; only what fits on the screen is repeated.
        """
        self.columns, self.rows = columns, rows
        self.live, self.row = [], 0
        lines = [self.paint(line) + CLEAR_LINE + "\r\n" for line in history]
        self.write(SYNC_ON + "\x1b[H" + CLEAR_BELOW + "".join(lines) + SYNC_OFF)

    def leave(self):
        """Remove the live area and stand on an empty line for the shell."""
        up = f"\x1b[{self.row}A" if self.row else ""
        self.write("\r" + up + CLEAR_BELOW)
        self.live, self.row = [], 0
