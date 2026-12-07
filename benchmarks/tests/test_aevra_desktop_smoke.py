"""Verify native smoke orchestration and failure cleanup without a display, browser or model dependency."""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from benchmarks import aevra_desktop_smoke as smoke

AEVRA_STATIC = (
    Path(__file__).resolve().parents[2] / "apps" / "harness" / "static" / "aevra"
)
# Values of a connected Aevra shell; the keys come from what inspection_script() emits.
READY_VALUES = dict(
    title="Aevra",
    sidebar_logo="/aevra/brand/icon-192.png",
    composer=True,
    composer_visible=True,
    send=True,
    connected=True,
)
# Keys the probe adds for its own flow rather than for ui_ready().
PROBE_KEYS = {"fixture"}


def _top_level_entries(literal):
    """Split a JS object literal body at its top-level commas, skipping quoted strings and nesting."""
    entries, depth, quote, escaped, start = [], 0, None, False, 0
    for index, char in enumerate(literal):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif char in "'\"`":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 0:
            entries.append(literal[start:index])
            start = index + 1
    entries.append(literal[start:])
    return [entry for entry in entries if entry.strip()]


def emitted_keys(script=None):
    """Keys of the object literal inside JSON.stringify({...}) of the inspection script."""
    script = smoke.inspection_script() if script is None else script
    match = re.fullmatch(r"JSON\.stringify\(\{(.*)\}\)", script, re.S)
    assert match, script
    keys = []
    for entry in _top_level_entries(match.group(1)):
        key = re.match(r"\s*([A-Za-z_]\w*)\s*:", entry)
        assert key, f"unexpected inspection entry: {entry}"
        keys.append(key.group(1))
    assert len(keys) == len(set(keys)), keys
    return keys


def ready_row():
    """Build the fake ready observation from the keys the probe really emits (unknown keys get None)."""
    return {
        key: READY_VALUES.get(key) for key in emitted_keys() if key not in PROBE_KEYS
    }


READY_ROW = ready_row()
# What the upstream llama.cpp page with brand.js renders: not the /aevra-app/ shell.
UPSTREAM_ROW = dict(READY_ROW, sidebar_logo=None, composer=False, send=False)
# The session-required screen: the shell exists but the chat host is hidden and the chip says "warn".
SESSION_REQUIRED_ROW = dict(READY_ROW, composer_visible=False, connected=False)


def install_native_doubles(
    monkeypatch,
    fail=False,
    row=None,
    submit_ok=True,
    run_error=None,
    ticks=4,
    rows=None,
):
    """Supply a deterministic native event loop that checks the smoke submits once and always closes its own window."""
    state = dict(sent=False, closed=False, focused=True, timer=None, scripts=[])
    # rows lists one observation per inspection (the last one repeats); row is a constant observation.
    rows = list(rows or [ready_row() if row is None else row])

    class View:
        """Return controlled DOM observations through the same asynchronous callback interface as WebKit."""

        def evaluate_javascript(
            self, script, length, world, uri, cancel, callback, data
        ):
            """Distinguish the one synthetic submit from recurring read-only UI inspections."""
            state["scripts"].append(script)
            submit = script.startswith("(() =>")
            if submit:
                assert not state["sent"]
                state["sent"] = True
            callback(self, submit, data)

        def evaluate_javascript_finish(self, result):
            """Return a WebKit-shaped scalar or fail the controlled DOM observation explicitly."""
            if fail:
                raise ValueError("fixture_failure")
            current = rows[0] if result or len(rows) == 1 else rows.pop(0)
            observed = dict(current, fixture=state["sent"])
            return SimpleNamespace(
                to_string=lambda: json.dumps(observed),
                to_boolean=lambda: submit_ok,
            )

    view = View()

    class Window:
        """Expose only the smoke-owned native window and its lifecycle state."""

        def get_title(self):
            """Identify the Aevra window without searching any external application."""
            return "Aevra"

        def get_child(self):
            """Return the controlled WebKit view."""
            return view

        def destroy(self):
            """Close the controlled window exactly as native smoke cleanup would."""
            state["closed"] = True

        def show_all(self):
            """Stand in for native presentation while allowing the no-focus wrapper to execute."""

        def set_accept_focus(self, enabled):
            """Record the nonintrusive QA presentation flag."""
            state["focused"] = enabled

        def set_focus_on_map(self, enabled):
            """Record that mapping does not steal the user's active keyboard focus."""
            assert enabled is False

        def get_window(self):
            """Return no actual display object in software-only tests."""
            return None

        def get_allocated_width(self):
            """Expose a deterministic capture width."""
            return 100

        def get_allocated_height(self):
            """Expose a deterministic capture height."""
            return 100

    window = Window()

    def timeout_add(interval, callback):
        """Schedule the finite test loop without sleeping or allocating a thread."""
        state["timer"] = callback

    def idle_add(callback):
        """Run owned-window cleanup immediately in this deterministic event loop."""
        return callback()

    def run(bootstrap):
        """Execute the actual smoke callbacks until their owned window is closed."""
        window.show_all()
        if run_error is not None:
            raise run_error
        for _ in range(ticks):
            state["timer"]()
            if state["closed"]:
                return 0
        pytest.fail("Smoke failed to close its window")

    gtk = SimpleNamespace(
        ApplicationWindow=Window,
        Window=SimpleNamespace(
            list_toplevels=lambda: [] if state["closed"] else [window]
        ),
    )
    glib = SimpleNamespace(timeout_add=timeout_add, idle_add=idle_add)
    repository = ModuleType("gi.repository")
    repository.Gdk = SimpleNamespace(pixbuf_get_from_window=lambda *args: None)
    monkeypatch.setitem(sys.modules, "gi", ModuleType("gi"))
    monkeypatch.setitem(sys.modules, "gi.repository", repository)
    monkeypatch.setattr(
        smoke.runtime,
        "dependencies",
        lambda: (None, glib, gtk, SimpleNamespace(WebView=View)),
    )
    monkeypatch.setattr(smoke.runtime, "run", run)
    return state, Window.show_all


