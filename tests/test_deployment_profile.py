"""Verify AEVRA_PROFILE selection, its startup checks and the active-profile base URL (ADR-201 S1)."""

import logging

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.core import deployment, model_config
from apps.api.core.deployment import (
    active_model,
    active_profile,
    verify_deployment,
)
from apps.api.core.model_config import ModelConfigError, get_model_profile
from src.application.services.special_literals import BOUND_MODEL_SHA256


def select(monkeypatch, value, *, allow_testing=False):
    """Set AEVRA_PROFILE (None removes it) and forget the cached selection."""
    if value is None:
        monkeypatch.delenv("AEVRA_PROFILE", raising=False)
    else:
        monkeypatch.setenv("AEVRA_PROFILE", value)
    if allow_testing:
        monkeypatch.setenv("AEVRA_ALLOW_TESTING_PROFILE", "1")
    deployment.reset_for_tests()


def edited_config(tmp_path, monkeypatch, edit):
    """Point model_config at a copy of models.yaml changed by edit(models)."""
    data = yaml.safe_load(model_config.CONFIG.read_text(encoding="utf-8"))
    edit(data["models"])
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setattr(model_config, "CONFIG", path)
    deployment.reset_for_tests()


def test_unset_means_core(monkeypatch):
    """No variable keeps today's behaviour."""
    select(monkeypatch, None)
    assert active_profile() == "core"
    assert active_model()["model_id"] == "qwen3.5-9b-core"
    assert active_model()["status"] == "approved"


def test_unrestricted_is_accepted(monkeypatch):
    """The exact configured name selects the unrestricted profile, approved like core."""
    select(monkeypatch, "unrestricted")
    assert active_profile() == "unrestricted"
    model = active_model()
    assert model["profile"] == "unrestricted"
    assert model["model_id"] == "qwen3.5-9b-unrestricted"
    assert model["status"] == "approved"
    assert verify_deployment() == {"profile": "unrestricted", "status": "approved"}


@pytest.mark.parametrize(
    "value",
    ["", " core", "core ", "CORE", "Unrestricted", "x", "core\n", "core,unrestricted"],
)
def test_other_spellings_fail_closed(monkeypatch, caplog, value):
    """Empty, whitespace, case variants and unknown names are refused without echoing the value."""
    caplog.set_level(logging.INFO)
    select(monkeypatch, value)
    with pytest.raises(ModelConfigError, match="invalid_deployment_profile"):
        active_profile()
    with pytest.raises(ModelConfigError, match="invalid_deployment_profile"):
        verify_deployment()
    assert "deployment_profile_refused code=invalid_deployment_profile" in caplog.text
    if value.strip():
        assert repr(value) not in caplog.text


def test_profile_missing_from_yaml_fails_closed(tmp_path, monkeypatch):
    """A name that models.yaml does not define is refused even if it was valid before."""
    edited_config(tmp_path, monkeypatch, lambda models: models.pop("unrestricted"))
    select(monkeypatch, "unrestricted", allow_testing=True)
    with pytest.raises(ModelConfigError, match="invalid_deployment_profile"):
        active_profile()


def test_unreadable_yaml_fails_closed(tmp_path, monkeypatch):
    """A missing or malformed config is refused as unavailable."""
    monkeypatch.setattr(model_config, "CONFIG", tmp_path / "absent.yaml")
    select(monkeypatch, None)
    with pytest.raises(ModelConfigError, match="model_config_unavailable"):
        active_profile()
    broken = tmp_path / "broken.yaml"
    broken.write_text("models: [", encoding="utf-8")
    monkeypatch.setattr(model_config, "CONFIG", broken)
    with pytest.raises(ModelConfigError, match="model_config_unavailable"):
        active_profile()


