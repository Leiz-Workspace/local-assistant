"""Load the pinned MCP server configuration and build its registry (P8 8.2, ADR-213 §7).

The host points ``ASSISTANT_MCP_CONFIG_FILE`` at one private JSON file: each server row
pins exact script bytes by SHA-256, fixed launch arguments, optional signal keywords and a
closed binding list (name ``mcp.<server>.<tool>``, effect R or A, host-written description,
the server's published input schema verbatim). The transports and strict input models are
built once at startup; discovery and budgets stay per turn (``McpRegistry.begin_turn``,
PR #197) and run only on a turn whose user text names a server or a keyword (ADR-213 §3).
An A binding stops the chat loop for approval (tool_registry host_effect W); without an
approval callback McpRegistry also refuses it, so it never runs before the approval card
(ADR-213 rollout 8.5). W and X stay unsupported at the transport layer (ADR-116). No file
configured means no servers: the product behaves exactly as before this module existed.
Any malformed file fails closed with the finite code ``invalid_configuration``.
"""

import asyncio
import copy
import json
import logging
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, create_model

from src.application.services.mcp_adapter import (
    McpAdapter,
    McpError,
    McpServer,
    McpTool,
    canonical,
    schema_digest,
)
from src.application.services.mcp_registry import MAX_TOOLS, McpBinding, McpRegistry
from src.application.services.signal_terms import mentions as _mentions
from src.application.services.signal_terms import terms as _terms
from src.infrastructure.mcp_stdio import PinnedPythonStdio

logger = logging.getLogger(__name__)

SERVER_ID = re.compile(r"[a-z][a-z0-9-]{0,63}")
TOOL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")
BINDING_NAME = re.compile(r"mcp\.[a-z][a-z0-9-]{0,63}\.[A-Za-z0-9_.-]{1,128}")
PROPERTY_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
HASH = re.compile(r"[0-9a-f]{64}")
EFFECTS = frozenset({"R", "A"})
SCALAR_TYPES = {"string": str, "integer": int, "number": float, "boolean": bool}
SCHEMA_TOP_KEYS = frozenset(
    {"type", "properties", "required", "additionalProperties", "title", "description"}
)
SCHEMA_KEYS = frozenset(
    {
        "type",
        "title",
        "description",
        "default",
        "minimum",
        "maximum",
        "minLength",
        "maxLength",
    }
)
MAX_CONFIG_BYTES = 262144
MAX_SERVERS = 8
# McpRegistry admits at most MAX_TOOLS bindings over all servers.
MAX_BINDINGS = MAX_TOOLS
MAX_PROPERTIES = 16
MAX_ARGS = 4
MAX_ARG_BYTES = 512
MAX_SCRIPT_BYTES = 1024
MAX_DESCRIPTION_BYTES = 512
MAX_KEYWORDS = 8
MAX_KEYWORD_CHARS = 64
# Each discovered server costs two of the adapter's eight requests per turn.
MAX_TURN_SERVERS = 2


@dataclass(frozen=True, slots=True, repr=False)
class McpServerSpec:
    """Bind one host-reviewed script, its hash, launch arguments, keywords and bindings."""

    identifier: str
    script: str
    script_sha256: str
    pinned_args: tuple[str, ...]
    bindings: tuple[dict[str, Any], ...]
    keywords: tuple[str, ...] = ()


