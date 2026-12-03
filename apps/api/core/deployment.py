"""Select the one model profile this process serves (ADR-201) and verify it at startup."""

import logging
import os

import yaml

from apps.api.core import model_config
from apps.api.core.model_config import ModelConfigError
from src.application.services.special_literals import BOUND_MODEL_SHA256

LOGGER = logging.getLogger(__name__)
PROFILE_ENV = "AEVRA_PROFILE"
TESTING_OPT_IN_ENV = "AEVRA_ALLOW_TESTING_PROFILE"
DEFAULT_PROFILE = "core"
STATUSES = frozenset({"approved", "testing"})
# ADR-201 D3: scanned pages and images are read only by a profile whose vision was measured.
VISION_PROFILES = frozenset({"core"})

# Read once per process; None means not read yet. A refused value is never cached.
_active = None


def _models():
    """Return the models mapping from configs/models.yaml or fail closed."""
    try:
        with model_config.CONFIG.open(encoding="utf-8") as file:
            data = yaml.safe_load(file)
        models = data["models"]
    except (OSError, KeyError, TypeError, yaml.YAMLError):
        raise ModelConfigError("model_config_unavailable") from None
    if not isinstance(models, dict):
        raise ModelConfigError("model_config_unavailable")
    return models


def active_profile() -> str:
    """Return the profile named by AEVRA_PROFILE (unset means core); any other spelling fails closed."""
    global _active
    if _active is not None:
        return _active
    value = os.environ.get(PROFILE_ENV)
    if value is None:
        value = DEFAULT_PROFILE
    if not isinstance(value, str) or value not in _models():
        LOGGER.error("deployment_profile_refused code=invalid_deployment_profile")
        raise ModelConfigError("invalid_deployment_profile")
    _active = value
    return value


def vision_allowed(profile) -> bool:
    """Report whether this profile may read images and scanned pages (ADR-201 D3)."""
    return isinstance(profile, str) and profile in VISION_PROFILES


def profile_status(profile: str) -> str:
    """Return the review status of one configured profile; a missing status means approved."""
    entry = _models().get(profile)
    if not isinstance(entry, dict):
        raise ModelConfigError("invalid_deployment_profile")
    status = entry.get("status", "approved")
    if status not in STATUSES:
        raise ModelConfigError("invalid_profile_status")
    return status


def active_model() -> dict:
    """Return the active profile's alias, validated base URL and review status."""
    profile = active_profile()
    return {
        **model_config.get_model_profile(profile),
        "status": profile_status(profile),
    }


def verify_deployment() -> dict:
    """Check the pinned digest and the testing opt-in for the active profile, then log the selection."""
    profile = active_profile()
    entry = _models()[profile]
    status = profile_status(profile)
    pinned = BOUND_MODEL_SHA256.get(profile)
    configured = entry.get("sha256") if isinstance(entry, dict) else None
    if (
        not isinstance(pinned, str)
        or not pinned
        or not isinstance(configured, str)
        or not configured
        or configured != pinned
    ):
        LOGGER.error(
            "deployment_profile_refused profile=%s code=deployment_profile_digest_mismatch",
            profile,
        )
        raise ModelConfigError("deployment_profile_digest_mismatch")
    if status == "testing":
        if os.environ.get(TESTING_OPT_IN_ENV) != "1":
            LOGGER.error(
                "deployment_profile_refused profile=%s code=testing_profile_not_allowed",
                profile,
            )
            raise ModelConfigError("testing_profile_not_allowed")
        LOGGER.warning("deployment_testing_profile_allowed profile=%s", profile)
    model_config.get_model_profile(profile)
    LOGGER.info("deployment_profile_selected profile=%s status=%s", profile, status)
    return {"profile": profile, "status": status}


def reset_for_tests() -> None:
    """Forget the cached profile so a test can select another one."""
    global _active
    _active = None