def test_value_is_read_once_and_cached(monkeypatch):
    """A later change of the variable does not switch a running process."""
    select(monkeypatch, "core")
    assert active_profile() == "core"
    monkeypatch.setenv("AEVRA_PROFILE", "unrestricted")
    assert active_profile() == "core"
    monkeypatch.setenv("AEVRA_PROFILE", "x")
    assert active_profile() == "core"
    deployment.reset_for_tests()
    with pytest.raises(ModelConfigError, match="invalid_deployment_profile"):
        active_profile()


def test_refused_value_is_not_cached(monkeypatch):
    """A refusal does not pin the process to a broken state or to a default."""
    select(monkeypatch, "x")
    with pytest.raises(ModelConfigError):
        active_profile()
    monkeypatch.setenv("AEVRA_PROFILE", "unrestricted")
    assert active_profile() == "unrestricted"


def test_core_verifies_and_logs_selection(monkeypatch, caplog):
    """The approved core profile passes without the testing opt-in."""
    caplog.set_level(logging.INFO)
    select(monkeypatch, None)
    assert verify_deployment() == {"profile": "core", "status": "approved"}
    assert "deployment_profile_selected profile=core status=approved" in caplog.text
    assert "deployment_testing_profile_allowed" not in caplog.text


@pytest.mark.usefixtures("unrestricted_on_trial")
def test_testing_profile_requires_the_opt_in(monkeypatch, caplog):
    """status: testing needs AEVRA_ALLOW_TESTING_PROFILE=1 exactly."""
    caplog.set_level(logging.INFO)
    select(monkeypatch, "unrestricted")
    with pytest.raises(ModelConfigError, match="testing_profile_not_allowed"):
        verify_deployment()
    assert (
        "deployment_profile_refused profile=unrestricted code=testing_profile_not_allowed"
        in caplog.text
    )
    for value in ("0", "true", "yes", " 1", "1 ", ""):
        monkeypatch.setenv("AEVRA_ALLOW_TESTING_PROFILE", value)
        with pytest.raises(ModelConfigError, match="testing_profile_not_allowed"):
            verify_deployment()
    monkeypatch.setenv("AEVRA_ALLOW_TESTING_PROFILE", "1")
    caplog.clear()
    assert verify_deployment() == {"profile": "unrestricted", "status": "testing"}
    assert "deployment_testing_profile_allowed profile=unrestricted" in caplog.text
    assert (
        "deployment_profile_selected profile=unrestricted status=testing" in caplog.text
    )


@pytest.mark.parametrize("profile", ["core", "unrestricted"])
def test_digest_mismatch_fails(tmp_path, monkeypatch, caplog, profile):
    """A models.yaml sha256 that differs from the pinned binding refuses startup for that profile."""
    caplog.set_level(logging.INFO)

    def stale(models):
        """Change only the selected profile's digest."""
        models[profile]["sha256"] = "0" * 64

    edited_config(tmp_path, monkeypatch, stale)
    select(monkeypatch, profile, allow_testing=True)
    with pytest.raises(ModelConfigError, match="deployment_profile_digest_mismatch"):
        verify_deployment()
    assert "code=deployment_profile_digest_mismatch" in caplog.text
    assert "0" * 64 not in caplog.text


def test_other_profile_digest_does_not_block_the_active_one(tmp_path, monkeypatch):
    """Only the active profile is checked at startup; the special-literal binding covers the rest."""

    def stale(models):
        """Change only the unrestricted digest."""
        models["unrestricted"]["sha256"] = "1" * 64

    edited_config(tmp_path, monkeypatch, stale)
    select(monkeypatch, None)
    assert verify_deployment()["profile"] == "core"
    assert BOUND_MODEL_SHA256["unrestricted"] != "1" * 64


