"""Test the idempotent harness RAG provisioning script with fake Qdrant adapters."""

import asyncio
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from scripts import provision_harness_rag as script
from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure import rag_deployment

OWNER = UUID("8d1f2c3b-4a5e-4f60-9a7b-0c1d2e3f4a5b")
KEY = "secret-" + "s" * 40
SELECTION = json.loads(
    (
        Path(__file__).resolve().parents[1] / "configs/embedding-selected.json"
    ).read_text()
)


class FakeVectors:
    """Model the owned-collection contract of QdrantIngestion without a network."""

    instances = []

    def __init__(self, selection, owner, key, *, state="missing", ensure_error=None):
        self.owner, self.key, self.state = owner, key, state
        self.ensure_error = ensure_error
        self.ensured = 0
        self.closed = False
        self.gate = None
        FakeVectors.instances.append(self)

    async def owned(self):
        if self.state == "foreign":
            raise StoragePolicyError("ingestion_collection_not_owned", 409)
        if self.state == "down":
            raise StoragePolicyError("ingestion_vector_unavailable", 503)
        return None if self.state == "missing" else {"config": {}}

    async def ensure(self):
        if self.gate is not None:
            await self.gate
        if self.ensure_error:
            raise StoragePolicyError(self.ensure_error, 503)
        self.ensured += 1
        self.state = "owned"

    async def close(self):
        self.closed = True


def factory(**options):
    """Build a vectors factory that records every adapter it creates."""
    FakeVectors.instances = []
    return lambda selection, owner, key: FakeVectors(selection, owner, key, **options)


@pytest.fixture
def paths(tmp_path):
    """Create an owner-only harness state dir and private ingestion configuration."""
    state = tmp_path / "harness"
    state.mkdir(mode=0o700)
    secrets = tmp_path / "secrets"
    secrets.mkdir(mode=0o700)
    config = secrets / "ingestion.json"
    config.write_text(json.dumps({"owner_id": str(OWNER), "api_key": KEY}))
    os.chmod(config, 0o600)
    return state, config


def run(state, config, **options):
    """Run provision with the approved selection and present weights by default."""
    options.setdefault("vectors_factory", factory())
    return asyncio.run(
        script.provision(
            state,
            config,
            selection_loader=lambda: SELECTION,
            artifacts_present=lambda selection: True,
            **options,
        )
    )


def test_dry_run_reports_without_mutation(paths):
    """The default mode inspects read-only and writes nothing."""
    state, config = paths
    report = run(state, config)
    assert report["mode"] == "dry_run"
    assert report["owner_id"] == str(OWNER) == report["namespace_id"]
    assert report["collection"] == "missing" and report["record"] == "missing"
    assert report["actions"] == [
        "ensure_collection_and_payload_indexes",
        "write_namespace_record",
    ]
    vectors = FakeVectors.instances[0]
    assert vectors.ensured == 0 and vectors.closed
    assert vectors.owner == OWNER and vectors.key == KEY
    assert not rag_deployment.namespace_record_path(state).exists()
    assert KEY not in json.dumps(report)


def test_apply_creates_collection_and_private_record_idempotently(paths):
    """Apply writes a 0600 record the harness loader accepts, and a rerun changes nothing."""
    state, config = paths
    report = run(state, config, apply=True)
    assert report["actions"] == ["collection_created", "namespace_record_written"]
    path = rag_deployment.namespace_record_path(state)
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert rag_deployment.load_namespace_record(state, SELECTION) == OWNER
    before = path.read_bytes(), path.stat().st_ino
    again = run(state, config, apply=True, vectors_factory=factory(state="owned"))
    assert again["actions"] == ["collection_verified", "namespace_record_unchanged"]
    assert (path.read_bytes(), path.stat().st_ino) == before
    assert FakeVectors.instances[0].ensured == 1
    dry = run(state, config, vectors_factory=factory(state="owned"))
    assert dry["record"] == "current"
    assert dry["actions"] == ["verify_payload_indexes", "keep_record"]


def test_existing_record_for_another_owner_is_never_replaced(paths):
    """A record bound to another owner refuses before Qdrant is contacted."""
    state, config = paths
    path = rag_deployment.namespace_record_path(state)
    path.parent.mkdir(mode=0o700)
    path.write_text(json.dumps(rag_deployment.namespace_record(SELECTION, uuid4())))
    os.chmod(path, 0o600)
    before = path.read_bytes()
    with pytest.raises(script.ProvisionRefused) as error:
        run(state, config, apply=True)
    assert error.value.code == "namespace_owner_mismatch"
    assert FakeVectors.instances == []
    assert path.read_bytes() == before