@pytest.mark.parametrize("fail", [False, True])
def test_native_smoke_is_bounded_and_restores_window_methods(
    tmp_path, monkeypatch, fail
):
    """Preserve first success/failure metadata, submit at most once, avoid focus theft and close the owned window."""
    state, original = install_native_doubles(monkeypatch, fail)
    output = tmp_path / "native"
    result = smoke.probe({}, output)
    assert state["closed"] and not state["focused"]
    assert result["model_calls"] == 0 and result["synthetic_backend"]
    assert result["ready"] is (not fail)
    assert result["error"] == ("native_dom_inspection_failed" if fail else None)
    inspection = state["scripts"][0]
    assert smoke.SIDEBAR_LOGO_SELECTOR in inspection
    assert "#aevra-brand" not in inspection and "#aevra-sidebar-brand" not in inspection
    assert ".svg" not in inspection
    assert state["sent"] is (not fail)
    assert json.loads((output / "summary.json").read_text()) == result
    assert smoke.runtime.dependencies()[2].ApplicationWindow.show_all is original
    with pytest.raises(FileExistsError):
        smoke.probe({}, output)


def test_native_smoke_times_out_on_a_page_that_is_not_the_aevra_app(
    tmp_path, monkeypatch
):
    """The upstream page injected by brand.js must never count as ready or receive the synthetic submit."""
    state, _ = install_native_doubles(monkeypatch, row=UPSTREAM_ROW, ticks=10)
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(smoke.time, "monotonic", lambda: next(clock))
    result = smoke.probe({}, tmp_path / "native")
    assert result["ready"] is False
    assert result["error"] == "native_smoke_timeout"
    assert result["synthetic_chat_submitted"] is False
    assert not state["sent"] and state["closed"]
    assert all(row["sidebar_logo"] is None for row in result["observations"])


def test_native_smoke_reports_a_refused_submit_without_retrying(tmp_path, monkeypatch):
    """A composer that refuses the synthetic input closes the window with one explicit error and no second submit."""
    state, _ = install_native_doubles(monkeypatch, submit_ok=False)
    result = smoke.probe({}, tmp_path / "native")
    assert result["ready"] is False
    assert result["error"] == "native_synthetic_submit_failed"
    assert result["synthetic_chat_submitted"] is True
    assert state["closed"]
    assert sum(script.startswith("(() =>") for script in state["scripts"]) == 1


def test_native_smoke_restores_window_methods_when_interrupted(tmp_path, monkeypatch):
    """An interrupt inside the native loop restores the patched show_all and writes no summary."""
    _, original = install_native_doubles(monkeypatch, run_error=KeyboardInterrupt())
    output = tmp_path / "native"
    with pytest.raises(KeyboardInterrupt):
        smoke.probe({}, output)
    assert smoke.runtime.dependencies()[2].ApplicationWindow.show_all is original
    assert not (output / "summary.json").exists()


