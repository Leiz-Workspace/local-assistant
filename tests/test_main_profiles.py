"""The two main models have the same powers and the same data (ADR-260)."""

import json
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.core import deployment
from apps.api.core.deployment import profile_status, vision_allowed
from apps.harness.core_pool import _named
from apps.harness.main import compose
from apps.harness.media_review import CoreVisionReviewer
from src.application.services.main_profiles import MAIN_PROFILES, main_profile
from src.application.services.special_literals import BOUND_MODEL_SHA256
from tests.test_harness_chat_stream import bearer
from tests.test_product_harness import PREFIX, FixtureInference, fixture_assets

ROOT = Path(__file__).resolve().parents[1]


def status_under(profile, monkeypatch, settings, root):
    """The /status answer of an app that runs this profile over a state directory of its own."""
    monkeypatch.setenv("AEVRA_PROFILE", profile)
    deployment.reset_for_tests()
    (root / profile).mkdir(mode=0o700)
    app = compose(
        FastAPI(),
        inference=FixtureInference(),
        asset_root=fixture_assets(root / profile),
        history_dir=str(root / profile / "harness"),
    )
    with TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    ) as client:
        on = dict(
            chats=app.state.chat_store is not None,
            pages=app.state.page_jobs is not None,
            memory=app.state.memory_jobs is not None,
        )
        return client.get(PREFIX + "/status", headers=bearer(settings)).json(), on


def test_every_main_model_is_approved_and_pinned():
    """No main model still waits for the owner, and each one has a pinned file."""
    for profile in MAIN_PROFILES:
        assert profile_status(profile) == "approved"
        assert re.fullmatch(r"[0-9a-f]{64}", BOUND_MODEL_SHA256[profile])
        assert vision_allowed(profile)
    for value in (None, 1, "", "CORE", " core", "other", ["core"]):
        assert not main_profile(value)


def test_the_web_names_the_same_main_models():
    """The page shares chats between exactly the models the server gives full powers."""
    source = (ROOT / "apps/harness/static/aevra/store.js").read_text(encoding="utf-8")
    names = re.search(r"MAIN_PROFILES = Object\.freeze\(\[(.*?)\]\)", source).group(1)
    assert set(re.findall(r'"([^"]+)"', names)) == MAIN_PROFILES


def test_status_differs_only_in_the_name(auth_settings, tmp_path, monkeypatch):
    """Whatever CORE may do on this host, the second main model may do too."""
    core, core_on = status_under("core", monkeypatch, auth_settings, tmp_path)
    other, other_on = status_under("unrestricted", monkeypatch, auth_settings, tmp_path)
    assert core_on == other_on
    assert other_on["chats"] and other_on["pages"] and other_on["memory"]
    assert (core.pop("profile"), other.pop("profile")) == ("core", "unrestricted")
    assert core["tools_authorized"] is True
    assert core == other


@pytest.mark.parametrize("profile", sorted(MAIN_PROFILES))
def test_the_review_of_made_pictures_asks_the_running_model(monkeypatch, profile):
    """A review bound to CORE would refuse every clip while the other model runs."""
    seen = []

    class Adapter:
        """Keep what the reviewer binds."""

        def __init__(self, **bound):
            seen.append(bound)

    from src.infrastructure.inference import core_vision_chat

    monkeypatch.setenv("AEVRA_PROFILE", profile)
    deployment.reset_for_tests()
    monkeypatch.setattr(core_vision_chat, "CoreVisionChatAdapter", Adapter)
    CoreVisionReviewer().bound()
    assert seen == [
        dict(
            expected_model=f"qwen3.5-9b-{profile}",
            profile=profile,
            endpoint="http://127.0.0.1:8080",
        )
    ]


def test_a_recorded_reply_takes_the_name_of_the_model_that_runs_now():
    """The picture adapters refuse a reply that names another model than the one they asked."""
    reply = json.dumps({"model": "qwen3.5-9b-core", "choices": [{"text": "chữ"}]})
    assert _named(reply, "qwen3.5-9b-core") is reply
    other = json.loads(_named(reply, "qwen3.5-9b-unrestricted"))
    assert other == {"model": "qwen3.5-9b-unrestricted", "choices": [{"text": "chữ"}]}
    for plain in ('{"input_tokens": 5}', "[1]", "not json"):
        assert _named(plain, "qwen3.5-9b-unrestricted") is plain
