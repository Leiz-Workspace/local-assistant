"""Per-category token accounting of one composed request (ADR-208 §4.1, method prefix-marginal-v2).

``account`` counts a strictly growing sequence of valid chat documents built from the exact
fitted request and its composer layout; each difference goes to one category, so the
categories sum to the request's input tokens by telescoping. ``budget_view`` is the pure
budget arithmetic of the Context panel. Audit logs carry counts only.
"""

import logging
import math

from apps.api.runtime.presets import (
    CONTEXT_RESERVE,
    CONTEXT_SIZE,
    PresetError,
    calculate_budget,
)

LOGGER = logging.getLogger(__name__)
METHOD = "prefix-marginal-v2"
SCHEMA_VERSION = 1
MAX_DETAIL_PAIRS = 48
AUTO_COMPACT_RATIO = {"auto": 0.85, "75": 0.75, "60": 0.60, "50": 0.50, "off": None}
CATEGORY_ORDER = (
    "system",
    "instructions",
    "memory",
    "skills",
    "tools",
    "summary",
    "messages",
    "evidence",
    "mcp",
)
# Composer segment ids mapped to (category, child).
SEGMENT_CATEGORY = {
    "system": ("system", None),
    "aevra_md": ("instructions", "aevra_md"),
    "conversation_system": ("instructions", "conversation_system"),
    "memory": ("memory", None),
    "skills": ("skills", None),
}
REASONS = ("no_layout", "unsupported_path", "layout_mismatch")


def merged_segments(segments, length):
    """Merge consecutive segments of one category; the last must end the system text."""
    merged = []
    for category, end in segments:
        if merged and merged[-1][0] == category:
            merged[-1] = (category, end)
        else:
            merged.append((category, end))
    if not merged or merged[-1][1] != length:
        return None
    return merged


def strip_spans(text, spans):
    """Remove character spans (sorted, non-overlapping) from a text."""
    result, position = [], 0
    for start, end in sorted(spans):
        result.append(text[position:start])
        position = end
    result.append(text[position:])
    return "".join(result)


def build_steps(fitted, layout, detail):
    """Return the ordered (key, document) steps, or None when the layout does not fit."""
    if not fitted or fitted[0]["role"] != "system" or fitted[-1]["role"] != "user":
        return None
    system = fitted[0]["content"]
    segments = merged_segments(layout.get("system") or [], len(system))
    current_layout = layout.get("current") or {}
    last = len(fitted) - 1
    if segments is None or current_layout.get("message") != last:
        return None
    carrier = layout.get("carrier")
    carrier_index = carrier["message"] if carrier else None
    carrier_chars = carrier["chars"] if carrier else 0
    history = layout.get("history")
    first, final = (history[0], history[1]) if history else (1, 0)
    if history and (first != 1 or final != last - 1):
        return None
    if not history and last != 1:
        return None
    stubs = {}
    for row in layout.get("stubs") or []:
        stubs.setdefault(row["message"], []).append((row["start"], row["end"]))
    current = fitted[last]["content"]
    user_end = current_layout["user_end"]
    user_start = carrier_chars if carrier_index == last else 0
    user_text = current[user_start:user_end]
    if not user_text:
        return None

    def history_rows(count, with_stubs, with_carrier):
        """The newest ``count`` history pairs, optionally with stubs and the carrier."""
        rows = []
        for index in range(final - 2 * count + 1, final + 1):
            content = fitted[index]["content"]
            if index == carrier_index and not with_carrier:
                content = content[carrier_chars:]
                shift = carrier_chars
            else:
                shift = 0
            if not with_stubs and index in stubs:
                content = strip_spans(
                    content, [(s - shift, e - shift) for s, e in stubs[index]]
                )
            rows.append({"role": fitted[index]["role"], "content": content})
        return rows

    def document(pairs, with_stubs, with_carrier, current_text):
        rows = [{"role": "system", "content": system}]
        rows += history_rows(pairs, with_stubs, with_carrier)
        rows.append({"role": "user", "content": current_text})
        return rows

    pair_count = (final - first + 1) // 2 if history else 0
    steps = [(("messages", "current"), [{"role": "user", "content": user_text}])]
    for category, end in segments:
        steps.append(
            (
                SEGMENT_CATEGORY.get(category, ("system", None)),
                [
                    {"role": "system", "content": system[:end]},
                    {"role": "user", "content": user_text},
                ],
            )
        )
    if pair_count:
        if detail:
            # Older pairs beyond the newest MAX_DETAIL_PAIRS form one first group.
            group = max(0, pair_count - MAX_DETAIL_PAIRS)
            sizes = ([group] if group else []) + list(range(group + 1, pair_count + 1))
            for size in sizes:
                steps.append(
                    (
                        ("messages", "history", size),
                        document_oldest(
                            fitted,
                            system,
                            first,
                            size,
                            user_text,
                            stubs,
                            carrier_index,
                            carrier_chars,
                        ),
                    )
                )
        else:
            steps.append(
                (("messages", "history"), document(pair_count, False, False, user_text))
            )
    if stubs:
        steps.append(
            (("messages", "tool_stubs"), document(pair_count, True, False, user_text))
        )
    if carrier:
        with_carrier = current[:user_end] if carrier_index == last else user_text
        steps.append(
            (("summary", None), document(pair_count, True, True, with_carrier))
        )
    for category, start, end, extra in current_layout.get("suffix") or []:
        key = ("evidence", extra) if category == "evidence" else ("system", None)
        steps.append((key, document(pair_count, True, True, current[:end])))
    return steps


