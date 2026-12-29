"""Start, stop and inspect the mutually exclusive Aevra stacks (ADR-201 slice S7, option A).

llama runs in Compose; the Aevra app runs natively on the host as a transient systemd user unit, so
the host bwrap sandbox (voice workers, PDF and image extraction) works. llama-pause and
llama-resume stop and restart only the llama container for an exclusive GPU job (ADR-228), behind
ASSISTANT_GPU_EXCLUSIVE_JOBS=1.
"""

import argparse
import ast
import contextlib
import errno
import fcntl
import hmac
import http.client
import json
import logging
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import yaml

LOGGER = logging.getLogger("aevra_stack")
PROJECT = Path(__file__).resolve().parents[1]
STACKS = {"core": "aevra-core-stack", "unrestricted": "aevra-unrestricted-stack"}
LLAMA, APP = "aevra-llama", "aevra-app"
# APP stays a reserved container name: a stack started before option A still has an app container.
CONTAINERS = (LLAMA, APP)
APP_PORT = 7090
# The Aevra llama container publishes LLAMA_PORT; APP_PORT belongs to the app unit or container.
LLAMA_PORT = 8080
PORTS = (LLAMA_PORT, APP_PORT)
IMAGES = ("local-assistant/llama-cuda:5c8854fd8",)
# Optional: only a container app needs it, and a container app cannot sandbox on this host.
APP_IMAGE = "local-assistant/aevra-stack:local"
# The profile's own loopback URL (configs/models.yaml inference host/port); never another endpoint.
MODEL_BASE_URL = "http://127.0.0.1:8080"
APP_COMMAND = ("run", "--no-sync", "python", "-m", "apps.cli.main", "serve")
# The only caller variables the app unit inherits; everything else comes from the guard.
APP_PASS_ENV = ("HOME", "PATH", "XDG_RUNTIME_DIR", "LANG")
APP_HEALTH_SECONDS = 180
APP_HEALTH_INTERVAL = 2
# A running target is judged by up to this many /healthz probes APP_HEALTH_INTERVAL apart (~6 s),
# so a momentarily busy app is not restarted by a switch.
TARGET_HEALTH_PROBES = 4
UNIT_STATES = frozenset(
    {
        "active",
        "reloading",
        "refreshing",
        "inactive",
        "failed",
        "activating",
        "deactivating",
        "maintenance",
    }
)
UNIT_ALIVE = frozenset({"active", "reloading", "refreshing", "activating"})
VOICE_ROOTS = (
    "d68-asr-evaluation",
    "d69-vad-evaluation",
    "d74-cuda-asr-sdk-first",
    "d74-vi-approved-campaign-20261103",
)
# ADR-201 section 5: llama needs the whole card minus foreign use.
VRAM_BEFORE_LLAMA_MIB = 14336
# ADR-201 §5: dictation needs this much free VRAM; must match ipc.ASR_FREE_VRAM.
DICTATION_VRAM_MIB = 5632
FOREIGN_GPU_MIB = 1024
MEM_AVAILABLE_KIB = 14 * 1024 * 1024
WAIT_SECONDS = 600
APP_STOP_SECONDS = 60
LLAMA_STOP_SECONDS = 30
MANIFEST_SECONDS = 900
# The single context-size parameter (plan QW7): CONTEXT_SIZE in the app's presets module, a key of
# its CONTEXT_LADDER. The guard parses it without importing the app, requires configs/models.yaml to
# agree, and passes it to compose as AEVRA_CTX_SIZE, the llama --ctx-size.
PRESETS_SOURCE = "apps/api/runtime/presets.py"
CONTEXT_ENV = "AEVRA_CTX_SIZE"
# stop and down never start llama; they only need the variable to parse the compose file.
STOP_COMMANDS = frozenset({"stop", "down"})
REQUIRED_KEYS = (
    "AEVRA_ROOT",
    "AEVRA_UID",
    "AEVRA_GID",
    "AEVRA_STATE_DIR",
    "AEVRA_SECRETS_DIR",
    "AEVRA_PRINCIPALS_FILE",
)
OPTIONAL_KEYS = ("AEVRA_WEB_AUTO_SESSION",)
# Keys the stack sets itself; common.env must not shadow or extend them.
LOCKED_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "WEB_CONCURRENCY",
        "ASSISTANT_AUTH_FILE",
        "ASSISTANT_ATTACHMENTS_ENABLED",
        "ASSISTANT_ATTACHMENTS_SPOOL_DIR",
    }
)
LOCKED_PREFIXES = (
    "AEVRA_",
    "ASSISTANT_VOICE_",
    "ASSISTANT_HARNESS_",
    "LD_",
    "PYTHON",
    "NVIDIA_",
    "CUDA_",
    "UV_",
)
VOICE_OFF_REASONS = ("vram_low", "operator_disabled", "gpu_unknown")
# ADR-222 section 8.8: a benchmark runner holds <state>/<stack dir>/measurement.lock while it measures;
# up, down and switch refuse while any stack's lock names a live process.
MEASUREMENT_LOCK = "measurement.lock"
MEASUREMENT_LOCK_MAX_BYTES = 4096
# Linux PID_MAX_LIMIT (64-bit); a larger pid in a lock is not a pid of any process.
PID_MAX_LIMIT = 4194304
PID_NS_PATTERN = re.compile(r"pid:\[[0-9]{1,20}\]")
# ADR-228 (INFRA-3): llama-pause / llama-resume for an exclusive GPU job. The pause record lives in
# $XDG_RUNTIME_DIR (tmpfs, so a reboot clears it); the app reads it with the same name and bound
# (src/infrastructure/gpu_pause_state.py; a test pins the two together).
EXCLUSIVE_KEY = "ASSISTANT_GPU_EXCLUSIVE_JOBS"
GPU_STATE_NAME = "aevra-gpu-state.json"
GPU_STATE_MAX_BYTES = 4096
GPU_STATES = frozenset({"pausing", "paused", "resuming", "failed"})
PAUSE_JOB = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# benchmarks/measurement_lock.py writes uuid4().hex as a lock's token.
MEASUREMENT_TOKEN = re.compile(r"[0-9a-f]{32}")
# The longest exclusive job window (ADR-228 §4); also the default expected pause length.
PAUSE_MAX_SECONDS = 2700
# After `compose stop` (30 s grace) the GPU must be free within this bound, or the pause fails
# closed with gpu_release_unverified and llama stays down.
PAUSE_RELEASE_SECONDS = 60
RESUME_GATE_SECONDS = 180
RESUME_MAX_SECONDS = 900
GATE_POLL_SECONDS = 2
# The ADR-205 switch request directory and its request lifetime (apps/harness/stack_switch.py).
SWITCH_DIRECTORY = "aevra-switch"
SWITCH_REQUEST_SECONDS = 120
# The ADR-228 GPU job broker (scripts/aevra_gpu_broker.py): while its handler holds handler.lock
# and processing.json exists, a worker may own the GPU, so up, down and switch refuse.
GPU_BROKER_DIRECTORY = "aevra-gpu"
GPU_BROKER_PROCESSING = "processing.json"
GPU_BROKER_HANDLER_LOCK = "handler.lock"
# llama-resume --lock-wait: how long it may wait for the guard's flock (the broker's dead-man).
LOCK_WAIT_MAX_SECONDS = 1200
LOCK_WAIT_POLL_SECONDS = 0.5
ENVIRON_MAX_BYTES = 262144


@dataclass(frozen=True)
class Feature:
    """One opt-in app feature common.env may enable, mirroring its apps/api/storage initializer."""

    name: str
    flag: str
    requires: tuple = ()
    database: bool = False
    # Write capabilities stay off until the UI has an approval flow (plan QW6).
    writes: bool = False
    core_only: bool = False
    # The feature keeps signed state under ASSISTANT_HARNESS_STATE_DIR, which app_env always sets.
    harness_state: bool = False


FEATURES = (
    Feature("web_search", "ASSISTANT_WEB_SEARCH_ENABLED"),
    Feature("files", "ASSISTANT_FILES_ENABLED", database=True),
    Feature("ingestion", "ASSISTANT_INGESTION_ENABLED", ("files",), database=True),
    Feature("retrieval", "ASSISTANT_RETRIEVAL_ENABLED", ("ingestion",), database=True),
    Feature("grounded", "ASSISTANT_GROUNDED_ENABLED", ("retrieval",), database=True),
    Feature("memory", "ASSISTANT_MEMORY_ENABLED", database=True),
    Feature("workspace", "ASSISTANT_WORKSPACE_ENABLED"),
    Feature(
        "workspace_explain",
        "ASSISTANT_WORKSPACE_EXPLAIN_ENABLED",
        ("workspace",),
        core_only=True,
    ),
    Feature(
        "workspace_diagnose",
        "ASSISTANT_WORKSPACE_DIAGNOSE_ENABLED",
        ("workspace",),
        core_only=True,
    ),
    Feature("approval", "ASSISTANT_APPROVAL_ENABLED", ("workspace",)),
    Feature(
        "planning", "ASSISTANT_PLANNING_ENABLED", ("workspace",), harness_state=True
    ),
    Feature("patch", "ASSISTANT_PATCH_ENABLED", ("workspace", "approval"), writes=True),
    Feature("checkpoint", "ASSISTANT_CHECKPOINT_ENABLED", ("patch",), writes=True),
    Feature("checks", "ASSISTANT_CHECKS_ENABLED", ("checkpoint",), writes=True),
    Feature(
        "coding_workflow",
        "ASSISTANT_CODING_WORKFLOW_ENABLED",
        ("checks",),
        writes=True,
        core_only=True,
    ),
    Feature(
        "coding_workflow_controls",
        "ASSISTANT_CODING_WORKFLOW_CONTROLS_ENABLED",
        writes=True,
    ),
)
# ASSISTANT_AGENT_LOOP is a three-mode setting, not an on/off flag: any other value, "0" and "1"
# included, stops the app at start (apps/harness/main.py agent_mode), so preflight refuses it.
AGENT_LOOP_KEY = "ASSISTANT_AGENT_LOOP"
AGENT_LOOP_MODES = frozenset({"off", "propose", "auto"})
# ASSISTANT_AGENT_ENGINE names the loop engine (ADR-212 D4): any value but o2|o3 stops the
# app at start (apps/harness/main.py agent_engine), so preflight refuses it the same way.
AGENT_ENGINE_KEY = "ASSISTANT_AGENT_ENGINE"
AGENT_ENGINE_MODES = frozenset({"o2", "o3"})
# ASSISTANT_O3_TEXT_WITH_CALLS (ADR-212 Amendment 1): answer|continue; any other value stops
# the app at start (apps/harness/main.py agent_text_with_calls), so preflight refuses it.
TEXT_WITH_CALLS_KEY = "ASSISTANT_O3_TEXT_WITH_CALLS"
TEXT_WITH_CALLS_MODES = frozenset({"answer", "continue"})
API_DOCS_KEY = "ASSISTANT_API_DOCS"
# ASSISTANT_MEDIA_AI_LABEL (ADR-227 §7, owner decision O5 2026-12-18): off|metadata|visible,
# unset or empty is off. Any other value, "0" and "1" included, stops the app at start
# (apps/harness/assistant_flags.py media_ai_label), and so does metadata or visible without
# ASSISTANT_MEDIA_SAFETY=1 (apps/harness/media_review.py media_label_mode); preflight refuses both.
MEDIA_AI_LABEL_KEY = "ASSISTANT_MEDIA_AI_LABEL"
MEDIA_AI_LABEL_MODES = frozenset({"", "off", "metadata", "visible"})
MEDIA_SAFETY_KEY = "ASSISTANT_MEDIA_SAFETY"
API_DOCS_VALUES = frozenset({"", "0", "1"})
MODEL_STORE_KEY = "ASSISTANT_MODEL_STORE"
OPEN_SOURCES_KEY = "ASSISTANT_SEARCH_OPEN_SOURCES"
WEB_SEARCH_KEY = "ASSISTANT_WEB_SEARCH_ENABLED"
# App-only switches the guard does not otherwise check. All but the last two are on only for
# exactly "1"; the last two default on and treat any value but "0" or "1" as off with only a log
# warning. The four media generation v2 kinds (ADR-227) are read by apps/harness/media_flags.py.
APP_FLAGS = {
    "ASSISTANT_IMAGE_GENERATION_ENABLED": frozenset({"", "0", "1"}),
    "ASSISTANT_AGENT_CREATE_TOOLS": frozenset({"", "0", "1"}),
    "ASSISTANT_AGENT_IMAGE_TOOL": frozenset({"", "0", "1"}),
    "ASSISTANT_RAG_DEPLOYMENT_ENABLED": frozenset({"", "0", "1"}),
    "ASSISTANT_RAG_HYBRID": frozenset({"", "0", "1"}),
    "ASSISTANT_IMAGE_EDIT": frozenset({"", "0", "1"}),
    "ASSISTANT_VIDEO_GENERATION_ENABLED": frozenset({"", "0", "1"}),
    # Lip sync was dropped (ADR-227 §16): only "off" is accepted, so an old line is noticed.
    "ASSISTANT_LIPSYNC_ENABLED": frozenset({"", "0"}),
    "ASSISTANT_DIALOGUE_VIDEO_ENABLED": frozenset({"", "0", "1"}),
    "ASSISTANT_SPEECH_SYNTHESIS_ENABLED": frozenset({"", "0", "1"}),
    # ADR-234: songs from the chat tool music.generate.
    "ASSISTANT_MUSIC_GENERATION_ENABLED": frozenset({"", "0", "1"}),
    # ADR-241: background sounds of a clip.
    "ASSISTANT_SOUND_EFFECTS_ENABLED": frozenset({"", "0", "1"}),
    # ADR-246: topic sites before search engines.
    OPEN_SOURCES_KEY: frozenset({"", "0", "1"}),
    "ASSISTANT_EXPRESSIVE_VOICES_ENABLED": frozenset({"", "0", "1"}),
    "ASSISTANT_TALKING_FILM_ENABLED": frozenset({"", "0", "1"}),
    # ADR-227 WP15: the pinned video model (configs/video-model-<id>.json); empty is the default.
    "ASSISTANT_VIDEO_MODEL": frozenset({"", "wan22-i2v-a14b"}),
    "ASSISTANT_LIPSYNC_MODEL": frozenset({""}),
    # ADR-227 WP5/WP12: prompt translation + L0 screen, output safety substitute. The AI label
    # (ASSISTANT_MEDIA_AI_LABEL) stops the app at start instead: see MEDIA_AI_LABEL_KEY.
    "ASSISTANT_MEDIA_PROMPT_TRANSLATE": frozenset({"", "off", "always", "backend"}),
    "ASSISTANT_MEDIA_PROMPT_UPSAMPLER": frozenset({"", "0", "1"}),
    "ASSISTANT_MEDIA_SAFETY": frozenset({"", "0", "1"}),
    "ASSISTANT_MEDIA_CORE_REVIEW_IMAGE": frozenset({"", "0", "1"}),
    "ASSISTANT_WEB_FETCH_ENABLED": frozenset({"0", "1"}),
    "ASSISTANT_KEEP_UPLOADS": frozenset({"0", "1"}),
    # ADR-226: the image model; unset or empty is flux2-klein-4b, any other value leaves images off.
    "ASSISTANT_IMAGE_MODEL": frozenset({"", "flux2-klein-4b", "flux3-klein"}),
    # ADR-227 WP14: real people in edits; empty is "consent" (the card on every edit).
    "ASSISTANT_IMAGE_EDIT_PEOPLE": frozenset({"", "consent", "off"}),
    # ADR-228 exclusive GPU jobs; llama-pause also requires exactly "1".
    "ASSISTANT_GPU_EXCLUSIVE_JOBS": frozenset({"", "0", "1"}),
}
# ADR-210 (P5) and ADR-211 (P5.1) switches, each off unless exactly "1". The app stops at start on any other
# value (apps/harness/assistant_flags.py), so every preflight checks them, with the app's code.
P5_FLAGS = {
    "ASSISTANT_SKILLS_CLAUDE_DIR": "skills_claude_dir_flag_invalid",
    "ASSISTANT_SKILL_CATALOG": "skill_catalog_flag_invalid",
    "ASSISTANT_AGENT_TRANSFORM_TOOLS": "transform_tools_flag_invalid",
    "ASSISTANT_AGENT_ROUTER": "agent_router_flag_invalid",
    # ADR-211 (P5.1): the local decision layer.
    "ASSISTANT_DECISION_LAYER": "decision_layer_flag_invalid",
    # ADR-222: code.run on the user's files in the agent loop.
    "ASSISTANT_AGENT_FILE_CODE": "agent_file_code_flag_invalid",
    # ADR-230: file.edit_plan replaces code.run on files-layout turns.
    "ASSISTANT_AGENT_EDIT_PLAN": "agent_edit_plan_flag_invalid",
    # ADR-223: the read-only GPU telemetry block on /status.
    "ASSISTANT_GPU_TELEMETRY": "gpu_telemetry_flag_invalid",
    # ADR-232: Word files from the Vietnamese document template library.
    "ASSISTANT_DOC_TEMPLATES": "doc_templates_flag_invalid",
    "ASSISTANT_PICTURE_LOOK": "picture_look_flag_invalid",
}
P5_FLAG_VALUES = frozenset({"", "0", "1"})
# ADR-220 tailnet browser access, off unless exactly "1". The app stops at start on an invalid
# flag, or with the flag on and a missing or malformed origin or login list
# (apps/harness/tailnet.py); these rules mirror it so a preflight refuses the same values.
TAILNET_ACCESS_KEY = "ASSISTANT_TAILNET_ACCESS"
TAILNET_ORIGINS_KEY = "ASSISTANT_PUBLIC_ORIGINS"
TAILNET_LOGINS_KEY = "ASSISTANT_TAILNET_LOGINS"
TAILNET_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
TAILNET_ORIGIN = re.compile(
    rf"https://((?:{TAILNET_LABEL}\.){{2,}}ts\.net)(?::([1-9][0-9]{{0,4}}))?"
)
TAILNET_LOGIN = re.compile(r"[a-z0-9._+-]{1,64}@[a-z0-9.-]{1,253}")
# ADR-229 `aevra-` keys for outside apps, off unless exactly "1". The app stops at start on an
# invalid flag or, with it on, on a missing, unsafe or malformed key file (apps/harness/api_keys.py).
API_KEYS_KEY = "ASSISTANT_API_KEYS"
API_KEYS_FILE_KEY = "ASSISTANT_API_KEYS_FILE"
API_KEYS_BYTES = 262144
API_KEYS_DOCS_KEY = "ASSISTANT_API_KEYS_DOCS"
# The Google connector (ADR-213 section 16): only 0, 1 or unset; anything else, empty included,
# stops the app at start (apps/harness/connector_routes.py), so every preflight refuses it. When it
# is 1, the app reads these private files at start and leaves the connector off (503) if one is
# unusable, so preflight names the key of each missing or unsafe file. Values are never logged.
CONNECTOR_GOOGLE_KEY = "ASSISTANT_CONNECTOR_GOOGLE_ENABLED"
CONNECTOR_GOOGLE_VALUES = frozenset({"0", "1"})
# Approval cards of the connector's create tools (ADR-213 section 18): same values and rule.
CONNECTOR_ACTIONS_KEY = "ASSISTANT_CONNECTOR_ACTIONS_ENABLED"
# The connector's X tools (ADR-213 section 19: send mail, delete an event, trash a file).
CONNECTOR_DESTRUCTIVE_KEY = "ASSISTANT_CONNECTOR_DESTRUCTIVE_ENABLED"
GOOGLE_CLIENT_KEY = "ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE"
CONNECTOR_APPROLE_KEY = "ASSISTANT_CONNECTOR_VAULT_APPROLE_FILE"
CONNECTOR_VAULT_ADDR_KEY = "ASSISTANT_CONNECTOR_VAULT_ADDR"
CONNECTOR_VAULT_CA_KEY = "ASSISTANT_CONNECTOR_VAULT_CA_FILE"
GOOGLE_CLIENT_BYTES = 8192
CONNECTOR_APPROLE_BYTES = 2048
GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
# The same limits parse_client_document applies (src/infrastructure/google_connectors/oauth.py).
GOOGLE_CALLBACK_PATH = "/api/v1/harness/connectors/google/callback"
GOOGLE_CLIENT_FIELD_CHARS = 512
GOOGLE_REDIRECT_CHARS = 512
GOOGLE_REDIRECT_URIS = 16
GOOGLE_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
VAULT_ADDR_CHARS = 256
# Relative to the checkout, like the app's default (../infras/vault-server/tls/ca.crt).
CONNECTOR_VAULT_CA = "../infras/vault-server/tls/ca.crt"
SEARXNG_PORT = 8889
QDRANT_PORT = 6333
DATABASE_SCHEME = "postgresql+psycopg://"
REVISION = re.compile(r"[0-9]{4}")
REVISION_QUERY = "SELECT version_num FROM assistant.alembic_version"
# The schema each initializer accepts (apps/api/storage/files.py, services/ingestion.py, memory.py).
FILE_REVISIONS = frozenset({"0002", "0003", "0004", "0005", "0006", "0007"})
INGESTION_REVISIONS = frozenset({"0004", "0005", "0006", "0007"})
MEMORY_REVISIONS = frozenset({"0006", "0007"})
INGESTION_GRANTS_QUERY = (
    "SELECT has_column_privilege(current_user,'assistant.ingestion_jobs','manifest_json','UPDATE'),"
    "has_column_privilege(current_user,'assistant.ingestion_jobs','state','UPDATE')"
)
INGESTION_GRANTS = (False, True)
MEMORY_GRANTS_QUERY = (
    "SELECT has_column_privilege(current_user,'assistant.memories','owner_id','UPDATE'),"
    "has_column_privilege(current_user,'assistant.memories','text','UPDATE'),"
    "has_column_privilege(current_user,'assistant.memory_consents','settings_revision','UPDATE'),"
    "has_column_privilege(current_user,'assistant.memory_consents','revoked_at','UPDATE'),"
    "has_table_privilege(current_user,'assistant.memories','TRUNCATE')"
)
MEMORY_GRANTS = (False, True, False, True, False)
INGESTION_CONFIG_BYTES = 16384
WORKSPACE_CONFIG_BYTES = 32768
DATABASE_SECONDS = 5
DOCKER_ENV = (
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "DOCKER_CERT_PATH",
    "DOCKER_TLS_VERIFY",
    "XDG_RUNTIME_DIR",
)
ENV_LINE = re.compile(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)(?:=(.*))?")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
PLAIN_VALUE = re.compile(r"[A-Za-z0-9_./:@+-]*")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
CONTAINERISED = re.compile(r"docker|containerd|libpod|kubepods")
MANIFEST_CODE = re.compile(r"voice_manifest_refused code=(voice_[a-z_]{1,48})")
# A full docker container id; rootless docker puts each container in .../docker-<id>.scope.
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
EXIT_OK, EXIT_USAGE, EXIT_REFUSED, EXIT_FAILED, EXIT_INTERRUPTED = 0, 2, 3, 4, 130


