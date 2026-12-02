"""Verify native private checkpoint roots, scope separation, exclusivity, bounded inode reads and durable journal ownership."""

import os
from uuid import uuid4

import pytest
from test_atomic_patch import patch_fixture as patch_fixture

from src.application.services.workspace_policy import (
    WorkspaceAccessError,
    WorkspaceSpec,
)
from src.infrastructure.checkpoint_storage import (
    PrivateCheckpointRoot,
    canonical,
    decode_record,
)
from src.infrastructure.readonly_workspace import WorkspaceCatalog


@pytest.fixture
def private_root(tmp_path, patch_fixture):
    """Keep an explicit temporary0700 backup root outside the synthetic workspace and close its exclusive native capability."""
    path = tmp_path / "checkpoints"
    path.mkdir(mode=0o700)
    root = PrivateCheckpointRoot(path, patch_fixture[4].catalog)
    yield root, path
    root.close()


def test_owned_root_lock_restart_and_nonqueued_native_admission(
    private_root, patch_fixture
):
    """Hold actual exclusive store ownership, reject a second process-style open and permit clean reopen after close."""
    root, path = private_root
    with pytest.raises(WorkspaceAccessError, match="checkpoint_store_busy"):
        PrivateCheckpointRoot(path, patch_fixture[4].catalog)
    with root.operation():
        with pytest.raises(WorkspaceAccessError, match="checkpoint_store_busy"):
            with root.operation():
                pytest.fail("overlapping store admitted")
        with pytest.raises(WorkspaceAccessError, match="checkpoint_store_busy"):
            root.close()
        assert not root.closing and os.fstat(root.fd).st_ino == root.identity.st_ino
    root.close()
    replacement = PrivateCheckpointRoot(path, patch_fixture[4].catalog)
    replacement.close()


@pytest.mark.parametrize("position", ["same", "inside", "ancestor"])
def test_native_workspace_overlap_is_rejected_before_lock_write(
    tmp_path, patch_fixture, position
):
    """Reject same-root and either ancestry direction without creating a lock in the configured project."""
    workspace, _, _, spec, store, _ = patch_fixture
    if position == "same":
        root, catalog = workspace, store.catalog
    elif position == "inside":
        root = workspace / "backups"
        root.mkdir(mode=0o700)
        catalog = store.catalog
    else:
        root = tmp_path
        root.chmod(0o700)
        catalog = WorkspaceCatalog(
            [WorkspaceSpec(spec.owner_id, uuid4(), str(workspace), "nested")]
        )
    with pytest.raises(WorkspaceAccessError, match="checkpoint_workspace_overlap"):
        PrivateCheckpointRoot(root, catalog)
    assert not (root / ".store.lock").exists()


@pytest.mark.parametrize(
    "fault", ["mode", "symlink", "lock_link", "root_replace", "lock_replace"]
)
def test_unsafe_or_replaced_root_lock_is_rejected(tmp_path, patch_fixture, fault):
    """Exercise actual unsafe permissions/symlinks/hardlinks and replaced root/lock identity without deleting unrelated files."""
    path = tmp_path / "private"
    path.mkdir(mode=0o700)
    catalog = patch_fixture[4].catalog
    if fault == "mode":
        path.chmod(0o750)
    elif fault == "symlink":
        alias = tmp_path / "alias"
        alias.symlink_to(path)
        path = alias
    elif fault == "lock_link":
        outside = tmp_path / "unrelated"
        outside.write_bytes(b"CANARY")
        outside.chmod(0o600)
        (path / ".store.lock").hardlink_to(outside)
    if fault in {"mode", "symlink", "lock_link"}:
        with pytest.raises((WorkspaceAccessError, OSError)):
            PrivateCheckpointRoot(path, catalog)
    else:
        root = PrivateCheckpointRoot(path, catalog)
        try:
            if fault == "root_replace":
                path.rename(tmp_path / "original")
                path.mkdir(mode=0o700)
            else:
                (path / ".store.lock").unlink()
                (path / ".store.lock").write_bytes(b"unrelated replacement")
            with pytest.raises(WorkspaceAccessError):
                root.validate()
        finally:
            root.close()


