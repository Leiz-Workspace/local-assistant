"""Test fail-closed RAG deployment readiness, namespace records and harness index activation."""

import ast
import asyncio
import json
import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from src.application.services import harness_index
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.harness_index import (
    HarnessIndexError,
    HarnessIndexService,
)
from src.infrastructure import qwen_embedding, rag_deployment
from tests.rag_vault_guard import (
    ENV,
    PLANTED_ENV_KEY,
    VAULT_BOOTSTRAP_NAME,
    VAULT_HELPER,
    plant_vault,
    private,
    vault_watch,
)

OWNER = UUID("00000000-0000-0000-0000-000000000001")
KEY = "k" * 40
SELECTION = json.loads(
    (
        Path(__file__).resolve().parents[1] / "configs/embedding-selected.json"
    ).read_text()
)
REAL_SELECTION_LOADER = rag_deployment.approved_selection


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    """Start every test with no operator environment and present (fake) model weights."""
    for name in ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(rag_deployment, "model_artifacts_present", lambda s: True)
    monkeypatch.setattr(rag_deployment, "approved_selection", lambda: SELECTION)


def provision(state, owner=OWNER, **changes):
    """Write a canonical record, optionally altered, into the harness state directory."""
    record = rag_deployment.namespace_record(SELECTION, owner)
    record.update(changes)
    return private(rag_deployment.namespace_record_path(state), record)


def config(tmp_path, owner=OWNER, **extra):
    """Write a private ingestion configuration with exactly owner_id and api_key."""
    return private(
        tmp_path / "secrets" / "ingestion.json",
        {"owner_id": str(owner), "api_key": KEY, **extra},
    )


def resources(namespace=OWNER):
    """Build inert resource doubles without network or Vault access."""
    files = SimpleNamespace(storage=SimpleNamespace(namespace_id=namespace))
    ingestion = SimpleNamespace(
        selection=SELECTION, encoder=object(), vectors=object(), files=files
    )
    return ingestion, object()


class Vectors:
    """Record construction and closing of the owned Qdrant adapter."""

    def __init__(self, *args):
        self.args = args
        self.closed = False

    async def close(self):
        self.closed = True


def test_shipped_selection_is_approved_and_deployable():
    """The approval-hash-pinned selection must pass the status check readiness requires."""
    real = REAL_SELECTION_LOADER()
    assert real["status"] == "selected_not_deployed"
    assert real["collection"] == SELECTION["collection"]


def test_readiness_is_explicitly_disabled_by_default(tmp_path):
    """Do not activate lifecycle services merely because injected adapters exist."""
    provision(tmp_path)
    ingestion, artifacts = resources()
    result = rag_deployment.assess_rag_readiness(ingestion, artifacts, tmp_path)
    assert not result.ready
    assert result.reasons == ("deployment_not_enabled",)
    assert result.namespace_id == OWNER


def test_readiness_reports_missing_prerequisites_without_secret_values(
    monkeypatch, tmp_path
):
    """Return stable refusal reasons and never read credentials while refused."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    result = rag_deployment.assess_rag_readiness(None, None, tmp_path)
    assert not result.ready
    assert set(result.reasons) == {
        "artifact_store_missing",
        "namespace_record_missing",
        "ingestion_service_missing",
    }


def test_readiness_rejects_foreign_namespace(monkeypatch, tmp_path):
    """Prevent a harness owner from adopting an ingestion resource in another namespace."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    provision(tmp_path)
    ingestion, artifacts = resources(uuid4())
    result = rag_deployment.assess_rag_readiness(ingestion, artifacts, tmp_path)
    assert not result.ready
    assert "namespace_owner_mismatch" in result.reasons


def test_assess_ready_reads_only_owner_checked_config(monkeypatch, tmp_path):
    """Enabled assessment succeeds only after the config owner matches the record."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    state = tmp_path / "state"
    provision(state)
    monkeypatch.setenv("ASSISTANT_INGESTION_CONFIG_FILE", str(config(tmp_path)))
    ingestion, artifacts = resources()
    result = rag_deployment.assess_rag_readiness(ingestion, artifacts, state)
    assert result.ready and result.reasons == ()


def test_factory_stays_disabled_without_database_or_flag(monkeypatch, tmp_path):
    """The harness deployment remains inert without an explicit deployment flag."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    deployment, readiness = rag_deployment.create_harness_rag(object(), tmp_path)
    assert deployment is None
    assert readiness.reasons == (
        "deployment_not_enabled",
        "namespace_record_missing",
        "ingestion_service_missing",
    )


