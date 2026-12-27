"""Build the step-0 router's closed group enum, parse its answer and widen by OR only (ADR-210 §10).

Pure logic: no I/O, no model call, no tool list literal. The document kinds come from the
registry's ``CREATE_TOOLS`` mapping (registry name -> explicit command) that callers pass in,
and the skill names from the turn's ``SkillView``. ``ProductInference.route`` sends the request
and ``ToolRegistry._apply_route`` applies a ``Widening``; any router failure means no route, so
the turn proceeds with exactly the regex-only inputs.
"""

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

ROUTE_NONE = "none"
ROUTE_IMAGE = "image"
ROUTE_COMPUTE = "compute"
ROUTE_MEMORY = "memory"
ROUTE_CONVERT = "convert"
ROUTE_EDIT_DOCX = "edit_docx"
# "document:<kind>" names one ready creation kind (docx, xlsx, md, csv, pdf, pptx).
ROUTE_DOCUMENT_PREFIX = "document:"
# "skill:<name>" names one loadable name of the turn's trimmed catalog.
ROUTE_SKILL_PREFIX = "skill:"
# The plain groups, in enum order after "none"; web and file are deliberately absent.
ROUTE_GROUPS = (
    ROUTE_NONE,
    ROUTE_IMAGE,
    ROUTE_COMPUTE,
    ROUTE_MEMORY,
    ROUTE_CONVERT,
    ROUTE_EDIT_DOCX,
)
MAX_SKILL_ROUTES = 24
ROUTER_SECONDS = 3
# Outcome classes of the agent_router audit event; any non-ok outcome means no route.
ROUTER_OUTCOMES = ("ok", "timeout", "invalid", "busy", "error")
# Answer presets a deliberate route raises to "deep"; "unlimited" stays as it is.
DELIBERATE_RAISES = frozenset({"fast", "balanced", "auto"})
DELIBERATE_PRESET = "deep"
# The explicit command of the image creation tool in CREATE_TOOLS; every other creation
# command but MUSIC_COMMAND is a document kind.
IMAGE_COMMAND = "image"
# Songs are recognized from the user's words only (ADR-233): the router never offers a group for
# them, so its measured vocabulary stays as it is.
MUSIC_COMMAND = "music"
# Characters of the skill-name digest an audit line carries instead of the name.
AUDIT_NAME_HASH_CHARS = 12
# The router answer is a tiny JSON object; anything larger is invalid, never parsed.
MAX_ROUTER_ANSWER_BYTES = 512


class RouterInvalid(ValueError):
    """The router answer is not one JSON object of the turn's schema."""

    def __init__(self):
        super().__init__("router_invalid")


@dataclass(frozen=True, slots=True)
class Route:
    """One parsed router answer; ToolRegistry receives it (or None) as ``route=``."""

    group: str = ROUTE_NONE
    deliberate: bool = False

    @property
    def document_kind(self) -> str | None:
        """Return the kind of a "document:<kind>" group, else None."""
        if self.group.startswith(ROUTE_DOCUMENT_PREFIX):
            return self.group[len(ROUTE_DOCUMENT_PREFIX) :] or None
        return None

    @property
    def skill_name(self) -> str | None:
        """Return the name of a "skill:<name>" group, else None."""
        if self.group.startswith(ROUTE_SKILL_PREFIX):
            return self.group[len(ROUTE_SKILL_PREFIX) :] or None
        return None


NO_ROUTE = Route()


@dataclass(frozen=True, slots=True)
class Widening:
    """What one route may add to the turn's registry inputs; never a removal (S13)."""

    # Registry creation tool names to OR into CreationFlags.requested.
    requested: frozenset = frozenset()
    code: bool = False
    memory: bool = False
    # "convert" or "edit" for a transform route, else None.
    transform: str | None = None
    # A catalog skill name treated as explicitly selected for this turn (R6), else None.
    skill: str | None = None

    @property
    def empty(self) -> bool:
        """True when the route adds nothing."""
        return not (
            self.requested or self.code or self.memory or self.transform or self.skill
        )


NO_WIDENING = Widening()


def document_kinds(create_tools: Mapping[str, str]) -> tuple[str, ...]:
    """Return the document kinds of a CREATE_TOOLS mapping, in its order (no image, no song)."""
    return tuple(
        command
        for command in create_tools.values()
        if command not in (IMAGE_COMMAND, MUSIC_COMMAND)
    )


def route_groups(
    *,
    image: bool = False,
    documents: Iterable[str] = (),
    compute: bool = False,
    memory: bool = False,
    convert: bool = False,
    edit_docx: bool = False,
    skills: Iterable[str] = (),
) -> tuple[str, ...]:
    """Return the per-turn closed enum: "none" first, then only groups this turn could offer.

    ``documents`` are the ready document kinds, ``skills`` the trimmed catalog names (at most
    MAX_SKILL_ROUTES are kept, in catalog order). Duplicates and empty names are dropped.
    """
    groups = [ROUTE_NONE]
    if image:
        groups.append(ROUTE_IMAGE)
    for kind in documents:
        group = ROUTE_DOCUMENT_PREFIX + str(kind)
        if kind and group not in groups:
            groups.append(group)
    if compute:
        groups.append(ROUTE_COMPUTE)
    if memory:
        groups.append(ROUTE_MEMORY)
    if convert:
        groups.append(ROUTE_CONVERT)
    if edit_docx:
        groups.append(ROUTE_EDIT_DOCX)
    named = 0
    for name in skills:
        group = ROUTE_SKILL_PREFIX + str(name)
        if not name or group in groups:
            continue
        if named >= MAX_SKILL_ROUTES:
            break
        groups.append(group)
        named += 1
    return tuple(groups)


