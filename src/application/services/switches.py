"""The one table of the app's switches, its other settings, and the switches it no longer has.

Leaf module: standard library only, no import of the project, no logging and no environment read
at import. The app imports it; scripts/aevra_stack.py loads it by path, so both apply one rule.

A switch is something the owner may want off. Everything else is always on, or follows a setting
(a path, a choice, a number). Adding a switch means adding it here and in tests/test_switches.py.
"""

import os
from dataclasses import dataclass

IMAGE = "ASSISTANT_IMAGE_GENERATION_ENABLED"
VIDEO = "ASSISTANT_VIDEO_GENERATION_ENABLED"
MUSIC = "ASSISTANT_MUSIC_GENERATION_ENABLED"
IMAGE_MODEL = "ASSISTANT_IMAGE_MODEL"
VOICE = "ASSISTANT_VOICE_ENABLED"
CODE_RUN = "ASSISTANT_CODE_RUN"
GOOGLE = "ASSISTANT_CONNECTOR_GOOGLE_ENABLED"
GOOGLE_DESTRUCTIVE = "ASSISTANT_CONNECTOR_DESTRUCTIVE_ENABLED"
TAILNET = "ASSISTANT_TAILNET_ACCESS"
API_KEYS = "ASSISTANT_API_KEYS"
API_KEYS_DOCS = "ASSISTANT_API_KEYS_DOCS"
WEB_AUTO_SESSION = "ASSISTANT_WEB_AUTO_SESSION"
WORKSPACE_CODING = "ASSISTANT_WORKSPACE_CODING"
OPEN_SOURCES = "ASSISTANT_SEARCH_OPEN_SOURCES"
AUTO_INDEX = "ASSISTANT_RAG_AUTO_INDEX"
TOOL_GUARD = "ASSISTANT_RAG_TOOL_GUARD"
DATABASE = "DATABASE_URL"
INGESTION_CONFIG = "ASSISTANT_INGESTION_CONFIG_FILE"
WORKSPACE_CONFIG = "ASSISTANT_WORKSPACE_CONFIG_FILE"
CHECKPOINT_ROOT = "ASSISTANT_CHECKPOINT_ROOT"
CHECKS_ROOT = "ASSISTANT_CHECKS_ROOT"

# How a switch reads its value. Every rule turns it on only for exactly "1" and reads an unset
# variable as off; they differ in what an unusable value does.
ONE = (
    "one"  # anything else is off in the app; the stack checker refuses it (--features)
)
STRICT = "strict"  # only 0 or 1; anything else, empty included, stops the start
STRICT_EMPTY = "strict_empty"  # like STRICT, but empty is off
CHOICE = "choice"  # one of ``choices``; unset or empty is the first one
VALUES = {
    ONE: frozenset({"", "0", "1"}),
    STRICT: frozenset({"0", "1"}),
    STRICT_EMPTY: frozenset({"", "0", "1"}),
}


@dataclass(frozen=True)
class Switch:
    """One thing the owner may turn off: why it is a switch, how it reads, and when it must go."""

    reason: str
    rule: str = ONE
    # The code that stops the start on an unusable value (STRICT and STRICT_EMPTY).
    refusal: str | None = None
    # ISO date by which a temporary switch is decided and removed; None for a permanent one.
    until: str | None = None
    choices: tuple = ()