def test_stale_record_is_refused(paths):
    """A record for another collection must be resolved by the operator, not overwritten."""
    state, config = paths
    path = rag_deployment.namespace_record_path(state)
    path.parent.mkdir(mode=0o700)
    record = rag_deployment.namespace_record(SELECTION, OWNER)
    record["model_fingerprint"] = "0" * 64
    path.write_text(json.dumps(record))
    os.chmod(path, 0o600)
    with pytest.raises(script.ProvisionRefused) as error:
        run(state, config, apply=True)
    assert error.value.code == "namespace_record_stale"


@pytest.mark.parametrize("apply", [False, True])
def test_foreign_collection_is_refused(paths, apply):
    """A collection tagged for another owner is never adopted or recreated."""
    state, config = paths
    with pytest.raises(script.ProvisionRefused) as error:
        run(state, config, apply=apply, vectors_factory=factory(state="foreign"))
    assert error.value.code == "collection_not_owned"
    assert FakeVectors.instances[0].closed
    assert FakeVectors.instances[0].ensured == 0
    assert not rag_deployment.namespace_record_path(state).exists()


def test_qdrant_unavailable_is_refused(paths):
    """An unreachable Qdrant yields a named refusal and no record."""
    state, config = paths
    with pytest.raises(script.ProvisionRefused) as error:
        run(state, config, apply=True, vectors_factory=factory(state="down"))
    assert error.value.code == "qdrant_unavailable"
    assert not rag_deployment.namespace_record_path(state).exists()


@pytest.mark.parametrize(
    ("ensure_error", "code"),
    [
        ("ingestion_collection_not_owned", "collection_not_owned"),
        ("ingestion_vector_schema_invalid", "collection_provision_failed"),
    ],
)
def test_failed_collection_provisioning_writes_no_record(paths, ensure_error, code):
    """The record is evidence of a verified collection, so it follows a successful ensure only."""
    state, config = paths
    with pytest.raises(script.ProvisionRefused) as error:
        run(
            state,
            config,
            apply=True,
            vectors_factory=factory(ensure_error=ensure_error),
        )
    assert error.value.code == code
    assert FakeVectors.instances[0].closed
    assert not rag_deployment.namespace_record_path(state).exists()


def test_cancellation_during_ensure_closes_client_and_writes_nothing(paths):
    """Cancelling mid-provisioning releases the client and leaves no partial record."""
    state, config = paths
    make = factory()

    async def scenario():
        started = asyncio.get_running_loop().create_future()

        def build(selection, owner, key):
            vectors = make(selection, owner, key)
            vectors.gate = asyncio.get_running_loop().create_future()
            started.set_result(vectors)
            return vectors

        task = asyncio.create_task(
            script.provision(
                state,
                config,
                apply=True,
                selection_loader=lambda: SELECTION,
                vectors_factory=build,
                artifacts_present=lambda selection: True,
            )
        )
        vectors = await started
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return vectors

    vectors = asyncio.run(scenario())
    assert vectors.closed and vectors.ensured == 0
    index = rag_deployment.namespace_record_path(state).parent
    assert not index.exists() or list(index.iterdir()) == []


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda c: os.chmod(c, 0o644), "ingestion_config_invalid"),
        (lambda c: c.unlink(), "ingestion_config_missing"),
        (
            lambda c: c.write_text(
                json.dumps(
                    {"owner_id": str(OWNER), "api_key": KEY, "owner": str(uuid4())}
                )
            ),
            "ingestion_config_invalid",
        ),
        (
            lambda c: c.write_text(json.dumps({"owner_id": "x", "api_key": KEY})),
            "ingestion_config_invalid",
        ),
    ],
)
def test_invalid_ingestion_config_is_refused(paths, mutate, code):
    """Owner and key come only from an exact, owner-only ingestion configuration."""
    state, config = paths
    mutate(config)
    with pytest.raises(script.ProvisionRefused) as error:
        run(state, config, apply=True)
    assert error.value.code == code