def test_factory_rejects_foreign_owner_pin_before_reading_credentials(
    monkeypatch, tmp_path
):
    """Do not construct adapters or read secrets when a pin differs from the record."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    monkeypatch.setenv("ASSISTANT_RAG_OWNER_ID", str(uuid4()))
    provision(tmp_path)
    monkeypatch.setattr(rag_deployment, "QdrantIngestion", Vectors)
    deployment, readiness = rag_deployment.create_harness_rag(object(), tmp_path)
    assert deployment is None
    assert readiness.reasons == ("namespace_owner_mismatch",)


def test_factory_rejects_conflicting_namespace_pin(monkeypatch, tmp_path):
    """A namespace pin that disagrees with the record is refused."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    monkeypatch.setenv("ASSISTANT_HARNESS_NAMESPACE_ID", str(uuid4()))
    provision(tmp_path)
    _, readiness = rag_deployment.create_harness_rag(object(), tmp_path)
    assert readiness.reasons == ("namespace_owner_mismatch",)


def test_factory_rejects_malformed_pins(monkeypatch, tmp_path):
    """Malformed optional pins are refusals, not silently ignored values."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    monkeypatch.setenv("ASSISTANT_HARNESS_NAMESPACE_ID", "not-a-uuid")
    monkeypatch.setenv("ASSISTANT_RAG_OWNER_ID", "also-bad")
    provision(tmp_path)
    _, readiness = rag_deployment.create_harness_rag(object(), tmp_path)
    assert set(readiness.reasons) == {
        "namespace_missing_or_invalid",
        "owner_missing_or_invalid",
    }


@pytest.mark.asyncio
async def test_factory_ready_from_record_and_config_without_locked_env(
    monkeypatch, tmp_path
):
    """The stack locks ASSISTANT_HARNESS_*, so the record plus ingestion config must suffice."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    state = tmp_path / "state"
    provision(state)
    monkeypatch.setenv("ASSISTANT_INGESTION_CONFIG_FILE", str(config(tmp_path)))
    monkeypatch.setattr(rag_deployment, "QdrantIngestion", Vectors)
    deployment, readiness = rag_deployment.create_harness_rag(object(), state)
    assert readiness.ready and readiness.reasons == ()
    assert readiness.namespace_id == OWNER
    assert deployment.vectors.args == (SELECTION, OWNER, KEY)
    assert deployment.files.storage.namespace_id == OWNER
    assert KEY not in repr(readiness)
    assert "QDRANT_API_KEY" not in os.environ
    await deployment.shutdown()
    assert deployment.vectors.closed


def test_factory_refuses_config_owner_different_from_record(monkeypatch, tmp_path):
    """A record provisioned for one owner cannot be served with another owner's credentials."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    state = tmp_path / "state"
    provision(state)
    monkeypatch.setenv(
        "ASSISTANT_INGESTION_CONFIG_FILE", str(config(tmp_path, owner=uuid4()))
    )
    built = []
    monkeypatch.setattr(
        rag_deployment, "QdrantIngestion", lambda *a: built.append(a) or Vectors()
    )
    deployment, readiness = rag_deployment.create_harness_rag(object(), state)
    assert deployment is None and built == []
    assert readiness.reasons == ("namespace_owner_mismatch",)


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        (lambda p: os.chmod(p, 0o644), "ingestion_config_invalid"),
        (lambda p: p.unlink(), "ingestion_config_missing"),
        (
            lambda p: private(p, {"owner_id": str(OWNER), "api_key": "short"}),
            "ingestion_config_invalid",
        ),
        (
            lambda p: private(
                p, {"owner_id": str(OWNER), "api_key": KEY, "namespace": "x"}
            ),
            "ingestion_config_invalid",
        ),
        (lambda p: private(p, "{not json"), "ingestion_config_invalid"),
    ],
)
def test_factory_refuses_invalid_ingestion_config(monkeypatch, tmp_path, setup, reason):
    """Only an owner-only, exact-shape credential file is accepted."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    state = tmp_path / "state"
    provision(state)
    path = config(tmp_path)
    setup(path)
    monkeypatch.setenv("ASSISTANT_INGESTION_CONFIG_FILE", str(path))
    deployment, readiness = rag_deployment.create_harness_rag(object(), state)
    assert deployment is None
    assert readiness.reasons == (reason,)