class ConfiguredMcpRegistry(McpRegistry):
    """An McpRegistry built from the config file, with the per-turn signal of ADR-213 §3.

    A turn discovers and exposes only the servers of its signaled bindings, so a server
    the user did not name is never spawned and cannot cost the named one its tools. An
    adapter closed by a timeout or a cancelled turn is rebuilt from the pinned specs on
    the next signaled turn (the script hash is checked again).
    """

    def __init__(
        self, adapter, bindings, *, approval=None, signals=(), rebuild=None, specs=()
    ):
        super().__init__(adapter, bindings, approval=approval)
        self.specs = tuple(specs)
        # (binding name, server id, own terms, server terms) in config order.
        self.signals = tuple(signals)
        self.rebuild = rebuild
        self.turn_names = frozenset()
        self.shut_down = False
        # One exchange at a time per adapter: the O3 loop runs a step's reads together,
        # and the adapter refuses a second concurrent exchange as ``busy``.
        self._serial = asyncio.Lock()

    def signaled(self, text, limit):
        """Return at most ``limit`` binding names the user's own text signals, best first.

        A binding whose operation or own keyword is named comes first; then the other
        bindings of a server named by identifier or keyword, in config order; at most
        MAX_TURN_SERVERS servers per turn, so discovery leaves calls in the turn's budget.
        No signal returns () and the turn's catalog stays byte-identical.
        """
        if type(text) is not str or not text or limit < 1:
            return ()
        folded = unicodedata.normalize("NFC", text).casefold()
        own, by_server = [], []
        for name, server_id, terms, server_terms in self.signals:
            if _mentions(folded, terms):
                own.append((name, server_id))
            elif _mentions(folded, server_terms):
                by_server.append((name, server_id))
        chosen, servers = [], []
        for name, server_id in own + by_server:
            if server_id not in servers:
                if len(servers) >= MAX_TURN_SERVERS:
                    continue
                servers.append(server_id)
            chosen.append(name)
            if len(chosen) >= limit:
                break
        return tuple(chosen)

    async def begin_turn(self, owner, names=None):
        """Restart the turn budgets and discover only the servers of ``names`` (all if None)."""
        async with self._serial:
            return await self._begin_turn(owner, names)

    async def execute(self, owner, name, arguments):
        async with self._serial:
            return await super().execute(owner, name, arguments)

    async def _begin_turn(self, owner, names):
        self._ready, self.turn_names = False, frozenset()
        if self.shut_down:
            # Closed by the host on purpose: never respawn servers nobody will reap.
            raise McpError("closed")
        # A timed-out adapter, or one whose server crashed or sent a bad frame (its
        # transport closes on its own), would refuse every later turn: start fresh.
        broken = self.adapter.closed or any(
            _gone(row.transport) for row in self.adapter.servers.values()
        )
        if broken and self.rebuild is not None:
            closed, self.adapter = self.adapter, self.rebuild()
            await closed.close()
            logger.info("mcp_adapter_rebuilt")
        self.adapter.begin_turn()
        chosen = tuple(
            name
            for name in (self.bindings if names is None else names)
            if name in self.bindings
        )
        for server_id in dict.fromkeys(
            self.bindings[name].server_id for name in chosen
        ):
            await self.adapter.discover(owner, server_id)
        self.turn_names = frozenset(chosen)
        self._ready = True
        return chosen

    async def close(self):
        self.shut_down, self._ready, self.turn_names = True, False, frozenset()
        await super().close()

    def describe(self):
        """The configured servers for the Connections panel: id, launch scope and tools.

        Built from the host's own config only (never from a server's reply), so it needs no
        spawn and shows what the owner configured, in config order.
        """
        return [
            {
                "id": spec.identifier,
                "scope": list(spec.pinned_args),
                "keywords": list(spec.keywords),
                "tools": [
                    {
                        "name": row["name"],
                        "operation": row["operation"],
                        "effect": row["effect"],
                        "description": row["description"],
                    }
                    for row in spec.bindings
                ],
            }
            for spec in self.specs
        ]

    def catalog(self):
        return tuple(
            item for item in super().catalog() if item["name"] in self.turn_names
        )

    def get(self, name):
        return super().get(name) if name in self.turn_names else None


def _gone(transport):
    """A transport that closed itself, or whose server exited (a CPU-ceiling retirement)."""
    if getattr(transport, "closed", False) is True:
        return True
    process = getattr(transport, "process", None)
    return process is not None and process.returncode is not None


def turn_bindings(registry, text, limit):
    """The binding names one chat turn may offer: the signaled ones of a configured registry.

    A registry injected by a caller (tests, a host that builds its own) has no signal
    terms; it keeps its earlier behavior and offers its bindings in order.
    """
    signaled = getattr(registry, "signaled", None)
    if callable(signaled):
        return signaled(text, limit)
    return tuple(registry.bindings)[:limit]


async def begin_signaled_turn(registry, owner, names):
    """Start one chat turn: a configured registry discovers only the named servers."""
    if isinstance(registry, ConfiguredMcpRegistry):
        return await registry.begin_turn(owner, names)
    return await registry.begin_turn(owner)


