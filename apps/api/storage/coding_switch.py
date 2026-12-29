"""Read the one opt-in switch of the workspace coding features."""

from src.application.services import switches


def coding_enabled():
    """Only the exact value 1 turns the coding features on."""
    return switches.enabled(switches.WORKSPACE_CODING)
