"""ADR-210 §5.9: the P5 flag readers are off by default and refuse unknown values."""

import pytest

from apps.harness import assistant_flags
from apps.harness.assistant_flags import (
    AGENT_EDIT_PLAN_ENV,
    AGENT_FILE_CODE_ENV,
    AGENT_ROUTER_ENV,
    DECISION_LAYER_ENV,
    DOC_TEMPLATES_ENV,
    FLAGS,
    GPU_TELEMETRY_ENV,
    PICTURE_LOOK_ENV,
    SKILL_CATALOG_ENV,
    SKILLS_CLAUDE_DIR_ENV,
    TRANSFORM_TOOLS_ENV,
    read_all,
)

READERS = [(name, variable, getattr(assistant_flags, name)) for name, variable in FLAGS]


def test_flag_names_follow_the_adr_table():
    assert FLAGS == (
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
    assert [variable for _, variable in FLAGS] == [
        "ASSISTANT_SKILLS_CLAUDE_DIR",
        "ASSISTANT_SKILL_CATALOG",
        "ASSISTANT_AGENT_TRANSFORM_TOOLS",
        "ASSISTANT_AGENT_ROUTER",
        "ASSISTANT_DECISION_LAYER",
        "ASSISTANT_AGENT_FILE_CODE",
        "ASSISTANT_AGENT_EDIT_PLAN",
        "ASSISTANT_GPU_TELEMETRY",
        "ASSISTANT_DOC_TEMPLATES",
        "ASSISTANT_PICTURE_LOOK",
    ]


@pytest.mark.parametrize("name, variable, reader", READERS)
def test_unset_empty_and_zero_are_off(name, variable, reader):
    assert reader({}) is False
    assert reader({variable: ""}) is False
    assert reader({variable: "0"}) is False


@pytest.mark.parametrize("name, variable, reader", READERS)
def test_only_exact_one_is_on(name, variable, reader):
    assert reader({variable: "1"}) is True


@pytest.mark.parametrize("name, variable, reader", READERS)
@pytest.mark.parametrize("value", ["true", "on", "yes", " 1", "1 ", "2", "01", "off"])
def test_other_values_stop_startup(name, variable, reader, value):
    with pytest.raises(RuntimeError, match=f"^{name}_flag_invalid$"):
        reader({variable: value})


@pytest.mark.parametrize("name, variable, reader", READERS)
def test_readers_use_the_process_environment_by_default(
    monkeypatch, name, variable, reader
):
    for _, other in FLAGS:
        monkeypatch.delenv(other, raising=False)
    assert reader() is False
    monkeypatch.setenv(variable, "1")
    assert reader() is True
    monkeypatch.setenv(variable, "bad")
    with pytest.raises(RuntimeError, match=f"^{name}_flag_invalid$"):
        reader()


def test_read_all_defaults_off_and_reports_each_flag():
    assert read_all({}) == {
        "skills_claude_dir": False,
        "skill_catalog": False,
        "transform_tools": False,
        "agent_router": False,
        "decision_layer": False,
        "agent_file_code": False,
        "agent_edit_plan": False,
        "gpu_telemetry": False,
        "doc_templates": False,
        "picture_look": False,
    }
    assert read_all({SKILL_CATALOG_ENV: "1", AGENT_ROUTER_ENV: "0"}) == {
        "skills_claude_dir": False,
        "skill_catalog": True,
        "transform_tools": False,
        "agent_router": False,
        "decision_layer": False,
        "agent_file_code": False,
        "agent_edit_plan": False,
        "gpu_telemetry": False,
        "doc_templates": False,
        "picture_look": False,
    }
    assert read_all({DECISION_LAYER_ENV: "1"})["decision_layer"] is True
    with pytest.raises(RuntimeError, match="^decision_layer_flag_invalid$"):
        read_all({DECISION_LAYER_ENV: "true"})
    with pytest.raises(RuntimeError, match="^transform_tools_flag_invalid$"):
        read_all({TRANSFORM_TOOLS_ENV: "yes"})


@pytest.mark.parametrize("name, variable", FLAGS)
def test_the_app_stops_at_start_on_an_invalid_flag(
    monkeypatch, tmp_path, name, variable
):
    """ADR-210 §15: compose's lifespan runs read_all() after verify_deployment()."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.harness.main import compose
    from tests.test_product_harness import FixtureInference, fixture_assets

    for _, other in FLAGS:
        monkeypatch.delenv(other, raising=False)
    monkeypatch.setenv(variable, "on")
    assets = fixture_assets(tmp_path)
    app = compose(FastAPI(), inference=FixtureInference(), asset_root=assets)
    with pytest.raises(RuntimeError, match=f"^{name}_flag_invalid$"):
        with TestClient(app):
            pass
    monkeypatch.setenv(variable, "0")
    app = compose(FastAPI(), inference=FixtureInference(), asset_root=assets)
    with TestClient(app):
        pass


def test_skill_roots_follow_the_claude_dir_flag(tmp_path):
    from apps.harness.main import skill_roots

    environ = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "xdg")}
    assert skill_roots(environ) == (tmp_path / "xdg" / "aevra" / "skills", None)
    environ[SKILLS_CLAUDE_DIR_ENV] = "1"
    assert skill_roots(environ)[1] == tmp_path / ".claude" / "skills"


def test_stack_preflight_refuses_each_invalid_flag():
    from scripts.aevra_stack import P5_FLAGS, app_value_refusals

    assert set(P5_FLAGS) == {variable for _, variable in FLAGS}
    for name, variable in FLAGS:
        assert P5_FLAGS[variable] == f"{name}_flag_invalid"
        assert app_value_refusals({variable: "1"}) == []
        assert app_value_refusals({variable: ""}) == []
        (refusal,) = app_value_refusals({variable: "true"})
        assert refusal.code == f"{name}_flag_invalid"


def test_decision_layer_flag_on_starts_the_runtime_in_the_lifespan(
    monkeypatch, tmp_path
):
    """ADR-211 §10.2: with the flag on the app starts a DecisionRuntime; off it has none."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.harness import decision_runtime
    from apps.harness.main import compose
    from tests.test_product_harness import FixtureInference, fixture_assets

    started = []

    class Recorder(decision_runtime.DecisionRuntime):
        def start(self):
            started.append(self)

    for _, other in FLAGS:
        monkeypatch.delenv(other, raising=False)
    monkeypatch.setattr(decision_runtime, "DecisionRuntime", Recorder)
    assets = fixture_assets(tmp_path)
    app = compose(FastAPI(), inference=FixtureInference(), asset_root=assets)
    with TestClient(app):
        assert app.state.decision_runtime is None
    monkeypatch.setenv(DECISION_LAYER_ENV, "1")
    app = compose(FastAPI(), inference=FixtureInference(), asset_root=assets)
    with TestClient(app):
        assert isinstance(app.state.decision_runtime, Recorder)
    assert len(started) == 1 and app.state.decision_runtime is None
