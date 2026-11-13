"""Check by AST that every product module naming a CORE content route is an allowlisted builder that seals (ADR-195 B2).

This is the second check; it cannot see a body rewritten after the seal, so the
per-builder capture tests stay the primary gate.
"""

import ast
import re
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ROUTE_SOURCE = "runtimes/llama.cpp/tools/server/server.cpp"
ROUTE_COMMIT = "5c8854fd88319125125dc4b836c98b1b215b0f23"
# Every ctx_http.get/post/del registration in ROUTE_SOURCE at ROUTE_COMMIT, in source
# order and without duplicates (the router-mode block, the main table at lines
# 263-304, the stream routes and the optional cors-proxy and tools routes).
# register_gcp_compat only aliases these handlers under an operator-set path.
PINNED_ROUTES = (
    ("post", "/models"),
    ("post", "/models/load"),
    ("post", "/models/unload"),
    ("get", "/models/sse"),
    ("del", "/models"),
    ("get", "/health"),
    ("get", "/v1/health"),
    ("get", "/metrics"),
    ("get", "/props"),
    ("post", "/props"),
    ("get", "/models"),
    ("get", "/v1/models"),
    ("post", "/completion"),
    ("post", "/completions"),
    ("post", "/v1/completions"),
    ("post", "/chat/completions"),
    ("post", "/v1/chat/completions"),
    ("post", "/v1/chat/completions/control"),
    ("post", "/v1/responses"),
    ("post", "/responses"),
    ("post", "/v1/audio/transcriptions"),
    ("post", "/audio/transcriptions"),
    ("post", "/v1/messages"),
    ("post", "/infill"),
    ("post", "/embedding"),
    ("post", "/embeddings"),
    ("post", "/v1/embeddings"),
    ("post", "/rerank"),
    ("post", "/reranking"),
    ("post", "/v1/rerank"),
    ("post", "/v1/reranking"),
    ("post", "/v1/systemone"),
    ("post", "/tokenize"),
    ("post", "/detokenize"),
    ("post", "/apply-template"),
    ("post", "/chat/completions/input_tokens"),
    ("post", "/v1/chat/completions/input_tokens"),
    ("post", "/responses/input_tokens"),
    ("post", "/v1/responses/input_tokens"),
    ("post", "/v1/messages/count_tokens"),
    ("get", "/lora-adapters"),
    ("post", "/lora-adapters"),
    ("get", "/slots"),
    ("post", "/slots/:id_slot"),
    ("get", "/v1/stream"),
    ("post", "/v1/streams/lookup"),
    ("del", "/v1/stream"),
    ("get", "/cors-proxy"),
    ("post", "/cors-proxy"),
    ("get", "/tools"),
    ("post", "/tools"),
)
# Routes that render a chat template, or act on a chat-completion session (control).
TEMPLATE_RENDERING = frozenset(
    {
        "/chat/completions",
        "/v1/chat/completions",
        "/v1/chat/completions/control",
        "/v1/responses",
        "/responses",
        "/v1/audio/transcriptions",
        "/audio/transcriptions",
        "/v1/messages",
        "/v1/systemone",
        "/apply-template",
        "/chat/completions/input_tokens",
        "/v1/chat/completions/input_tokens",
        "/responses/input_tokens",
        "/v1/responses/input_tokens",
        "/v1/messages/count_tokens",
    }
)
# Routes that tokenize caller text with special-token parsing.
TEXT_TOKENIZING = frozenset(
    {
        "/completion",
        "/completions",
        "/v1/completions",
        "/infill",
        "/embedding",
        "/embeddings",
        "/v1/embeddings",
        "/rerank",
        "/reranking",
        "/v1/rerank",
        "/v1/reranking",
        "/tokenize",
    }
)
NON_CONTENT = frozenset(
    {
        "/models",
        "/models/load",
        "/models/unload",
        "/models/sse",
        "/health",
        "/v1/health",
        "/metrics",
        "/props",
        "/v1/models",
        "/detokenize",
        "/lora-adapters",
        "/slots",
        "/slots/:id_slot",
        "/v1/stream",
        "/v1/streams/lookup",
        "/cors-proxy",
        "/tools",
    }
)
GUARDED = TEMPLATE_RENDERING | TEXT_TOKENIZING
# Outbound builders: the content-route literals each holds and its seal_payload calls.
BUILDERS = {
    "apps/api/services/llama_gateway.py": (
        {"/apply-template": 1, "/tokenize": 1, "/v1/chat/completions": 2},
        3,
    ),
    "apps/harness/inference.py": ({"/v1/chat/completions": 2}, 2),
    "apps/harness/summarizer.py": ({"/v1/chat/completions": 1}, 1),
    "src/infrastructure/inference/structured_profile.py": (
        {"/v1/chat/completions": 1},
        1,
    ),
    "src/infrastructure/inference/structured_excerpt_adapter.py": (
        {"/v1/chat/completions": 1},
        1,
    ),
    "src/infrastructure/inference/core_vision_chat.py": (
        {"/v1/chat/completions": 1},
        1,
    ),
    "apps/api/services/vision_ocr.py": ({"/v1/chat/completions": 1}, 1),
}
# Inbound routes this product serves itself; they never call CORE directly.
INBOUND = {
    "apps/harness/browser.py": {"/v1/chat/completions": 2},
    "apps/api/routes/chat.py": {"/completions": 1},
}
# A function that posts a template-rendering route but receives an already sealed body.
SEALED_BY_CALLER = {
    ("src/infrastructure/inference/structured_profile.py", "_complete_native"): (
        "complete"
    ),
}
# The /tokenize body is the rendered template output, which must keep its real control tokens.
UNSEALED_BY_DESIGN = {("apps/api/services/llama_gateway.py", "/tokenize")}


