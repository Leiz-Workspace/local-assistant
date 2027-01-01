"""Pick the design of a new slide deck with one closed question to CORE (ADR-236)."""

import asyncio
import json
import logging
import zlib

from apps.harness.core_pool import working
from src.application.services import deck_design, template_catalog

LOGGER = logging.getLogger(__name__)
SECONDS = 20
NO_COLOR = "khong"
CLASSIC_USE = "Cổ điển (xanh và trắng, mẫu cũ của app); cơ quan nhà nước, họp chi bộ, hội nghị trang trọng"
TASK = (
    "Host task: choose the look of a slide deck. Reply with one JSON object.\n"
    "designs: the three looks of the list that suit the topic best, the best one first. When "
    "the user describes a look (simple, dark, colorful, like a notebook), that one comes "
    "first.\n"
    "look_asked: true only when the user's own words describe how the slides should look; a "
    "topic alone is not a look.\n"
    "color_words: the words of the user that name a color for the slides, copied exactly, or "
    "an empty string. A color that belongs to the topic (green tea, red ants) and the colors "
    "in the list of looks do not count, nor does a wish for many colors.\n"
    'color: the color those words name, or "khong" when color_words is empty.\n'
)


def question(designs, request, titles):
    """The message CORE reads: the looks, the user's words and the titles of the slides."""
    looks = {deck_design.CLASSIC: CLASSIC_USE}
    looks |= {
        key: f"{item['name']} ({item['look']}); {item['for']}"
        for key, item in designs.items()
    }
    listed = "\n".join(f"- {key}: {use}" for key, use in looks.items())
    return (
        f"{TASK}\nLooks:\n{listed}\n\nThe user's words: “{request[:1500]}”\n"
        f"Slides: {'; '.join(titles)[:900]}"
    )


def schema(designs):
    """Only looks of the library and known colors can be answered."""
    looks = [deck_design.CLASSIC, *designs]
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["designs", "look_asked", "color_words", "color"],
        "properties": {
            "designs": {
                "type": "array",
                "items": {"enum": looks},
                "minItems": 3,
                "maxItems": 3,
            },
            "look_asked": {"type": "boolean"},
            "color_words": {"type": "string", "maxLength": 80},
            "color": {"enum": [NO_COLOR, *deck_design.TINTS]},
        },
    }


def picked(answer, seed):
    """The look to use: the one asked for, else one of the two that suit the topic best.

    Two decks on one topic then do not always look the same. The classic look has no colors
    to change, so a deck with a color asked for takes the next look. It is plain, so it is
    used only when it suits best: CORE often puts it second, and a shop report then came out
    white and bare (measured 2026-12-29).
    """
    looks = list(dict.fromkeys(answer["designs"]))
    if answer["color"] != NO_COLOR:
        looks = [look for look in looks if look != deck_design.CLASSIC] or looks
    if answer["look_asked"]:
        return looks[0]
    if looks[0] == deck_design.CLASSIC:
        return looks[0]
    looks = [look for look in looks if look != deck_design.CLASSIC]
    return looks[zlib.crc32(str(seed).encode()) % len(looks[:2])]


async def chosen_design(tools, call, plan):
    """(design, line for the answer), or (None, "") for the classic look.

    A deck never fails over its look: when CORE does not answer, it gets the classic one.
    """
    service = getattr(tools.app.state, "product_harness", None)
    inference = getattr(service, "inference", None)
    try:
        designs = template_catalog.usable("deck")
        if not designs:
            return None, ""
        request = getattr(call, "owner_text", "") or call.argument
        titles = [slide["title"] for slide in plan["slides"]]
        message = dict(role="user", content=question(designs, request, titles))
        async with working(SECONDS):
            raw, _ = await inference.plan(
                [message], schema=schema(designs), now=tools.clock()
            )
        answer = json.loads(raw)
        # A color counts only when the user really wrote the words the answer quotes.
        quoted = " ".join(answer["color_words"].lower().split())
        if not quoted or quoted not in " ".join(request.lower().split()):
            answer["color"] = NO_COLOR
        look, color = picked(answer, call.identifier), answer["color"]
    except asyncio.CancelledError:
        raise
    except Exception as error:
        LOGGER.warning(
            "deck_design_failed tool_call_id=%s error=%s",
            call.identifier,
            type(error).__name__,
        )
        return None, ""
    LOGGER.info(
        "deck_design tool_call_id=%s design=%s color=%s asked=%s",
        call.identifier,
        look,
        color,
        answer["look_asked"],
    )
    if look == deck_design.CLASSIC:
        return None, ""
    design = deck_design.tinted(designs[look], color)
    others = ", ".join(item["name"] for key, item in designs.items() if key != look)
    line = (
        f"Slide dùng phong cách “{design['name']}”. Nếu người dùng muốn làm lại với phong "
        f"cách khác, có: {others}."
    )
    return design, line