@pytest.mark.parametrize(
    "change",
    [
        dict(title="llama.cpp"),
        dict(title=None),
        dict(sidebar_logo=None),
        dict(sidebar_logo="/aevra/brand/icon.svg"),
        dict(sidebar_logo="/aevra/brand/icon-192.png?x"),
        dict(composer=False),
        dict(composer="true"),
        dict(send=False),
        dict(send=1),
        dict(composer_visible=False),
        dict(composer_visible=None),
        dict(composer_visible="true"),
        dict(connected=False),
        dict(connected=None),
        dict(connected=1),
    ],
)
def test_ui_ready_rejects_anything_but_the_aevra_app_shell(change):
    """Each readiness signal is required and must have the exact type and value the probe produces."""
    assert smoke.ui_ready(READY_ROW)
    assert not smoke.ui_ready(dict(READY_ROW, **change))


@pytest.mark.parametrize(
    "observed", [None, [], "ready", {}, UPSTREAM_ROW, SESSION_REQUIRED_ROW]
)
def test_ui_ready_rejects_malformed_observations(observed):
    """A malformed or upstream observation is not ready and does not raise."""
    assert not smoke.ui_ready(observed)


def test_inspection_keys_are_exactly_the_keys_ui_ready_reads():
    """A renamed or dropped probe key cannot hide behind a hand-written fake row."""
    keys = emitted_keys()
    assert set(keys) == set(READY_VALUES) | PROBE_KEYS
    assert set(READY_ROW) == set(READY_VALUES)
    assert None not in READY_ROW.values()
    assert smoke.ui_ready(READY_ROW)
    for key in READY_ROW:
        observed = dict(READY_ROW)
        del observed[key]
        assert not smoke.ui_ready(observed), f"ui_ready ignores {key}"


def test_emitted_keys_detects_a_renamed_probe_key():
    """The key parser reads the real literal: a rename shows up and the derived fake row is not ready."""
    script = smoke.inspection_script()
    assert "connected:" in script
    renamed = script.replace("connected:", "online:")
    keys = emitted_keys(renamed)
    assert "online" in keys and "connected" not in keys
    row = {key: READY_VALUES.get(key) for key in keys if key not in PROBE_KEYS}
    assert not smoke.ui_ready(row)
    nested = "JSON.stringify({a:f(1,\"x,y\"),b:{c:1,d:2},e:'q\\',r'})"
    assert emitted_keys(nested) == ["a", "b", "e"]


def test_native_smoke_waits_for_a_stable_connected_shell(tmp_path, monkeypatch):
    """The first ready poll may precede /status; the submit waits for READY_STREAK consecutive ready polls."""
    flicker = [READY_ROW, SESSION_REQUIRED_ROW] * 5
    state, _ = install_native_doubles(monkeypatch, rows=flicker, ticks=40)
    # A 2 s step against the 25 s deadline lets every flickering row be observed.
    clock = iter(range(0, 1000, 2))
    monkeypatch.setattr(smoke.time, "monotonic", lambda: next(clock))
    result = smoke.probe({}, tmp_path / "flicker")
    assert result["error"] == "native_smoke_timeout"
    assert not state["sent"] and state["closed"]
    assert len(state["scripts"]) >= len(flicker)

    monkeypatch.setattr(smoke.time, "monotonic", lambda: 0)
    rows = [SESSION_REQUIRED_ROW, READY_ROW, READY_ROW]
    state, _ = install_native_doubles(monkeypatch, rows=rows, ticks=6)
    result = smoke.probe({}, tmp_path / "stable")
    assert result["ready"] is True and result["error"] is None
    submit = [script.startswith("(() =>") for script in state["scripts"]]
    assert submit.index(True) == 1 + smoke.READY_STREAK
    assert smoke.READY_STREAK >= 2


def test_native_smoke_never_submits_on_the_session_required_screen(
    tmp_path, monkeypatch
):
    """A hidden composer with a "warn" chip is not ready, so the synthetic input is never typed into it."""
    state, _ = install_native_doubles(monkeypatch, row=SESSION_REQUIRED_ROW, ticks=10)
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(smoke.time, "monotonic", lambda: next(clock))
    result = smoke.probe({}, tmp_path / "native")
    assert result["error"] == "native_smoke_timeout"
    assert not state["sent"] and state["closed"]