def load_server_specs(environ=None):
    """Return the pinned server specs from ASSISTANT_MCP_CONFIG_FILE, or () when unset.

    A file that is configured but unreadable or malformed fails closed with
    ``invalid_configuration``; with no path the product keeps its earlier behavior.
    """
    environ = os.environ if environ is None else environ
    path = environ.get("ASSISTANT_MCP_CONFIG_FILE")
    if not path:
        return ()
    try:
        specs = _load(path)
    except Exception:
        # TypeError, RecursionError, a pydantic error: never a traceback with config bytes.
        raise McpError("invalid_configuration") from None
    logger.info("mcp_config_loaded servers=%d", len(specs))
    return specs


def _load(path):
    """Read and validate the whole config document."""
    document = json.loads(
        _read_bounded(path),
        object_pairs_hook=_unique_object,
        parse_constant=_refuse_constant,
    )
    if type(document) is not dict or set(document) != {"version", "servers"}:
        raise McpError("invalid_configuration")
    if type(document["version"]) is not int or document["version"] != 1:
        raise McpError("invalid_configuration")
    servers = document["servers"]
    if type(servers) is not list or not 1 <= len(servers) <= MAX_SERVERS:
        raise McpError("invalid_configuration")
    specs, identifiers = [], set()
    for row in servers:
        spec = _server_spec(row)
        if spec.identifier in identifiers:
            raise McpError("invalid_configuration")
        identifiers.add(spec.identifier)
        specs.append(spec)
    if sum(len(spec.bindings) for spec in specs) > MAX_BINDINGS:
        raise McpError("invalid_configuration")
    return tuple(specs)


def _read_bounded(path):
    """Read one regular, non-symlink file of at most MAX_CONFIG_BYTES without blocking."""
    try:
        descriptor = os.open(
            path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        )
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise McpError("invalid_configuration")
            raw = stream.read(MAX_CONFIG_BYTES + 1)
    except (OSError, TypeError, ValueError):
        raise McpError("invalid_configuration") from None
    if not 1 <= len(raw) <= MAX_CONFIG_BYTES:
        raise McpError("invalid_configuration")
    return raw


def _refuse_constant(name):
    """Refuse NaN and Infinity, which JSON does not define."""
    raise McpError("invalid_configuration")


def _unique_object(pairs):
    """Refuse a JSON object that repeats a key (the last one would silently win)."""
    out = {}
    for key, value in pairs:
        if key in out:
            raise McpError("invalid_configuration")
        out[key] = value
    return out


def _keywords(value):
    """Validate an optional closed keyword list."""
    if (
        type(value) is not list
        or len(value) > MAX_KEYWORDS
        or not all(
            type(item) is str
            and 2 <= len(item) <= MAX_KEYWORD_CHARS
            and item == item.strip()
            and item.isprintable()
            for item in value
        )
    ):
        raise McpError("invalid_configuration")
    return tuple(value)


def _server_spec(row):
    """Validate one closed server row: identifier, script, hash, arguments and bindings."""
    if type(row) is not dict or not set(row) <= {
        "identifier",
        "script",
        "script_sha256",
        "args",
        "keywords",
        "bindings",
    }:
        raise McpError("invalid_configuration")
    identifier, script, digest = (
        row.get("identifier"),
        row.get("script"),
        row.get("script_sha256"),
    )
    if (
        type(identifier) is not str
        or SERVER_ID.fullmatch(identifier) is None
        or type(script) is not str
        or not script
        or len(script.encode("utf-8")) > MAX_SCRIPT_BYTES
        or type(digest) is not str
        or HASH.fullmatch(digest) is None
    ):
        raise McpError("invalid_configuration")
    arguments = row.get("args", [])
    if (
        type(arguments) is not list
        or len(arguments) > MAX_ARGS
        or not all(
            type(item) is str
            and 1 <= len(item.encode("utf-8")) <= MAX_ARG_BYTES
            and item == item.strip()
            and "\n" not in item
            and "\r" not in item
            for item in arguments
        )
    ):
        raise McpError("invalid_configuration")
    keywords = _keywords(row.get("keywords", []))
    bindings = row.get("bindings")
    if type(bindings) is not list or not 1 <= len(bindings) <= MAX_BINDINGS:
        raise McpError("invalid_configuration")
    rows, names, operations = [], set(), set()
    for binding in bindings:
        out = _binding(binding, identifier)
        if out["name"] in names or out["operation"] in operations:
            raise McpError("invalid_configuration")
        names.add(out["name"])
        operations.add(out["operation"])
        rows.append(out)
    return McpServerSpec(
        identifier, script, digest, tuple(arguments), tuple(rows), keywords
    )