def document_oldest(
    fitted, system, first, size, user_text, stubs, carrier_index, carrier_chars
):
    """The system, the oldest ``size`` history pairs (no stubs, no carrier) and the current text."""
    rows = [{"role": "system", "content": system}]
    for index in range(first, first + 2 * size):
        content = fitted[index]["content"]
        shift = 0
        if index == carrier_index:
            content, shift = content[carrier_chars:], carrier_chars
        if index in stubs:
            content = strip_spans(
                content, [(s - shift, e - shift) for s, e in stubs[index]]
            )
        rows.append({"role": fitted[index]["role"], "content": content})
    rows.append({"role": "user", "content": user_text})
    return rows


def same(left, right):
    """Compare two chat message lists by role and content."""
    return len(left) == len(right) and all(
        a["role"] == b["role"] and a["content"] == b["content"]
        for a, b in zip(left, right)
    )


async def account(fitted, layout, count_tokens, *, input_tokens, detail=False):
    """Count the category marginals of one fitted request.

    Returns {"exact", "reason", "categories", "calls"}. The last document must equal
    ``fitted``; its count is ``input_tokens`` (no recount). Counter failures propagate.
    """
    if layout is None:
        return dict(exact=False, reason="unsupported_path", categories=None, calls=0)
    steps = build_steps(fitted, layout, detail)
    if steps is None or not same(steps[-1][1], fitted):
        LOGGER.warning("context_usage_inexact reason=layout_mismatch")
        return dict(exact=False, reason="layout_mismatch", categories=None, calls=0)
    # Steps whose document equals the previous one add nothing and are not counted.
    previous_doc, previous_count, calls = None, 0, 0
    totals = {}
    for position, (key, doc) in enumerate(steps):
        if previous_doc is not None and same(doc, previous_doc):
            continue
        if position == len(steps) - 1:
            tokens = input_tokens
        else:
            tokens = await count_tokens(doc)
            calls += 1
        marginal = tokens - previous_count
        previous_doc, previous_count = doc, tokens
        totals.setdefault(freeze(key), 0)
        totals[freeze(key)] += marginal
    categories = categories_from(totals, layout, detail)
    if sum(row["tokens"] for row in categories if row["in_request"]) != input_tokens:
        LOGGER.warning("context_usage_inexact reason=layout_mismatch")
        return dict(exact=False, reason="layout_mismatch", categories=None, calls=calls)
    return dict(exact=True, reason=None, categories=categories, calls=calls)


def freeze(key):
    """Make a step key hashable (evidence extras are dicts)."""
    category, child = key[0], key[1] if len(key) > 1 else None
    if isinstance(child, dict):
        return (category, ("evidence", child["index"], child["kind"]))
    if len(key) > 2:
        return (category, child, key[2])
    return (category, child)


def categories_from(totals, layout, detail):
    """Fold step marginals into the frozen category list (§4.1.4)."""

    def total(category, child=None):
        return sum(
            value
            for key, value in totals.items()
            if key[0] == category and (child is None or key[1] == child)
        )

    history_pairs = 0
    history = layout.get("history")
    if history:
        history_pairs = (history[1] - history[0] + 1) // 2
    pairs = None
    if detail:
        pairs = []
        previous = 0
        for key, value in sorted(
            (key, value)
            for key, value in totals.items()
            if key[0] == "messages" and key[1] == "history" and len(key) > 2
        ):
            size = key[2]
            pairs.append(
                {"index": previous + 1, "count": size - previous, "tokens": value}
            )
            previous = size
    evidence_children = [
        {"id": "evidence", "index": key[1][1], "kind": key[1][2], "tokens": value}
        for key, value in sorted(
            (item for item in totals.items() if item[0][0] == "evidence"),
            key=lambda item: item[0][1][1],
        )
    ]
    return [
        {"id": "system", "tokens": total("system"), "in_request": True},
        {
            "id": "instructions",
            "tokens": total("instructions"),
            "in_request": True,
            "children": [
                {"id": "aevra_md", "tokens": total("instructions", "aevra_md")},
                {
                    "id": "conversation_system",
                    "tokens": total("instructions", "conversation_system"),
                },
            ],
        },
        {"id": "memory", "tokens": total("memory"), "in_request": True},
        {"id": "skills", "tokens": total("skills"), "in_request": True},
        {"id": "tools", "tokens": None, "in_request": False},
        {"id": "summary", "tokens": total("summary"), "in_request": True},
        {
            "id": "messages",
            "tokens": total("messages"),
            "in_request": True,
            "children": [
                {
                    "id": "history",
                    "tokens": total("messages", "history"),
                    "pairs": history_pairs,
                },
                {"id": "tool_stubs", "tokens": total("messages", "tool_stubs")},
                {"id": "current", "tokens": total("messages", "current")},
            ],
            "pairs": pairs,
        },
        {
            "id": "evidence",
            "tokens": total("evidence"),
            "in_request": True,
            "children": evidence_children,
        },
        {"id": "mcp", "tokens": None, "in_request": False, "available": False},
    ]