def test_missing_digest_or_unknown_status_fails(tmp_path, monkeypatch):
    """A profile without sha256 or with an unknown status is refused."""
    edited_config(tmp_path, monkeypatch, lambda models: models["core"].pop("sha256"))
    select(monkeypatch, None)
    with pytest.raises(ModelConfigError, match="deployment_profile_digest_mismatch"):
        verify_deployment()

    def odd_status(models):
        """Use a status that is neither approved nor testing."""
        models["core"]["status"] = "approved-ish"

    edited_config(tmp_path, monkeypatch, odd_status)
    with pytest.raises(ModelConfigError, match="invalid_profile_status"):
        verify_deployment()


def test_profile_without_digest_on_either_side_fails(tmp_path, monkeypatch, caplog):
    """A configured profile with no pinned binding and no sha256 is refused, not matched as None == None."""
    caplog.set_level(logging.INFO)

    def unpinned(models):
        """Add a profile that neither models.yaml nor the binding pins."""
        models["extra"] = {
            key: value for key, value in models["core"].items() if key != "sha256"
        }

    edited_config(tmp_path, monkeypatch, unpinned)
    assert "extra" not in BOUND_MODEL_SHA256
    select(monkeypatch, "extra")
    assert active_profile() == "extra"
    with pytest.raises(ModelConfigError, match="deployment_profile_digest_mismatch"):
        verify_deployment()
    assert "profile=extra code=deployment_profile_digest_mismatch" in caplog.text
    assert "deployment_profile_selected" not in caplog.text


@pytest.mark.parametrize("digest", ["", None, 0, ["x"]])
def test_unpinned_profile_with_any_configured_digest_fails(
    tmp_path, monkeypatch, digest
):
    """A profile missing from the binding is refused whatever its configured sha256 says."""

    def unpinned(models):
        """Add a profile with an empty or non-string digest."""
        models["extra"] = {**models["core"], "sha256": digest}

    edited_config(tmp_path, monkeypatch, unpinned)
    select(monkeypatch, "extra")
    with pytest.raises(ModelConfigError, match="deployment_profile_digest_mismatch"):
        verify_deployment()


@pytest.mark.parametrize("digest", ["", None])
def test_empty_pinned_and_configured_digests_fail(tmp_path, monkeypatch, digest):
    """An empty binding entry never matches, even against an equally empty configured digest."""
    from apps.api.core import deployment as module

    def emptied(models):
        """Blank the core digest in models.yaml."""
        models["core"]["sha256"] = digest

    edited_config(tmp_path, monkeypatch, emptied)
    monkeypatch.setitem(module.BOUND_MODEL_SHA256, "core", digest)
    select(monkeypatch, None)
    with pytest.raises(ModelConfigError, match="deployment_profile_digest_mismatch"):
        verify_deployment()


def test_model_base_url_applies_to_the_active_profile_only(monkeypatch):
    """AEVRA_MODEL_BASE_URL moves the active profile; the other keeps its configured port."""
    monkeypatch.setenv("AEVRA_MODEL_BASE_URL", "http://localhost:18085/")
    select(monkeypatch, None)
    assert get_model_profile("core")["base_url"] == "http://localhost:18085"
    assert get_model_profile("unrestricted")["base_url"] == "http://127.0.0.1:8080"
    select(monkeypatch, "unrestricted")
    assert get_model_profile("unrestricted")["base_url"] == "http://localhost:18085"
    assert get_model_profile("core")["base_url"] == "http://127.0.0.1:8080"
    assert active_model()["base_url"] == "http://localhost:18085"


def test_core_base_url_alias_follows_the_active_profile(monkeypatch):
    """The older AEVRA_CORE_BASE_URL is an alias of AEVRA_MODEL_BASE_URL."""
    monkeypatch.delenv("AEVRA_MODEL_BASE_URL", raising=False)
    monkeypatch.setenv("AEVRA_CORE_BASE_URL", "http://127.0.0.1:18086")
    select(monkeypatch, "unrestricted")
    assert get_model_profile("unrestricted")["base_url"] == "http://127.0.0.1:18086"
    assert get_model_profile("core")["base_url"] == "http://127.0.0.1:8080"
    monkeypatch.setenv("AEVRA_MODEL_BASE_URL", "http://127.0.0.1:18086")
    assert get_model_profile("unrestricted")["base_url"] == "http://127.0.0.1:18086"