def _binding(binding, identifier):
    """Validate one closed binding of the server ``identifier``."""
    if type(binding) is not dict or not set(binding) <= {
        "name",
        "operation",
        "effect",
        "description",
        "keywords",
        "schema",
    }:
        raise McpError("invalid_configuration")
    name, operation = binding.get("name"), binding.get("operation")
    effect = binding.get("effect", "R")
    description = binding.get("description", "Host-registered MCP operation")
    schema = binding.get("schema")
    if (
        type(name) is not str
        or BINDING_NAME.fullmatch(name) is None
        # The name shown to the model and in approval previews names the server that runs it.
        or not name.startswith(f"mcp.{identifier}.")
        or type(operation) is not str
        or TOOL_NAME.fullmatch(operation) is None
        or type(effect) is not str
        or effect not in EFFECTS
        or type(description) is not str
        or not description.strip()
        or len(description.encode("utf-8")) > MAX_DESCRIPTION_BYTES
    ):
        raise McpError("invalid_configuration")
    keywords = _keywords(binding.get("keywords", []))
    _input_model(name, schema)  # Refuses any schema the strict builder cannot honor.
    return {
        "name": name,
        "operation": operation,
        "effect": effect,
        "description": description,
        "keywords": keywords,
        "schema": schema,
    }


def build_registry(owner, specs, *, approval=None):
    """Return one ConfiguredMcpRegistry built from the pinned specs, or None without specs.

    The transports (which verify the script hash on a guarded bounded read) and the input
    models are built here once; nothing is spawned before a signaled turn's discovery.
    """
    if not specs:
        return None
    try:
        return _build(owner, specs, approval)
    except Exception:
        # Every refusal, an McpError of the transport or adapter included, has one code.
        raise McpError("invalid_configuration") from None


def _adapter(owner, specs):
    """Build one adapter over fresh transports; each transport re-verifies its script hash."""
    servers = []
    for spec in specs:
        try:
            transport = PinnedPythonStdio(
                spec.script, spec.script_sha256, pinned_args=spec.pinned_args
            )
        except McpError as error:
            logger.warning(
                "mcp_server_refused server=%s code=%s", spec.identifier, error.code
            )
            raise
        tools = []
        for row in spec.bindings:
            model = _input_model(row["name"], row["schema"])
            tools.append(McpTool(row["operation"], model, schema_digest(model), True))
        servers.append(McpServer(spec.identifier, owner, transport, tuple(tools)))
    return McpAdapter(owner, tuple(servers), profile="core")


def _build(owner, specs, approval):
    if not all(type(item) is McpServerSpec for item in specs):
        raise McpError("invalid_configuration")
    specs = tuple(specs)
    bindings, signals = [], []
    for spec in specs:
        server_terms = _terms(spec.identifier) + _terms(*spec.keywords, floor=2)
        for row in spec.bindings:
            bindings.append(
                McpBinding(
                    row["name"],
                    spec.identifier,
                    row["operation"],
                    row["effect"],
                    row["description"],
                )
            )
            signals.append(
                (
                    row["name"],
                    spec.identifier,
                    _terms(row["operation"]) + _terms(*row["keywords"], floor=2),
                    server_terms,
                )
            )
    registry = ConfiguredMcpRegistry(
        _adapter(owner, specs),
        tuple(bindings),
        approval=approval,
        signals=signals,
        rebuild=lambda: _adapter(owner, specs),
        specs=specs,
    )
    logger.info(
        "mcp_registry_built servers=%d bindings=%d actions=%d",
        len(specs),
        len(bindings),
        sum(1 for item in bindings if item.effect == "A"),
    )
    return registry


def _text(value):
    """A bounded schema title or description."""
    return (
        type(value) is str
        and value.isprintable()
        and len(value.encode("utf-8")) <= MAX_DESCRIPTION_BYTES
    )