SWITCHES = {
    IMAGE: Switch("pictures need 8 GiB of weights and take the GPU"),
    VIDEO: Switch("a clip stops the chat while it is filmed"),
    MUSIC: Switch("songs need their own weights and take the GPU"),
    IMAGE_MODEL: Switch(
        "the two picture models differ in licence and speed",
        CHOICE,
        choices=("flux2-klein-4b", "flux3-klein"),
    ),
    VOICE: Switch(
        "the voice files and the microphone are not on every machine",
        STRICT,
        "voice_flag_invalid",
    ),
    CODE_RUN: Switch("runs programs the model wrote, in a sandbox"),
    GOOGLE: Switch(
        "reaches the owner's Google account", STRICT, "connector_google_flag_invalid"
    ),
    GOOGLE_DESTRUCTIVE: Switch(
        "sends mail and deletes in the Google account",
        STRICT,
        "connector_destructive_flag_invalid",
    ),
    TAILNET: Switch(
        "lets other devices in", STRICT_EMPTY, "tailnet_access_flag_invalid"
    ),
    API_KEYS: Switch("lets outside apps in", STRICT_EMPTY, "api_keys_flag_invalid"),
    API_KEYS_DOCS: Switch(
        "opens /docs and the key login through a public tunnel",
        STRICT_EMPTY,
        "api_keys_docs_flag_invalid",
    ),
    WEB_AUTO_SESSION: Switch("opens a session for the local browser without pairing"),
    WORKSPACE_CODING: Switch(
        "reads workspace code into the model; its write half has no approval page yet"
    ),
    OPEN_SOURCES: Switch(
        "on trial: topic sites before the search engine", until="2027-01-15"
    ),
    AUTO_INDEX: Switch("on trial: indexes uploads by itself", until="2027-02-28"),
    TOOL_GUARD: Switch("on trial: checks passages found by a tool", until="2027-02-28"),
}

# Paths, addresses, lists, budgets and policies: each is read where it is used.
SETTINGS = frozenset(
    {
        "ASSISTANT_API_KEYS_FILE",
        "ASSISTANT_ATTACHMENTS_SPOOL_DIR",
        "ASSISTANT_AUTH_FILE",
        CHECKPOINT_ROOT,
        "ASSISTANT_CHECKS_PYTHON_PATH",
        "ASSISTANT_CHECKS_PYTHON_SHA256",
        CHECKS_ROOT,
        "ASSISTANT_CHECKS_RUFF_PATH",
        "ASSISTANT_CHECKS_RUFF_SHA256",
        "ASSISTANT_CHECKS_STDLIB_ROOT",
        "ASSISTANT_CODE_VENV",
        "ASSISTANT_CONNECTOR_VAULT_ADDR",
        "ASSISTANT_CONNECTOR_VAULT_APPROLE_FILE",
        "ASSISTANT_CONNECTOR_VAULT_CA_FILE",
        "ASSISTANT_EDITION",
        "ASSISTANT_FILES_ROOT",
        "ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE",
        "ASSISTANT_HARNESS_NAMESPACE_ID",
        "ASSISTANT_HARNESS_STATE_DIR",
        "ASSISTANT_IMAGE_EDIT_PEOPLE",
        INGESTION_CONFIG,
        "ASSISTANT_MCP_CONFIG_FILE",
        "ASSISTANT_MEDIA_JOB_DIR",
        "ASSISTANT_MODEL_STORE",
        "ASSISTANT_OCR_ENGINE",
        "ASSISTANT_OCR_LANGS",
        "ASSISTANT_OCR_OVISOCR3_URL",
        "ASSISTANT_PUBLIC_ORIGINS",
        "ASSISTANT_RAG_OWNER_ID",
        "ASSISTANT_RAG_QUERY_IDLE_SECONDS",
        "ASSISTANT_RAG_QUERY_PREWARM",
        "ASSISTANT_SEARCH_CONTACT",
        "ASSISTANT_TAILNET_LOGINS",
        "ASSISTANT_VIDEO_MODEL",
        "ASSISTANT_VOICE_MANIFEST",
        "ASSISTANT_VOICE_OFF_REASON",
        "ASSISTANT_VOICE_PURPOSE",
        WORKSPACE_CONFIG,
    }
)

OFF = frozenset({"", "0", "off"})
ON = frozenset({"1"})


@dataclass(frozen=True)
class Removed:
    """A switch the app no longer has: what it does now, so an old line can be judged.

    ``on`` holds the values that ask for what the app does while the feature is on, None for a
    deleted feature. The feature is on while every name in ``needs`` is set ("1" for a switch, not
    empty for a setting), or any of them with ``any_need``. ``part`` marks a feature that was
    already nothing without its parent switch: its old "1" then still changes nothing.
    ``ignored`` is a setting of a deleted feature, harmless with any value.
    """

    on: frozenset | None = ON
    needs: tuple = ()
    any_need: bool = False
    part: bool = False
    ignored: bool = False