def test_actual_bounded_file_read_and_atomic_journal(private_root):
    """Round-trip private canonical records and atomically publish a new journal without leaving temporary entries."""
    root, path = private_root
    original = dict(description="Synthetic checkpoint journal.", state="ready")
    root.create_file(root.fd, "journal.json", canonical(original))
    assert decode_record(root.read(root.fd, "journal.json")) == original
    root.replace_journal(root.fd, dict(original, state="applying"))
    assert decode_record(root.read(root.fd, "journal.json"))["state"] == "applying"
    assert not list(path.glob(".journal-*"))
    assert (path / "journal.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "fault", ["symlink", "hardlink", "permissions", "size", "duplicate", "nan"]
)
def test_private_read_rejects_untrusted_inode_or_ambiguous_json(
    private_root, tmp_path, fault
):
    """Reject actual native aliases/permissions/oversize and ambiguous JSON without interpreting it as recovery authority."""
    root, path = private_root
    target = path / "record.json"
    raw = b'{"description":"Synthetic record."}'
    if fault in {"symlink", "hardlink"}:
        outside = tmp_path / "unrelated"
        outside.write_bytes(raw)
        outside.chmod(0o600)
        if fault == "symlink":
            target.symlink_to(outside)
        else:
            target.hardlink_to(outside)
    else:
        target.write_bytes(
            {
                "size": b"x" * 32769,
                "duplicate": b'{"x":1,"x":2}',
                "nan": b'{"x":NaN}',
            }.get(fault, raw)
        )
        target.chmod(0o644 if fault == "permissions" else 0o600)
    with pytest.raises((WorkspaceAccessError, OSError)):
        decode_record(root.read(root.fd, "record.json"))


def plan_state(owner, workspace, *, status="ready", next_step=0, attempts=0):
    """Build a valid signed-plan metadata state without arguments, outputs or grants."""
    return dict(
        owner_id=str(owner),
        workspace_id=str(workspace),
        profile="core",
        plan_sha256="a" * 64,
        catalog_sha256="b" * 64,
        created_at=100.0,
        observed_at=100.0,
        expires_at=220.0,
        next_step=next_step,
        attempts=attempts,
        step_attempts=[attempts],
        output_bytes=0,
        outputs=[] if not next_step else [dict(step_id="one", sha256="c" * 64)],
        status=status,
    )


def test_plan_checkpoints_survive_harness_restart_beside_history(tmp_path):
    """The history allowlist keeps plans/ so a restarted harness reopens the signed chain."""
    from src.infrastructure.harness_history import (
        STORE_DIRECTORIES,
        HarnessHistoryStore,
    )
    from src.infrastructure.plan_checkpoints import PlanCheckpointStore

    assert "plans" in STORE_DIRECTORIES
    history_dir = tmp_path / "harness"
    owner, workspace, run_id = uuid4(), uuid4(), uuid4()
    history = HarnessHistoryStore(history_dir)
    plans = PlanCheckpointStore(history_dir / "plans")
    with plans.lock(run_id):
        first = plans.append(run_id, plan_state(owner, workspace), None)
        second = plans.append(
            run_id,
            plan_state(owner, workspace, status="inflight", attempts=1),
            first,
        )
        latest = plans.append(
            run_id,
            plan_state(owner, workspace, status="complete", next_step=1, attempts=1),
            second,
        )
    plans.close()
    history.close()

    reopened_history = HarnessHistoryStore(history_dir)
    reopened = PlanCheckpointStore(history_dir / "plans")
    state, reference = reopened.latest(run_id)
    assert reference == latest
    assert state["status"] == "complete" and state["owner_id"] == str(owner)
    assert reopened.latest(uuid4()) == (None, None)
    reopened.close()
    reopened_history.close()


def test_tampered_plan_checkpoint_is_not_recovered(tmp_path):
    from src.application.ports.plan_checkpoint import CheckpointError
    from src.infrastructure.plan_checkpoints import PlanCheckpointStore

    root = tmp_path / "harness"
    root.mkdir(mode=0o700)
    owner, workspace, run_id = uuid4(), uuid4(), uuid4()
    store = PlanCheckpointStore(root / "plans")
    with store.lock(run_id):
        store.append(run_id, plan_state(owner, workspace), None)
    store.close()
    record = root / "plans" / f"{run_id}.01.json"
    record.write_bytes(
        record.read_bytes().replace(str(owner).encode(), str(uuid4()).encode())
    )
    reopened = PlanCheckpointStore(root / "plans")
    with pytest.raises(CheckpointError, match="invalid"):
        reopened.latest(run_id)
    reopened.close()


def test_symlinked_plans_directory_is_refused_by_history_and_store(tmp_path):
    from src.application.ports.plan_checkpoint import CheckpointError
    from src.infrastructure.harness_history import HarnessHistoryStore, HistoryError
    from src.infrastructure.plan_checkpoints import PlanCheckpointStore

    root = tmp_path / "harness"
    root.mkdir(mode=0o700)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (root / "plans").symlink_to(elsewhere)
    with pytest.raises(CheckpointError, match="unavailable"):
        PlanCheckpointStore(root / "plans")
    with pytest.raises(HistoryError, match="history_unavailable"):
        HarnessHistoryStore(root)
    assert list(elsewhere.iterdir()) == []
