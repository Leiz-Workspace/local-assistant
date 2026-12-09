# code.run venv (ADR-209 §5.6)

`requirements.in` lists the packages a `code.run` program may import, with lower bounds only. `requirements.lock` pins every transitive dependency with hashes. After changing `requirements.in`, regenerate the lock from `ai/` with `uv pip compile configs/code-venv/requirements.in --generate-hashes --python-version 3.12 --python-platform x86_64-manylinux_2_28 --only-binary :all: -o configs/code-venv/requirements.lock`, commit it, and rebuild the venv.

Build or rebuild the venv with `uv run --no-sync python scripts/setup_code_venv.py` (not as root). It installs the lock into `$ASSISTANT_CODE_VENV` (default `~/.local/share/aevra/code-venv`) on `/usr/bin/python3.12`, writes a manifest bound to the lock's SHA-256, makes the tree read-only and keeps the previous venv as `<target>.previous` for rollback. The server refuses a venv whose manifest does not match the committed lock (`venv_stale`).