def test_invalid_state_dir_is_refused(paths, tmp_path):
    """The state dir must be absolute, existing, owner-only and not a symlink."""
    state, config = paths
    cases = {
        "state_dir_relative": Path("harness"),
        "state_dir_missing": tmp_path / "absent",
    }
    for code, target in cases.items():
        with pytest.raises(script.ProvisionRefused) as error:
            run(target, config, apply=True)
        assert error.value.code == code
    os.chmod(state, 0o770)
    with pytest.raises(script.ProvisionRefused) as error:
        run(state, config, apply=True)
    assert error.value.code == "state_dir_invalid"
    os.chmod(state, 0o700)
    link = tmp_path / "link"
    link.symlink_to(state)
    with pytest.raises(script.ProvisionRefused) as error:
        run(link, config, apply=True)
    assert error.value.code == "state_dir_invalid"
    (state / "index").symlink_to(tmp_path)
    with pytest.raises(script.ProvisionRefused) as error:
        run(state, config, apply=True)
    assert error.value.code == "state_dir_invalid"


def test_cli_has_no_owner_argument_and_defaults_to_dry_run(tmp_path):
    """The owner cannot be supplied on the command line and apply is opt-in."""
    args = script.parse_args(["--state-dir", str(tmp_path), "--ingestion-config", "x"])
    assert args.apply is False
    with pytest.raises(SystemExit):
        script.parse_args(["--state-dir", str(tmp_path), "--owner", str(OWNER)])


def test_cli_refuses_without_ingestion_config(monkeypatch, tmp_path, capsys):
    """Without a configuration the CLI prints a refusal and exits 2 before any I/O."""
    monkeypatch.delenv("ASSISTANT_INGESTION_CONFIG_FILE", raising=False)
    assert script.main(["--state-dir", str(tmp_path)]) == 2
    assert json.loads(capsys.readouterr().out) == {
        "refused": "ingestion_config_missing"
    }


def test_cli_prints_refusal_without_secret(monkeypatch, paths, capsys):
    """The CLI reports a refusal code only and never echoes the credential."""
    state, config = paths
    real = script.provision

    async def fake_provision(state_dir, ingestion_config, *, apply, rebind_stale):
        return await real(
            state_dir,
            ingestion_config,
            apply=apply,
            rebind_stale=rebind_stale,
            selection_loader=lambda: SELECTION,
            vectors_factory=lambda *a: FakeVectors(*a, state="foreign"),
            artifacts_present=lambda selection: True,
        )

    monkeypatch.setattr(script, "provision", fake_provision)
    code = script.main(
        ["--state-dir", str(state), "--ingestion-config", str(config), "--apply"]
    )
    output = capsys.readouterr()
    assert code == 2
    assert json.loads(output.out) == {"refused": "collection_not_owned"}
    assert KEY not in output.out + output.err


def test_record_write_failure_is_a_refusal_not_a_traceback(paths, monkeypatch):
    """An OSError while writing the record becomes one bounded refusal code."""
    state, config = paths

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(script, "write_record", broken)
    with pytest.raises(script.ProvisionRefused) as error:
        run(state, config, apply=True)
    assert error.value.code == "namespace_record_write_failed"
    assert not rag_deployment.namespace_record_path(state).exists()


def test_reread_configuration_error_is_a_refusal(paths, monkeypatch):
    """A record the harness loader rejects after writing is refused with its own code."""
    state, config = paths
    real = script.load_namespace_record
    calls = []

    def flaky(state_dir, selection):
        calls.append(1)
        if len(calls) > 1:
            raise rag_deployment.RagConfigurationError("namespace_record_invalid")
        return real(state_dir, selection)

    monkeypatch.setattr(script, "load_namespace_record", flaky)
    with pytest.raises(script.ProvisionRefused) as error:
        run(state, config, apply=True)
    assert error.value.code == "namespace_record_invalid"


# --- audit finding 46: recovery from namespace_record_stale ---------------------------------


def stale_record(state, owner=OWNER):
    path = rag_deployment.namespace_record_path(state)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    record = rag_deployment.namespace_record(SELECTION, owner)
    record["collection_name"] = "older_collection"
    record["model_fingerprint"] = "0" * 64
    path.write_text(json.dumps(record))
    os.chmod(path, 0o600)
    return path


def test_dry_run_with_rebind_reports_the_stale_record_without_writing(paths):
    state, config = paths
    path = stale_record(state)
    before = path.read_bytes()
    report = run(
        state, config, rebind_stale=True, vectors_factory=factory(state="owned")
    )
    assert report["record"] == "stale"
    assert report["actions"] == [
        "verify_payload_indexes",
        "replace_stale_namespace_record",
        "mark_index_journal_stale",
    ]
    assert report["journal_rows_rebound"] == 0
    assert path.read_bytes() == before