def test_connected_and_visible_signals_match_the_aevra_app_source():
    """data-tone="ok" comes only from showConnected(), and the session screen hides the composer's chat host."""
    app = (AEVRA_STATIC / "app.js").read_text(encoding="utf-8")
    assert 'statusChip = h("span", { class: "status-chip"' in app
    assert "statusChip.dataset.tone = tone;" in app
    calls = set_status_calls(app)
    assert len(calls) >= 3, calls
    ok_calls = [args for args in calls if len(args) == 1 or args[1] != '"warn"']
    # showConnected() is the only call that can produce "ok" (one argument uses the default).
    assert len(ok_calls) == 1 and "connectionText(" in ok_calls[0][0], ok_calls
    assert all(len(args) <= 2 for args in calls), calls
    shown = re.search(r"function showConnected\(\) \{(.*?)\n\}", app, re.S).group(1)
    assert "!connection.web" in shown and "state.sessionLost" in shown
    assert "composer.node" in re.search(r"const chatHost = (.*)", app).group(1)
    required = re.search(
        r"function showSessionRequired\(message\) \{(.*?)\n\}", app, re.S
    ).group(1)
    assert "chatHost.hidden = true;" in required
    assert 'setStatus("Chưa có phiên", "warn");' in required
    # The topbar chip class is not reused by the sidebar status line.
    assert "status-chip" not in (AEVRA_STATIC / "ui" / "sidebar.js").read_text(
        encoding="utf-8"
    )


def _sources():
    """Read every Aevra static source that can create DOM elements."""
    files = sorted(AEVRA_STATIC.rglob("*.js")) + sorted(AEVRA_STATIC.rglob("*.html"))
    assert files, "Aevra static files are missing"
    return {path: path.read_text(encoding="utf-8") for path in files}