def router_schema(groups: Iterable[str]) -> dict:
    """Return the router grammar: one group of the closed enum and the deliberate flag."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["group", "deliberate"],
        "properties": {
            "group": {"enum": list(groups)},
            "deliberate": {"type": "boolean"},
        },
    }


def parse_route(raw, groups: Iterable[str]) -> Route:
    """Parse the router answer strictly; anything outside the schema raises RouterInvalid."""
    allowed = tuple(groups)
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            raise RouterInvalid() from None
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_ROUTER_ANSWER_BYTES:
        raise RouterInvalid()
    try:
        value = json.loads(raw)
    except ValueError:
        raise RouterInvalid() from None
    if not isinstance(value, dict) or set(value) != {"group", "deliberate"}:
        raise RouterInvalid()
    group, deliberate = value["group"], value["deliberate"]
    if not isinstance(group, str) or group not in allowed:
        raise RouterInvalid()
    if not isinstance(deliberate, bool):
        raise RouterInvalid()
    return Route(group, deliberate)


def outcome_of(error: BaseException | None) -> str:
    """Classify a router failure into a finite outcome of ROUTER_OUTCOMES ("ok" for None)."""
    if error is None:
        return "ok"
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, RouterInvalid):
        return "invalid"
    code = getattr(error, "code", None)
    if isinstance(code, str) and code.endswith("_busy"):
        return "busy"
    status = getattr(getattr(error, "response", None), "status_code", None)
    if status in {429, 503}:
        return "busy"
    if type(error).__name__ == "IncompleteCompletion":
        # A cut or malformed completion is an answer outside the grammar.
        return "invalid"
    return "error"


def widen(
    route: Route | None,
    *,
    create_tools: Mapping[str, str],
    image_allowed: bool = False,
    arithmetic: bool = False,
) -> Widening:
    """Map one route to OR-only additions (ADR-210 §10.3); None or "none" adds nothing.

    ``create_tools`` is the registry's CREATE_TOOLS mapping; ``image_allowed`` is
    CreationFlags.image; ``arithmetic`` is true when the latest message is only an
    expression (the ADR-215 calc path keeps it, so a compute route adds nothing there).
    """
    if route is None or route.group == ROUTE_NONE:
        return NO_WIDENING
    group = route.group
    if group == ROUTE_IMAGE:
        if not image_allowed:
            return NO_WIDENING
        names = frozenset(
            name for name, command in create_tools.items() if command == IMAGE_COMMAND
        )
        return Widening(requested=names)
    kind = route.document_kind
    if kind is not None:
        if kind in (IMAGE_COMMAND, MUSIC_COMMAND):
            return NO_WIDENING
        names = frozenset(
            name for name, command in create_tools.items() if command == kind
        )
        return Widening(requested=names)
    if group == ROUTE_COMPUTE:
        return NO_WIDENING if arithmetic else Widening(code=True)
    if group == ROUTE_MEMORY:
        return Widening(memory=True)
    if group == ROUTE_CONVERT:
        return Widening(transform="convert")
    if group == ROUTE_EDIT_DOCX:
        return Widening(transform="edit")
    name = route.skill_name
    if name is not None:
        return Widening(skill=name)
    return NO_WIDENING


def widened_requested(requested, widening: Widening):
    """OR the widening's creation names into CreationFlags.requested.

    None means the caller did not narrow by request (everything enabled stays allowed), so
    nothing is added to it; otherwise the result is a superset of ``requested``.
    """
    if requested is None or not widening.requested:
        return requested
    return frozenset(requested) | widening.requested


def routed_transform_intent(kind: str, sources):
    """Return the TransformIntent a convert/edit route ORs in, or None (ADR-210 §10.3).

    Every allowed target of the turn's valid sources and no claimed create kind, so a
    routed transform never suppresses a creation tool the regex offered; without a valid
    source (or a docx source for an edit) there is no intent.
    """
    from src.application.services.transform_intent import any_intent

    return any_intent(kind, sources)


def answer_preset(preset, route: Route | None):
    """Return the answer preset for this turn: a deliberate route raises fast/balanced/auto."""
    if route is not None and route.deliberate and preset in DELIBERATE_RAISES:
        return DELIBERATE_PRESET
    return preset


def audit_group(route: Route | None) -> tuple[str, str | None]:
    """Return the loggable group and, for a skill route, a SHA-256 prefix of its name.

    The skill name itself never reaches a log line (S15); every other group is a finite
    enum value or "document:<kind>" from capability data.
    """
    if route is None:
        return "none", None
    name = route.skill_name
    if name is not None:
        digest = hashlib.sha256(name.encode("utf-8")).hexdigest()
        return "skill", digest[:AUDIT_NAME_HASH_CHARS]
    if route.group.startswith(ROUTE_SKILL_PREFIX):
        return "skill", None
    return route.group, None


def audit_fields(
    route: Route | None,
    outcome: str,
    *,
    ms: int,
    prompt_n: int = -1,
    cache_n: int = -1,
) -> dict:
    """Return the closed agent_router audit record: no text, path or skill name (S15)."""
    group, skill = audit_group(route)
    return {
        "group": group,
        "skill": skill,
        "deliberate": bool(route.deliberate) if route is not None else False,
        "outcome": outcome if outcome in ROUTER_OUTCOMES else "error",
        "ms": int(ms),
        "prompt_n": int(prompt_n),
        "cache_n": int(cache_n),
    }