ALWAYS = Removed()
DELETED = Removed(on=None)
IGNORED = Removed(on=None, ignored=True)
WITH_DATABASE = Removed(needs=(DATABASE,))
WITH_INGESTION = Removed(needs=(DATABASE, INGESTION_CONFIG))
WITH_WORKSPACE = Removed(needs=(WORKSPACE_CONFIG,))
WITH_CODING = Removed(needs=(WORKSPACE_CONFIG, WORKSPACE_CODING))
WITH_PATCHES = Removed(needs=(*WITH_CODING.needs, CHECKPOINT_ROOT))
WITH_CHECKS = Removed(needs=(*WITH_PATCHES.needs, CHECKS_ROOT))
WITH_IMAGE = Removed(needs=(IMAGE,), part=True)
WITH_VIDEO = Removed(needs=(VIDEO,), part=True)

REMOVED = {
    # Always on.
    "ASSISTANT_AGENT_CREATE_TOOLS": ALWAYS,
    "ASSISTANT_AGENT_ENGINE": Removed(on=frozenset({"o3"})),
    "ASSISTANT_AGENT_LOOP": Removed(on=frozenset({"auto"})),
    "ASSISTANT_ATTACHMENTS_ENABLED": ALWAYS,
    "ASSISTANT_DOC_TEMPLATES": ALWAYS,
    "ASSISTANT_HARNESS_ENABLED": ALWAYS,
    "ASSISTANT_KEEP_UPLOADS": ALWAYS,
    "ASSISTANT_MEDIA_PROMPT_TRANSLATE": Removed(on=frozenset({"always"})),
    "ASSISTANT_MEDIA_PROMPT_UPSAMPLER": ALWAYS,
    "ASSISTANT_MEDIA_SAFETY": ALWAYS,
    "ASSISTANT_O3_TEXT_WITH_CALLS": Removed(on=frozenset({"continue"})),
    "ASSISTANT_PICTURE_LOOK": ALWAYS,
    "ASSISTANT_RAG_EMBEDDER": Removed(on=frozenset({"", "qwen3-0.6b"})),
    "ASSISTANT_WEB_FETCH_ENABLED": ALWAYS,
    "ASSISTANT_WEB_SEARCH_ENABLED": ALWAYS,
    # On with a switch the app keeps.
    "ASSISTANT_AGENT_EDIT_PLAN": Removed(needs=(CODE_RUN,), part=True),
    "ASSISTANT_AGENT_FILE_CODE": Removed(needs=(CODE_RUN,), part=True),
    "ASSISTANT_AGENT_IMAGE_TOOL": WITH_IMAGE,
    "ASSISTANT_API_DOCS": Removed(needs=(API_KEYS_DOCS,)),
    "ASSISTANT_CONNECTOR_ACTIONS_ENABLED": Removed(needs=(GOOGLE,), part=True),
    "ASSISTANT_DIALOGUE_VIDEO_ENABLED": WITH_VIDEO,
    "ASSISTANT_EXPRESSIVE_VOICES_ENABLED": WITH_VIDEO,
    "ASSISTANT_GPU_EXCLUSIVE_JOBS": Removed(
        needs=(VIDEO, MUSIC), any_need=True, part=True
    ),
    "ASSISTANT_IMAGE_EDIT": WITH_IMAGE,
    "ASSISTANT_SOUND_EFFECTS_ENABLED": WITH_VIDEO,
    "ASSISTANT_TALKING_FILM_ENABLED": WITH_VIDEO,
    # On with the setting it needs.
    "ASSISTANT_APPROVAL_ENABLED": WITH_WORKSPACE,
    "ASSISTANT_CHECKPOINT_ENABLED": WITH_PATCHES,
    "ASSISTANT_CHECKS_ENABLED": WITH_CHECKS,
    "ASSISTANT_CODING_WORKFLOW_CONTROLS_ENABLED": WITH_CHECKS,
    "ASSISTANT_CODING_WORKFLOW_ENABLED": WITH_CHECKS,
    "ASSISTANT_FILES_ENABLED": WITH_DATABASE,
    "ASSISTANT_GROUNDED_ENABLED": WITH_INGESTION,
    "ASSISTANT_INGESTION_ENABLED": WITH_INGESTION,
    "ASSISTANT_MEMORY_ENABLED": WITH_DATABASE,
    "ASSISTANT_PATCH_ENABLED": WITH_PATCHES,
    "ASSISTANT_PLANNING_ENABLED": WITH_WORKSPACE,
    "ASSISTANT_RAG_DEPLOYMENT_ENABLED": Removed(needs=(INGESTION_CONFIG,)),
    "ASSISTANT_RETRIEVAL_ENABLED": WITH_INGESTION,
    "ASSISTANT_WORKSPACE_DIAGNOSE_ENABLED": WITH_CODING,
    "ASSISTANT_WORKSPACE_ENABLED": WITH_WORKSPACE,
    "ASSISTANT_WORKSPACE_EXPLAIN_ENABLED": WITH_CODING,
    # Deleted with their code.
    "ASSISTANT_AGENT_ROUTER": DELETED,
    "ASSISTANT_AGENT_TRANSFORM_TOOLS": DELETED,
    "ASSISTANT_DECISION_LAYER": DELETED,
    "ASSISTANT_GPU_TELEMETRY": DELETED,
    "ASSISTANT_GPU_TELEMETRY_NVML": IGNORED,
    "ASSISTANT_GROUNDED_EXTRACT_ENABLED": DELETED,
    "ASSISTANT_LIPSYNC_ENABLED": DELETED,
    "ASSISTANT_LIPSYNC_MODEL": DELETED,
    "ASSISTANT_MEDIA_AI_LABEL": DELETED,
    "ASSISTANT_MEDIA_CORE_REVIEW_IMAGE": DELETED,
    "ASSISTANT_RAG_HYBRID": DELETED,
    "ASSISTANT_RAG_PASSIVE": DELETED,
    "ASSISTANT_RAG_RERANK": DELETED,
    "ASSISTANT_RAG_RERANK_DEVICE": IGNORED,
    "ASSISTANT_RAG_RERANK_GPU_FALLBACK": IGNORED,
    "ASSISTANT_RAG_RERANK_GPU_IDLE_SECONDS": IGNORED,
    "ASSISTANT_RAG_RERANK_IDLE_SECONDS": IGNORED,
    "ASSISTANT_RAG_RERANK_MODEL": IGNORED,
    "ASSISTANT_RAG_VAULT_SECRET_PATH": IGNORED,
    "ASSISTANT_SKILLS_CLAUDE_DIR": DELETED,
    "ASSISTANT_SKILL_CATALOG": DELETED,
    "ASSISTANT_SPEECH_SYNTHESIS_ENABLED": DELETED,
}