def derive_routes(source):
    """Return every (method, path) registration in a llama.cpp server.cpp, in order, without duplicates."""
    routes = []
    for match in re.finditer(r'ctx_http\.(get|post|del)\s*\(\s*"([^"]+)"', source):
        if (match.group(1), match.group(2)) not in routes:
            routes.append((match.group(1), match.group(2)))
    return tuple(routes)


def route_of(value):
    """Return the guarded route a string constant names, or None."""
    if value in GUARDED:
        return value
    if "://" in value:
        for route in GUARDED:
            if value.endswith(route):
                return route
    return None


def scan():
    """Map every Python file under src/ and apps/ to the guarded routes and seal calls it holds."""
    found = {}
    for path in sorted([*ROOT.glob("src/**/*.py"), *ROOT.glob("apps/**/*.py")]):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        routes, seals, functions = Counter(), 0, {}
        for function in ast.walk(tree):
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for node in ast.walk(function):
                    functions.setdefault(id(node), function.name)
        per_function = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and type(node.value) is str:
                route = route_of(node.value)
                if route is not None:
                    routes[route] += 1
                    name = functions.get(id(node))
                    per_function.setdefault(name, set()).add(route)
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "seal_payload"
            ):
                seals += 1
                per_function.setdefault(functions.get(id(node)), set()).add("SEAL")
        if routes or seals:
            found[path.relative_to(ROOT).as_posix()] = (
                dict(routes),
                seals,
                per_function,
                tree,
            )
    return found


def test_vendored_route_table_is_pinned_to_the_llama_cpp_commit():
    assert (ROOT / "configs/llama-cpp-commit.txt").read_text().strip() == ROUTE_COMMIT
    paths = {path for _, path in PINNED_ROUTES}
    assert len(PINNED_ROUTES) == 51 and len(paths) == 44
    assert TEMPLATE_RENDERING | TEXT_TOKENIZING | NON_CONTENT == paths
    assert not TEMPLATE_RENDERING & TEXT_TOKENIZING
    assert not GUARDED & NON_CONTENT
    for route in (
        "/chat/completions/input_tokens",
        "/responses/input_tokens",
        "/v1/responses/input_tokens",
        "/v1/chat/completions/control",
        "/infill",
        "/apply-template",
        "/tokenize",
        "/v1/audio/transcriptions",
        "/embedding",
        "/embeddings",
        "/v1/embeddings",
        "/rerank",
        "/reranking",
        "/v1/rerank",
        "/v1/reranking",
    ):
        assert route in GUARDED


def test_vendored_route_table_matches_the_runtime_source_when_present():
    source = ROOT / ROUTE_SOURCE
    if not source.is_file():
        pytest.skip("runtimes/llama.cpp is not checked out here")
    assert derive_routes(source.read_text(encoding="utf-8")) == PINNED_ROUTES


def test_content_routes_appear_only_in_allowlisted_builders_that_seal():
    found = scan()
    holders = {path for path, (routes, _, _, _) in found.items() if routes}
    assert holders == set(BUILDERS) | set(INBOUND)
    for path, (routes, seals) in BUILDERS.items():
        assert found[path][0] == routes, path
        assert found[path][1] == seals, path
        imports = {
            (node.module, alias.name)
            for node in ast.walk(found[path][3])
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        }
        assert (
            "src.infrastructure.inference.core_request_seal",
            "seal_payload",
        ) in imports, path
    for path, routes in INBOUND.items():
        assert found[path][0] == routes and found[path][1] == 0, path


def test_every_function_posting_a_template_route_seals_its_body():
    found = scan()
    for path in BUILDERS:
        per_function = found[path][2]
        for name, marks in per_function.items():
            routes = marks - {"SEAL"}
            if not routes:
                continue
            unsealed = {
                route for route in routes if (path, route) not in UNSEALED_BY_DESIGN
            }
            if not unsealed or "SEAL" in marks:
                continue
            sealer = SEALED_BY_CALLER.get((path, name))
            assert sealer is not None, (path, name)
            assert "SEAL" in per_function[sealer], (path, sealer)
            assert unsealed <= TEMPLATE_RENDERING


def test_grounded_precheck_seals_without_naming_a_route():
    found = scan()
    routes, seals, _, _ = found["apps/api/services/grounded.py"]
    assert routes == {} and seals == 1