def test_apply_with_rebind_replaces_only_a_stale_record_of_the_same_owner(paths):
    state, config = paths
    stale_record(state)
    report = run(state, config, apply=True, rebind_stale=True)
    assert report["actions"] == [
        "collection_created",
        "index_journal_marked_stale",
        "stale_namespace_record_replaced",
    ]
    assert report["record"] == "current"
    path = rag_deployment.namespace_record_path(state)
    assert path.stat().st_mode & 0o777 == 0o600
    assert rag_deployment.load_namespace_record(state, SELECTION) == OWNER
    # A rerun finds the record current and leaves it alone.
    again = run(
        state,
        config,
        apply=True,
        rebind_stale=True,
        vectors_factory=factory(state="owned"),
    )
    assert again["actions"] == ["collection_verified", "namespace_record_unchanged"]


def test_rebind_never_replaces_a_stale_record_of_another_owner(paths):
    state, config = paths
    path = stale_record(state, owner=uuid4())
    before = path.read_bytes()
    with pytest.raises(script.ProvisionRefused) as error:
        run(state, config, apply=True, rebind_stale=True)
    assert error.value.code == "namespace_owner_mismatch"
    assert FakeVectors.instances == []
    assert path.read_bytes() == before


def test_rebind_never_replaces_a_malformed_record(paths):
    state, config = paths
    path = rag_deployment.namespace_record_path(state)
    path.parent.mkdir(mode=0o700)
    path.write_text("{}")
    os.chmod(path, 0o600)
    with pytest.raises(script.ProvisionRefused) as error:
        run(state, config, apply=True, rebind_stale=True)
    assert error.value.code == "namespace_record_invalid"
    assert path.read_text() == "{}"


def test_cli_names_the_recovery_for_a_stale_record(monkeypatch, paths, capsys):
    state, config = paths
    stale_record(state)
    monkeypatch.setattr(script, "approved_selection", lambda: SELECTION)
    monkeypatch.setattr(script, "QdrantIngestion", factory())
    argv = ["--state-dir", str(state), "--ingestion-config", str(config), "--apply"]
    assert script.main(argv) == 2
    printed = json.loads(capsys.readouterr().out)
    assert printed == {
        "refused": "namespace_record_stale",
        "recovery": "--apply --rebind-stale",
    }
    assert script.parse_args(argv + ["--rebind-stale"]).rebind_stale is True


# --- round-2 review: a rebind must not leave old journal rows reported as active -------------


def journal_path(state):
    return state / "index" / "journal.json"


def write_journal(state, rows):
    path = journal_path(state)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_text(json.dumps(rows))
    os.chmod(path, 0o600)
    return path


def journal_row(owner, state, **extra):
    file_id = uuid4()
    return f"{owner}:{file_id}", {
        "key": f"{owner}:{file_id}",
        "owner_id": str(owner),
        "file_id": str(file_id),
        "state": state,
        "source_sha256": "a" * 64,
        "generation": "g-old",
        "point_ids": ["p1"],
        **extra,
    }


def test_apply_rebind_marks_every_active_or_inflight_row_of_the_owner_stale(paths):
    state, config = paths
    stale_record(state)
    other = uuid4()
    rows = dict(
        [
            journal_row(OWNER, "active"),
            journal_row(OWNER, "queued"),
            journal_row(OWNER, "indexing"),
            journal_row(OWNER, "failed"),
            journal_row(other, "active"),
        ]
    )
    path = write_journal(state, rows)
    report = run(state, config, apply=True, rebind_stale=True)
    assert report["journal_rows_rebound"] == 3
    assert "index_journal_marked_stale" in report["actions"]
    after = json.loads(path.read_text())
    assert path.stat().st_mode & 0o777 == 0o600
    for key, row in rows.items():
        if row["owner_id"] == str(OWNER) and row["state"] != "failed":
            assert after[key]["state"] == "stale"
            assert after[key]["stale_reason"] == "namespace_rebound"
            assert "point_ids" not in after[key]
        else:
            assert after[key] == row
    # Dry run on the now-current record reports nothing more to rebind.
    again = run(state, config, vectors_factory=factory(state="owned"))
    assert again["record"] == "current" and "journal_rows_rebound" not in again


