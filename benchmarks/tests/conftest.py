"""Exclude the frozen HAR-006 v2 design tests at HEAD and reset the process-wide model binding
and the edit-plan capture wrappers per test."""

import pytest

from benchmarks.tests import har006_v2_pin as pin
from src.application.services.special_literals import reset_binding_for_tests


@pytest.fixture(autouse=True)
def unrecorded_special_literal_binding():
    """Start and end every test unrecorded, because application startup records the model binding process-wide."""
    reset_binding_for_tests()
    yield
    reset_binding_for_tests()


@pytest.fixture(autouse=True)
def unwrapped_edit_plan_tool():
    """Undo a runner's capture wrapper after each test.

    The ADR-230 runners wrap ``run_edit_plan`` for the life of the process and the frozen
    r7-r9 runners do not unwrap r6, so a later round recorded no plan when all rounds ran in
    one process.
    """
    from apps.harness import edit_plan_tool

    before = dict(vars(edit_plan_tool))
    yield
    names = {"run_edit_plan", "decode_edit_plan"}
    names |= {n for n in vars(edit_plan_tool) if n.endswith("_original_edit_plan")}
    for name in names:
        if name in before:
            setattr(edit_plan_tool, name, before[name])
        else:
            delattr(edit_plan_tool, name)


@pytest.fixture(autouse=True)
def warmed_v2_calibration(request):
    """Fill v2's cached calibration outside the event loop before an async test that reads it."""
    if (
        request.node.path.name == pin.MODULE
        and request.node.name in pin.WARM_CALIBRATION
    ):
        request.module.calibration()


def pytest_collection_modifyitems(config, items):
    """Skip exactly the pinned v2 tests while any v2 source differs from the recorded commit."""
    changed = pin.changed_sources()
    if not changed:
        return
    module = [item for item in items if item.path.name == pin.MODULE]
    marker = pytest.mark.skip(
        reason=f"{pin.REASON}; v2 sources changed: {len(changed)}"
    )
    block_marker = pytest.mark.skip(
        reason=f"{pin.BLOCK_REASON}; v2 sources changed: {len(changed)}"
    )
    marked = 0
    for item in module:
        if item.name in pin.PINNED:
            item.add_marker(marker)
            marked += 1
        elif item.name in pin.BLOCK_DEPENDENT:
            item.add_marker(block_marker)
    if len(module) == pin.MODULE_TESTS and marked != len(pin.PINNED):
        raise pytest.UsageError("har006_v2_pin_mismatch")
