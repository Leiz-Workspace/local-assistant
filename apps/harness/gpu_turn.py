"""Let helpers that serve one user at a time take their users in turn (ADR-258).

With several answers at once two turns may want the graphics card for a picture or a song, or the
one page reader, in the same moment. Such a helper refuses the second one at once; here it waits a
bounded time instead. The wait does not count as time of the tool that waits.
"""

import asyncio
import contextlib

# ``moving`` is imported from here by the tools that wait for the card.
from apps.harness.core_pool import TURN, moving as moving, stopped_clocks

# One FLUX.2 picture takes 16 to 46 s (measured) and at most 147 s.
GPU_WAIT_SECONDS = 150
# One slow web page, or two of the usual ones.
HELPER_WAIT_SECONDS = 20


@contextlib.asynccontextmanager
async def in_turn(lock, seconds, waits=None):
    """Hold ``lock`` while inside, after waiting at most so long for it.

    Nothing is refused here: when the time is over the caller goes on without the lock, and a
    helper that is still taken answers with its own code. ``waits`` tells the page of the turn
    what it waits for. Take a place of CORE before this, never inside.
    """
    turn, held = TURN.get(), True
    if turn is not None and waits is not None and lock.locked():
        turn["waits"] = waits
    try:
        with stopped_clocks():
            async with asyncio.timeout(seconds):
                await lock.acquire()
    except TimeoutError:
        held = False
    finally:
        if turn is not None and waits is not None:
            turn["waits"] = None
    try:
        yield
    finally:
        if held:
            lock.release()


def gpu_turn(app):
    """The one turn on the graphics card for pictures, songs and sounds made beside CORE.

    It goes around the calls that use the card, not around the tool, and never into itself.
    """
    lock = getattr(app.state, "gpu_turns", None)
    if lock is None:
        lock = app.state.gpu_turns = asyncio.Lock()
    return in_turn(lock, GPU_WAIT_SECONDS, "media")


class InTurn:
    """Put a helper's one-at-a-time calls in line; everything else of it is as it was."""

    def __init__(self, helper):
        """Keep the helper; ``lock`` can be shared with others who use what it uses."""
        self.helper, self.lock = helper, asyncio.Lock()

    def __getattr__(self, name):
        """Give what the helper itself has."""
        return getattr(self.helper, name)

    async def fetch(self, *arguments, **options):
        """Read one web page (BoundedWebFetcher)."""
        async with in_turn(self.lock, HELPER_WAIT_SECONDS):
            return await self.helper.fetch(*arguments, **options)

    @contextlib.asynccontextmanager
    async def operation(self, *arguments, **options):
        """Search the owner's files once (HarnessRetrievalService)."""
        async with in_turn(self.lock, HELPER_WAIT_SECONDS):
            async with self.helper.operation(*arguments, **options) as found:
                yield found
