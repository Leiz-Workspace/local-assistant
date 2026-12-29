"""The one table of switches: every ASSISTANT_* name is in it, and old lines are judged by it."""

import ast
import logging
import re
import warnings
from datetime import date, timedelta
from pathlib import Path

import pytest

from apps.api.storage import lifecycle
from src.application.services import switches

ROOT = Path(__file__).resolve().parents[1]
TABLE = ROOT / "src/application/services/switches.py"
SUFFIXES = {".py", ".js", ".mjs", ".html", ".sh", ".yaml", ".yml", ".example", ""}
NAME = re.compile(r"(?<![A-Z0-9_])ASSISTANT_[A-Z0-9_]+")
# Python constants that only look like a variable name: limits of the answer texts kept in memory.
NOT_VARIABLES = {"ASSISTANT_CLIP", "ASSISTANT_HEAD", "ASSISTANT_TAIL"}
# A removed name that code still has to know, with the only file that may.
STILL_NAMED = {
    "ASSISTANT_RAG_VAULT_SECRET_PATH": "src/infrastructure/rag_deployment.py",
}
# Adding a permanent switch is a decision: it needs a line here, seen in the review.
PERMANENT = {
    "ASSISTANT_API_KEYS",
    "ASSISTANT_API_KEYS_DOCS",
    "ASSISTANT_CODE_RUN",
    "ASSISTANT_CONNECTOR_DESTRUCTIVE_ENABLED",
    "ASSISTANT_CONNECTOR_GOOGLE_ENABLED",
    "ASSISTANT_IMAGE_GENERATION_ENABLED",
    "ASSISTANT_IMAGE_MODEL",
    "ASSISTANT_MUSIC_GENERATION_ENABLED",
    "ASSISTANT_TAILNET_ACCESS",
    "ASSISTANT_VIDEO_GENERATION_ENABLED",
    "ASSISTANT_VOICE_ENABLED",
    "ASSISTANT_WEB_AUTO_SESSION",
    "ASSISTANT_WORKSPACE_CODING",
}
GRACE = timedelta(days=30)


def named_in_the_app():
    """Map every ASSISTANT_* name in the app's own files to the files that name it."""
    paths = [ROOT / "docker-compose.web.yaml"]
    for folder in ("src", "apps", "scripts", "stacks"):
        paths += [p for p in (ROOT / folder).rglob("*") if p.is_file()]
    found = {}
    for path in paths:
        relative = path.relative_to(ROOT)
        if path.suffix not in SUFFIXES or "__pycache__" in relative.parts:
            continue
        if path == TABLE or "node_modules" in relative.parts:
            continue
        for name in NAME.findall(path.read_text(encoding="utf-8", errors="ignore")):
            # A trailing underscore is a prefix such as ASSISTANT_VOICE_*, not a variable.
            if name not in NOT_VARIABLES and not name.endswith("_"):
                found.setdefault(name, set()).add(relative.as_posix())
    return found


def overdue(until, today):
    """How a temporary switch stands on a day: None, "warn" after its end date, then "fail"."""
    end = date.fromisoformat(until)
    if today <= end:
        return None
    return "warn" if today <= end + GRACE else "fail"


def test_every_name_the_app_uses_is_in_the_table():
    found = named_in_the_app()
    assert len(found) > 40, "the scan no longer sees the app"
    known = set(switches.SWITCHES) | switches.SETTINGS | set(STILL_NAMED)
    unknown = {name: sorted(found[name]) for name in found if name not in known}
    assert not unknown, f"add to {TABLE.name} or delete: {unknown}"
    for name, path in STILL_NAMED.items():
        assert name in switches.REMOVED and found[name] == {path}


def test_the_table_lists_nothing_the_app_does_not_use():
    found = named_in_the_app()
    assert not (set(switches.SWITCHES) | switches.SETTINGS) - set(found)


def test_the_tables_do_not_overlap():
    groups = [set(switches.SWITCHES), set(switches.SETTINGS), set(switches.REMOVED)]
    assert len(set.union(*groups)) == sum(map(len, groups))
    # An on/off name among the settings would escape the reason, the list and the end date.
    assert not [name for name in switches.SETTINGS if name.endswith("_ENABLED")]