def usable(variable, value):
    """Whether a kept switch accepts this value; None is an unset variable."""
    switch = SWITCHES[variable]
    if value is None:
        return True
    if switch.rule == CHOICE:
        return value == "" or value in switch.choices
    return value in VALUES[switch.rule]


def enabled(variable, environ=None):
    """Whether a switch is on; a strict switch with an unusable value raises its refusal code."""
    source = os.environ if environ is None else environ
    value = source.get(variable)
    refusal = SWITCHES[variable].refusal
    if refusal is not None and not usable(variable, value):
        raise RuntimeError(refusal)
    return value == "1"


def choice(variable, environ=None):
    """The chosen value, the first choice when unset or empty, None for an unknown one."""
    source = os.environ if environ is None else environ
    value = source.get(variable) or ""
    if not usable(variable, value):
        return None
    return value or SWITCHES[variable].choices[0]


def has(name, environ):
    """Whether a prerequisite is there: a switch set to 1, or a setting that is not empty."""
    value = environ.get(name) or ""
    return value == "1" if name in SWITCHES else value != ""


def still_true(variable, environ):
    """Whether the old line of a removed switch asks for what the app now does."""
    switch, value = REMOVED[variable], environ[variable]
    if switch.ignored:
        return True
    if switch.on is None:
        return value in OFF
    needs = [has(name, environ) for name in switch.needs]
    if not needs or (any(needs) if switch.any_need else all(needs)):
        return value in switch.on
    return value in OFF or (switch.part and value in switch.on)


def removed_lines(environ=None):
    """Return (names without effect, names to refuse) of the removed switches still set.

    Names only, sorted; a value never leaves this function.
    """
    source = os.environ if environ is None else environ
    names = sorted(name for name in REMOVED if source.get(name) is not None)
    refused = [name for name in names if not still_true(name, source)]
    return [name for name in names if name not in refused], refused
