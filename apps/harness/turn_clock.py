"""How long the user waits for the first words of a turn, as one line of the log.

Closed questions to CORE come before the first step of a turn, and nothing said how many they were
or how long the user waited for them. Counts, seconds and the owner's id only, never a text.
"""

import logging
import time
from contextvars import ContextVar

LOGGER = logging.getLogger(__name__)
# The clock of the turn that is running; its tasks see the same one.
_RUNNING: ContextVar["TurnClock | None"] = ContextVar("turn_clock", default=None)


class TurnClock:
    """Times one turn from the moment its request came."""

    def __init__(self):
        self.began = time.monotonic()
        # Closed questions before the first step; seconds to that step and to the first text.
        self.questions, self.step, self.text = 0, None, None

    def start(self):
        """Let the calls of this turn find the clock."""
        _RUNNING.set(self)

    def seconds(self):
        """Seconds since the request came."""
        return time.monotonic() - self.began

    def spoke(self):
        """The user sees the first words."""
        if self.text is None:
            self.text = self.seconds()

    def log(self, owner, route):
        """Write the line of this turn; "-" for what never came."""
        step, text = (
            "-" if value is None else f"{value:.1f}" for value in (self.step, self.text)
        )
        LOGGER.info(
            "product_turn_timing owner_id=%s route=%s questions=%d first_step_seconds=%s "
            "first_text_seconds=%s total_seconds=%.1f",
            owner,
            route,
            self.questions,
            step,
            text,
            self.seconds(),
        )


def asked():
    """CORE gets a closed question."""
    clock = _RUNNING.get()
    if clock is not None and clock.step is None:
        clock.questions += 1


def stepped():
    """The turn's own work begins: a tool, a step of the loop or the answer."""
    clock = _RUNNING.get()
    if clock is not None and clock.step is None:
        clock.step = clock.seconds()