def test_a_permanent_switch_is_added_on_purpose():
    permanent = {n for n, s in switches.SWITCHES.items() if s.until is None}
    assert permanent == PERMANENT
    assert all(s.reason.strip() for s in switches.SWITCHES.values())


def test_a_temporary_switch_ends():
    """After its end date a trial warns for 30 days, then fails: keep the feature or delete it."""
    today = date.today()
    temporary = {n: s.until for n, s in switches.SWITCHES.items() if s.until}
    assert set(temporary) == set(switches.SWITCHES) - PERMANENT
    states = {name: overdue(until, today) for name, until in temporary.items()}
    for name in [n for n, state in states.items() if state == "warn"]:
        warnings.warn(f"{name} ended on {temporary[name]}: decide it", stacklevel=1)
    assert not [name for name, state in states.items() if state == "fail"]


@pytest.mark.parametrize(
    ("today", "expected"),
    [
        ("2027-01-15", None),
        ("2027-01-16", "warn"),
        ("2027-02-14", "warn"),
        ("2027-02-15", "fail"),
    ],
)
def test_the_end_date_rule(today, expected):
    assert overdue("2027-01-15", date.fromisoformat(today)) == expected


def test_the_table_is_a_leaf_module():
    """The stack checker loads it by path under python -I: standard library only."""
    imported = set()
    for node in ast.walk(ast.parse(TABLE.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module)
    assert imported == {"os", "dataclasses"}


ON_OFF = [n for n, s in switches.SWITCHES.items() if s.rule != switches.CHOICE]


@pytest.mark.parametrize("name", ON_OFF)
def test_only_a_plain_1_turns_a_switch_on(name, monkeypatch):
    assert switches.enabled(name, {name: "1"}) is True
    assert switches.enabled(name, {}) is False
    assert switches.enabled(name, {name: "0"}) is False
    refusal = switches.SWITCHES[name].refusal
    for value in ("", "true", "yes", "on", " 1", "1 ", "01", "1 # on"):
        if refusal is None or switches.usable(name, value):
            assert switches.enabled(name, {name: value}) is False
        else:
            with pytest.raises(RuntimeError, match=f"^{refusal}$"):
                switches.enabled(name, {name: value})
    monkeypatch.setenv(name, "1")
    assert switches.enabled(name) is True


def test_who_may_leave_a_switch_empty():
    strict = {n for n in ON_OFF if not switches.usable(n, "")}
    assert strict == {switches.VOICE, switches.GOOGLE, switches.GOOGLE_DESTRUCTIVE}
    for name in ON_OFF:
        rule = switches.SWITCHES[name].rule
        assert (switches.SWITCHES[name].refusal is None) == (rule == switches.ONE)


def test_the_picture_model_choice():
    name = switches.IMAGE_MODEL
    assert switches.choice(name, {}) == "flux2-klein-4b"
    assert switches.choice(name, {name: ""}) == "flux2-klein-4b"
    assert switches.choice(name, {name: "flux3-klein"}) == "flux3-klein"
    assert switches.choice(name, {name: "sd15"}) is None


def test_the_readers_take_their_names_from_the_table():
    from apps.harness import api_keys, media_flags, tailnet
    from src.infrastructure import gpu_pause_state

    assert gpu_pause_state.SWITCHES == (switches.VIDEO, switches.MUSIC)
    assert media_flags.VIDEO_ENV == switches.VIDEO
    assert api_keys.ACCESS_ENV == switches.API_KEYS
    assert api_keys.DOCS_ENV == switches.API_KEYS_DOCS
    assert tailnet.ACCESS_ENV == switches.TAILNET


ALWAYS_ON = [n for n, row in switches.REMOVED.items() if row == switches.ALWAYS]
DELETED = [n for n, row in switches.REMOVED.items() if row == switches.DELETED]


@pytest.mark.parametrize("name", ALWAYS_ON)
def test_an_old_line_of_an_always_on_feature(name):
    assert switches.removed_lines({name: "1"}) == ([name], [])
    for value in ("0", "", "off", "true"):
        assert switches.removed_lines({name: value}) == ([], [name])


@pytest.mark.parametrize("name", DELETED)
def test_an_old_line_of_a_deleted_feature(name):
    for value in ("0", "", "off"):
        assert switches.removed_lines({name: value}) == ([name], [])
    for value in ("1", "on", "shadow"):
        assert switches.removed_lines({name: value}) == ([], [name])


@pytest.mark.parametrize(
    ("line", "others", "fine"),
    [
        # A setting turns the feature on: the old line must agree with it.
        ("ASSISTANT_FILES_ENABLED=1", {"DATABASE_URL": "x"}, True),
        ("ASSISTANT_FILES_ENABLED=1", {}, False),
        ("ASSISTANT_FILES_ENABLED=0", {"DATABASE_URL": "x"}, False),
        ("ASSISTANT_FILES_ENABLED=0", {"DATABASE_URL": ""}, True),
        ("ASSISTANT_RETRIEVAL_ENABLED=1", {"DATABASE_URL": "x"}, False),
        ("ASSISTANT_WORKSPACE_ENABLED=0", {switches.WORKSPACE_CONFIG: "/w"}, False),
        # A part of a kept switch: its 1 was already nothing without the parent.
        ("ASSISTANT_IMAGE_EDIT=1", {}, True),
        ("ASSISTANT_IMAGE_EDIT=0", {}, True),
        ("ASSISTANT_IMAGE_EDIT=0", {switches.IMAGE: "1"}, False),
        ("ASSISTANT_TALKING_FILM_ENABLED=0", {switches.VIDEO: "1"}, False),
        ("ASSISTANT_GPU_EXCLUSIVE_JOBS=0", {switches.MUSIC: "1"}, False),
        ("ASSISTANT_GPU_EXCLUSIVE_JOBS=1", {switches.MUSIC: "1"}, True),
        # /docs follows the API key docs, so asking for it alone is not what happens.
        ("ASSISTANT_API_DOCS=1", {switches.API_KEYS_DOCS: "1"}, True),
        ("ASSISTANT_API_DOCS=1", {}, False),
        ("ASSISTANT_API_DOCS=0", {switches.API_KEYS_DOCS: "1"}, False),
        # The write half of coding stays off without its folders.
        (
            "ASSISTANT_PATCH_ENABLED=1",
            {switches.WORKSPACE_CONFIG: "/w", switches.WORKSPACE_CODING: "1"},
            False,
        ),
        ("ASSISTANT_PATCH_ENABLED=0", {}, True),
        # A setting of a deleted feature is harmless.
        ("ASSISTANT_RAG_RERANK_MODEL=anything", {}, True),
    ],
)
def test_an_old_line_is_judged_by_what_the_app_does(line, others, fine):
    name, value = line.split("=")
    expected = ([name], []) if fine else ([], [name])
    assert switches.removed_lines({name: value, **others}) == expected


def test_the_app_names_old_lines_once_and_never_their_values(caplog):
    environ = {"ASSISTANT_RAG_HYBRID": "0", "ASSISTANT_AGENT_LOOP": "auto"}
    lifecycle.check_removed_switches(environ)
    assert [r.getMessage() for r in caplog.records] == [
        "switches_without_effect keys=ASSISTANT_AGENT_LOOP,ASSISTANT_RAG_HYBRID"
    ]
    caplog.clear()
    lifecycle.check_removed_switches({"ASSISTANT_CODE_RUN": "1"})
    assert not caplog.records


@pytest.mark.asyncio
async def test_the_app_does_not_start_on_an_unsafe_old_line(monkeypatch, caplog):
    """Started without aevra-stack, the app itself stops before it opens anything."""
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("ASSISTANT_MEDIA_SAFETY", "SEEN-NOWHERE")
    opened = []
    monkeypatch.setattr(
        lifecycle, "initialize_memory_service", lambda *a: opened.append(a)
    )
    with pytest.raises(RuntimeError, match="^removed_switch_unsafe$"):
        async with lifecycle.conversation_lifespan(object()):
            raise AssertionError("the app started")
    assert "removed_switch_unsafe keys=ASSISTANT_MEDIA_SAFETY" in caplog.text
    assert "SEEN-NOWHERE" not in caplog.text and not opened
