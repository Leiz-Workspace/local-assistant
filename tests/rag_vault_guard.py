"""Shared guard of the RAG tests: planted fake Vault files and an audit watch for Vault access.

Both RAG test files import this one module, so the process-wide audit hook below is registered
exactly once per pytest session.  Every value planted here is fake.
"""

import contextlib
import json
import os
import sys

ENV = (
    "ASSISTANT_RAG_DEPLOYMENT_ENABLED",
    "ASSISTANT_HARNESS_NAMESPACE_ID",
    "ASSISTANT_RAG_OWNER_ID",
    "ASSISTANT_INGESTION_CONFIG_FILE",
    "ASSISTANT_RAG_VAULT_SECRET_PATH",
    "QDRANT_API_KEY",
    "VAULT_TOKEN",
    "VAULT_INIT_FILE",
    "VAULT_ENV_FILE",
    "VAULT_CA_FILE",
)
VAULT_HELPER = "vault_static_secret"
VAULT_BOOTSTRAP_NAME = "vault-init.json"
PLANTED_ENV_KEY = "planted-fake-environment-qdrant-key-0123456789"
_VAULT_WATCHES: list[list] = []


def _vault_audit(event, args):
    """Record any import of the Vault helper or open of a Vault bootstrap file while watched."""
    if not _VAULT_WATCHES or not args:
        return
    if event == "import" and args[0] == VAULT_HELPER:
        seen = ("import", args[0])
    elif (
        event == "open"
        and isinstance(args[0], (str, bytes, os.PathLike))
        and os.path.basename(os.fsdecode(args[0])) == VAULT_BOOTSTRAP_NAME
    ):
        seen = ("open", os.fsdecode(args[0]))
    else:
        return
    for watch in _VAULT_WATCHES:
        watch.append(seen)


sys.addaudithook(_vault_audit)


@contextlib.contextmanager
def vault_watch():
    """Collect Vault helper imports and bootstrap-file opens made inside the block."""
    seen: list = []
    _VAULT_WATCHES.append(seen)
    try:
        yield seen
    finally:
        _VAULT_WATCHES.remove(seen)


def private(path, data, mode=0o600):
    """Write a private file the way an operator would."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    os.chmod(path, mode)
    return path


def plant_vault(monkeypatch, directory):
    """Plant every other plausible key source with fake values and drop any Vault token.

    The env file names ``VAULT_LOCAL_URL`` (a dead local port), the key the real helper reads,
    so a reintroduced helper call would get as far as reading the planted bootstrap file.  A fake
    ``QDRANT_API_KEY`` is planted too, so an environment fallback would also be caught.
    """
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    bootstrap = private(
        directory / VAULT_BOOTSTRAP_NAME,
        {"root_token": "planted-fake-root-token", "unseal_keys_b64": ["planted"]},
    )
    env_file = private(directory / "vault.env", "VAULT_LOCAL_URL=https://127.0.0.1:9\n")
    ca_file = private(directory / "ca.crt", "planted\n")
    monkeypatch.delenv("VAULT_TOKEN", raising=False)
    monkeypatch.setenv("VAULT_INIT_FILE", str(bootstrap))
    monkeypatch.setenv("VAULT_ENV_FILE", str(env_file))
    monkeypatch.setenv("VAULT_CA_FILE", str(ca_file))
    monkeypatch.setenv("ASSISTANT_RAG_VAULT_SECRET_PATH", "server/qdrant/admin")
    monkeypatch.setenv("QDRANT_API_KEY", PLANTED_ENV_KEY)
    monkeypatch.delitem(sys.modules, VAULT_HELPER, raising=False)
    return bootstrap