@dataclass(frozen=True)
class Refusal:
    """One finite refusal code with non-secret details (ports, counts, key or root names)."""

    code: str
    details: dict = field(default_factory=dict)

    def line(self):
        """Render as key=value pairs for the audit log."""
        extra = "".join(f" {k}={v}" for k, v in sorted(self.details.items()))
        return f"code={self.code}{extra}"


class StackRefused(Exception):
    """Refuse an operation before any container changes.

    ``changed`` is set by a switch whose target was refused after it had already stopped a stack;
    main() still logs every refusal but exits 4, because the host is no longer as it was.
    """

    def __init__(self, refusals):
        super().__init__(refusals[0].code)
        self.refusals = list(refusals)
        self.changed = False


class StackFailed(Exception):
    """Report an operation that failed after containers started changing."""


# Everything main() turns into exit 3 or 4; a switch restores the previous stack only after these.
SWITCH_ERRORS = (StackRefused, StackFailed, subprocess.TimeoutExpired, OSError)
# Refusals a switch's downs always clear, so the pre-down preflight ignores them.
# container_name_in_use names a container outside both stack projects, which no down removes.
# port_busy, the GPU refusals and memory_insufficient are judged in Guard.check_before_downs.
CLEARED_BY_DOWN = frozenset(
    {"other_stack_present", "stack_already_running", "app_unit_present"}
)
# The signals that cancel a run; an up's rollback defers them until it has finished.
INTERRUPT_SIGNALS = (signal.SIGTERM, signal.SIGHUP)
DEFERRED_SIGNALS = frozenset({signal.SIGINT, *INTERRUPT_SIGNALS})


def failure_code(error):
    """Name a refusal or failure with the same finite code main() logs for it."""
    if isinstance(error, StackRefused):
        return error.refusals[0].code
    if isinstance(error, StackFailed):
        return error.args[0]
    if isinstance(error, subprocess.TimeoutExpired):
        return "command_timeout"
    return "command_unavailable"


@dataclass(frozen=True)
class Container:
    """One container that matters to the guard."""

    name: str
    project: str
    state: str
    health: str


@dataclass(frozen=True)
class Unit:
    """Load and active state of one systemd user unit; 'unknown' when systemctl cannot answer."""

    load: str
    active: str

    @property
    def known(self):
        return "unknown" not in (self.load, self.active)

    @property
    def present(self):
        """A loaded unit file or any non-inactive state blocks a new transient unit of that name."""
        return self.load != "not-found" or self.active != "inactive"


def unit_name(stack):
    """Name the transient user unit that runs one stack's app."""
    return f"aevra-app-{stack}.service"


@dataclass(frozen=True)
class Settings:
    """Validated interpolation values from stack.env."""

    values: dict

    @property
    def state_dir(self):
        return Path(self.values["AEVRA_STATE_DIR"])

    @property
    def secrets_dir(self):
        return Path(self.values["AEVRA_SECRETS_DIR"])

    @property
    def principals(self):
        return Path(self.values["AEVRA_PRINCIPALS_FILE"])


def refuse(code, **details):
    """Raise a single refusal."""
    raise StackRefused([Refusal(code, details)])


def parse_env(text, code):
    """Parse KEY=VALUE lines the way compose reads env files; refuse duplicates and odd syntax."""
    result = {}
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = ENV_LINE.fullmatch(line)
        if match is None or match.group(1) in result:
            refuse(code, line=number)
        result[match.group(1)] = match.group(2)
    return result


def owner_only_file(path, code, *, mode_mask):
    """Require a regular file, not a symlink, owned by this uid and without the masked mode bits."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        refuse(code + "_missing")
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & mode_mask
    ):
        refuse(code + "_permissions")


def owner_directory(path, code):
    """Require a real directory owned by this uid that nobody else can write."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        refuse(code + "_missing")
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o022
    ):
        refuse(code + "_permissions")


def outside(path, root):
    """Report whether an absolute path lies outside root after resolving symlinks."""
    resolved = Path(path).resolve()
    return not resolved.is_relative_to(root.resolve())


def load_settings(path, project=PROJECT):
    """Read and validate stack.env: plain absolute values that match this checkout and this uid."""
    path = Path(path)
    if os.getuid() == 0:
        refuse("stack_uid_root")
    owner_only_file(path, "stack_env", mode_mask=0o022)
    values = parse_env(path.read_text(encoding="utf-8"), "stack_env_invalid")
    for key, value in values.items():
        if key not in REQUIRED_KEYS + OPTIONAL_KEYS:
            refuse("stack_env_unknown_key", key=key)
        if value is None or not PLAIN_VALUE.fullmatch(value):
            refuse("stack_env_invalid_value", key=key)
    missing = [key for key in REQUIRED_KEYS if not values.get(key)]
    if missing:
        refuse("stack_env_missing_key", key=missing[0])
    for key in (
        "AEVRA_ROOT",
        "AEVRA_STATE_DIR",
        "AEVRA_SECRETS_DIR",
        "AEVRA_PRINCIPALS_FILE",
    ):
        if not Path(values[key]).is_absolute():
            refuse("stack_env_relative_path", key=key)
    if Path(values["AEVRA_ROOT"]).resolve() != Path(project).resolve():
        refuse("stack_root_mismatch")
    # Root, written as 0 or 00, is refused before the match check: the app must never run as uid 0.
    if any(re.fullmatch(r"0+", values[key]) for key in ("AEVRA_UID", "AEVRA_GID")):
        refuse("stack_uid_root")
    if values["AEVRA_UID"] != str(os.getuid()) or values["AEVRA_GID"] != str(
        os.getgid()
    ):
        refuse("stack_uid_mismatch")
    for key in ("AEVRA_STATE_DIR", "AEVRA_SECRETS_DIR"):
        if not outside(values[key], Path(project)):
            refuse("stack_env_path_inside_repo", key=key)
    if values.get("AEVRA_WEB_AUTO_SESSION", "1") not in {"0", "1"}:
        refuse("stack_env_invalid_value", key="AEVRA_WEB_AUTO_SESSION")
    return Settings(values)


