"""Write one private workspace configuration file that apps/api/storage/workspaces.py accepts.

Usage (from ai/):

    uv run --no-sync python scripts/aevra_workspace_config.py \\
        --owner-id OWNER_UUID --root /absolute/project --label "Project" \\
        --output /absolute/secrets/workspaces.json

The file is written owner-only (mode 0600, one hard link) through a temporary file in the same
directory, checked with the application's own loader, and only then published atomically. An
existing output is refused unless --replace is given; symlinks are never followed or replaced.
"""

import argparse
import json
import logging
import os
import secrets
import stat
import sys
from pathlib import Path
from uuid import UUID, uuid4

PROJECT = Path(__file__).resolve().parents[1]
if __package__ in (None, "") and str(PROJECT) not in sys.path:
    # Running the file directly puts only scripts/ on sys.path; the loader lives in the project.
    sys.path.insert(0, str(PROJECT))

LOGGER = logging.getLogger("aevra_workspace_config")
DESCRIPTION = "Private read-only workspace catalogue for the Aevra harness."
EXIT_OK, EXIT_REFUSED, EXIT_USAGE = 0, 1, 2


class ConfigRefused(Exception):
    """A finite refusal code; messages never contain file contents."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def parse_uuid(value):
    """Accept only a canonical lowercase UUID string so the file matches what is typed."""
    try:
        parsed = UUID(value)
    except (TypeError, ValueError, AttributeError):
        raise argparse.ArgumentTypeError("invalid UUID") from None
    if str(parsed) != value:
        raise argparse.ArgumentTypeError("UUID must be canonical lowercase")
    return parsed


def parser():
    result = argparse.ArgumentParser(
        description="Write an owner-only workspace configuration for the Aevra harness."
    )
    result.add_argument("--owner-id", required=True, type=parse_uuid)
    result.add_argument("--workspace-id", type=parse_uuid, default=None)
    result.add_argument("--root", required=True)
    result.add_argument("--label", required=True)
    result.add_argument("--output", required=True)
    result.add_argument("--replace", action="store_true")
    return result


def no_symlink_components(path, code):
    """Refuse a path whose any existing component is a symlink (the app opens with NO_SYMLINKS)."""
    current = Path("/")
    for part in Path(path).parts[1:]:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return
        except OSError:
            raise ConfigRefused(code + "_unavailable") from None
        if stat.S_ISLNK(info.st_mode):
            raise ConfigRefused(code + "_symlink")


def checked_root(root):
    """Require an existing absolute real directory without symlinked components.

    One trailing slash, which shell tab-completion adds to a directory, is dropped; any other
    non-normalized form ("..", ".", "//") is still refused.
    """
    if not isinstance(root, str) or not os.path.isabs(root):
        raise ConfigRefused("root_relative")
    if len(root) > 1 and root.endswith("/") and not root.endswith("//"):
        root = root[:-1]
    if os.path.normpath(root) != root or "//" in root:
        raise ConfigRefused("root_not_normalized")
    no_symlink_components(root, "root")
    try:
        info = os.lstat(root)
    except FileNotFoundError:
        raise ConfigRefused("root_missing") from None
    except OSError:
        raise ConfigRefused("root_unavailable") from None
    if not stat.S_ISDIR(info.st_mode):
        raise ConfigRefused("root_not_directory")
    return root


def checked_output(output, replace):
    """Require an absolute, non-symlink target in an existing real directory."""
    if not isinstance(output, str) or not os.path.isabs(output):
        raise ConfigRefused("output_relative")
    if os.path.normpath(output) != output or "//" in output:
        raise ConfigRefused("output_not_normalized")
    path = Path(output)
    no_symlink_components(str(path.parent), "output_parent")
    try:
        parent = os.lstat(path.parent)
    except OSError:
        raise ConfigRefused("output_parent_missing") from None
    if not stat.S_ISDIR(parent.st_mode):
        raise ConfigRefused("output_parent_missing")
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return path
    except OSError:
        raise ConfigRefused("output_unavailable") from None
    if stat.S_ISLNK(info.st_mode):
        raise ConfigRefused("output_symlink")
    if not replace:
        raise ConfigRefused("output_exists")
    if not stat.S_ISREG(info.st_mode):
        raise ConfigRefused("output_not_regular")
    return path


def render(owner_id, workspace_id, root, label):
    """Build the exact JSON shape the loader accepts, validated by the app's own spec type."""
    from src.application.services.workspace_policy import (
        WorkspaceAccessError,
        WorkspaceSpec,
    )

    try:
        WorkspaceSpec(owner_id, workspace_id, root, label)
    except WorkspaceAccessError as error:
        raise ConfigRefused(error.code) from None
    value = {
        "description": DESCRIPTION,
        "workspaces": [
            {
                "owner_id": str(owner_id),
                "workspace_id": str(workspace_id),
                "root": root,
                "name": label,
            }
        ],
    }
    raw = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(raw) > 32768:
        raise ConfigRefused("config_too_large")
    return raw