def _object_literal(text, start):
    """Return the balanced {...} literal that begins at start."""
    depth = 0
    for index in range(start, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return text[start:]


def _elements(sources):
    """List (tag, id, classes, src) for each element the Aevra UI builds with h() or writes in HTML."""
    found = []
    for path, text in sources.items():
        if path.suffix == ".js":
            for match in re.finditer(r'\bh\("([a-z0-9]+)",\s*(\{)', text):
                attrs = _object_literal(text, match.start(2))
                # Keep only the element's own attributes, not nested handler objects.
                own, count = attrs[1:-1], 1
                while count:
                    own, count = re.subn(r"\{[^{}]*\}", "", own)
                found.append(_element(match.group(1), own, r"(\w+):\s*\"([^\"]*)\""))
        else:
            for match in re.finditer(r"<([a-z0-9]+)\b([^>]*)>", text):
                found.append(
                    _element(match.group(1), match.group(2), r'([\w-]+)="([^"]*)"')
                )
    return found


def _element(tag, attrs, pattern):
    """Collect the attributes a CSS compound selector can test."""
    values = dict(re.findall(pattern, attrs))
    return dict(
        tag=tag,
        id=values.get("id"),
        classes=set(values.get("class", "").split()),
        src=values.get("src"),
    )


def _compound_exists(compound, elements):
    """True when one element matches a tag/#id/.class compound selector."""
    match = re.fullmatch(r"([a-z0-9]*)((?:[#.][\w-]+)*)", compound)
    assert match, f"unsupported selector part: {compound}"
    tag = match.group(1) or None
    ids = re.findall(r"#([\w-]+)", match.group(2))
    classes = set(re.findall(r"\.([\w-]+)", match.group(2)))
    return any(
        (tag is None or element["tag"] == tag)
        and all(element["id"] == value for value in ids)
        and classes <= element["classes"]
        for element in elements
    )


def _selector_exists(selector, elements):
    """True when every descendant part of a simple selector is built by the Aevra UI."""
    assert not re.search(r"[>+~\[\]:,*]", selector), (
        f"keep smoke selectors simple: {selector}"
    )
    return all(_compound_exists(part, elements) for part in selector.split())


def _script_selectors(script):
    """Extract every DOM lookup a generated smoke script performs."""
    lookups = re.findall(r"document\.(\w+)\(", script)
    assert set(lookups) <= {"querySelector"}, lookups
    selectors = [
        json.loads(value)
        for value in re.findall(r'querySelector\(("(?:[^"\\]|\\.)*")\)', script)
    ]
    assert len(selectors) == len(lookups)
    return selectors


def test_every_smoke_selector_is_rendered_by_the_aevra_app():
    """The fake View cannot hide a selector drift: each lookup must exist in static/aevra/**."""
    elements = _elements(_sources())
    selectors = _script_selectors(smoke.inspection_script()) + _script_selectors(
        smoke.submit_script()
    )
    assert set(selectors) == {
        smoke.SIDEBAR_LOGO_SELECTOR,
        smoke.COMPOSER_SELECTOR,
        smoke.SEND_SELECTOR,
        smoke.STATUS_SELECTOR,
    }
    missing = [value for value in selectors if not _selector_exists(value, elements)]
    assert missing == []


def test_the_selector_check_catches_the_upstream_brand_selectors():
    """The ids brand.js injects into the upstream page do not exist in the Aevra app, so the check must fail them."""
    elements = _elements(_sources())
    for selector in ("#aevra-brand img", "#aevra-sidebar-brand img", "form.missing"):
        assert not _selector_exists(selector, elements)
    with pytest.raises(AssertionError):
        _selector_exists("form > textarea", elements)


def test_app_title_and_sidebar_logo_match_the_aevra_static_files():
    """The title and the sidebar logo src the smoke expects are the ones /aevra-app/ ships."""
    sources = _sources()
    index = sources[AEVRA_STATIC / "index.html"]
    title = re.search(r"<title>([^<]*)</title>", index).group(1)
    assert smoke.APP_TITLE in title
    sidebar = _elements(
        {
            AEVRA_STATIC / "ui" / "sidebar.js": sources[
                AEVRA_STATIC / "ui" / "sidebar.js"
            ]
        }
    )
    assert any(
        element["tag"] == "img" and element["src"] == smoke.BRAND_ICON
        for element in sidebar
    )
    assert any(
        element["tag"] == "button" and "brand" in element["classes"]
        for element in sidebar
    )
    assert any(
        element["tag"] == "aside" and element["id"] == "sidebar" for element in sidebar
    )


def set_status_calls(source):
    """Every setStatus(...) call (not the definition) split into its top-level arguments."""
    calls = []
    for match in re.finditer(r"(?<![\w.])setStatus\(", source):
        if source[max(0, match.start() - 9) : match.start()] == "function ":
            continue
        depth, index, quote, args, current = 1, match.end(), None, [], ""
        while depth:
            char = source[index]
            index += 1
            if quote:
                current += char
                if char == "\\":
                    current += source[index]
                    index += 1
                elif char == quote:
                    quote = None
                continue
            if char in "\"'`":
                quote = char
            elif char in "([{":
                depth += 1
            elif char in ")]}":
                depth -= 1
                if not depth:
                    break
            elif char == "," and depth == 1:
                args.append(current.strip())
                current = ""
                continue
            current += char
        args.append(current.strip())
        calls.append(args)
    return calls


def test_set_status_call_scan_sees_calls_anywhere_on_a_line():
    source = 'function setStatus(text, tone = "ok") {}\nx(() => setStatus(a(1, 2), "warn"), 3);\nsetStatus("b");'
    assert set_status_calls(source) == [["a(1, 2)", '"warn"'], ['"b"']]


def run_probe_in_node(document):
    """Evaluate inspection_script() under node against a minimal fake DOM description."""
    harness = r"""
const spec = JSON.parse(process.argv[1]);
function element(name) {
  const item = spec.elements[name];
  if (!item) return null;
  return {
    getAttribute: (key) => (item.attrs || {})[key] ?? null,
    closest: (selector) => (selector === "[hidden]" && item.hidden ? {} : null),
    dataset: item.dataset || {},
  };
}
globalThis.document = {
  title: spec.title,
  body: { innerText: spec.text || "" },
  querySelector: (selector) => element(selector),
};
process.stdout.write(eval(process.argv[2]));
"""
    result = subprocess.run(
        ["node", "-e", harness, json.dumps(document), smoke.inspection_script()],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return json.loads(result.stdout)


def fake_document(*, hidden=False, tone="ok"):
    return dict(
        title="Aevra",
        elements={
            smoke.SIDEBAR_LOGO_SELECTOR: dict(attrs={"src": smoke.BRAND_ICON}),
            smoke.COMPOSER_SELECTOR: dict(hidden=hidden),
            smoke.SEND_SELECTOR: dict(),
            smoke.STATUS_SELECTOR: dict(dataset={"tone": tone}),
        },
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_probe_expressions_compute_readiness_in_a_dom():
    """The real probe JS, not a hand-written row: visible + ok is ready, hidden or warn is not."""
    assert smoke.ui_ready(run_probe_in_node(fake_document()))
    assert not smoke.ui_ready(run_probe_in_node(fake_document(hidden=True)))
    assert not smoke.ui_ready(run_probe_in_node(fake_document(tone="warn")))
    session = run_probe_in_node(fake_document(hidden=True, tone="warn"))
    assert session["composer_visible"] is False and session["connected"] is False
    empty = run_probe_in_node(dict(title="Aevra", elements={}))
    assert not smoke.ui_ready(empty)