def app_context_size(project):
    """Return the app's CONTEXT_SIZE when it is a CONTEXT_LADDER rung, else None.

    The presets module is parsed, never imported or run, so the guard keeps its isolated
    interpreter. Only plain top-level assignments of literals count; anything else is unreadable.
    """
    try:
        tree = ast.parse((Path(project) / PRESETS_SOURCE).read_bytes())
    except (OSError, SyntaxError, ValueError):
        return None
    nodes = {}
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id in {
                    "CONTEXT_SIZE",
                    "CONTEXT_LADDER",
                }:
                    if target.id in nodes or not isinstance(node, ast.Assign):
                        return None
                    nodes[target.id] = node.value
    try:
        size = ast.literal_eval(nodes["CONTEXT_SIZE"])
        ladder = ast.literal_eval(nodes["CONTEXT_LADDER"])
    except (KeyError, ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return None
    if type(size) is not int or type(ladder) is not dict or size not in ladder:
        return None
    if any(type(key) is not int or key <= 0 for key in ladder):
        return None
    return size


def default_env_file(environ):
    """Locate stack.env from AEVRA_STACK_ENV or the XDG config directory."""
    if environ.get("AEVRA_STACK_ENV"):
        return Path(environ["AEVRA_STACK_ENV"])
    config = environ.get("XDG_CONFIG_HOME") or str(
        Path(environ.get("HOME", "~")).expanduser() / ".config"
    )
    return Path(config) / "aevra/stacks/stack.env"


def locked_key(key):
    """Report whether common.env may not set this key."""
    return key in LOCKED_KEYS or key.startswith(LOCKED_PREFIXES)


def read_common_env(path):
    """Parse common.env into literal values; refuse locked keys, bare keys, quotes and control bytes.

    systemd, not compose, now reads these values, so quoting would change their meaning: values are
    taken literally and a leading quote is refused instead of being interpreted.
    """
    values = parse_env(Path(path).read_text(encoding="utf-8"), "common_env_invalid")
    refusals = []
    for key, value in sorted(values.items()):
        if locked_key(key):
            refusals.append(Refusal("common_env_locked_key", {"key": key}))
        elif value is None or CONTROL.search(value):
            refusals.append(Refusal("common_env_invalid_value", {"key": key}))
        elif value[:1] in {"'", '"'}:
            refusals.append(Refusal("common_env_quoted_value", {"key": key}))
    if refusals:
        raise StackRefused(refusals)
    return values


def feature_flags(common):
    """Split common.env feature flags into enabled names and refusals for values the app reads as off.

    The app turns a feature on only for exactly "1"; unset, empty or "0" is off. Any other value is
    also off in the app, which is rarely what the operator meant, so it is refused here by name.
    """
    enabled, refusals = set(), []
    for feature in FEATURES:
        value = common.get(feature.flag)
        if value in (None, "", "0"):
            continue
        if value == "1":
            enabled.add(feature.name)
        else:
            refusals.append(Refusal("feature_flag_invalid", {"feature": feature.name}))
    return enabled, refusals


def app_value_refusals(common):
    """Refuse ASSISTANT_AGENT_LOOP, ASSISTANT_API_DOCS or ADR-210 flag values the app stops at start on (always checked)."""
    refusals = []
    value = common.get(AGENT_LOOP_KEY)
    if value is not None and value not in AGENT_LOOP_MODES:
        refusals.append(Refusal("agent_loop_flag_invalid", {"key": AGENT_LOOP_KEY}))
    value = common.get(AGENT_ENGINE_KEY)
    if value is not None and value not in AGENT_ENGINE_MODES:
        refusals.append(Refusal("agent_engine_flag_invalid", {"key": AGENT_ENGINE_KEY}))
    value = common.get(TEXT_WITH_CALLS_KEY)
    if value is not None and value not in TEXT_WITH_CALLS_MODES:
        refusals.append(
            Refusal("o3_text_with_calls_flag_invalid", {"key": TEXT_WITH_CALLS_KEY})
        )
    value = common.get(API_DOCS_KEY)
    if value is not None and value not in API_DOCS_VALUES:
        refusals.append(Refusal("api_docs_flag_invalid", {"key": API_DOCS_KEY}))
    value = common.get(MEDIA_AI_LABEL_KEY)
    if value is not None and value not in MEDIA_AI_LABEL_MODES:
        refusals.append(
            Refusal("media_ai_label_flag_invalid", {"key": MEDIA_AI_LABEL_KEY})
        )
    elif value in ("metadata", "visible") and common.get(MEDIA_SAFETY_KEY) != "1":
        refusals.append(
            Refusal("media_ai_label_requires_safety", {"key": MEDIA_AI_LABEL_KEY})
        )
    for key, code in P5_FLAGS.items():
        value = common.get(key)
        if value is not None and value not in P5_FLAG_VALUES:
            refusals.append(Refusal(code, {"key": key}))
    value = common.get(CONNECTOR_GOOGLE_KEY)
    if value is not None and value not in CONNECTOR_GOOGLE_VALUES:
        refusals.append(
            Refusal("connector_google_flag_invalid", {"key": CONNECTOR_GOOGLE_KEY})
        )
    value = common.get(CONNECTOR_ACTIONS_KEY)
    if value is not None and value not in CONNECTOR_GOOGLE_VALUES:
        refusals.append(
            Refusal("connector_actions_flag_invalid", {"key": CONNECTOR_ACTIONS_KEY})
        )
    value = common.get(CONNECTOR_DESTRUCTIVE_KEY)
    if value is not None and value not in CONNECTOR_GOOGLE_VALUES:
        refusals.append(
            Refusal(
                "connector_destructive_flag_invalid", {"key": CONNECTOR_DESTRUCTIVE_KEY}
            )
        )
    refusals.extend(tailnet_refusals(common))
    refusals.extend(api_key_refusals(common))
    return refusals


def api_key_refusals(common):
    """Refuse ADR-229 values the app stops at start on; refusals name the key, never a value."""
    docs = common.get(API_KEYS_DOCS_KEY)
    if docs is not None and docs not in P5_FLAG_VALUES:
        return [Refusal("api_keys_docs_flag_invalid", {"key": API_KEYS_DOCS_KEY})]
    value = common.get(API_KEYS_KEY)
    if value is not None and value not in P5_FLAG_VALUES:
        return [Refusal("api_keys_flag_invalid", {"key": API_KEYS_KEY})]
    if value != "1":
        return []
    data, refusal = private_config(
        common.get(API_KEYS_FILE_KEY, ""),
        "api_keys_file",
        max_bytes=API_KEYS_BYTES,
        exact_mode=True,
    )
    if refusal is not None:
        return [Refusal(refusal.code, {"key": API_KEYS_FILE_KEY})]
    if not api_key_document_valid(data):
        return [Refusal("api_keys_file_invalid", {"key": API_KEYS_FILE_KEY})]
    return []


def api_key_document_valid(data):
    """The outer shape the app requires: {"version": 1, "keys": [<= 100 objects]}."""
    try:
        payload = json.loads(data)
    except ValueError:
        return False
    return (
        isinstance(payload, dict)
        and set(payload) == {"version", "keys"}
        and payload["version"] == 1
        and isinstance(payload["keys"], list)
        and len(payload["keys"]) <= 100
        and all(isinstance(item, dict) for item in payload["keys"])
    )


def tailnet_list_valid(value, pattern, limit, *, host=False):
    """A comma-separated list of 1..limit distinct entries, each matching pattern exactly."""
    items = value.split(",") if value else []
    if not 1 <= len(items) <= limit or len(set(items)) != len(items):
        return False
    for item in items:
        match = pattern.fullmatch(item)
        if match is None:
            return False
        # An origin: name of at most 253 chars and a port, if any, other than 443 (ADR-220 7).
        if host and (
            len(match.group(1)) > 253
            or (
                match.group(2) is not None
                and (int(match.group(2)) > 65535 or match.group(2) == "443")
            )
        ):
            return False
    return True


def tailnet_refusals(common):
    """Refuse ADR-220 values the app stops at start on; the refusal names the key, never the value."""
    value = common.get(TAILNET_ACCESS_KEY)
    if value is not None and value not in P5_FLAG_VALUES:
        return [Refusal("tailnet_access_flag_invalid", {"key": TAILNET_ACCESS_KEY})]
    if value != "1":
        return []
    refusals = []
    origins = common.get(TAILNET_ORIGINS_KEY, "")
    if not tailnet_list_valid(origins, TAILNET_ORIGIN, 4, host=True):
        refusals.append(
            Refusal("tailnet_origins_invalid", {"key": TAILNET_ORIGINS_KEY})
        )
    logins = common.get(TAILNET_LOGINS_KEY, "")
    if not tailnet_list_valid(logins, TAILNET_LOGIN, 8):
        refusals.append(Refusal("tailnet_logins_invalid", {"key": TAILNET_LOGINS_KEY}))
    return refusals


def app_flag_refusals(common):
    """Refuse app-only switches whose value the app would silently read as off (--features)."""
    refusals = [
        Refusal("feature_flag_invalid", {"key": key})
        for key, allowed in APP_FLAGS.items()
        if common.get(key) is not None and common[key] not in allowed
    ]
    # ADR-246: the switch only changes how the web search finds pages.
    if common.get(OPEN_SOURCES_KEY) == "1" and common.get(WEB_SEARCH_KEY) != "1":
        refusals.append(Refusal("feature_flag_invalid", {"key": OPEN_SOURCES_KEY}))
    # ADR-226 §16: the app ignores a store that is not an absolute path. Whether the drive is
    # mounted is not checked: the app falls back to models/.
    store = common.get(MODEL_STORE_KEY) or ""
    if store and (not Path(store).is_absolute() or ".." in Path(store).parts):
        refusals.append(Refusal("feature_flag_invalid", {"key": MODEL_STORE_KEY}))
    return refusals


def private_config(path, code, *, max_bytes, exact_mode):
    """Read an owner-only, single-link regular file without following a final symlink.

    Returns (bytes, None) or (None, Refusal). The bytes may be secret and are never logged.
    """
    if not path:
        return None, Refusal(code + "_missing")
    if not Path(path).is_absolute():
        return None, Refusal(code + "_relative")
    try:
        descriptor = os.open(
            path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        )
    except FileNotFoundError:
        return None, Refusal(code + "_missing")
    except OSError:
        # ELOOP for a symlink, EACCES for an unreadable file.
        return None, Refusal(code + "_permissions")
    try:
        info = os.fstat(descriptor)
        mode = stat.S_IMODE(info.st_mode)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or not 1 <= info.st_size <= max_bytes
            or (mode != 0o600 if exact_mode else mode & 0o077)
        ):
            return None, Refusal(code + "_permissions")
        return os.read(descriptor, max_bytes + 1), None
    finally:
        os.close(descriptor)


def ingestion_credentials_valid(data):
    """Check the shape apps/api/storage/ingestion.py requires: owner_id UUID and a 32-512 char key."""
    try:
        value = json.loads(data)
        if not isinstance(value, dict) or set(value) != {"owner_id", "api_key"}:
            return False
        if not isinstance(value["owner_id"], str):
            return False
        uuid.UUID(value["owner_id"])
        key = value["api_key"]
    except (ValueError, TypeError, RecursionError):
        return False
    return (
        isinstance(key, str)
        and 32 <= len(key) <= 512
        and not any(character.isspace() for character in key)
    )


def config_refusals(common, enabled):
    """Refusals for the private configuration files enabled features read at app startup."""
    refusals = []
    if "ingestion" in enabled:
        data, refusal = private_config(
            common.get("ASSISTANT_INGESTION_CONFIG_FILE"),
            "ingestion_config",
            max_bytes=INGESTION_CONFIG_BYTES,
            exact_mode=False,
        )
        if refusal is not None:
            refusals.append(refusal)
        elif len(data) > INGESTION_CONFIG_BYTES or not ingestion_credentials_valid(
            data
        ):
            refusals.append(Refusal("ingestion_config_invalid"))
    if "workspace" in enabled:
        _, refusal = private_config(
            common.get("ASSISTANT_WORKSPACE_CONFIG_FILE"),
            "workspace_config",
            max_bytes=WORKSPACE_CONFIG_BYTES,
            exact_mode=True,
        )
        if refusal is not None:
            refusals.append(refusal)
    return refusals


def json_object(data):
    """Decode a JSON object with unique keys, or None; the bytes may be secret and are never logged."""

    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("duplicate_key")
            value[key] = item
        return value

    try:
        value = json.loads(data, object_pairs_hook=unique)
    except (ValueError, TypeError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def printable_field(value, limit):
    """Printable ASCII without whitespace, 1 to limit characters, like the app's client fields."""
    return (
        isinstance(value, str)
        and 1 <= len(value) <= limit
        and all(33 <= ord(char) <= 126 for char in value)
    )


def google_redirect_usable(uri):
    """Whether the app would use this redirect: the exact callback path, https or loopback http."""
    if (
        not isinstance(uri, str)
        or not 1 <= len(uri) <= GOOGLE_REDIRECT_CHARS
        or not uri.isascii()
        or any(char.isspace() for char in uri)
        or "?" in uri
        or "#" in uri
    ):
        return False
    try:
        parts = urlsplit(uri)
        parts.port
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if (
        scheme not in {"http", "https"}
        or not host
        or parts.username is not None
        or parts.password is not None
        or parts.path != GOOGLE_CALLBACK_PATH
    ):
        return False
    return scheme == "https" or host in GOOGLE_LOOPBACK_HOSTS


def google_client_valid(data):
    """Check the "web" OAuth client the way the app parses it, so preflight and start agree."""
    value = json_object(data)
    if value is None or set(value) != {"web"} or not isinstance(value["web"], dict):
        return False
    web = value["web"]
    uris = web.get("redirect_uris")
    return (
        all(
            printable_field(web.get(key), GOOGLE_CLIENT_FIELD_CHARS)
            for key in ("client_id", "client_secret")
        )
        and web.get("auth_uri") == GOOGLE_AUTH_URI
        and web.get("token_uri") == GOOGLE_TOKEN_URI
        and isinstance(uris, list)
        and 1 <= len(uris) <= GOOGLE_REDIRECT_URIS
        and all(isinstance(uri, str) for uri in uris)
        and any(google_redirect_usable(uri) for uri in uris)
    )


def vault_addr_valid(address):
    """Accept only an https://host[:port][/] origin the app's Vault client would take."""
    if (
        not isinstance(address, str)
        or len(address) > VAULT_ADDR_CHARS
        or any(char.isspace() for char in address)
    ):
        return False
    try:
        parts = urlsplit(address)
        parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and parts.username is None
        and parts.password is None
        and parts.path in ("", "/")
        and not parts.query
        and not parts.fragment
    )


def approle_valid(data):
    """Check the AppRole file holds exactly two non-empty strings, role_id and secret_id."""
    value = json_object(data)
    return (
        value is not None
        and set(value) == {"role_id", "secret_id"}
        and all(isinstance(item, str) and item for item in value.values())
    )


def connector_refusals(common, project=PROJECT):
    """Refusals for the Google connector's files when ASSISTANT_CONNECTOR_GOOGLE_ENABLED=1.

    Every refusal names the key only, never a path or a value.
    """
    if common.get(CONNECTOR_GOOGLE_KEY) != "1":
        return []
    refusals = []
    for key, code, limit, valid in (
        (
            GOOGLE_CLIENT_KEY,
            "google_oauth_client",
            GOOGLE_CLIENT_BYTES,
            google_client_valid,
        ),
        (
            CONNECTOR_APPROLE_KEY,
            "connector_approle",
            CONNECTOR_APPROLE_BYTES,
            approle_valid,
        ),
    ):
        data, refusal = private_config(
            common.get(key), code, max_bytes=limit, exact_mode=True
        )
        if refusal is not None:
            refusals.append(Refusal(refusal.code, {"key": key}))
        elif len(data) > limit or not valid(data):
            refusals.append(Refusal(code + "_invalid", {"key": key}))
    address = common.get(CONNECTOR_VAULT_ADDR_KEY)
    if address and not vault_addr_valid(address):
        refusals.append(
            Refusal("connector_vault_addr_invalid", {"key": CONNECTOR_VAULT_ADDR_KEY})
        )
    ca_file = common.get(CONNECTOR_VAULT_CA_KEY)
    if ca_file and not Path(ca_file).is_absolute():
        refusals.append(
            Refusal("connector_vault_ca_relative", {"key": CONNECTOR_VAULT_CA_KEY})
        )
    else:
        path = Path(ca_file) if ca_file else Path(project) / CONNECTOR_VAULT_CA
        if not path.is_file():
            refusals.append(
                Refusal("connector_vault_ca_missing", {"key": CONNECTOR_VAULT_CA_KEY})
            )
    return refusals


def accepted(revisions):
    """Render an accepted revision set for a refusal line, for example 0002-0006."""
    low, high = min(revisions), max(revisions)
    return low if low == high else f"{low}-{high}"


def env_line(key, value):
    """Render one assignment for a systemd EnvironmentFile so the value arrives byte for byte."""
    if not ENV_NAME.fullmatch(key) or CONTROL.search(value):
        raise ValueError("unit_env_invalid")
    if "'" not in value:
        # Single quotes are literal in systemd env files: no escapes and no expansion.
        return f"{key}='{value}'\n"
    escaped = re.sub(r'(["\\$`])', r"\\\1", value)
    return f'{key}="{escaped}"\n'


def parse_gpu(text):
    """Parse one 'total, free' nvidia-smi line in MiB; anything else is a probe failure."""
    rows = [line for line in text.splitlines() if line.strip()]
    if len(rows) != 1:
        raise ValueError("gpu_count_unexpected")
    parts = rows[0].split(",")
    if len(parts) != 2:
        raise ValueError("gpu_probe_failed")
    return int(parts[0].strip()), int(parts[1].strip())


def parse_gpu_processes(text):
    """Parse 'pid, used_memory' nvidia-smi lines into (pid, MiB); anything odd is a probe failure."""
    rows = []
    for line in text.splitlines():
        if line.strip():
            parts = line.split(",")
            if len(parts) != 2:
                raise ValueError("gpu_probe_failed")
            rows.append((int(parts[0].strip()), int(parts[1].strip())))
    return rows


def parse_gpu_apps(text):
    """Sum compute-process memory in MiB; a non-numeric value is a probe failure."""
    return sum(used for _, used in parse_gpu_processes(text))


def aevra_cgroup(cgroup, units, ids):
    """True when a /proc/<pid>/cgroup text places the process in an Aevra app unit or container.

    A component must equal an app unit name, or carry the full id of a running Aevra container
    (docker-<id>.scope under rootless docker, <id> under the cgroupfs driver).
    """
    for line in cgroup.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        for component in parts[2].split("/"):
            if component in units or any(cid in component for cid in ids):
                return True
    return False


def parse_meminfo(text):
    """Return MemAvailable in KiB."""
    for line in text.splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1])
    raise ValueError("meminfo_unavailable")