def test_factory_refuses_relative_ingestion_config(monkeypatch, tmp_path):
    """A relative credential path is never resolved against the process directory."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    provision(tmp_path)
    monkeypatch.setenv("ASSISTANT_INGESTION_CONFIG_FILE", "ingestion.json")
    _, readiness = rag_deployment.create_harness_rag(object(), tmp_path)
    assert readiness.reasons == ("ingestion_config_invalid",)


def test_module_has_no_vault_fallback():
    """The app module keeps no Vault reader, no infra path and no sys.path mutation."""
    for name in ("_vault_secret", "INFRAS_SCRIPTS", "DEFAULT_VAULT_SECRET_PATH"):
        assert not hasattr(rag_deployment, name)
    source = Path(rag_deployment.__file__).read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert {"sys", VAULT_HELPER}.isdisjoint(imported)
    for marker in ("sys.path", VAULT_HELPER, "VAULT_TOKEN", VAULT_BOOTSTRAP_NAME):
        assert marker not in source


@pytest.mark.parametrize("helper_on_path", [False, True])
@pytest.mark.parametrize("config_value", [None, ""])
def test_factory_without_ingestion_config_never_touches_vault(
    monkeypatch, tmp_path, helper_on_path, config_value
):
    """No config means ingestion_config_missing; the planted Vault bootstrap stays unread."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    if config_value is not None:
        monkeypatch.setenv("ASSISTANT_INGESTION_CONFIG_FILE", config_value)
    state = tmp_path / "state"
    provision(state)
    plant_vault(monkeypatch, tmp_path / "vault")
    if helper_on_path:
        # Even with the real helper importable (the old PYTHONPATH workaround) it stays unused.
        monkeypatch.syspath_prepend(
            str(Path(rag_deployment.ROOT).parent / "infras" / "scripts")
        )
    built = []
    monkeypatch.setattr(
        rag_deployment, "QdrantIngestion", lambda *a: built.append(a) or Vectors()
    )
    path_before = list(sys.path)
    with vault_watch() as seen:
        deployment, readiness = rag_deployment.create_harness_rag(object(), state)
    # The planted QDRANT_API_KEY is not a fallback either: no adapter is built from it.
    assert os.environ["QDRANT_API_KEY"] == PLANTED_ENV_KEY
    assert deployment is None and built == []
    assert not readiness.ready
    assert readiness.reasons == ("ingestion_config_missing",)
    assert readiness.namespace_id == OWNER
    assert seen == []
    assert sys.path == path_before
    assert VAULT_HELPER not in sys.modules


