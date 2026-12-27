"""How long an optional step of a tool may still take (ADR-233).

A file is planned, read once more, given pictures and drawn inside one time bound. The optional
steps used to have bounds of their own that added up to more than the whole, so a slow model
could cost the user a file that was already finished.
"""

import asyncio

# Drawing the file and storing it after the last optional step.
KEPT_SECONDS = 30


def seconds_left(call, most, kept=KEPT_SECONDS):
    """At most ``most`` seconds, and less when the bound of the whole call comes first."""
    ends = getattr(call, "ends", None)
    if ends is None:
        return most
    return max(0, min(most, ends - asyncio.get_running_loop().time() - kept))