def parse_health(status):
    """Read the health word docker ps puts in its Status column."""
    for word in ("unhealthy", "healthy", "health: starting"):
        if f"({word})" in status:
            return "starting" if word == "health: starting" else word
    return "none"


def voice_shutdown(logs):
    """Classify the app's last voice lifecycle from its log events, never printing the log."""
    started = logs.rfind("harness_voice_started")
    if started < 0:
        return "not_started"
    closed = logs.rfind("harness_voice_closed")
    quarantined = logs.rfind("harness_voice_shutdown_quarantined")
    if quarantined > started and quarantined > closed:
        return "quarantined"
    if closed > started:
        return "clean"
    return "unknown"


class Host:
    """Read-only host probes and the docker/compose/manifest commands the guard runs."""

    def __init__(self, proc=Path("/proc")):
        self.proc = proc

    def run(self, argv, *, env=None, cwd=None, timeout=60, capture=True):
        """Run one command without a shell; stdin is closed."""
        return subprocess.run(
            argv,
            env=env,
            cwd=cwd,
            timeout=timeout,
            capture_output=capture,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )

    def native_llama(self):
        """Count llama-server processes that do not run inside a container."""
        count = 0
        for entry in self.proc.glob("[0-9]*"):
            try:
                if (entry / "comm").read_text().strip() != "llama-server":
                    continue
                cgroup = (entry / "cgroup").read_text()
            except OSError:
                continue
            if not CONTAINERISED.search(cgroup):
                count += 1
        return count

    def port_free(self, port):
        """Probe by binding loopback; nothing is sent to whatever holds the port."""
        for family, address in (
            (socket.AF_INET, "127.0.0.1"),
            (socket.AF_INET6, "::1"),
        ):
            try:
                probe = socket.socket(family, socket.SOCK_STREAM)
            except OSError:
                continue
            with probe:
                # Without SO_REUSEADDR a TIME_WAIT left by the last stack's down reads as busy;
                # Linux still refuses the bind while any socket listens on the port.
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    probe.bind((address, port))
                except OSError as error:
                    if error.errno == errno.EADDRINUSE:
                        return False
        return True

    def containers(self):
        """List every container with its compose project, state and health."""
        result = self.run(
            [
                "docker",
                "ps",
                "--all",
                "--no-trunc",
                "--format",
                '{{.Names}}\t{{.Label "com.docker.compose.project"}}\t{{.State}}\t{{.Status}}',
            ]
        )
        if result.returncode != 0:
            raise StackFailed("docker_unavailable")
        rows = []
        for line in result.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) == 4:
                rows.append(
                    Container(parts[0], parts[1], parts[2], parse_health(parts[3]))
                )
        return rows

    def image_present(self, image):
        """Check a local image without pulling it."""
        result = self.run(["docker", "image", "inspect", "--format", "{{.Id}}", image])
        return result.returncode == 0

    def container_logs(self, name):
        """Return one container's combined log text for event matching."""
        result = self.run(["docker", "logs", name], timeout=60)
        return (result.stdout or "") + (result.stderr or "")

    def stop_container(self, name, seconds):
        """Stop one container directly (a pre-option-A app container has no compose service now)."""
        return self.run(
            ["docker", "stop", "--time", str(seconds), name], timeout=seconds + 60
        ).returncode

    def unit(self, name, env=None):
        """Return the user unit's LoadState and `systemctl --user is-active` state."""
        try:
            load = self.run(
                [
                    "systemctl",
                    "--user",
                    "show",
                    "--property=LoadState",
                    "--value",
                    name,
                ],
                env=env,
                timeout=15,
            )
            active = self.run(
                ["systemctl", "--user", "is-active", name], env=env, timeout=15
            )
        except OSError:
            return Unit("unknown", "unknown")
        load_state = (load.stdout or "").strip()
        if load.returncode != 0 or not ENV_NAME.fullmatch(load_state.replace("-", "_")):
            load_state = "unknown"
        active_state = (active.stdout or "").strip()
        if active_state not in UNIT_STATES:
            active_state = "unknown"
        return Unit(load_state, active_state)

    def linger(self):
        """Return "yes", "no" or "unknown": whether logind keeps this user's manager after logout."""
        try:
            result = self.run(
                [
                    "loginctl",
                    "show-user",
                    str(os.getuid()),
                    "--property=Linger",
                    "--value",
                ],
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            return "unknown"
        value = (result.stdout or "").strip()
        return value if result.returncode == 0 and value in {"yes", "no"} else "unknown"

    def unit_env_value(self, name, key, env):
        """Return one variable of a unit's main process environment: "" when unset, None when unreadable.

        Only the named key is decoded; no other value leaves this method or reaches a log.
        """
        try:
            result = self.run(
                ["systemctl", "--user", "show", "--property=MainPID", "--value", name],
                env=env,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        pid = (result.stdout or "").strip()
        if result.returncode != 0 or not pid.isdigit() or int(pid) <= 0:
            return None
        try:
            with open(self.proc / pid / "environ", "rb") as handle:
                data = handle.read(ENVIRON_MAX_BYTES + 1)
        except OSError:
            return None
        if len(data) > ENVIRON_MAX_BYTES:
            return None
        prefix = key.encode("ascii") + b"="
        for item in data.split(b"\0"):
            if item.startswith(prefix):
                return item[len(prefix) :].decode("utf-8", "replace")
        return ""

    def manager_env_names(self, env):
        """Return only the variable names of the user manager's environment; values are dropped."""
        result = self.run(
            ["systemctl", "--user", "show-environment"], env=env, timeout=15
        )
        if result.returncode != 0:
            raise StackFailed("systemd_user_unavailable")
        names = set()
        for line in (result.stdout or "").splitlines():
            name = line.split("=", 1)[0]
            if "=" in line and ENV_NAME.fullmatch(name):
                names.add(name)
        return names

    def systemd_run(self, argv, env):
        """Start the transient app unit; return systemd-run's exit code."""
        return self.run(argv, env=env, timeout=120).returncode

    def stop_unit(self, name, env, seconds):
        """Stop the app unit (SIGTERM to the main process, SIGKILL to the rest after the timeout)."""
        code = self.run(
            ["systemctl", "--user", "stop", name], env=env, timeout=seconds + 60
        ).returncode
        # A failed unit would block the next start under the same name; --collect normally covers it.
        self.run(["systemctl", "--user", "reset-failed", name], env=env, timeout=15)
        return code

    def unit_logs(self, name, env):
        """Return the latest invocation's journal text for event matching, or None if unreadable."""
        result = self.run(
            ["journalctl", "--user", f"--unit={name}", "-I", "-o", "cat"]
            + ["--no-pager", "--quiet"],
            env=env,
            timeout=60,
        )
        return result.stdout if result.returncode == 0 else None

    def app_healthy(self, port=APP_PORT):
        """GET /healthz on the loopback app port; proxies are never consulted."""
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            connection.request("GET", "/healthz")
            return connection.getresponse().status == 200
        except (OSError, http.client.HTTPException):
            return False
        finally:
            connection.close()

    def which(self, name, path):
        """Resolve an executable on the given PATH."""
        return shutil.which(name, path=path)

    def monotonic(self):
        return time.monotonic()

    def sleep(self, seconds):
        time.sleep(seconds)

    def compose(self, argv, env):
        """Run docker compose with progress on the operator's terminal; return its exit code."""
        return self.run(
            argv, env=env, timeout=WAIT_SECONDS + 300, capture=False
        ).returncode

    def gpu(self):
        """Return (total, free) MiB of the single GPU."""
        result = self.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            timeout=15,
        )
        if result.returncode != 0:
            raise ValueError("gpu_probe_failed")
        return parse_gpu(result.stdout)

    def gpu_processes(self):
        """Return (pid, used MiB, cgroup text or None) for every GPU compute process.

        The cgroup is read from /proc/<pid>/cgroup; a process that exited meanwhile reads as None.
        """
        result = self.run(
            [
                "nvidia-smi",
                "--query-compute-apps=pid,used_memory",
                "--format=csv,noheader,nounits",
            ],
            timeout=15,
        )
        if result.returncode != 0:
            raise ValueError("gpu_probe_failed")
        rows = []
        for pid, used in parse_gpu_processes(result.stdout):
            try:
                cgroup = (self.proc / str(pid) / "cgroup").read_text()
            except OSError:
                cgroup = None
            rows.append((pid, used, cgroup))
        return rows

    def running_container_ids(self):
        """Return (full id, compose project) for every running container."""
        result = self.run(
            [
                "docker",
                "ps",
                "--no-trunc",
                "--format",
                '{{.ID}}\t{{.Label "com.docker.compose.project"}}',
            ]
        )
        if result.returncode != 0:
            raise StackFailed("docker_unavailable")
        rows = []
        for line in result.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) == 2:
                rows.append((parts[0], parts[1]))
        return rows

    def gpu_apps(self):
        """Return the MiB held by all GPU compute processes."""
        result = self.run(
            [
                "nvidia-smi",
                "--query-compute-apps=pid,used_memory",
                "--format=csv,noheader,nounits",
            ],
            timeout=15,
        )
        if result.returncode != 0:
            raise ValueError("gpu_probe_failed")
        return parse_gpu_apps(result.stdout)

    def mem_available_kib(self):
        """Return MemAvailable in KiB."""
        return parse_meminfo((self.proc / "meminfo").read_text())

    def database_row(self, url, statement):
        """Run one read-only statement as the app's database user and return its first row.

        Any failure is the single code database_unreachable: neither the URL nor the driver's
        message (which can name the host or user) leaves this method.
        """
        try:
            import psycopg
        except ImportError:
            raise ValueError("database_unreachable") from None
        conninfo = "postgresql://" + url[len(DATABASE_SCHEME) :]
        try:
            with psycopg.connect(
                conninfo,
                connect_timeout=DATABASE_SECONDS,
                options=(
                    f"-c statement_timeout={DATABASE_SECONDS * 1000}"
                    " -c default_transaction_read_only=on"
                ),
                autocommit=True,
            ) as connection:
                row = connection.execute(statement).fetchone()
        except Exception:
            raise ValueError("database_unreachable") from None
        return () if row is None else tuple(row)

    def write_manifest(self, project, output, env):
        """Run the committed voice manifest writer on the host; return a refusal code or None."""
        result = self.run(
            [
                str(project / ".venv/bin/python"),
                str(project / "scripts/voice_manifest.py"),
                "--purpose",
                "product",
                "--output",
                str(output),
            ],
            env=env,
            cwd=project,
            timeout=MANIFEST_SECONDS,
        )
        if result.returncode == 0:
            return None
        match = MANIFEST_CODE.search((result.stdout or "") + (result.stderr or ""))
        return match.group(1) if match else "voice_manifest_failed"


@contextlib.contextmanager
def signals_deferred():
    """Block SIGINT, SIGTERM and SIGHUP for this thread; a pending one is delivered on exit.

    Children started meanwhile inherit the mask, so a second Ctrl-C does not abort the docker or
    systemctl commands of a rollback either; their own timeouts still bound them.
    """
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, DEFERRED_SIGNALS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


@contextlib.contextmanager
def stack_lock(runtime_dir, wait_seconds=0):
    """Hold the per-user flock that serialises up, down and switch.

    Non-blocking by default (stack_lock_busy at once). ``wait_seconds`` (llama-resume --lock-wait
    only) polls for at most that long first, so the GPU broker's dead-man resume is not used up
    while the broker's own resume still holds the lock.
    """
    if not runtime_dir or not Path(runtime_dir).is_absolute():
        refuse("runtime_dir_missing")
    owner_directory(runtime_dir, "runtime_dir")
    path = Path(runtime_dir) / "aevra-stack.lock"
    try:
        descriptor = os.open(
            path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
        )
    except OSError:
        refuse("stack_lock_unavailable")
    try:
        deadline = time.monotonic() + wait_seconds
        logged = False
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    refuse("stack_lock_busy")
                if not logged:
                    LOGGER.info("aevra_stack_lock_waiting seconds=%d", wait_seconds)
                    logged = True
                time.sleep(LOCK_WAIT_POLL_SECONDS)
        yield
    finally:
        os.close(descriptor)


def gpu_job_active(runtime_dir):
    """Whether the ADR-228 broker handler runs a job now: processing.json and a held handler.lock.

    processing.json alone may be a leftover of a killed handler; the handler holds an exclusive
    flock on handler.lock for its whole run, so a lock nobody holds means no worker runs. A lock
    file that cannot be opened (but exists) counts as held: the guard cannot tell.
    """
    directory = Path(runtime_dir) / GPU_BROKER_DIRECTORY
    if not os.path.lexists(directory / GPU_BROKER_PROCESSING):
        return False
    try:
        descriptor = os.open(
            directory / GPU_BROKER_HANDLER_LOCK,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        )
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        return False
    finally:
        os.close(descriptor)


def proc_start_ticks(pid):
    """Return a process's start time in clock ticks since boot from /proc, or None."""
    try:
        data = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
        # The command name may hold spaces or parentheses; the fields after the last ')' do not.
        return int(data.rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def pid_namespace():
    """Return this process's pid namespace label ("pid:[inode]"), or None when it cannot be trusted.

    A pid only names a process inside one pid namespace. The label is None when /proc is not this
    process's own (``/proc/self`` names another pid), because start times read there would be of
    another process.
    """
    try:
        if os.readlink("/proc/self") != str(os.getpid()):
            return None
        label = os.readlink("/proc/self/ns/pid")
    except OSError:
        return None
    return label if PID_NS_PATTERN.fullmatch(label) else None


def pid_alive(pid, start=None):
    """Report whether pid runs and, when start is known, is still the process that took the lock."""
    if type(pid) is not int or not 0 < pid <= PID_MAX_LIMIT:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except (OSError, OverflowError):
        return False
    if type(start) is int:
        current = proc_start_ticks(pid)
        if current is not None and current != start:
            return False
    return True


def read_measurement_lock(path):
    """Classify one measurement lock as ("absent"|"live"|"stale"|"foreign"|"invalid", record).

    A lock that is not a small regular JSON object of ours with a pid in range and a pid namespace
    label is invalid, never ignored: the guard cannot tell whether a measurement still runs, so it
    refuses until the owner removes the file. A lock taken in another pid namespace (bwrap
    --unshare-pid, a container), or read where this process's own namespace is unknown, is
    "foreign": its pid cannot be checked here, so it refuses too and is never called stale.
    """
    try:
        descriptor = os.open(
            path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        )
    except FileNotFoundError:
        return "absent", None
    except OSError:
        return "invalid", None
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_size > MEASUREMENT_LOCK_MAX_BYTES
        ):
            return "invalid", None
        data = os.read(descriptor, MEASUREMENT_LOCK_MAX_BYTES + 1)
    except OSError:
        return "invalid", None
    finally:
        os.close(descriptor)
    record = json_object(data)
    if record is None:
        return "invalid", None
    pid, namespace = record.get("pid"), record.get("pid_ns")
    if (
        type(pid) is not int
        or not 0 < pid <= PID_MAX_LIMIT
        or not isinstance(namespace, str)
        or not PID_NS_PATTERN.fullmatch(namespace)
    ):
        return "invalid", None
    if namespace != pid_namespace():
        return "foreign", record
    return ("live" if pid_alive(pid, record.get("pid_start")) else "stale"), record


def lock_text(value, limit):
    """Render an operator label from a lock as one quoted, control-free audit value."""
    if not isinstance(value, str) or not value:
        return "unknown"
    text = "".join(char if char.isprintable() else "?" for char in value[:limit])
    return json.dumps(text, ensure_ascii=False)


def lock_overdue(record, now):
    """Return "1" when expected_end has passed, "0" when not, "unknown" when it is unreadable."""
    try:
        end = datetime.fromisoformat(str(record.get("expected_end")))
    except ValueError:
        return "unknown"
    if end.tzinfo is None:
        return "unknown"
    return "1" if end.timestamp() < now else "0"