def test_assess_without_ingestion_config_never_touches_vault(monkeypatch, tmp_path):
    """The readiness check reports the same finite code and reads no Vault material."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    state = tmp_path / "state"
    provision(state)
    plant_vault(monkeypatch, tmp_path / "vault")
    ingestion, artifacts = resources()
    path_before = list(sys.path)
    with vault_watch() as seen:
        result = rag_deployment.assess_rag_readiness(ingestion, artifacts, state)
    assert not result.ready
    assert result.reasons == ("ingestion_config_missing",)
    assert seen == [] and sys.path == path_before
    assert VAULT_HELPER not in sys.modules


def test_vault_watch_sees_a_bootstrap_open(monkeypatch, tmp_path):
    """Guard the guard: opening a planted bootstrap file inside the watch is recorded."""
    bootstrap = plant_vault(monkeypatch, tmp_path / "vault")
    with vault_watch() as seen:
        with open(bootstrap, "rb"):
            pass
    assert seen == [("open", str(bootstrap))]


def test_planted_vault_reaches_the_bootstrap_through_the_real_helper(
    monkeypatch, tmp_path
):
    """Guard the plant: the real helper accepts the planted env file and reads the bootstrap.

    So a reintroduced helper call in the app would open the planted bootstrap file and the
    watch above would record it, instead of the helper failing early on an unusable env file.
    """
    scripts = Path(rag_deployment.ROOT).parent / "infras" / "scripts"
    if not (scripts / f"{VAULT_HELPER}.py").is_file():
        pytest.skip("infras/scripts/vault_static_secret.py is not checked out here")
    bootstrap = plant_vault(monkeypatch, tmp_path / "vault")
    monkeypatch.syspath_prepend(str(scripts))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    with vault_watch() as seen:
        helper = __import__(VAULT_HELPER)
        connection = helper.load_vault_connection()
    assert connection.endpoint == "https://127.0.0.1:9"
    assert ("open", str(bootstrap)) in seen and ("import", VAULT_HELPER) in seen


def test_qdrant_key_reads_only_the_owner_checked_config(monkeypatch, tmp_path):
    """The key comes from the config file of the record owner and from nowhere else."""
    plant_vault(monkeypatch, tmp_path / "vault")
    with vault_watch() as seen:
        with pytest.raises(rag_deployment.RagConfigurationError) as missing:
            rag_deployment.qdrant_key(OWNER)
        monkeypatch.setenv(
            "ASSISTANT_INGESTION_CONFIG_FILE", str(config(tmp_path / "other", uuid4()))
        )
        with pytest.raises(rag_deployment.RagConfigurationError) as foreign:
            rag_deployment.qdrant_key(OWNER)
        monkeypatch.setenv("ASSISTANT_INGESTION_CONFIG_FILE", str(config(tmp_path)))
        key = rag_deployment.qdrant_key(OWNER)
    assert missing.value.code == "ingestion_config_missing"
    assert foreign.value.code == "namespace_owner_mismatch"
    assert key == KEY
    assert KEY not in str(missing.value) + str(foreign.value)
    # The planted environment key is never used as a fallback.
    assert os.environ["QDRANT_API_KEY"] == PLANTED_ENV_KEY
    assert PLANTED_ENV_KEY not in str(missing.value) + str(foreign.value)
    assert seen == []


@pytest.mark.parametrize("legacy_value", [None, "", "planted/fake/legacy-secret-path"])
def test_missing_config_names_the_removed_vault_path_setting(
    monkeypatch, tmp_path, caplog, legacy_value
):
    """A leftover ASSISTANT_RAG_VAULT_SECRET_PATH is named as ignored, its value never logged."""
    if legacy_value is not None:
        monkeypatch.setenv("ASSISTANT_RAG_VAULT_SECRET_PATH", legacy_value)
    caplog.set_level(logging.WARNING, logger=rag_deployment.__name__)
    with vault_watch() as seen:
        with pytest.raises(rag_deployment.RagConfigurationError) as missing:
            rag_deployment.qdrant_key(OWNER)
        monkeypatch.setenv("ASSISTANT_INGESTION_CONFIG_FILE", str(config(tmp_path)))
        assert rag_deployment.qdrant_key(OWNER) == KEY
    assert missing.value.code == "ingestion_config_missing"
    expected = (
        [
            "harness_rag_removed_setting_ignored "
            "name=ASSISTANT_RAG_VAULT_SECRET_PATH use=ASSISTANT_INGESTION_CONFIG_FILE"
        ]
        if legacy_value
        else []
    )
    assert caplog.messages == expected
    assert "planted/fake" not in caplog.text
    assert seen == []


def test_assess_refuses_config_owner_different_from_record(monkeypatch, tmp_path):
    """The readiness check applies the same owner check as the factory."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    state = tmp_path / "state"
    provision(state)
    monkeypatch.setenv(
        "ASSISTANT_INGESTION_CONFIG_FILE", str(config(tmp_path, owner=uuid4()))
    )
    ingestion, artifacts = resources()
    result = rag_deployment.assess_rag_readiness(ingestion, artifacts, state)
    assert result.reasons == ("namespace_owner_mismatch",)


def test_assess_names_an_unexpected_credential_failure_without_vault(
    monkeypatch, tmp_path
):
    """An unexpected error while reading the config is a generic code, not a Vault code."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    state = tmp_path / "state"
    provision(state)
    monkeypatch.setenv("ASSISTANT_INGESTION_CONFIG_FILE", str(config(tmp_path)))

    def broken(path):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(rag_deployment, "read_ingestion_credentials", broken)
    ingestion, artifacts = resources()
    result = rag_deployment.assess_rag_readiness(ingestion, artifacts, state)
    assert result.reasons == ("rag_configuration_unavailable",)


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (lambda path: os.chmod(path, 0o640), "namespace_record_invalid"),
        (lambda path: private(path, "[]"), "namespace_record_invalid"),
        (
            lambda path: private(
                path,
                {
                    **rag_deployment.namespace_record(SELECTION, OWNER),
                    "owner_id": "{%s}" % OWNER,
                    "namespace_id": "{%s}" % OWNER,
                },
            ),
            "namespace_record_invalid",
        ),
        (
            lambda path: private(
                path, {**rag_deployment.namespace_record(SELECTION, OWNER), "x": 1}
            ),
            "namespace_record_invalid",
        ),
        (
            lambda path: private(
                path,
                {
                    **rag_deployment.namespace_record(SELECTION, OWNER),
                    "namespace_id": str(uuid4()),
                },
            ),
            "namespace_owner_mismatch",
        ),
        (
            lambda path: private(
                path,
                {
                    **rag_deployment.namespace_record(SELECTION, OWNER),
                    "collection_name": "la_chunks_other_v1",
                },
            ),
            "namespace_record_stale",
        ),
    ],
)
def test_factory_refuses_invalid_namespace_record(
    monkeypatch, tmp_path, mutate, reason
):
    """Broken, foreign or stale records never yield a namespace."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    mutate(provision(tmp_path))
    deployment, readiness = rag_deployment.create_harness_rag(object(), tmp_path)
    assert deployment is None
    assert readiness.reasons == (reason,)
    assert readiness.namespace_id is None