def test_conflicting_base_urls_fail_closed(monkeypatch):
    """Two different values for the new and old names are refused rather than guessed."""
    monkeypatch.setenv("AEVRA_MODEL_BASE_URL", "http://127.0.0.1:18085")
    monkeypatch.setenv("AEVRA_CORE_BASE_URL", "http://127.0.0.1:18086")
    select(monkeypatch, None)
    with pytest.raises(ModelConfigError, match="Invalid model configuration"):
        get_model_profile("core")


@pytest.mark.parametrize(
    "value",
    [
        "http://core:8080",
        "http://192.168.1.5:8080",
        "http://user:secret@127.0.0.1:8080",
        "http://127.0.0.1:8080/private",
        "http://127.0.0.1:8080?x=1",
        "file:///tmp/core",
    ],
)
def test_model_base_url_keeps_the_loopback_validation(monkeypatch, value):
    """The renamed override keeps the unchanged loopback, credential and path checks for any active profile."""
    monkeypatch.setenv("AEVRA_MODEL_BASE_URL", value)
    select(monkeypatch, "unrestricted", allow_testing=True)
    with pytest.raises(ModelConfigError, match="Invalid model configuration"):
        get_model_profile("unrestricted")
    with pytest.raises(ModelConfigError):
        verify_deployment()


@pytest.mark.usefixtures("unrestricted_on_trial")
@pytest.mark.parametrize(
    "value,allow,code",
    [
        ("x", False, "invalid_deployment_profile"),
        ("unrestricted", False, "testing_profile_not_allowed"),
    ],
)
def test_api_lifespan_fails_closed(auth_settings, monkeypatch, value, allow, code):
    """The default API refuses to start on a bad profile selection."""
    from apps.api import main

    monkeypatch.delenv("DATABASE_URL", raising=False)
    select(monkeypatch, value, allow_testing=allow)
    with pytest.raises(ModelConfigError, match=code):
        with TestClient(main.app, client=("127.0.0.1", 42000)):
            pass


@pytest.mark.usefixtures("unrestricted_on_trial")
@pytest.mark.parametrize(
    "value,allow,code",
    [
        ("", False, "invalid_deployment_profile"),
        ("unrestricted", False, "testing_profile_not_allowed"),
    ],
)
def test_harness_lifespan_fails_closed_before_the_base_lifespan(
    auth_settings, monkeypatch, value, allow, code
):
    """The harness composition refuses before the base lifespan opens any resource."""
    from contextlib import asynccontextmanager

    from apps.harness.main import compose
    from tests.test_product_harness import FixtureInference

    entered = []

    @asynccontextmanager
    async def base_lifespan(app):
        """Record whether the base resources were opened."""
        entered.append(True)
        yield

    select(monkeypatch, value, allow_testing=allow)
    app = compose(FastAPI(lifespan=base_lifespan), inference=FixtureInference())
    with pytest.raises(ModelConfigError, match=code):
        with TestClient(app, base_url="http://127.0.0.1:7090"):
            pass
    assert entered == []


@pytest.mark.parametrize(
    "value,profile,status",
    [(None, "core", "approved"), ("unrestricted", "unrestricted", "approved")],
)
def test_harness_lifespan_binds_the_verified_profile(
    auth_settings, monkeypatch, value, profile, status
):
    """The verified profile and status reach the product coordinator and its default inference."""
    from apps.harness.main import compose

    select(monkeypatch, value, allow_testing=True)
    app = compose(FastAPI())
    with TestClient(app, base_url="http://127.0.0.1:7090"):
        product = app.state.product_harness
        assert (product.profile, product.model_status) == (profile, status)
        assert product.inference.profile == profile
        assert product.tools_authorized
