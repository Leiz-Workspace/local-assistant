"""Read the ADR-210 (P5), ADR-211 (P5.1), ADR-222 and ADR-223 feature flags; each is off unless exactly 1.

Agents read these readers and never the environment themselves (ADR-210 §5.9). Each
reader accepts only "", "0" or "1"; any other value raises RuntimeError
("<name>_flag_invalid"), so ``read_all`` at startup stops a misconfigured stack the way
``agent_mode`` and ``api_docs_requested`` do. ``media_ai_label`` reads the three-mode media
label setting (off | metadata | visible, ADR-227 §7) under the same stop-at-start rule.
"""

import os

SKILLS_CLAUDE_DIR_ENV = "ASSISTANT_SKILLS_CLAUDE_DIR"
SKILL_CATALOG_ENV = "ASSISTANT_SKILL_CATALOG"
TRANSFORM_TOOLS_ENV = "ASSISTANT_AGENT_TRANSFORM_TOOLS"
AGENT_ROUTER_ENV = "ASSISTANT_AGENT_ROUTER"
DECISION_LAYER_ENV = "ASSISTANT_DECISION_LAYER"
AGENT_FILE_CODE_ENV = "ASSISTANT_AGENT_FILE_CODE"
AGENT_EDIT_PLAN_ENV = "ASSISTANT_AGENT_EDIT_PLAN"
GPU_TELEMETRY_ENV = "ASSISTANT_GPU_TELEMETRY"
DOC_TEMPLATES_ENV = "ASSISTANT_DOC_TEMPLATES"
PICTURE_LOOK_ENV = "ASSISTANT_PICTURE_LOOK"
# ADR-227 §7 (owner decision O5, 2026-12-18): the AI label of generated media is a three-mode
# setting, not an on/off flag; unset or empty is off.
MEDIA_AI_LABEL_ENV = "ASSISTANT_MEDIA_AI_LABEL"
MEDIA_AI_LABEL_MODES = ("off", "metadata", "visible")

# (reader name, variable) in the order of ADR-210 §17, then ADR-211 §17, ADR-222, ADR-223, ADR-232,
# ADR-201 §2.3.
FLAGS = (
    ("skills_claude_dir", SKILLS_CLAUDE_DIR_ENV),
    ("skill_catalog", SKILL_CATALOG_ENV),
    ("transform_tools", TRANSFORM_TOOLS_ENV),
    ("agent_router", AGENT_ROUTER_ENV),
    ("decision_layer", DECISION_LAYER_ENV),
    ("agent_file_code", AGENT_FILE_CODE_ENV),
    ("agent_edit_plan", AGENT_EDIT_PLAN_ENV),
    ("gpu_telemetry", GPU_TELEMETRY_ENV),
    ("doc_templates", DOC_TEMPLATES_ENV),
    ("picture_look", PICTURE_LOOK_ENV),
)
FLAG_VALUES = frozenset({"", "0", "1"})


def _flag(name, variable, environ=None):
    """Return True only for the exact value 1; unset, "" and 0 are off, anything else fails."""
    source = os.environ if environ is None else environ
    value = source.get(variable, "0")
    if value not in FLAG_VALUES:
        raise RuntimeError(f"{name}_flag_invalid")
    return value == "1"


def skills_claude_dir(environ=None):
    """Read ASSISTANT_SKILLS_CLAUDE_DIR: add ~/.claude/skills as the third-party claude scope."""
    return _flag("skills_claude_dir", SKILLS_CLAUDE_DIR_ENV, environ)


def skill_catalog(environ=None):
    """Read ASSISTANT_SKILL_CATALOG: the skill catalog block and skill.load enum (R7)."""
    return _flag("skill_catalog", SKILL_CATALOG_ENV, environ)


def transform_tools(environ=None):
    """Read ASSISTANT_AGENT_TRANSFORM_TOOLS: file.convert and doc.edit_docx in the loop (R10)."""
    return _flag("transform_tools", TRANSFORM_TOOLS_ENV, environ)


def agent_router(environ=None):
    """Read ASSISTANT_AGENT_ROUTER: the local step-0 capability router (R11, R12, R14)."""
    return _flag("agent_router", AGENT_ROUTER_ENV, environ)


def decision_layer(environ=None):
    """Read ASSISTANT_DECISION_LAYER: the local System One decision layer (ADR-211)."""
    return _flag("decision_layer", DECISION_LAYER_ENV, environ)


def agent_file_code(environ=None):
    """Read ASSISTANT_AGENT_FILE_CODE: code.run on the user's files in the loop (ADR-222)."""
    return _flag("agent_file_code", AGENT_FILE_CODE_ENV, environ)


def agent_edit_plan(environ=None):
    """Read ASSISTANT_AGENT_EDIT_PLAN: file.edit_plan replaces code.run on file turns (ADR-230)."""
    return _flag("agent_edit_plan", AGENT_EDIT_PLAN_ENV, environ)


def gpu_telemetry(environ=None):
    """Read ASSISTANT_GPU_TELEMETRY: the read-only NVML ``gpu`` block on /status (ADR-223)."""
    return _flag("gpu_telemetry", GPU_TELEMETRY_ENV, environ)


def doc_templates(environ=None):
    """Read ASSISTANT_DOC_TEMPLATES: Word files from the document template library (ADR-232)."""
    return _flag("doc_templates", DOC_TEMPLATES_ENV, environ)


def picture_look(environ=None):
    """Read ASSISTANT_PICTURE_LOOK: read an attached original again for a detail (ADR-201 §2.3)."""
    return _flag("picture_look", PICTURE_LOOK_ENV, environ)


def read_all(environ=None):
    """Return every P5/P5.1/ADR-222/ADR-223 flag by reader name; raises on the first invalid value (startup)."""
    return {name: _flag(name, variable, environ) for name, variable in FLAGS}


def media_ai_label(environ=None):
    """Read ASSISTANT_MEDIA_AI_LABEL: off (default, also unset or empty), metadata or visible.

    Any other value, "0" and "1" included, raises RuntimeError("media_ai_label_flag_invalid")
    so a misconfigured stack stops at start (ADR-227 §7).
    """
    source = os.environ if environ is None else environ
    value = source.get(MEDIA_AI_LABEL_ENV, "")
    if value == "":
        return "off"
    if value not in MEDIA_AI_LABEL_MODES:
        raise RuntimeError("media_ai_label_flag_invalid")
    return value