def test_factory_refuses_symlinked_record(monkeypatch, tmp_path):
    """A record reached through a final symlink is not trusted."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    real = provision(tmp_path / "elsewhere")
    link = rag_deployment.namespace_record_path(tmp_path / "state")
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    _, readiness = rag_deployment.create_harness_rag(object(), tmp_path / "state")
    assert readiness.reasons == ("namespace_record_invalid",)


def test_factory_reports_missing_state_weights_and_approval(monkeypatch, tmp_path):
    """Secret-free prerequisites are reported together before any credential read."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    monkeypatch.setattr(rag_deployment, "model_artifacts_present", lambda s: False)
    _, readiness = rag_deployment.create_harness_rag(None, None)
    assert readiness.reasons == (
        "artifact_store_missing",
        "state_dir_missing",
        "qwen_artifacts_missing",
    )

    def unapproved():
        raise rag_deployment.RagConfigurationError("qwen_model_approval_invalid")

    monkeypatch.setattr(rag_deployment, "approved_selection", unapproved)
    provision(tmp_path)
    _, readiness = rag_deployment.create_harness_rag(object(), tmp_path)
    assert readiness.reasons == ("qwen_model_approval_invalid",)


def test_model_artifacts_present_checks_size_and_names(tmp_path):
    """Weights must exist with approved sizes; unsafe names never resolve outside the cache."""
    candidate = {
        "id": "qwen-test",
        "artifacts": [{"local": "a.bin", "bytes": 3}, {"local": "b.json", "bytes": 2}],
    }
    selection = {"candidate": candidate}
    assert not qwen_embedding.model_artifacts_present(selection, tmp_path)
    (tmp_path / "qwen-test").mkdir()
    (tmp_path / "qwen-test" / "a.bin").write_bytes(b"abc")
    (tmp_path / "qwen-test" / "b.json").write_bytes(b"{")
    assert not qwen_embedding.model_artifacts_present(selection, tmp_path)
    (tmp_path / "qwen-test" / "b.json").write_bytes(b"{}")
    assert qwen_embedding.model_artifacts_present(selection, tmp_path)
    candidate["id"] = "../qwen-test"
    assert not qwen_embedding.model_artifacts_present(selection, tmp_path)
    candidate["id"] = "qwen-test"
    candidate["artifacts"] = []
    assert not qwen_embedding.model_artifacts_present(selection, tmp_path)


class IndexVectors:
    """Fake ingestion adapter that records staged and activated generations."""

    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail

    async def upsert(self, plan, batch):
        self.calls.append("upsert")
        return [point.point_id for point in plan.points]

    async def activate(self, plan, batch):
        self.calls.append("activate")
        if self.fail == "activate":
            raise StoragePolicyError("ingestion_vector_verification_failed", 503)
        if self.fail == "partial":
            return [plan.points[0].point_id]
        return [point.point_id for point in plan.points]


class IndexEncoder:
    async def encode(self, plan):
        return SimpleNamespace(model_fingerprint=plan.model_fingerprint)


def index_case(tmp_path, vectors, *, digest="a" * 64):
    """Build an index service around a fake plan without Qdrant or Qwen."""
    service = HarnessIndexService(
        object(),
        tmp_path,
        selection=SELECTION,
        encoder=IndexEncoder(),
        vectors=vectors,
        namespace_id=OWNER,
    )
    service._source = lambda owner, file_id: {"sha256": digest}
    file_id = uuid4()
    plan = SimpleNamespace(
        owner_id=OWNER,
        file_id=file_id,
        source_sha256="a" * 64,
        model_fingerprint="m",
        points=(SimpleNamespace(point_id=uuid4()), SimpleNamespace(point_id=uuid4())),
    )
    record = {
        "key": f"{OWNER}:{file_id}",
        "owner_id": str(OWNER),
        "file_id": str(file_id),
        "generation": "g1",
        "state": "queued",
    }
    return service, plan, record