def auto_ratio(value):
    """The auto-compact ratio of a selector value; unknown or absent means off."""
    return AUTO_COMPACT_RATIO.get(value or "off")


def budget_view(*, input_limit, preset, max_tokens, input_tokens, auto_compact):
    """The pure budget arithmetic of the Context panel (§4.1.3)."""
    value = auto_compact if auto_compact in AUTO_COMPACT_RATIO else "off"
    ratio = AUTO_COMPACT_RATIO[value]
    trigger = math.floor(ratio * input_limit) if ratio else None
    if ratio:
        free = max(0, trigger - input_tokens)
        buffer = input_limit - max(trigger, min(input_tokens, input_limit))
    else:
        free = max(0, input_limit - input_tokens)
        buffer = 0
    try:
        output_max = calculate_budget(
            preset=preset, input_tokens=input_tokens, requested_max_tokens=max_tokens
        ).max_tokens
    except PresetError:
        output_max = 0
    return dict(
        context_size=CONTEXT_SIZE,
        input_limit=input_limit,
        context_reserve=CONTEXT_RESERVE,
        output_reserve=CONTEXT_SIZE - CONTEXT_RESERVE - input_limit,
        output_max=output_max,
        auto_compact=dict(value=value, ratio=ratio, trigger_tokens=trigger),
        autocompact_buffer=buffer,
        free=free,
        percent_used=round(100 * input_tokens / input_limit) if input_limit else 0,
    )


def build_usage(
    *,
    request,
    accounted,
    budget,
    preset,
    input_tokens,
    untrimmed_tokens,
    trimmed_pairs,
    fallback,
    probe=False,
    preset_assumed=False,
    decision=None,
):
    """Assemble the frozen schema-1 usage object."""
    return {
        "schema_version": SCHEMA_VERSION,
        "method": METHOD,
        "exact": accounted["exact"],
        "reason": accounted["reason"],
        "request": request,
        "probe": probe,
        "preset": preset,
        "preset_assumed": preset_assumed,
        "context_size": budget["context_size"],
        "input_limit": budget["input_limit"],
        "input_tokens": input_tokens,
        "untrimmed_tokens": untrimmed_tokens,
        "percent_used": budget["percent_used"],
        "output_reserve": budget["output_reserve"],
        "output_max": budget["output_max"],
        "context_reserve": budget["context_reserve"],
        "auto_compact": budget["auto_compact"],
        "autocompact_buffer": budget["autocompact_buffer"],
        "free": budget["free"],
        "trimmed_pairs": trimmed_pairs,
        "fallback": fallback,
        "categories": accounted["categories"] if accounted["exact"] else None,
        "decision": decision,
    }


SKILL_CATALOG_ROW = "skill_catalog"


def with_skill_catalog(usage, decision):
    """Add the decision's skill catalog block as a "skill catalog" sub-row of "skills".

    ADR-210 §6.4: the catalog is sent only in decision requests (as part of their host
    block, like the tools list), so the row is ``in_request`` False and never adds to the
    answer's total. Without a measured catalog the usage object is returned unchanged.
    """
    tokens = (decision or {}).get("skill_catalog_tokens")
    if not isinstance(usage, dict) or type(tokens) is not int or tokens < 0:
        return usage
    categories = usage.get("categories")
    if not isinstance(categories, list):
        return usage
    rows = []
    for row in categories:
        if isinstance(row, dict) and row.get("id") == "skills":
            row = {
                **row,
                "children": [
                    *(row.get("children") or ()),
                    {"id": SKILL_CATALOG_ROW, "tokens": tokens, "in_request": False},
                ],
            }
        rows.append(row)
    return {**usage, "categories": rows}


def category_tokens(usage, category):
    """Tokens of one category of a usage object, or None."""
    for row in (usage or {}).get("categories") or ():
        if row["id"] == category:
            return row["tokens"]
    return None
