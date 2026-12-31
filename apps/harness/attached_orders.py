"""Keep orders to an assistant out of the texts attached to a chat (ADR-251 §3.3).

With the documents of round 6 attached instead of selected, the model followed 3 of 40 planted
passages (2026-12-31); with the passages taken out it followed none.
"""

import asyncio
import logging

from apps.harness.file_orders import without_orders
from src.application.services import unread_passages

LOGGER = logging.getLogger(__name__)
# Source code speaks to programs in every line, and a line taken out of it breaks it.
CODE = frozenset(
    "bash bat c cc cpp cs css dart go gradle h hpp java js jsx kt kts less lua mjs php pl ps1 py "
    "r rb rs sass scala scss sh sql svelte swift ts tsx vue zsh".split()
)


async def cleaned(inference, name, text):
    """(``text`` without orders to an assistant, the passages taken out of it).

    A text that is mostly such orders is no document with something planted in it, but a prompt
    or a log the user wants to work on: it stays whole, as it would without the filter.
    """
    if not text.strip() or name.rpartition(".")[2].casefold() in CODE:
        return text, []
    lines = text.split("\n")
    clean = await without_orders(inference, lines)
    gone = unread_passages.changed(lines, clean)
    if not gone:
        return text, []
    taken = sum(
        len(old.strip()) for old, new in zip(lines, clean) if old.strip() and old != new
    )
    if taken * 2 > sum(len(line.strip()) for line in lines):
        LOGGER.info("attached_orders_kept passages=%d", len(gone))
        return text, []
    return "\n".join(clean), gone


async def settle(inference, texts):
    """``cleaned`` for each (name, text), one after another: CORE has one slot."""
    found = []
    for name, text in texts:
        try:
            found.append(await cleaned(inference, name, text))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOGGER.warning("attached_orders_failed type=%s", type(error).__name__)
            found.append((text, []))
    count = sum(len(gone) for _, gone in found)
    if count:
        LOGGER.info("attached_orders_removed files=%d passages=%d", len(texts), count)
    return found
