"""Name the model profiles that may do everything Aevra does (ADR-260)."""

# Each one is approved by the owner in configs/models.yaml. A profile outside this set answers
# text only: no tools, no pictures, no memory and no server-side chats. Taking a model's powers
# away means taking its name out here and in static/aevra/store.js; its status alone does not.
MAIN_PROFILES = frozenset({"core", "unrestricted"})


def main_profile(value) -> bool:
    """Whether this profile is one of the main models."""
    return isinstance(value, str) and value in MAIN_PROFILES