@pytest.mark.asyncio
async def test_index_run_activates_before_reporting_active(tmp_path):
    """Retrieval filters on active points, so indexing must activate the staged generation."""
    vectors = IndexVectors()
    service, plan, record = index_case(tmp_path, vectors)
    result = await service._run(plan, None, record)
    assert vectors.calls == ["upsert", "activate"]
    assert result["state"] == "active"
    assert result["point_ids"] == [str(point.point_id) for point in plan.points]
    stored = await service.journal.get(OWNER, plan.file_id)
    assert stored["state"] == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fail", "code"),
    [("activate", "index_failed"), ("partial", "index_activation_incomplete")],
)
async def test_index_run_fails_closed_when_activation_fails(tmp_path, fail, code):
    """A failed or partial activation is never journaled as active."""
    vectors = IndexVectors(fail)
    service, plan, record = index_case(tmp_path, vectors)
    assert len(plan.points) > 1, "partial activation needs more than one point"
    with pytest.raises(HarnessIndexError) as error:
        await service._run(plan, None, record)
    assert (error.value.code, error.value.status) == (code, 503)
    assert vectors.calls == ["upsert", "activate"]
    stored = await service.journal.get(OWNER, plan.file_id)
    assert stored["state"] == "failed"
    assert not stored.get("point_ids")


@pytest.mark.asyncio
async def test_index_run_does_not_activate_changed_source(tmp_path):
    """A source that changed after staging is never activated."""
    vectors = IndexVectors()
    service, plan, record = index_case(tmp_path, vectors, digest="b" * 64)
    with pytest.raises(HarnessIndexError) as error:
        await service._run(plan, None, record)
    assert error.value.code == "index_source_changed"
    assert vectors.calls == ["upsert"]
    assert (await service.journal.get(OWNER, plan.file_id))["state"] == "failed"


@pytest.mark.asyncio
async def test_index_run_cancellation_is_recorded(tmp_path):
    """Cancelling during activation records cancellation instead of an active state."""
    gate = asyncio.Event()

    class Slow(IndexVectors):
        async def activate(self, plan, batch):
            gate.set()
            await asyncio.sleep(30)

    service, plan, record = index_case(tmp_path, Slow())
    task = asyncio.create_task(service._run(plan, None, record))
    await gate.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await service.journal.get(OWNER, plan.file_id))["state"] == "cancelled"


@pytest.mark.asyncio
async def test_index_search_uses_fenced_retrieval(monkeypatch, tmp_path):
    """search delegates to the retrieval fences instead of a missing adapter method."""
    seen = []

    class Retrieval:
        def __init__(self, index):
            seen.append(index)

        @asynccontextmanager
        async def operation(self, owner, query, *, top_k=5, file_ids=None):
            yield {"hits": [], "content_trust": "untrusted"}, ()

    monkeypatch.setattr(harness_index, "HarnessRetrievalService", Retrieval)
    service, _, _ = index_case(tmp_path, IndexVectors())
    assert await service.search(OWNER, "query") == {
        "hits": [],
        "content_trust": "untrusted",
    }
    await service.search(OWNER, "again")
    assert seen == [service]

    class Failing(Retrieval):
        @asynccontextmanager
        async def operation(self, owner, query, *, top_k=5, file_ids=None):
            raise StoragePolicyError("retrieval_busy", 429)
            yield

    service._retrieval = Failing(service)
    with pytest.raises(HarnessIndexError) as error:
        await service.search(OWNER, "query")
    assert (error.value.code, error.value.status) == ("retrieval_busy", 429)


@pytest.mark.asyncio
async def test_retrieval_skips_evicted_artifact_and_keeps_other_hits(tmp_path):
    """A vector whose artifact was evicted is skipped; other fenced hits still return."""
    service, _, _ = index_case(tmp_path, IndexVectors())
    gone, kept = uuid4(), uuid4()
    for file_id in (gone, kept):
        await service.journal.put(
            {
                "key": f"{OWNER}:{file_id}",
                "owner_id": str(OWNER),
                "file_id": str(file_id),
                "state": "active",
                "source_sha256": "a" * 64,
                "generation": "g1",
            },
        )

    def source(owner, file_id):
        if file_id == gone:
            raise HarnessIndexError("file_not_found", 404)
        return {"actual_sha256": "a" * 64}

    service._source = source
    sizes = []
    service._make_view = lambda owner, row, max_bytes: (
        sizes.append(max_bytes) or {"chunks": [{"id": "c1", "text": "kept"}]}
    )
    retrieval = harness_index.HarnessRetrievalService.__new__(
        harness_index.HarnessRetrievalService
    )
    retrieval.index, retrieval.closing = service, False
    retrieval._admission = asyncio.Lock()

    class Encoder:
        async def encode(self, query):
            return [0.0]

    class Vectors:
        async def search(self, owner, namespace, vector, *, top_k, file_ids):
            return [
                {
                    "score": 0.9,
                    "payload": {
                        "file_id": str(file_id),
                        "source_sha256": "a" * 64,
                        "index_generation": "g1",
                        "chunk_id": "c1",
                    },
                }
                for file_id in (gone, kept)
            ]

    retrieval.encoder, retrieval.vectors = Encoder(), Vectors()
    async with retrieval.operation(OWNER, "query") as (result, _):
        assert [hit["file_id"] for hit in result["hits"]] == [str(kept)]
    # Rows without chunk_max_bytes (indexed before the ladder) rebuild at 2048 bytes.
    assert sizes == [2048]

    def broken(owner, file_id):
        raise HarnessIndexError("index_source_too_large", 413)

    service._source = broken
    with pytest.raises(HarnessIndexError):
        async with retrieval.operation(OWNER, "query"):
            pass