def _input_model(name, schema):
    """Build the strict input model of one binding from the server's published schema.

    The declared schema is the server's ``inputSchema`` verbatim, limited to a bounded flat
    object of scalar fields (the subset the tool grammar accepts). The model validates
    exactly those fields (strict, extra=forbid) and reports the declared schema as its JSON
    schema, so ``schema_digest`` equals the digest discovery compares against the server.
    Every optional field must carry a default: the adapter sends the dumped model, and a
    null the server never declared is not sent.
    """
    if (
        type(schema) is not dict
        or not set(schema) <= SCHEMA_TOP_KEYS
        or schema.get("type") != "object"
        or schema.get("additionalProperties", False) is not False
        or type(schema.get("properties")) is not dict
        or len(schema["properties"]) > MAX_PROPERTIES
        or ("title" in schema and not _text(schema["title"]))
        or ("description" in schema and not _text(schema["description"]))
    ):
        raise McpError("invalid_configuration")
    required = schema.get("required", [])
    if (
        type(required) is not list
        or not all(type(item) is str for item in required)
        or len(set(required)) != len(required)
        or not set(required) <= set(schema["properties"])
    ):
        raise McpError("invalid_configuration")
    fields = {}
    for key, value in schema["properties"].items():
        if (
            type(key) is not str
            or PROPERTY_NAME.fullmatch(key) is None
            # Names pydantic takes as model configuration or methods, never as fields.
            or key.startswith("model_")
            or hasattr(BaseModel, key)
            or type(value) is not dict
            or not set(value) <= SCHEMA_KEYS
            or type(value.get("type")) is not str
            or value["type"] not in SCALAR_TYPES
            or ("title" in value and not _text(value["title"]))
            or ("description" in value and not _text(value["description"]))
        ):
            raise McpError("invalid_configuration")
        kind = value["type"]
        python_type = SCALAR_TYPES[kind]
        constraints = {}
        for key_json, key_model in (("minimum", "ge"), ("maximum", "le")):
            if key_json in value:
                if kind not in {"integer", "number"} or type(value[key_json]) not in (
                    int,
                    float,
                ):
                    raise McpError("invalid_configuration")
                constraints[key_model] = value[key_json]
        for key_json, key_model in (
            ("minLength", "min_length"),
            ("maxLength", "max_length"),
        ):
            if key_json in value:
                if (
                    kind != "string"
                    or type(value[key_json]) is not int
                    or value[key_json] < 0
                ):
                    raise McpError("invalid_configuration")
                constraints[key_model] = value[key_json]
        if key in required:
            if "default" in value:
                raise McpError("invalid_configuration")
            fields[key] = (python_type, Field(..., **constraints))
            continue
        if "default" not in value:
            raise McpError("invalid_configuration")
        default = value["default"]
        if not (
            type(default) is python_type or (kind == "number" and type(default) is int)
        ) or not _within(default, constraints):
            raise McpError("invalid_configuration")
        fields[key] = (python_type, Field(default=default, **constraints))
    declared = copy.deepcopy(schema)

    def pin(json_schema):
        # The reported schema is the declared one, byte for byte (ADR-116 digest pinning).
        json_schema.clear()
        json_schema.update(copy.deepcopy(declared))

    model = create_model(
        "McpArgs",
        __config__=ConfigDict(extra="forbid", strict=True, json_schema_extra=pin),
        **fields,
    )
    # The pinned schema always reports the declared one, so check the real fields instead.
    if (
        not issubclass(model, BaseModel)
        or list(model.model_fields) != list(schema["properties"])
        or {key for key, item in model.model_fields.items() if item.is_required()}
        != set(required)
        or canonical(model.model_json_schema()) != canonical(declared)
    ):
        raise McpError("invalid_configuration")
    return model


def _within(value, constraints):
    """Whether a declared default satisfies its own declared bounds."""
    if "ge" in constraints and value < constraints["ge"]:
        return False
    if "le" in constraints and value > constraints["le"]:
        return False
    if "min_length" in constraints and len(value) < constraints["min_length"]:
        return False
    if "max_length" in constraints and len(value) > constraints["max_length"]:
        return False
    return True