def lock_details(stack, record, now):
    """Name who holds a measurement lock and until when; labels only, never measurement data."""
    pid = record.get("pid")
    return dict(
        stack=STACKS[stack],
        owner=lock_text(record.get("owner"), 64),
        purpose=lock_text(record.get("purpose"), 160),
        pid=pid if type(pid) is int else "unknown",
        started_at=lock_text(record.get("started_at"), 40),
        until=lock_text(record.get("expected_end"), 40),
        overdue=lock_overdue(record, now),
    )


def iso_utc(seconds):
    """Format epoch seconds as an ISO-8601 UTC timestamp with an explicit offset."""
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


def gpu_state_file(runtime_dir):
    """Return the CORE pause record path in the guard's runtime directory."""
    return Path(runtime_dir) / GPU_STATE_NAME


def read_gpu_state(path):
    """Classify the CORE pause record as ("absent"|"invalid"|"valid", record).

    A record that is not a small regular JSON object of this uid with a known state and stack is
    invalid; the guard refuses on it rather than guessing whether CORE is paused.
    """
    try:
        descriptor = os.open(
            path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        )
    except FileNotFoundError:
        return "absent", None
    except OSError:
        return "invalid", None
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_size > GPU_STATE_MAX_BYTES
        ):
            return "invalid", None
        data = os.read(descriptor, GPU_STATE_MAX_BYTES + 1)
    except OSError:
        return "invalid", None
    finally:
        os.close(descriptor)
    record = json_object(data) if len(data) <= GPU_STATE_MAX_BYTES else None
    if (
        record is None
        or record.get("state") not in GPU_STATES
        or record.get("stack") not in STACKS
    ):
        return "invalid", None
    return "valid", record


def write_gpu_state(path, record):
    """Replace the pause record atomically, owner-only; StackFailed when it cannot be written."""
    data = json.dumps(record, sort_keys=True).encode("utf-8")
    if len(data) > GPU_STATE_MAX_BYTES:
        raise StackFailed("gpu_state_unwritable")
    temporary = Path(path).with_name(f".{GPU_STATE_NAME}.{uuid.uuid4().hex}")
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except OSError:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise StackFailed("gpu_state_unwritable") from None