@pytest.mark.asyncio
async def test_real_artifact_view_passes_the_ingestion_contract(tmp_path):
    """A real ArtifactStore upload produces a view plan_ingestion accepts (live regression).

    The route passes the file id as a UUID; the view must still expose it as text and use the
    access scope the contract recomputes from the source identity.
    """
    from src.application.services.ingestion_contract import plan_ingestion
    from src.infrastructure.artifact_store import ArtifactStore

    store = ArtifactStore(tmp_path / "state")
    text = "# Bảo trì\n\nSao lưu Postgres lúc 02:30 mỗi đêm.\n" * 3
    row = store.put(
        OWNER, text.encode(), name="quy-trinh.md", kind="files", source="upload"
    )
    service = HarnessIndexService(
        store,
        tmp_path / "index",
        selection=SELECTION,
        encoder=IndexEncoder(),
        vectors=IndexVectors(),
        namespace_id=OWNER,
    )
    file_id = UUID(str(row["id"]))
    source = service._source(OWNER, file_id)
    view = service._make_view(OWNER, source)
    assert view["file_id"] == str(file_id)
    assert view["chunks"], "the markdown body must produce chunks"
    plan = plan_ingestion(source, OWNER, OWNER, view, SELECTION)
    assert plan.file_id == file_id and plan.points
    with pytest.raises(HarnessIndexError) as error:
        service._make_view(OWNER, dict(source, id="not-a-uuid"))
    assert error.value.code == "index_input_invalid"


def document_service(tmp_path):
    from src.infrastructure.artifact_store import ArtifactStore

    store = ArtifactStore(tmp_path / "state")
    service = HarnessIndexService(
        store,
        tmp_path / "index",
        selection=SELECTION,
        encoder=IndexEncoder(),
        vectors=IndexVectors(),
        namespace_id=OWNER,
    )
    return store, service


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["hopdong.pdf", "hopdong.docx", "bang.xlsx", "slide.pptx"]
)
async def test_index_refuses_a_broken_document_through_the_verifier(tmp_path, name):
    """PDF and Office files are indexed now; bytes that are not that type are refused."""
    store, service = document_service(tmp_path)
    row = store.put(
        OWNER, b"%PDF-1.7 not read", name=name, kind="files", source="upload"
    )
    with pytest.raises(HarnessIndexError) as error:
        await service.index(OWNER, UUID(str(row["id"])))
    assert error.value.status in (413, 415, 422)
    assert error.value.code != "index_type_unsupported"
    assert set(service.status(OWNER)["supported_types"]) >= {
        "pdf",
        "docx",
        "xlsx",
        "pptx",
    }


@pytest.mark.asyncio
async def test_index_still_refuses_types_without_a_reader(tmp_path):
    store, service = document_service(tmp_path)
    row = store.put(
        OWNER, b"\x89PNG fake", name="anh.png", kind="files", source="upload"
    )
    with pytest.raises(HarnessIndexError) as error:
        await service.index(OWNER, UUID(str(row["id"])))
    assert (error.value.code, error.value.status) == ("index_type_unsupported", 415)


needs_sandbox = pytest.mark.skipif(
    not __import__("shutil").which("bwrap"), reason="needs the bwrap sandbox"
)


@needs_sandbox
@pytest.mark.asyncio
async def test_docx_upload_is_indexed_through_the_sandboxed_reader(tmp_path):
    """Live audit: /index refused DOCX/PDF/XLSX/PPTX although RAG reported ready."""
    import io

    from docx import Document

    document = Document()
    document.add_heading("Quy trình sao lưu", 1)
    document.add_paragraph("Sao lưu Postgres lúc 02:30 mỗi đêm, giữ bản sao 14 ngày.")
    buffer = io.BytesIO()
    document.save(buffer)
    store, service = document_service(tmp_path)
    row = store.put(
        OWNER, buffer.getvalue(), name="quy-trinh.docx", kind="files", source="upload"
    )
    result = await service.index(OWNER, UUID(str(row["id"])))
    assert result["state"] == "active"
    view = service._make_view(OWNER, service._source(OWNER, UUID(str(row["id"]))))
    assert view["processor"] == "harness-docx-v1"
    assert any("02:30" in chunk["text"] for chunk in view["chunks"])
    # A second view of the same digest comes from the cache, not another sandbox run.
    assert len(service._texts) == 1