def test_dry_run_rebind_counts_journal_rows_without_writing(paths):
    state, config = paths
    stale_record(state)
    path = write_journal(state, dict([journal_row(OWNER, "active")]))
    before = path.read_bytes()
    report = run(
        state, config, rebind_stale=True, vectors_factory=factory(state="owned")
    )
    assert report["journal_rows_rebound"] == 1
    assert report["actions"][-1] == "mark_index_journal_stale"
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("content", "code"),
    [
        ("not json", "index_journal_invalid"),
        ("[]", "index_journal_invalid"),
        ('{"k": 1}', "index_journal_invalid"),
    ],
)
def test_malformed_journal_refuses_the_rebind_before_any_change(paths, content, code):
    state, config = paths
    record = stale_record(state)
    record_before = record.read_bytes()
    path = journal_path(state)
    path.write_text(content)
    os.chmod(path, 0o600)
    with pytest.raises(script.ProvisionRefused) as error:
        run(state, config, apply=True, rebind_stale=True)
    assert error.value.code == code
    assert FakeVectors.instances == []
    assert record.read_bytes() == record_before
    assert path.read_text() == content


def test_symlinked_journal_refuses_the_rebind(paths, tmp_path):
    state, config = paths
    stale_record(state)
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps(dict([journal_row(OWNER, "active")])))
    journal_path(state).symlink_to(target)
    with pytest.raises(script.ProvisionRefused) as error:
        run(state, config, apply=True, rebind_stale=True)
    assert error.value.code == "index_journal_invalid"


def test_journal_of_a_current_record_is_never_touched(paths):
    state, config = paths
    run(state, config, apply=True)
    path = write_journal(state, dict([journal_row(OWNER, "active")]))
    before = path.read_bytes()
    report = run(
        state,
        config,
        apply=True,
        rebind_stale=True,
        vectors_factory=factory(state="owned"),
    )
    assert report["actions"] == ["collection_verified", "namespace_record_unchanged"]
    assert path.read_bytes() == before


@pytest.mark.asyncio
async def test_rebind_then_index_reembeds_the_file_into_the_new_collection(
    paths, tmp_path
):
    """Reviewer scenario: report indexed, selection changed, rebind, then /index the same file.

    The journal row even carries the generation the current selection would produce, so only
    the rebind's stale mark stops the old record from being returned unchanged.
    """
    from types import SimpleNamespace

    from src.application.services.harness_index import HarnessIndexService
    from src.application.services.ingestion_contract import plan_ingestion
    from src.infrastructure.artifact_store import ArtifactStore

    state, config = paths
    stale_record(state)
    store = ArtifactStore(tmp_path / "store")
    stored = store.put(
        OWNER,
        b"# Report\n\nBackup at 02:30.\n",
        name="report.md",
        kind="files",
        source="upload",
    )
    file_id = UUID(str(stored["id"]))

    class Vectors:
        def __init__(self):
            self.calls = []

        async def upsert(self, plan, batch):
            self.calls.append(("upsert", plan.collection_name))

        async def activate(self, plan, batch):
            self.calls.append("activate")
            return [point.point_id for point in plan.points]

    class Encoder:
        async def encode(self, plan):
            return SimpleNamespace(model_fingerprint=plan.model_fingerprint)

    def service(vectors):
        return HarnessIndexService(
            store,
            state,
            selection=SELECTION,
            encoder=Encoder(),
            vectors=vectors,
            namespace_id=OWNER,
        )

    first = service(Vectors())
    source = first._source(OWNER, file_id)
    plan = plan_ingestion(
        source, OWNER, OWNER, first._make_view(OWNER, source), SELECTION
    )
    write_journal(
        state,
        {
            f"{OWNER}:{file_id}": {
                "key": f"{OWNER}:{file_id}",
                "owner_id": str(OWNER),
                "file_id": str(file_id),
                "namespace_id": str(OWNER),
                "source_sha256": source["actual_sha256"],
                "generation": plan.generation,
                "state": "active",
                "point_ids": [str(point.point_id) for point in plan.points],
            }
        },
    )
    await asyncio.to_thread(run, state, config, apply=True, rebind_stale=True)

    vectors = Vectors()
    harness = service(vectors)
    assert (await harness.get_status(OWNER, file_id))["state"] == "stale"
    assert harness.status(OWNER)["active"] == 0
    result = await harness.index(OWNER, file_id)
    assert vectors.calls == [
        ("upsert", SELECTION["collection"]["collection_name"]),
        "activate",
    ]
    assert result["state"] == "active"
    assert result["collection_name"] == SELECTION["collection"]["collection_name"]
    assert harness.status(OWNER)["active"] == 1