def clear_gpu_state(path):
    """Remove the pause record; an absent one is fine."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        raise StackFailed("gpu_state_unwritable") from None


def switch_pending(runtime_dir, now):
    """Whether an ADR-205 switch request waits or runs: processing.json or a young request.json.

    An unreadable request counts as pending, so the pause refuses rather than races a switch.
    """
    directory = Path(runtime_dir) / SWITCH_DIRECTORY
    if os.path.lexists(directory / "processing.json"):
        return True
    try:
        info = os.lstat(directory / "request.json")
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return abs(now - info.st_mtime) <= SWITCH_REQUEST_SECONDS


def stop_code(error):
    """The finite code a pause or resume records for the exception that ended it."""
    if isinstance(error, KeyboardInterrupt):
        return "interrupted"
    if isinstance(error, SWITCH_ERRORS):
        return failure_code(error)
    return "unexpected_error"


class Guard:
    """Apply the ADR-201 refusals and the start/stop order to one stack at a time."""

    def __init__(self, settings, host, project=PROJECT, environ=None):
        self.settings, self.host, self.project = settings, host, Path(project)
        self.environ = os.environ if environ is None else environ

    def compose_file(self, stack):
        return self.project / "stacks" / STACKS[stack] / "compose.yaml"

    def state(self, stack):
        """Return the per-stack harness, voice and upload spool directories."""
        root = self.settings.state_dir / STACKS[stack]
        return root / "harness", root / "voice", root / "attachment-spool"

    def measurement_lock_path(self, stack):
        """Return the stack's measurement lock file, which a benchmark runner creates."""
        return self.settings.state_dir / STACKS[stack] / MEASUREMENT_LOCK

    def check_measurement_locks(
        self, command, *, override=False, now=None, token=None, resume=False
    ):
        """Refuse a state change while any stack's measurement lock names a live process.

        Every stack is checked: both share the GPU and the container names, so changing either
        disturbs a running measurement. A stale lock (its process is gone) is reported and ignored,
        never removed: the runner that takes the next lock cleans it up. A lock from another pid
        namespace refuses like a live one. ``override`` (owner only) logs each live, foreign or
        invalid lock and goes on.

        ADR-228 adds two exceptions and no new lock. ``token`` (llama-pause only) is the ``token``
        a runner's MeasurementLock wrote: the pause goes on only when every live lock is that
        runner's own, so an exclusive-GPU measurement may pause CORE but never another session's
        run. ``resume`` (llama-resume) never refuses: giving CORE back cannot hurt a measurement
        more than leaving it stopped, so each lock is only logged.
        """
        now = time.time() if now is None else now
        refusals = []
        matched = False
        for stack in sorted(STACKS):
            state, record = read_measurement_lock(self.measurement_lock_path(stack))
            if state == "absent":
                continue
            if state == "stale":
                details = lock_details(stack, record, now)
                LOGGER.warning(
                    "aevra_stack_measurement_lock_stale command=%s stack=%s owner=%s pid=%s "
                    "effect=ignored",
                    command,
                    details["stack"],
                    details["owner"],
                    details["pid"],
                )
                continue
            if (
                state == "live"
                and token is not None
                and isinstance(record.get("token"), str)
                and hmac.compare_digest(record["token"], token)
            ):
                matched = True
                details = lock_details(stack, record, now)
                LOGGER.warning(
                    "aevra_stack_measurement_lock_pause_allowed command=%s stack=%s owner=%s pid=%s",
                    command,
                    details["stack"],
                    details["owner"],
                    details["pid"],
                )
                continue
            if state in ("live", "foreign"):
                code = (
                    "measurement_lock_held"
                    if state == "live"
                    else "measurement_lock_foreign"
                )
                refusal = Refusal(code, lock_details(stack, record, now))
            else:
                refusal = Refusal("measurement_lock_invalid", {"stack": STACKS[stack]})
            if resume:
                LOGGER.warning(
                    "aevra_stack_measurement_lock_resume_allowed command=%s %s",
                    command,
                    refusal.line(),
                )
                continue
            if override:
                LOGGER.warning(
                    "aevra_stack_measurement_lock_overridden command=%s %s",
                    command,
                    refusal.line(),
                )
                continue
            refusals.append(refusal)
        if token is not None and not matched and not override:
            # A token that names no live lock: the caller is confused about its own run.
            refusals.append(Refusal("measurement_token_unmatched"))
        if refusals:
            raise StackRefused(refusals)

    def profile(self, stack):
        """Return the configs/models.yaml entry for the profile."""
        return yaml.safe_load(
            (self.project / "configs/models.yaml").read_text(encoding="utf-8")
        )["models"][stack]

    def model_files(self, stack):
        """Return the model and projector paths configs/models.yaml names for the profile."""
        models = self.profile(stack)
        return self.project / models["path"], self.project / models["mmproj_path"]

    def base_env(self):
        """Minimal environment for host commands: no inherited secrets or Python overrides."""
        env = {
            "PATH": self.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": self.environ.get("HOME", "/"),
            "LANG": "C.UTF-8",
        }
        env.update({k: self.environ[k] for k in DOCKER_ENV if self.environ.get(k)})
        return env

    def context_size(self, stack):
        """Return the stack's context size: the app's CONTEXT_SIZE, which models.yaml must equal."""
        size = app_context_size(self.project)
        if size is None:
            refuse("context_size_invalid")
        try:
            configured = self.profile(stack)["inference"]["context_size"]
        except (OSError, KeyError, TypeError, yaml.YAMLError):
            configured = None
        if type(configured) is not int or configured != size:
            refuse(
                "context_size_mismatch",
                app=size,
                models=configured if type(configured) is int else "invalid",
                profile=stack,
            )
        return size

    def check_context(self, stack):
        """Refusals for the context-size parameter; never more than one."""
        try:
            self.context_size(stack)
        except StackRefused as error:
            return error.refusals
        return []

    def compose_env(self, stack, command):
        """Interpolation values come only from validated stack.env and the context-size parameter.

        A broken context setting refuses every command that may start llama, but never keeps a
        running stack from stopping: stop and down then get a placeholder that llama never sees.
        """
        env = self.base_env()
        env.update(self.settings.values)
        try:
            env[CONTEXT_ENV] = str(self.context_size(stack))
        except StackRefused:
            if command not in STOP_COMMANDS:
                raise
            env[CONTEXT_ENV] = "unread"
        return env

    def compose(self, stack, *args):
        """Run one compose command for a stack; the project's own .env file is never read."""
        argv = [
            "docker",
            "compose",
            "--project-name",
            STACKS[stack],
            "--file",
            str(self.compose_file(stack)),
            "--env-file",
            os.devnull,
            *args,
        ]
        return self.host.compose(argv, self.compose_env(stack, args[0]))

    def check_files(self, stack):
        """Refusals for secrets, principals, state, voice roots and model files."""
        refusals = []

        def collect(check, *args, **kwargs):
            try:
                check(*args, **kwargs)
            except StackRefused as error:
                refusals.extend(error.refusals)

        collect(owner_directory, self.settings.secrets_dir, "secrets_dir")
        common = self.settings.secrets_dir / "common.env"
        before = len(refusals)
        collect(owner_only_file, common, "common_env", mode_mask=0o077)
        if len(refusals) == before:
            try:
                values = read_common_env(common)
                refusals.extend(app_value_refusals(values))
                refusals.extend(connector_refusals(values, self.project))
            except StackRefused as error:
                refusals.extend(error.refusals)
        collect(
            owner_only_file, self.settings.principals, "principals", mode_mask=0o077
        )
        if self.settings.state_dir.exists():
            collect(owner_directory, self.settings.state_dir, "state_dir")
        # The chat history store opens the harness dir at every start and refuses any mode but
        # 0700, so this is checked whether or not planning is on.
        refusals.extend(self.check_harness_state(stack, plans=False))
        for root in VOICE_ROOTS:
            if not (self.project / "data/backups" / root).is_dir():
                refusals.append(Refusal("voice_root_missing", {"root": root}))
        for path in self.model_files(stack):
            if not path.is_file():
                refusals.append(Refusal("model_missing", {"file": path.name}))
        if not self.compose_file(stack).is_file():
            refusals.append(Refusal("compose_file_missing"))
        return refusals

    def check_host(self, stack, *, gpu_own=0):
        """Refusals for native CORE, busy ports, other stacks, images, VRAM, RAM and foreign GPU.

        ``gpu_own`` is the MiB a running Aevra stack holds, which a switch's downs free: it is
        counted as free and not as foreign use. up() always passes 0.
        """
        refusals = []
        if self.host.native_llama():
            refusals.append(Refusal("native_core_running"))
        for port in PORTS:
            if not self.host.port_free(port):
                refusals.append(Refusal("port_busy", {"port": port}))
        projects = set(STACKS.values())
        for container in self.host.containers():
            if container.project == STACKS[stack]:
                if container.state in {"running", "restarting", "paused"}:
                    refusals.append(
                        Refusal("stack_already_running", {"container": container.name})
                    )
            elif container.project in projects:
                refusals.append(
                    Refusal(
                        "other_stack_present",
                        {"stack": container.project, "container": container.name},
                    )
                )
            elif container.name in CONTAINERS:
                refusals.append(
                    Refusal("container_name_in_use", {"container": container.name})
                )
        for image in IMAGES:
            if not self.host.image_present(image):
                refusals.append(Refusal("image_missing", {"image": image}))
        refusals.extend(self.check_units(stack))
        if not self.uv():
            refusals.append(Refusal("uv_missing"))
        try:
            _, free = self.host.gpu()
            foreign = self.host.gpu_apps()
        except (ValueError, OSError, subprocess.SubprocessError):
            refusals.append(Refusal("gpu_probe_failed"))
        else:
            free += gpu_own
            foreign = max(foreign - gpu_own, 0)
            if free < VRAM_BEFORE_LLAMA_MIB:
                refusals.append(
                    Refusal(
                        "vram_insufficient",
                        {"free_mib": free, "required_mib": VRAM_BEFORE_LLAMA_MIB},
                    )
                )
            if foreign > FOREIGN_GPU_MIB:
                refusals.append(
                    Refusal(
                        "foreign_gpu_over_budget",
                        {"used_mib": foreign, "budget_mib": FOREIGN_GPU_MIB},
                    )
                )
        try:
            available = self.host.mem_available_kib()
        except (ValueError, OSError):
            refusals.append(Refusal("memory_probe_failed"))
        else:
            if available < MEM_AVAILABLE_KIB:
                refusals.append(
                    Refusal(
                        "memory_insufficient",
                        {
                            "available_mib": available // 1024,
                            "required_mib": MEM_AVAILABLE_KIB // 1024,
                        },
                    )
                )
        return refusals

    def check_units(self, stack):
        """Refuse while either stack's app unit exists or systemd --user cannot be asked."""
        refusals = []
        for name, project in STACKS.items():
            unit = self.host.unit(unit_name(name), self.base_env())
            if not unit.known:
                return [Refusal("systemd_user_unavailable")]
            if not unit.present:
                continue
            if name == stack:
                refusals.append(Refusal("app_unit_present", {"unit": unit_name(name)}))
            else:
                refusals.append(
                    Refusal(
                        "other_stack_present",
                        {"stack": project, "unit": unit_name(name)},
                    )
                )
        return refusals

    def uv(self):
        """Resolve uv on the PATH the app unit receives."""
        return self.host.which("uv", self.app_pass_env()["PATH"])

    def check_features(self, stack):
        """Refusals for the features common.env enables, so the app does not die at startup.

        Mirrors apps/api/storage/*.py: dependencies, DATABASE_URL, private config files, the Alembic
        revision and grants, and the SearXNG and Qdrant listeners (probed by bind, never contacted).
        """
        path = self.settings.secrets_dir / "common.env"
        try:
            owner_only_file(path, "common_env", mode_mask=0o077)
            common = read_common_env(path)
        except (StackRefused, OSError):
            # check_files already reports an unusable common.env.
            return []
        enabled, refusals = feature_flags(common)
        refusals.extend(app_flag_refusals(common))
        for feature in FEATURES:
            if feature.name not in enabled:
                continue
            if feature.writes:
                refusals.append(
                    Refusal("feature_needs_ui_approval", {"feature": feature.name})
                )
            for need in feature.requires:
                if need not in enabled:
                    refusals.append(
                        Refusal(
                            "feature_requires",
                            {"feature": feature.name, "requires": need},
                        )
                    )
            if feature.harness_state:
                refusals.extend(self.check_harness_state(stack))
            if feature.core_only and stack != "core":
                # The app starts and leaves the feature off (ADR-201 2.6); a shared common.env is fine.
                LOGGER.warning(
                    "aevra_stack_feature_inactive stack=%s feature=%s reason=profile_not_supported",
                    STACKS[stack],
                    feature.name,
                )
        database = [f.name for f in FEATURES if f.database and f.name in enabled]
        url = common.get("DATABASE_URL")
        if url and not url.startswith(DATABASE_SCHEME):
            refusals.append(Refusal("database_url_invalid"))
        elif database and not url:
            refusals.extend(
                Refusal("feature_requires_database", {"feature": name})
                for name in database
            )
        elif database:
            refusals.extend(self.check_database(enabled, url))
        refusals.extend(config_refusals(common, enabled))
        if "web_search" in enabled and self.host.port_free(SEARXNG_PORT):
            refusals.append(Refusal("searxng_unavailable", {"port": SEARXNG_PORT}))
        if "ingestion" in enabled and self.host.port_free(QDRANT_PORT):
            refusals.append(Refusal("qdrant_unavailable", {"port": QDRANT_PORT}))
        if not refusals:
            LOGGER.info(
                "aevra_stack_features stack=%s enabled=%s",
                STACKS[stack],
                ",".join(f.name for f in FEATURES if f.name in enabled) or "none",
            )
        return refusals

    def check_database(self, enabled, url):
        """Refuse a schema revision or grants the enabled features' initializers would reject."""
        try:
            row = self.host.database_row(url, REVISION_QUERY)
        except ValueError:
            return [Refusal("database_unreachable")]
        value = row[0] if len(row) == 1 else None
        # The revision is printed, so only a plain four-digit value is shown as read.
        revision = (
            value if isinstance(value, str) and REVISION.fullmatch(value) else "unknown"
        )
        refusals = []
        for name, revisions, query, grants in (
            ("files", FILE_REVISIONS, None, None),
            (
                "ingestion",
                INGESTION_REVISIONS,
                INGESTION_GRANTS_QUERY,
                INGESTION_GRANTS,
            ),
            ("memory", MEMORY_REVISIONS, MEMORY_GRANTS_QUERY, MEMORY_GRANTS),
        ):
            if name not in enabled:
                continue
            if revision not in revisions:
                refusals.append(
                    Refusal(
                        "database_schema_incompatible",
                        {
                            "feature": name,
                            "revision": revision,
                            "accepted": accepted(revisions),
                        },
                    )
                )
                continue
            if query is None:
                continue
            try:
                row = self.host.database_row(url, query)
            except ValueError:
                refusals.append(Refusal("database_unreachable"))
                continue
            if row != grants:
                refusals.append(
                    Refusal("database_grants_unexpected", {"feature": name})
                )
        return refusals

    def check_harness_state(self, stack, *, plans=True):
        """Refusals for the harness state the app opens for history and signed plan checkpoints.

        up creates the directory with mode 0700; an existing one must already be a real directory
        of this uid with exactly that mode (the history store refuses anything else), and, with
        ``plans``, an existing plans/ inside it must be private (the checkpoint store refuses
        group or other bits), so the app does not fail at startup or silently start with
        planning off.
        """
        harness = self.state(stack)[0]
        refusals = []
        checks = [(harness, "harness_state", lambda mode: mode == 0o700)]
        if plans:
            checks.append(
                (harness / "plans", "plan_state", lambda mode: not mode & 0o077)
            )
        for path, code, private in checks:
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                break
            except OSError:
                refusals.append(Refusal(code + "_permissions"))
                break
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid()
                or not private(stat.S_IMODE(info.st_mode))
            ):
                refusals.append(Refusal(code + "_permissions"))
                break
        else:
            if not plans:
                return refusals
            # The checkpoint store also reads plans/signing.key and refuses a key that is
            # not a private regular file of this uid; check that leaf too when it exists.
            try:
                info = os.lstat(harness / "plans" / "signing.key")
            except FileNotFoundError:
                return refusals
            except OSError:
                return refusals + [Refusal("plan_state_permissions")]
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077
            ):
                refusals.append(Refusal("plan_state_permissions"))
        return refusals

    def preflight(self, stack, *, features=False, gpu_own=0):
        """Return every refusal for starting this stack now; an empty list means it may start."""
        refusals = self.check_files(stack) + self.check_context(stack)
        refusals += self.check_host(stack, gpu_own=gpu_own)
        if features:
            refusals += self.check_features(stack)
        self.warn_linger()
        # check_files and the planning check both look at the harness dir; report it once.
        unique = []
        for refusal in refusals:
            if refusal not in unique:
                unique.append(refusal)
        return unique

    def warn_linger(self):
        """Warn, without refusing, when the user manager stops at logout and takes the app unit.

        The app is a transient unit of `systemd --user`; without lingering, logind stops that
        manager when the owner's last session ends, while the llama container keeps the GPU.
        """
        state = self.host.linger()
        if state == "yes":
            return
        LOGGER.warning(
            "aevra_stack_user_linger_off linger=%s effect=app_unit_stops_at_logout "
            "fix=loginctl_enable-linger_<user>_run_by_the_owner",
            state if state == "no" else "unknown",
        )

    def prepare_state(self, stack):
        """Create the per-stack state directories owner-only (the manifest writer requires it)."""
        for directory in (self.settings.state_dir, *self.state(stack)):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            owner_directory(directory, "state_dir")

    def voice_decision(self, stack):
        """Decide voice after llama loaded; low VRAM is named but only limits dictation.

        Reading aloud and spoken clips run their voices on the CPU, and the app checks the VRAM
        again at every Prepare, so a desktop program holding the GPU now never turns voice off.
        """
        try:
            _, free = self.host.gpu()
        except (ValueError, OSError, subprocess.SubprocessError):
            LOGGER.warning(
                "aevra_stack_voice_disabled stack=%s reason=gpu_unknown", STACKS[stack]
            )
            return "0", "gpu_unknown"
        if free < DICTATION_VRAM_MIB:
            LOGGER.warning(
                "aevra_stack_dictation_waits stack=%s reason=vram_low free_mib=%d required_mib=%d",
                STACKS[stack],
                free,
                DICTATION_VRAM_MIB,
            )
            return "1", "vram_low"
        return "1", ""

    def app_pass_env(self):
        """The only caller variables the app unit keeps: HOME, PATH, XDG_RUNTIME_DIR and LANG."""
        env = {k: self.environ[k] for k in APP_PASS_ENV if self.environ.get(k)}
        env.setdefault("PATH", "/usr/bin:/bin")
        env.setdefault("LANG", "C.UTF-8")
        return env

    def app_env(self, stack, enabled, reason, common):
        """The app environment the container had, plus the validated common.env values."""
        harness, voice, spool = self.state(stack)
        env = self.app_pass_env()
        env.update(common)
        env.update(
            AEVRA_PROFILE=stack,
            AEVRA_MODEL_BASE_URL=MODEL_BASE_URL,
            ASSISTANT_HARNESS_ENABLED="1",
            ASSISTANT_HARNESS_STATE_DIR=str(harness),
            ASSISTANT_AUTH_FILE=str(self.settings.principals),
            ASSISTANT_WEB_AUTO_SESSION=self.settings.values.get(
                "AEVRA_WEB_AUTO_SESSION", "1"
            ),
            ASSISTANT_ATTACHMENTS_ENABLED="1",
            # Raw uploads (up to 50 MiB) spool here on disk, not in the RAM-backed TMPDIR below.
            ASSISTANT_ATTACHMENTS_SPOOL_DIR=str(spool),
            ASSISTANT_VOICE_ENABLED=enabled,
            ASSISTANT_VOICE_OFF_REASON=reason,
            ASSISTANT_VOICE_PURPOSE="personal_local_product",
            ASSISTANT_VOICE_MANIFEST=str(voice / "manifest.json"),
            WEB_CONCURRENCY="1",
            # The voice runtime keeps its per-turn audio in RAM and requires a /dev/shm tempdir.
            TMPDIR="/dev/shm",
            PYTHONDONTWRITEBYTECODE="1",
        )
        if self.profile(stack).get("status") == "testing":
            env["AEVRA_ALLOW_TESTING_PROFILE"] = "1"
        return env

    def write_unit_env(self, stack, env):
        """Write the unit's EnvironmentFile owner-only in XDG_RUNTIME_DIR; argv never holds a value."""
        path = Path(self.environ["XDG_RUNTIME_DIR"]) / f"aevra-app-{stack}.env"
        try:
            text = "".join(env_line(k, v) for k, v in sorted(env.items()))
        except ValueError:
            # A caller HOME, PATH or LANG with a control byte cannot be passed safely.
            raise StackFailed("unit_env_invalid") from None
        try:
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            descriptor = os.open(
                path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(text)
        except OSError:
            with contextlib.suppress(OSError):
                path.unlink()
            raise StackFailed("unit_env_unwritable") from None
        return path

    def unit_argv(self, stack, env_path, unset, uv):
        """systemd-run argv for the transient app unit; values travel only in the EnvironmentFile."""
        argv = [
            "systemd-run",
            "--user",
            f"--unit={unit_name(stack)}",
            "--collect",
            "--quiet",
            f"--description=Aevra app {STACKS[stack]} (ADR-201 option A)",
            f"--working-directory={self.project}",
            "--property=Type=exec",
            "--property=Restart=no",
            # SIGTERM reaches uv, which forwards it to the app; the rest of the cgroup gets SIGKILL
            # after the stop timeout, so no voice or bwrap worker survives a stop.
            "--property=KillMode=mixed",
            f"--property=TimeoutStopSec={APP_STOP_SECONDS}",
            "--property=UMask=0077",
            f"--property=EnvironmentFile={env_path}",
        ]
        if unset:
            # The user manager's own environment (DISPLAY, SSH_AUTH_SOCK, ...) never reaches the app.
            argv.append("--property=UnsetEnvironment=" + " ".join(sorted(unset)))
        argv += ["--", uv, *APP_COMMAND, "--port", str(APP_PORT)]
        return argv

    def start_app(self, stack, enabled, reason):
        """Start the app natively as a transient user unit and wait for /healthz."""
        # llama may load for minutes after preflight; recheck so a squatter cannot answer /healthz.
        if not self.host.port_free(APP_PORT):
            raise StackFailed("port_busy")
        common_path = self.settings.secrets_dir / "common.env"
        try:
            owner_only_file(common_path, "common_env", mode_mask=0o077)
            common = read_common_env(common_path)
        except StackRefused as error:
            # common.env changed after the preflight; llama already runs, so this is a failure.
            raise StackFailed(error.refusals[0].code) from None
        late = app_value_refusals(common)
        if late:
            raise StackFailed(late[0].code)
        uv = self.uv()
        if not uv:
            raise StackFailed("uv_missing")
        env = self.app_env(stack, enabled, reason, common)
        unset = self.host.manager_env_names(self.base_env()) - set(env)
        path = self.write_unit_env(stack, env)
        try:
            code = self.host.systemd_run(
                self.unit_argv(stack, path, unset, uv), self.base_env()
            )
        finally:
            # Type=exec: systemd-run returns after the exec, so the file has been read by then.
            with contextlib.suppress(OSError):
                path.unlink()
        if code != 0:
            raise StackFailed("app_unit_start_failed")
        self.wait_app(stack)

    def wait_app(self, stack):
        """Poll /healthz until it answers 200 while the unit is active, or fail."""
        deadline = self.host.monotonic() + APP_HEALTH_SECONDS
        while True:
            state = self.host.unit(unit_name(stack), self.base_env()).active
            if state not in UNIT_ALIVE:
                raise StackFailed("app_unit_failed")
            if state == "active" and self.host.app_healthy():
                return
            if self.host.monotonic() >= deadline:
                raise StackFailed("app_health_timeout")
            self.host.sleep(APP_HEALTH_INTERVAL)

    def up(self, stack, *, voice=True, features=False):
        """Preflight, write the voice manifest, start llama, decide voice, then start the app."""
        refusals = self.preflight(stack, features=features)
        if refusals:
            raise StackRefused(refusals)
        size = self.context_size(stack)
        self.prepare_state(stack)
        if voice:
            code = self.host.write_manifest(
                self.project, self.state(stack)[1] / "manifest.json", self.base_env()
            )
            if code is not None:
                refuse("voice_manifest_failed", reason=code)
        wait = ["up", "--detach", "--wait", "--wait-timeout", str(WAIT_SECONDS)]
        wait += ["--pull", "never", "--no-build", "--remove-orphans"]
        try:
            if self.compose(stack, *wait, LLAMA) != 0:
                raise StackFailed("llama_start_failed")
            if voice:
                enabled, reason = self.voice_decision(stack)
            else:
                enabled, reason = "0", "operator_disabled"
            self.start_app(stack, enabled, "" if enabled == "1" else reason)
        except BaseException as error:
            # A second Ctrl-C, SIGTERM or SIGHUP must not abort the rollback and leave llama
            # running; it is delivered as KeyboardInterrupt once the rollback has finished.
            with signals_deferred():
                LOGGER.error(
                    "aevra_stack_rollback stack=%s cause=%s",
                    STACKS[stack],
                    error.args[0]
                    if isinstance(error, StackFailed)
                    else type(error).__name__,
                )
                try:
                    self.stop(stack)
                except (StackFailed, OSError, subprocess.SubprocessError):
                    # Keep the original failure; the operator runs down again.
                    LOGGER.error("aevra_stack_rollback_failed stack=%s", STACKS[stack])
            raise
        LOGGER.info(
            "aevra_stack_up stack=%s profile=%s voice=%s reason=%s app_unit=%s port=%d"
            " context_size=%d",
            STACKS[stack],
            stack,
            "on" if enabled == "1" else "off",
            reason or "none",
            unit_name(stack),
            APP_PORT,
            size,
        )
        return dict(stack=STACKS[stack], voice=enabled == "1", reason=reason or None)

    def stop(self, stack):
        """Stop the app unit (and any pre-option-A app container) before llama; return (voice, ok)."""
        env = self.base_env()
        names = {c.name for c in self.host.containers() if c.project == STACKS[stack]}
        ok = True
        voice = "absent"
        unit = self.host.unit(unit_name(stack), env)
        if not unit.known:
            LOGGER.error("aevra_stack_app_unit_unknown stack=%s", STACKS[stack])
            ok = False
        elif unit.present:
            ok &= self.host.stop_unit(unit_name(stack), env, APP_STOP_SECONDS) == 0
            logs = self.host.unit_logs(unit_name(stack), env)
            voice = "unknown" if logs is None else voice_shutdown(logs)
        if APP in names:
            ok &= self.host.stop_container(APP, APP_STOP_SECONDS) == 0
            voice = voice_shutdown(self.host.container_logs(APP))
        if LLAMA in names:
            ok &= (
                self.compose(stack, "stop", "--timeout", str(LLAMA_STOP_SECONDS), LLAMA)
                == 0
            )
        if names:
            ok &= (
                self.compose(
                    stack,
                    "down",
                    "--remove-orphans",
                    "--timeout",
                    str(LLAMA_STOP_SECONDS),
                )
                == 0
            )
        return voice, ok

    def down(self, stack):
        """Stop one stack in order and report how voice shut down."""
        containers = any(c.project == STACKS[stack] for c in self.host.containers())
        unit = self.host.unit(unit_name(stack), self.base_env())
        if not containers and unit.known and not unit.present:
            LOGGER.info("aevra_stack_down stack=%s state=absent", STACKS[stack])
            return dict(stack=STACKS[stack], state="absent", voice="absent")
        voice, ok = self.stop(stack)
        if voice in {"quarantined", "unknown"}:
            LOGGER.warning(
                "aevra_stack_voice_shutdown stack=%s state=%s", STACKS[stack], voice
            )
        if not ok:
            raise StackFailed("stack_stop_failed")
        LOGGER.info(
            "aevra_stack_down stack=%s state=stopped voice=%s", STACKS[stack], voice
        )
        return dict(stack=STACKS[stack], state="stopped", voice=voice)

    def target_healthy(self, target, unit, containers):
        """True when the target's unit is active, its llama runs healthy and /healthz answers.

        llama has restart: "no", so an exited or unhealthy llama under an active unit is not a
        working stack. /healthz is probed up to TARGET_HEALTH_PROBES times before it counts as down.
        """
        if unit.active != "active":
            return False
        if not any(
            c.project == STACKS[target]
            and c.name == LLAMA
            and c.state == "running"
            and c.health in {"healthy", "none"}
            for c in containers
        ):
            return False
        for attempt in range(TARGET_HEALTH_PROBES):
            if attempt:
                self.host.sleep(APP_HEALTH_INTERVAL)
            if self.host.app_healthy():
                return True
        return False

    def aevra_gpu_mib(self):
        """Return the GPU MiB held by Aevra's own processes, or None when none can be attributed.

        A compute process is Aevra's when its cgroup is an app unit (the app's ASR) or a running
        container of a stack project (llama, or a pre-option-A app container). Any probe failure
        also reads as None; the preflight reports a GPU it cannot read by itself.
        """
        projects = set(STACKS.values())
        try:
            processes = self.host.gpu_processes()
            ids = {
                cid
                for cid, project in self.host.running_container_ids()
                if project in projects and CONTAINER_ID.fullmatch(cid)
            }
        except (ValueError, OSError, subprocess.SubprocessError, StackFailed):
            return None
        units = {unit_name(name) for name in STACKS}
        owned = [
            used
            for _, used, cgroup in processes
            if cgroup and aevra_cgroup(cgroup, units, ids)
        ]
        # A running llama always holds the GPU: if no compute process matches any running Aevra
        # container, the layout is not understood and a partial sum would count llama as foreign.
        if ids and not any(
            cgroup and aevra_cgroup(cgroup, set(), ids) for _, _, cgroup in processes
        ):
            return None
        return sum(owned) if owned else None

    def check_before_downs(self, target, *, features, containers, units):
        """Refuse a switch before anything stops when the downs would not let the target start.

        Only what the downs free is ignored; up() runs the full preflight again. A busy port is
        ignored only while an alive Aevra component holds it (APP_PORT: an app unit or a legacy app
        container; LLAMA_PORT: an Aevra llama container). While a stack is alive the GPU checks
        count its attributed memory as free; if nothing can be attributed they are left to up().
        """
        projects = set(STACKS.values())
        running = [
            c for c in containers if c.project in projects and c.state == "running"
        ]
        app_unit = any(unit.active in UNIT_ALIVE for unit in units.values())
        alive = bool(running) or app_unit
        owned_ports = set()
        if any(c.name == LLAMA for c in running):
            owned_ports.add(LLAMA_PORT)
        if app_unit or any(c.name == APP for c in running):
            owned_ports.add(APP_PORT)
        ignored = set(CLEARED_BY_DOWN)
        own = None
        if alive:
            # The running llama and the app hold RAM the downs release.
            ignored.add("memory_insufficient")
            own = self.aevra_gpu_mib()
            if own is None:
                LOGGER.warning(
                    "aevra_stack_gpu_attribution_unavailable target=%s"
                    " effect=gpu_checked_after_downs",
                    STACKS[target],
                )
                ignored |= {"vram_insufficient", "foreign_gpu_over_budget"}
        refusals = [
            refusal
            for refusal in self.preflight(target, features=features, gpu_own=own or 0)
            if refusal.code not in ignored
            and not (
                refusal.code == "port_busy"
                and refusal.details.get("port") in owned_ports
            )
        ]
        if refusals:
            raise StackRefused(refusals)

    def switch(self, target, *, voice=True, features=False):
        """Make ``target`` the running stack: down every other stack, then up the target.

        The caller holds the stack lock for the whole switch, so a target that is present but not
        healthy is a leftover and is downed too. Host-wide refusals are checked before anything
        stops. When the up is refused or fails and another stack was active before, that stack is
        started once again with the same flags; the original refusal or failure is re-raised either
        way, so a failed switch never exits 0. An interrupt only rolls the target back: the
        previous stack is not started again, and the log says restored=no once it was stopped.
        """
        previous, restored = "none", "n/a"
        try:
            containers = self.host.containers()
            env = self.base_env()
            units = {name: self.host.unit(unit_name(name), env) for name in STACKS}
            if not all(unit.known for unit in units.values()):
                refuse("systemd_user_unavailable")

            def present(name):
                rows = any(c.project == STACKS[name] for c in containers)
                return rows or units[name].present

            def alive(name):
                rows = any(
                    c.project == STACKS[name] and c.state == "running"
                    for c in containers
                )
                return rows or units[name].active in UNIT_ALIVE

            others = [name for name in sorted(STACKS) if name != target]
            running = [name for name in others if alive(name)]
            if running:
                previous = running[0]
            elif alive(target):
                previous = target
            stale = [name for name in others if present(name)]
            healthy = self.target_healthy(target, units[target], containers)
            if healthy and not stale:
                self.log_switch(target, target, "already_active", "none", "n/a")
                return dict(stack=STACKS[target], state="already_active")
            if not healthy:
                if present(target):
                    # A failed unit, an exited llama or a unit that does not answer: never a
                    # start in progress under the lock, and it would refuse the up.
                    stale.append(target)
                if stale:
                    self.check_before_downs(
                        target, features=features, containers=containers, units=units
                    )
            if stale and previous not in {"none", target}:
                # From here the previous stack may be stopped: a failed down, an interrupt or a
                # failed restore all leave it not restored.
                restored = "no"
            for name in stale:
                self.down(name)
            if healthy:
                # Only leftovers of the other stack were in the way; the healthy target stays.
                self.log_switch(previous, target, "done", "none", "n/a")
                return dict(stack=STACKS[target], state="done")
            try:
                result = self.up(target, voice=voice, features=features)
            except SWITCH_ERRORS as error:
                if isinstance(error, StackRefused) and stale:
                    error.changed = True
                if previous not in {"none", target}:
                    # restored is already "no", so an interrupt during the restore keeps it.
                    restored = self.restore(previous, voice=voice, features=features)
                raise
        except KeyboardInterrupt:
            self.log_switch(previous, target, "failed", "interrupted", restored)
            raise
        except SWITCH_ERRORS as error:
            self.log_switch(previous, target, "failed", failure_code(error), restored)
            raise
        self.log_switch(previous, target, "done", "none", "n/a")
        return dict(result, state="done")

    def restore(self, stack, *, voice, features):
        """Start the stack that ran before a failed switch once; return "yes" or "no"."""
        try:
            self.up(stack, voice=voice, features=features)
        except SWITCH_ERRORS as error:
            refusals = error.refusals if isinstance(error, StackRefused) else []
            for refusal in refusals:
                LOGGER.error(
                    "aevra_stack_restore_refused stack=%s %s",
                    STACKS[stack],
                    refusal.line(),
                )
            if not refusals:
                LOGGER.error(
                    "aevra_stack_restore_failed stack=%s code=%s",
                    STACKS[stack],
                    failure_code(error),
                )
            return "no"
        return "yes"

    def log_switch(self, source, target, state, code, restored):
        """Write the one switch audit line; it never carries values from stack.env or common.env."""
        log = LOGGER.error if state == "failed" else LOGGER.info
        log(
            "aevra_stack_switch from=%s to=%s state=%s code=%s restored=%s",
            source,
            target,
            state,
            code,
            restored,
        )

    def gpu_state_path(self):
        """The CORE pause record in XDG_RUNTIME_DIR (main() checked the directory under the lock)."""
        return gpu_state_file(self.environ["XDG_RUNTIME_DIR"])

    def check_gpu_state(self):
        """Refuse up and switch while a CORE pause record exists: resume or down that stack first."""
        state, record = read_gpu_state(self.gpu_state_path())
        if state == "absent":
            return
        if state == "invalid":
            refuse("gpu_state_invalid")
        refuse("core_paused", stack=STACKS[record["stack"]], state=record["state"])

    def clear_gpu_state_after_down(self, stack):
        """A stopped stack is not paused: drop its pause record (or an unreadable one) after down."""
        path = self.gpu_state_path()
        state, record = read_gpu_state(path)
        if state == "absent" or (state == "valid" and record["stack"] != stack):
            return
        clear_gpu_state(path)
        LOGGER.warning(
            "aevra_stack_gpu_state_cleared stack=%s reason=down state=%s",
            STACKS[stack],
            record["state"] if record else "invalid",
        )

    def app_gpu_mib(self, stack):
        """MiB the stack's app unit holds on the GPU (voice ASR or a short image lease), or None."""
        try:
            processes = self.host.gpu_processes()
        except (ValueError, OSError, subprocess.SubprocessError):
            return None
        units = {unit_name(stack)}
        return sum(
            used
            for _, used, cgroup in processes
            if cgroup and aevra_cgroup(cgroup, units, set())
        )

    def pause_refusals(self, stack, job, seconds):
        """Every reason not to pause CORE now; nothing is changed while they are collected."""
        refusals = []
        if not isinstance(job, str) or not PAUSE_JOB.fullmatch(job):
            refusals.append(Refusal("pause_job_invalid"))
        if type(seconds) is not int or not 1 <= seconds <= PAUSE_MAX_SECONDS:
            refusals.append(
                Refusal("pause_seconds_invalid", {"max_seconds": PAUSE_MAX_SECONDS})
            )
        common_path = self.settings.secrets_dir / "common.env"
        try:
            owner_only_file(common_path, "common_env", mode_mask=0o077)
            common = read_common_env(common_path)
        except StackRefused as error:
            refusals.extend(error.refusals)
            common = {}
        if common.get(EXCLUSIVE_KEY) != "1":
            refusals.append(Refusal("exclusive_jobs_disabled", {"key": EXCLUSIVE_KEY}))
        state, record = read_gpu_state(self.gpu_state_path())
        if state == "invalid":
            refusals.append(Refusal("gpu_state_invalid"))
        elif state == "valid":
            refusals.append(
                Refusal(
                    "core_already_paused",
                    {"stack": STACKS[record["stack"]], "state": record["state"]},
                )
            )
        if switch_pending(self.environ["XDG_RUNTIME_DIR"], time.time()):
            refusals.append(Refusal("switch_in_progress"))
        containers = self.host.containers()
        if not any(
            c.project == STACKS[stack]
            and c.name == LLAMA
            and c.state == "running"
            and c.health == "healthy"
            for c in containers
        ):
            refusals.append(Refusal("core_not_running", {"stack": STACKS[stack]}))
        for container in containers:
            if (
                container.project in set(STACKS.values()) - {STACKS[stack]}
                and container.state == "running"
            ):
                refusals.append(
                    Refusal(
                        "other_stack_present",
                        {"stack": container.project, "container": container.name},
                    )
                )
        env = self.base_env()
        unit = self.host.unit(unit_name(stack), env)
        if not unit.known:
            refusals.append(Refusal("systemd_user_unavailable"))
        elif unit.active != "active":
            refusals.append(Refusal("app_unit_not_active", {"unit": unit_name(stack)}))
        else:
            # The running app must have read the flag, or it would not fail fast while paused.
            value = self.host.unit_env_value(unit_name(stack), EXCLUSIVE_KEY, env)
            if value is None:
                refusals.append(
                    Refusal("app_environment_unreadable", {"unit": unit_name(stack)})
                )
            elif value != "1":
                refusals.append(Refusal("app_flag_not_loaded", {"key": EXCLUSIVE_KEY}))
        own = self.app_gpu_mib(stack)
        aevra = self.aevra_gpu_mib()
        try:
            used = self.host.gpu_apps()
        except (ValueError, OSError, subprocess.SubprocessError):
            used = None
        if own is None or used is None:
            refusals.append(Refusal("gpu_probe_failed"))
        else:
            if own:
                # Voice residency (ASR) or a short image lease lives in the app unit's cgroup.
                refusals.append(Refusal("app_gpu_resident", {"used_mib": own}))
            if aevra is None:
                refusals.append(Refusal("gpu_attribution_unavailable"))
            elif used - aevra > FOREIGN_GPU_MIB:
                refusals.append(
                    Refusal(
                        "foreign_gpu_over_budget",
                        {"used_mib": used - aevra, "budget_mib": FOREIGN_GPU_MIB},
                    )
                )
        return refusals

    def gpu_free_refusals(self):
        """Refusals while the GPU lacks room for CORE: free VRAM below the llama gate or foreign use over budget."""
        try:
            _, free = self.host.gpu()
            used = self.host.gpu_apps()
        except (ValueError, OSError, subprocess.SubprocessError):
            return [Refusal("gpu_probe_failed")]
        refusals = []
        if free < VRAM_BEFORE_LLAMA_MIB:
            refusals.append(
                Refusal(
                    "gpu_release_unverified",
                    {"free_mib": free, "required_mib": VRAM_BEFORE_LLAMA_MIB},
                )
            )
        if used > FOREIGN_GPU_MIB:
            refusals.append(
                Refusal(
                    "foreign_gpu_over_budget",
                    {"used_mib": used, "budget_mib": FOREIGN_GPU_MIB},
                )
            )
        return refusals

    def llama_running(self, stack):
        """Whether the stack's llama container runs (or restarts)."""
        return any(
            c.project == STACKS[stack]
            and c.name == LLAMA
            and c.state in {"running", "restarting"}
            for c in self.host.containers()
        )

    def wait_gpu_released(self, stack, seconds):
        """Poll until llama is stopped and the GPU has CORE's room free, or fail closed."""
        deadline = self.host.monotonic() + seconds
        while True:
            refusals = (
                [Refusal("llama_still_running")] if self.llama_running(stack) else []
            )
            refusals = refusals or self.gpu_free_refusals()
            if not refusals:
                return
            if self.host.monotonic() >= deadline:
                LOGGER.error(
                    "aevra_stack_gpu_release_unverified stack=%s %s",
                    STACKS[stack],
                    refusals[0].line(),
                )
                raise StackFailed("gpu_release_unverified")
            self.host.sleep(GATE_POLL_SECONDS)

    def llama_pause(self, stack, job, seconds=PAUSE_MAX_SECONDS):
        """Stop only the stack's llama container for one exclusive job and record CORE paused.

        The app unit keeps running and, reading the record, answers 503 core_paused. Refused before
        any change while the flag is off, a record exists, a switch is pending, CORE is not
        healthy, the running app lacks the flag, the app holds GPU memory (voice or an image
        lease) or a foreign tenant is over budget. After the stop the GPU must be released within
        PAUSE_RELEASE_SECONDS; otherwise the record says failed/gpu_release_unverified and llama
        stays down, so two models never share the card.
        """
        refusals = self.pause_refusals(stack, job, seconds)
        if refusals:
            raise StackRefused(refusals)
        path = self.gpu_state_path()
        now = time.time()
        record = dict(
            version=1,
            stack=stack,
            state="pausing",
            job=job,
            code=None,
            started_at=iso_utc(now),
            expected_end=iso_utc(now + seconds),
            paused_at=None,
        )
        write_gpu_state(path, record)
        started = self.host.monotonic()
        try:
            stopped = self.compose(
                stack, "stop", "--timeout", str(LLAMA_STOP_SECONDS), LLAMA
            )
            if stopped != 0:
                raise StackFailed("llama_stop_failed")
            self.wait_gpu_released(stack, PAUSE_RELEASE_SECONDS)
        except BaseException as error:
            # The record must say failed even when a second signal arrives meanwhile.
            with signals_deferred():
                code = stop_code(error)
                with contextlib.suppress(StackFailed):
                    write_gpu_state(path, dict(record, state="failed", code=code))
                LOGGER.error(
                    "aevra_stack_llama_pause_failed stack=%s job=%s code=%s"
                    " effect=llama_down_until_resume",
                    STACKS[stack],
                    job,
                    code,
                )
            raise
        record.update(state="paused", paused_at=iso_utc(time.time()))
        write_gpu_state(path, record)
        LOGGER.info(
            "aevra_stack_llama_paused stack=%s job=%s seconds=%.1f expected_end=%s",
            STACKS[stack],
            job,
            self.host.monotonic() - started,
            record["expected_end"],
        )
        return dict(stack=STACKS[stack], state="paused", job=job)

    def resume_refusals(self, stack, worker):
        """Every reason llama may not start yet: the job's worker, a native CORE, port, image, GPU, RAM."""
        refusals = []
        if worker is not None and pid_alive(*worker):
            refusals.append(Refusal("worker_running", {"pid": worker[0]}))
        if self.host.native_llama():
            refusals.append(Refusal("native_core_running"))
        if not self.host.port_free(LLAMA_PORT):
            refusals.append(Refusal("port_busy", {"port": LLAMA_PORT}))
        for image in IMAGES:
            if not self.host.image_present(image):
                refusals.append(Refusal("image_missing", {"image": image}))
        refusals.extend(self.gpu_free_refusals())
        try:
            available = self.host.mem_available_kib()
        except (ValueError, OSError):
            refusals.append(Refusal("memory_probe_failed"))
        else:
            if available < MEM_AVAILABLE_KIB:
                refusals.append(
                    Refusal(
                        "memory_insufficient",
                        {
                            "available_mib": available // 1024,
                            "required_mib": MEM_AVAILABLE_KIB // 1024,
                        },
                    )
                )
        return refusals

    def llama_healthy(self, stack):
        """Whether the stack's llama container runs and its healthcheck passed."""
        return any(
            c.project == STACKS[stack]
            and c.name == LLAMA
            and c.state == "running"
            and c.health == "healthy"
            for c in self.host.containers()
        )

    def voice_headroom(self, stack):
        """Re-check the voice gate after llama loaded; a warning only, the app decides at Prepare."""
        _, reason = self.voice_decision(stack)
        if reason:
            LOGGER.warning(
                "aevra_stack_voice_headroom stack=%s state=low reason=%s"
                " effect=dictation_waits_for_free_vram",
                STACKS[stack],
                reason,
            )
        return reason or "ok"

    def llama_resume(
        self, stack, job=None, worker_pid=None, seconds=RESUME_GATE_SECONDS
    ):
        """Start the paused llama again once the job's GPU and RAM are released, then clear the record.

        Waits up to ``seconds`` for the worker (when named) to exit, free VRAM of at least
        VRAM_BEFORE_LLAMA_MIB, foreign GPU use within FOREIGN_GPU_MIB and MemAvailable of at least
        14 GiB. A gate still failing at the deadline refuses with the record kept (its code set).
        The existing container starts with `up --no-recreate`, so the B4 flags are the ones it
        was created with; a start or health failure stops llama again and records failed.
        """
        if job is not None and (
            not isinstance(job, str) or not PAUSE_JOB.fullmatch(job)
        ):
            refuse("pause_job_invalid")
        if type(seconds) is not int or not 1 <= seconds <= RESUME_MAX_SECONDS:
            refuse("resume_seconds_invalid", max_seconds=RESUME_MAX_SECONDS)
        if worker_pid is not None and (
            type(worker_pid) is not int or not 0 < worker_pid <= PID_MAX_LIMIT
        ):
            refuse("worker_pid_invalid")
        path = self.gpu_state_path()
        state, record = read_gpu_state(path)
        if state == "absent" and job is None:
            refuse("core_not_paused", stack=STACKS[stack])
        if state == "invalid":
            refuse("gpu_state_invalid")
        if state == "absent" or (job is not None and record.get("job") != job):
            # A resume named for one job (the broker's or its dead-man timer) never touches
            # another job's pause, nor a CORE that is no longer paused: a no-op, exit 0.
            reason = "core_not_paused" if state == "absent" else "pause_job_mismatch"
            LOGGER.warning(
                "aevra_stack_llama_resume_skipped stack=%s job=%s reason=%s",
                STACKS[stack],
                job,
                reason,
            )
            return dict(stack=STACKS[stack], state="skipped", job=job)
        if record["stack"] != stack:
            refuse("gpu_state_stack_mismatch", stack=STACKS[record["stack"]])
        if self.llama_healthy(stack):
            # A stale record (the pause or resume died after llama was up again, or someone
            # started it by hand): CORE serves, so the record only blocks chat. Drop it.
            clear_gpu_state(path)
            LOGGER.warning(
                "aevra_stack_gpu_state_stale_cleared stack=%s state=%s job=%s",
                STACKS[stack],
                record["state"],
                record.get("job"),
            )
            return dict(
                stack=STACKS[stack], state="already_running", job=record.get("job")
            )
        if self.llama_running(stack):
            refuse("llama_already_running", stack=STACKS[stack])
        for container in self.host.containers():
            if (
                container.project in set(STACKS.values()) - {STACKS[stack]}
                and container.state == "running"
            ):
                refuse(
                    "other_stack_present",
                    stack=container.project,
                    container=container.name,
                )
        # The start time pins the worker, so a reused pid never reads as the job's worker.
        worker = (
            None if worker_pid is None else (worker_pid, proc_start_ticks(worker_pid))
        )
        deadline = self.host.monotonic() + seconds
        while True:
            refusals = self.resume_refusals(stack, worker)
            if not refusals:
                break
            if self.host.monotonic() >= deadline:
                with signals_deferred(), contextlib.suppress(StackFailed):
                    write_gpu_state(path, dict(record, code=refusals[0].code))
                raise StackRefused(refusals)
            self.host.sleep(GATE_POLL_SECONDS)
        record.update(state="resuming", code=None, resumed_at=iso_utc(time.time()))
        write_gpu_state(path, record)
        started = self.host.monotonic()
        wait = ["up", "--detach", "--wait", "--wait-timeout", str(WAIT_SECONDS)]
        wait += ["--no-recreate", "--no-deps", "--pull", "never", "--no-build"]
        try:
            if self.compose(stack, *wait, LLAMA) != 0:
                raise StackFailed("llama_start_failed")
            if not self.llama_healthy(stack):
                raise StackFailed("llama_unhealthy")
        except BaseException as error:
            with signals_deferred():
                code = stop_code(error)
                LOGGER.error(
                    "aevra_stack_llama_resume_failed stack=%s job=%s code=%s"
                    " effect=llama_stopped",
                    STACKS[stack],
                    record.get("job"),
                    code,
                )
                try:
                    self.compose(
                        stack, "stop", "--timeout", str(LLAMA_STOP_SECONDS), LLAMA
                    )
                except (OSError, subprocess.SubprocessError):
                    LOGGER.error(
                        "aevra_stack_llama_stop_failed stack=%s", STACKS[stack]
                    )
                with contextlib.suppress(StackFailed):
                    write_gpu_state(path, dict(record, state="failed", code=code))
            raise
        headroom = self.voice_headroom(stack)
        clear_gpu_state(path)
        LOGGER.info(
            "aevra_stack_llama_resumed stack=%s job=%s seconds=%.1f voice_headroom=%s",
            STACKS[stack],
            record.get("job"),
            self.host.monotonic() - started,
            headroom,
        )
        return dict(stack=STACKS[stack], state="resumed", job=record.get("job"))

    def config(self, stack):
        """Validate the merged compose file quietly; the resolved output would include secrets."""
        if self.compose(stack, "config", "--quiet") != 0:
            raise StackFailed("compose_config_invalid")
        LOGGER.info("aevra_stack_config stack=%s valid=1", STACKS[stack])


def snapshot(host):
    """Collect which stack runs, its containers and app unit, and the host headroom.

    A stack is active when one of its containers runs or its app unit is alive; more than one
    active stack is a conflict. Probes that fail read as None instead of failing the snapshot;
    without docker, "docker" is "unavailable", each stack's containers are None and the active
    stack is read from the app units alone.
    """
    try:
        containers = host.containers()
    except (StackFailed, OSError, subprocess.SubprocessError):
        containers = None
    stacks, alive = {}, []
    for name, project in STACKS.items():
        rows = (
            None
            if containers is None
            else [c for c in containers if c.project == project]
        )
        state = host.unit(unit_name(name)).active
        stacks[name] = dict(
            containers=None
            if rows is None
            else [dict(name=c.name, state=c.state, health=c.health) for c in rows],
            app_unit=state,
        )
        if state in UNIT_ALIVE or any(c.state == "running" for c in rows or ()):
            alive.append(name)
    gpu_total = gpu_free = memory = None
    try:
        gpu_total, gpu_free = host.gpu()
    except (ValueError, OSError, subprocess.SubprocessError):
        pass
    try:
        memory = host.mem_available_kib() // 1024
    except (ValueError, OSError):
        pass
    probe = {
        f"port_{port}": "free" if host.port_free(port) else "busy" for port in PORTS
    }
    return dict(
        active="conflict" if len(alive) > 1 else (alive[0] if alive else "none"),
        docker="unavailable" if containers is None else "ok",
        stacks=stacks,
        host=dict(
            native_core=host.native_llama(),
            **probe,
            gpu_total_mib=gpu_total,
            gpu_free_mib=gpu_free,
            mem_available_mib=memory,
        ),
    )


def status(host, *, as_json=False):
    """Report which stack runs, port holders and GPU/RAM headroom without changing anything.

    The plain form writes audit log lines; ``as_json`` prints exactly one JSON object on stdout,
    also when docker is unavailable. The plain form then logs what it could read and main() still
    exits 4, so a script reading only the exit code does not take the report as complete.
    """
    data = snapshot(host)
    if as_json:
        sys.stdout.write(json.dumps(data, sort_keys=True) + "\n")
        sys.stdout.flush()
        return data
    for name, stack in STACKS.items():
        entry = data["stacks"][name]
        if entry["containers"] is None:
            listing = "unknown"
        else:
            listing = (
                ",".join(
                    f"{c['name']}:{c['state']}:{c['health']}"
                    for c in entry["containers"]
                )
                or "none"
            )
        LOGGER.info(
            "aevra_stack_status stack=%s containers=%s app_unit=%s:%s app_port=%d",
            stack,
            listing,
            unit_name(name),
            entry["app_unit"],
            APP_PORT,
        )
    host_data = data["host"]
    if host_data["gpu_total_mib"] is None:
        gpu = "gpu=unknown"
    else:
        gpu = (
            f"gpu_total_mib={host_data['gpu_total_mib']}"
            f" gpu_free_mib={host_data['gpu_free_mib']}"
        )
    if host_data["mem_available_mib"] is None:
        memory = "mem=unknown"
    else:
        memory = f"mem_available_mib={host_data['mem_available_mib']}"
    ports = " ".join(f"port_{port}={host_data[f'port_{port}']}" for port in PORTS)
    LOGGER.info(
        "aevra_stack_host active=%s native_core=%d %s %s %s%s",
        STACKS.get(data["active"], data["active"]),
        host_data["native_core"],
        ports,
        gpu,
        memory,
        " docker=unavailable" if data["docker"] == "unavailable" else "",
    )
    if data["docker"] == "unavailable":
        raise StackFailed("docker_unavailable")
    return data


def parser():
    """Declare the guard's command surface."""
    root = argparse.ArgumentParser(prog="aevra-stack", description=__doc__)
    root.add_argument("--env-file", type=Path, help="stack.env (default: XDG config)")
    sub = root.add_subparsers(dest="command", required=True)
    up = sub.add_parser(
        "up", help="preflight, write the voice manifest and start a stack"
    )
    switch = sub.add_parser(
        "switch",
        help="stop every other stack, then start this one; restore the previous on failure",
    )
    for command in (up, switch):
        command.add_argument("stack", choices=sorted(STACKS))
        command.add_argument(
            "--no-voice", action="store_true", help="start without voice"
        )
    for name, text in (
        ("down", "stop a stack, app before llama"),
        ("preflight", "run every start refusal without starting"),
        ("config", "validate the merged compose file quietly"),
    ):
        sub.add_parser(name, help=text).add_argument("stack", choices=sorted(STACKS))
    pause = sub.add_parser(
        "llama-pause",
        help="stop only llama for an exclusive GPU job (ADR-228); the app keeps running",
    )
    pause.add_argument("stack", choices=sorted(STACKS))
    pause.add_argument("--job", required=True, help="the exclusive job's id (a label)")
    pause.add_argument(
        "--measurement-token",
        help="the token of this runner's own live measurement lock (MeasurementLock.record)",
    )
    pause.add_argument(
        "--seconds",
        type=int,
        default=PAUSE_MAX_SECONDS,
        help=f"expected pause length, 1..{PAUSE_MAX_SECONDS} s (sets Retry-After)",
    )
    resume = sub.add_parser(
        "llama-resume",
        help="start the paused llama once the job released the GPU and RAM, then clear the pause",
    )
    resume.add_argument("stack", choices=sorted(STACKS))
    resume.add_argument("--job", help="refuse unless the pause belongs to this job")
    resume.add_argument(
        "--worker-pid", type=int, help="wait until this worker process has exited"
    )
    resume.add_argument(
        "--timeout",
        type=int,
        default=RESUME_GATE_SECONDS,
        help=f"seconds to wait for the release gates, 1..{RESUME_MAX_SECONDS}",
    )
    resume.add_argument(
        "--lock-wait",
        type=int,
        default=0,
        help=f"seconds to wait for another guard command's flock, 0..{LOCK_WAIT_MAX_SECONDS}",
    )
    for command in (up, switch, sub.choices["down"], pause):
        command.add_argument(
            "--override-measurement-lock",
            action="store_true",
            help="owner only: go on although a live benchmark measurement holds the lock",
        )
    for command in (up, switch, sub.choices["preflight"]):
        command.add_argument(
            "--features",
            action="store_true",
            help="also check the prerequisites of the features common.env enables",
        )
    sub.add_parser(
        "status", help="show which stack runs and the host headroom"
    ).add_argument(
        "--json", action="store_true", help="print one JSON object on stdout"
    )
    return root


def interrupt(signum, frame):
    """Turn SIGTERM or SIGHUP into the same cancellation path as Ctrl-C."""
    raise KeyboardInterrupt


def install_signal_handlers():
    """Route SIGTERM and SIGHUP (closed terminal or session) through the interrupt path."""
    for signum in INTERRUPT_SIGNALS:
        signal.signal(signum, interrupt)


def main(argv=None, *, host=None, environ=None, project=PROJECT):
    """Run one guard command and return its exit code."""
    environ = os.environ if environ is None else environ
    try:
        args = parser().parse_args(argv)
    except SystemExit as error:
        return EXIT_OK if error.code == 0 else EXIT_USAGE
    host = Host() if host is None else host
    try:
        if args.command == "status":
            status(host, as_json=args.json)
            return EXIT_OK
        settings = load_settings(args.env_file or default_env_file(environ), project)
        guard = Guard(settings, host, project, environ)
        if args.command == "preflight":
            refusals = guard.preflight(args.stack, features=args.features)
            if refusals:
                raise StackRefused(refusals)
            LOGGER.info("aevra_stack_preflight stack=%s ready=1", STACKS[args.stack])
            return EXIT_OK
        if args.command == "config":
            guard.config(args.stack)
            return EXIT_OK
        wait = getattr(args, "lock_wait", 0)
        if type(wait) is not int or not 0 <= wait <= LOCK_WAIT_MAX_SECONDS:
            refuse("lock_wait_invalid", max_seconds=LOCK_WAIT_MAX_SECONDS)
        with stack_lock(environ.get("XDG_RUNTIME_DIR"), wait):
            # Checked under the flock a runner also takes to create its lock, so no race is left.
            if args.command == "llama-pause" and args.measurement_token is not None:
                if not MEASUREMENT_TOKEN.fullmatch(args.measurement_token):
                    refuse("measurement_token_invalid")
            guard.check_measurement_locks(
                args.command,
                # ADR-228: llama-resume only gives back CORE, so a lock never stops it; a
                # llama-pause may go on under its own runner's live lock, named by its token.
                override=getattr(args, "override_measurement_lock", False),
                token=getattr(args, "measurement_token", None),
                resume=args.command == "llama-resume",
            )
            if args.command in ("up", "switch", "down") and gpu_job_active(
                environ["XDG_RUNTIME_DIR"]
            ):
                # An exclusive GPU job's worker may hold the card: down would drop the pause
                # record and let up start llama beside it. Cancel the job or stop
                # aevra-gpu.service (its handler resumes CORE) first.
                refuse("gpu_job_active")
            if args.command in ("up", "switch"):
                # A paused CORE (ADR-228) is resumed or downed first, never switched away.
                guard.check_gpu_state()
            if args.command == "up":
                guard.up(args.stack, voice=not args.no_voice, features=args.features)
            elif args.command == "switch":
                guard.switch(
                    args.stack, voice=not args.no_voice, features=args.features
                )
            elif args.command == "llama-pause":
                guard.llama_pause(args.stack, args.job, args.seconds)
            elif args.command == "llama-resume":
                guard.llama_resume(args.stack, args.job, args.worker_pid, args.timeout)
            else:
                guard.down(args.stack)
                guard.clear_gpu_state_after_down(args.stack)
        return EXIT_OK
    except StackRefused as error:
        for refusal in error.refusals:
            LOGGER.error(
                "aevra_stack_refused command=%s %s", args.command, refusal.line()
            )
        # A switch refused after it had stopped a stack has changed the host: exit 4, not 3.
        return EXIT_FAILED if error.changed else EXIT_REFUSED
    except StackFailed as error:
        LOGGER.error(
            "aevra_stack_failed command=%s code=%s", args.command, error.args[0]
        )
        return EXIT_FAILED
    except subprocess.TimeoutExpired:
        LOGGER.error("aevra_stack_failed command=%s code=command_timeout", args.command)
        return EXIT_FAILED
    except OSError:
        LOGGER.error(
            "aevra_stack_failed command=%s code=command_unavailable", args.command
        )
        return EXIT_FAILED
    except KeyboardInterrupt:
        LOGGER.error("aevra_stack_interrupted command=%s", args.command)
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    install_signal_handlers()
    sys.exit(main())
