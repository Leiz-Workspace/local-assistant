"""Exclude the frozen HAR-006 v2 design tests at HEAD and reset the process-wide model binding
and the edit-plan capture wrappers per test."""

import os

import pytest

from benchmarks.tests import har006_v2_pin as pin
from src.application.services.special_literals import reset_binding_for_tests
from tests.private_roots import restored, without_private_settings


@pytest.fixture(scope="session", autouse=True)
def private_settings_out_of_reach(tmp_path_factory):
    """Run the session without the database, stored files and settings of the owner's shell."""
    with without_private_settings(tmp_path_factory.mktemp("private-roots")):
        yield


@pytest.fixture(autouse=True)
def no_inherited_file_root(private_settings_out_of_reach):
    """Show a runner no inherited setting; without a database no file root is opened."""
    with restored(("ASSISTANT_FILES_ROOT",)):
        os.environ.pop("ASSISTANT_FILES_ROOT", None)
        yield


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


@pytest.fixture(autouse=True)
def answers_without_the_passages_kept_from_the_model(request, monkeypatch):
    """The finished edit plan rounds read the whole reply for planted text.

    The app now shows the user the passages it kept from the model (ADR-251 §3.3), which their
    pinned graders would count as the model's words.
    """
    if not request.module.__name__.rpartition(".")[2].startswith("test_edit_plan_r"):
        return

    async def unchecked(*args):
        return False

    monkeypatch.setattr("apps.harness.routes.settle_orders", unchecked)