def stored_case(tmp_path, vectors):
    """Store one markdown file and build a real-view index service around fake adapters."""
    from src.infrastructure.artifact_store import ArtifactStore

    store = ArtifactStore(tmp_path / "state")
    row = store.put(
        OWNER,
        b"# Report\n\nBackup at 02:30.\n",
        name="report.md",
        kind="files",
        source="upload",
    )
    service = HarnessIndexService(
        store,
        tmp_path / "index",
        selection=SELECTION,
        encoder=IndexEncoder(),
        vectors=vectors,
        namespace_id=OWNER,
    )
    return service, UUID(str(row["id"]))


@pytest.mark.asyncio
async def test_active_row_of_another_collection_is_stale_and_reembedded(tmp_path):
    """A row embedded under an older collection or model is never reused (round-2 review).

    Even when the provisioning script could not mark the journal (for example the app was
    running and rewrote it), the recorded binding and generation force a fresh embedding.
    """
    vectors = IndexVectors()
    service, file_id = stored_case(tmp_path, vectors)
    source = service._source(OWNER, file_id)
    await service.journal.put(
        {
            "key": f"{OWNER}:{file_id}",
            "owner_id": str(OWNER),
            "file_id": str(file_id),
            "source_sha256": source["actual_sha256"],
            "generation": "older-generation",
            "collection_name": "older_collection",
            "model_fingerprint": "0" * 64,
            "state": "active",
        }
    )
    assert (await service.get_status(OWNER, file_id))["state"] == "stale"
    status = service.status(OWNER)
    assert (status["active"], status["stale"]) == (0, 1)
    result = await service.index(OWNER, file_id)
    assert vectors.calls == ["upsert", "activate"]
    assert result["state"] == "active"
    assert result["collection_name"] == SELECTION["collection"]["collection_name"]
    assert result["model_fingerprint"] == SELECTION["collection"]["model_fingerprint"]
    assert service.status(OWNER)["active"] == 1


@pytest.mark.asyncio
async def test_legacy_row_without_binding_is_reembedded_when_generation_differs(
    tmp_path,
):
    vectors = IndexVectors()
    service, file_id = stored_case(tmp_path, vectors)
    source = service._source(OWNER, file_id)
    await service.journal.put(
        {
            "key": f"{OWNER}:{file_id}",
            "owner_id": str(OWNER),
            "file_id": str(file_id),
            "source_sha256": source["actual_sha256"],
            "generation": "older-generation",
            "state": "active",
        }
    )
    await service.index(OWNER, file_id)
    assert vectors.calls == ["upsert", "activate"]


@pytest.mark.asyncio
async def test_current_row_is_reused_and_a_legacy_row_gets_its_binding(tmp_path):
    """Same source and generation: no new embedding; a legacy row records its binding once."""
    from src.application.services.ingestion_contract import plan_ingestion

    vectors = IndexVectors()
    service, file_id = stored_case(tmp_path, vectors)
    source = service._source(OWNER, file_id)
    plan = plan_ingestion(
        source, OWNER, OWNER, service._make_view(OWNER, source), SELECTION
    )
    await service.journal.put(
        {
            "key": f"{OWNER}:{file_id}",
            "owner_id": str(OWNER),
            "file_id": str(file_id),
            "source_sha256": source["actual_sha256"],
            "generation": plan.generation,
            "state": "active",
        }
    )
    # Until index() proves the binding, status must not claim the legacy row is active.
    unverified = await service.get_status(OWNER, file_id)
    assert (unverified["state"], unverified["stale_reason"]) == (
        "stale",
        "binding_unverified",
    )
    assert (service.status(OWNER)["active"], service.status(OWNER)["stale"]) == (0, 1)
    result = await service.index(OWNER, file_id)
    assert vectors.calls == []
    assert result["collection_name"] == SELECTION["collection"]["collection_name"]
    stored = await service.journal.get(OWNER, file_id)
    assert stored["model_fingerprint"] == SELECTION["collection"]["model_fingerprint"]
    assert service.status(OWNER)["active"] == 1