def write_config(output, raw, *, replace):
    """Write a private temporary file, verify it with the real loader, then publish atomically."""
    from apps.api.storage.workspaces import load_workspace_catalog

    directory = output.parent
    temporary = directory / f".{output.name}.{secrets.token_hex(8)}.tmp"
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    published = False
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            load_workspace_catalog(str(temporary))
        except Exception:
            raise ConfigRefused("config_rejected_by_loader") from None
        if replace:
            # rename(2) replaces the directory entry itself; a symlink target is never written.
            os.replace(temporary, output)
        else:
            try:
                # link(2) never overwrites, so a file created since the check is not clobbered.
                os.link(temporary, output, follow_symlinks=False)
            except FileExistsError:
                raise ConfigRefused("output_exists") from None
            os.unlink(temporary)
        published = True
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if not published:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
    info = os.lstat(output)
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise ConfigRefused("output_unsafe_after_write")


def replacement_workspace_id(output, owner_id, root, requested):
    """Keep the existing workspace identity when --replace rewrites one owner/root entry.

    Plan checkpoints, approvals and managers are keyed by workspace_id, so a replacement
    must never mint a new id for the same root or silently drop other configured entries.
    """
    from apps.api.storage.workspaces import load_workspace_catalog

    try:
        existing = load_workspace_catalog(str(output)).specifications
    except FileNotFoundError:
        return requested or uuid4()
    except Exception:
        raise ConfigRefused("existing_config_unreadable") from None
    if len(existing) != 1:
        raise ConfigRefused("replace_drops_workspaces")
    (current,) = existing
    if current.owner_id != owner_id or os.path.realpath(current.root) != root:
        raise ConfigRefused("replace_drops_workspaces")
    if requested is not None and requested != current.workspace_id:
        raise ConfigRefused("replace_changes_workspace_id")
    return current.workspace_id


def main(argv=None):
    """Write the configuration and return an exit code; refusals print one finite code."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        args = parser().parse_args(argv)
    except SystemExit as error:
        return EXIT_OK if error.code == 0 else EXIT_USAGE
    workspace_id = args.workspace_id
    try:
        root = checked_root(args.root)
        output = checked_output(args.output, args.replace)
        if args.replace:
            workspace_id = replacement_workspace_id(
                output, args.owner_id, root, args.workspace_id
            )
        elif workspace_id is None:
            workspace_id = uuid4()
        raw = render(args.owner_id, workspace_id, root, args.label)
        write_config(output, raw, replace=args.replace)
    except ConfigRefused as error:
        LOGGER.error("aevra_workspace_config_refused code=%s", error.code)
        return EXIT_REFUSED
    except OSError as error:
        LOGGER.error(
            "aevra_workspace_config_refused code=io_error errno=%s", error.errno
        )
        return EXIT_REFUSED
    LOGGER.info(
        "aevra_workspace_config_written workspace_id=%s output=%s",
        workspace_id,
        output,
    )
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
