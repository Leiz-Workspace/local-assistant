"""Write a pinned image-model manifest (configs/image-model-<id>.json) from a download MANIFEST.json.

The download manifest lists the repository, the full revision and every file with its byte size
and SHA-256. This tool checks the local snapshot against it (exact sizes always, every SHA-256
with --verify-hashes), refuses any file that is not safetensors, JSON, text or a Jinja template,
and writes the manifest format that LocalImageBackend readiness reads (ADR-204, ADR-226). It
never downloads and never follows a symlink.
"""

import argparse
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

ALLOWED_SUFFIXES = (".json", ".safetensors", ".txt", ".jinja")
REVISION_CHARS = frozenset("0123456789abcdef")
CHUNK = 16 * 1024 * 1024


class ManifestError(Exception):
    """Carry one finite reason the manifest cannot be written."""


def read_download_manifest(path, skip=frozenset()):
    """Parse and validate the download manifest; return (repository, revision, files).

    ``skip`` names documentation files (for example README.md) that were downloaded but are
    neither loaded nor pinned; every other file must have an allowed suffix.
    """
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ManifestError("download_manifest_invalid")
    repository, revision = value.get("repository"), value.get("revision")
    if not isinstance(repository, str) or "/" not in repository:
        raise ManifestError("repository_invalid")
    if (
        not isinstance(revision, str)
        or len(revision) != 40
        or not set(revision) <= REVISION_CHARS
    ):
        raise ManifestError("revision_invalid")
    entries = value.get("files")
    if not isinstance(entries, list) or not entries:
        raise ManifestError("files_invalid")
    files = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ManifestError("file_entry_invalid")
        relative, size, digest = (
            entry.get("file"),
            entry.get("bytes"),
            entry.get("sha256"),
        )
        parts = relative.split("/") if isinstance(relative, str) else []
        if (
            not parts
            or relative.startswith("/")
            or any(part in ("", ".", "..") for part in parts)
            or relative in files
        ):
            raise ManifestError("file_path_invalid")
        if relative in skip:
            continue
        if not relative.endswith(ALLOWED_SUFFIXES):
            raise ManifestError("file_type_refused")
        if (
            type(size) is not int
            or size <= 0
            or not isinstance(digest, str)
            or len(digest) != 64
            or not set(digest) <= REVISION_CHARS
        ):
            raise ManifestError("file_entry_invalid")
        files[relative] = dict(bytes=size, sha256=digest)
    return repository, revision, files


def sha256_file(path):
    """Hash one regular file without following a symlink."""
    digest = hashlib.sha256()
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        while chunk := stream.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def check_snapshot(snapshot, files, verify_hashes):
    """Check every listed file is a regular non-symlink file of the pinned size (and hash)."""
    root = Path(snapshot)
    for relative, entry in files.items():
        path = root
        for part in relative.split("/"):
            path = path / part
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                raise ManifestError("snapshot_symlink")
        if not stat.S_ISREG(info.st_mode) or info.st_size != entry["bytes"]:
            raise ManifestError("snapshot_size_mismatch")
        if verify_hashes and sha256_file(path) != entry["sha256"]:
            raise ManifestError("snapshot_hash_mismatch")


def select_files(files, only):
    """Keep only the named files (all when none are named); a name not downloaded is refused."""
    if not only:
        return files
    if len(set(only)) != len(only) or not set(only) <= set(files):
        raise ManifestError("only_file_invalid")
    return {relative: files[relative] for relative in only}


def build(args):
    """Return the manifest document for the arguments."""
    repository, revision, files = read_download_manifest(
        args.download_manifest, skip=frozenset(args.skip)
    )
    files = select_files(files, args.only)
    try:
        check_snapshot(args.snapshot, files, args.verify_hashes)
    except FileNotFoundError:
        raise ManifestError("snapshot_file_missing") from None
    return dict(
        model_id=args.model_id,
        source=f"https://huggingface.co/{repository}",
        revision=revision,
        license=args.license,
        status=args.status,
        local_dir=args.local_dir,
        variant=args.variant,
        safety_checker=args.safety_checker,
        files=dict(sorted(files.items())),
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download-manifest", required=True)
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--model-id", required=True)
    parser.add_argument("--local-dir", required=True)
    parser.add_argument("--license", required=True)
    parser.add_argument("--status", required=True)
    parser.add_argument("--safety-checker", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--verify-hashes", action="store_true")
    parser.add_argument(
        "--variant", default="bf16 safetensors only (no pickle checkpoints)"
    )
    # Pin only these files (repeatable); by default every downloaded file is pinned.
    parser.add_argument("--only", action="append", default=[])
    # Downloaded documentation files that are never loaded, so never pinned (repeatable).
    parser.add_argument("--skip", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        document = build(args)
    except (ManifestError, OSError, ValueError) as error:
        code = error.args[0] if isinstance(error, ManifestError) else "manifest_failed"
        print(json.dumps({"ok": False, "code": code}))
        return 2
    try:
        descriptor = os.open(
            args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644
        )
    except OSError:
        print(json.dumps({"ok": False, "code": "output_exists"}))
        return 2
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(document, stream, indent=2)
        stream.write("\n")
    print(json.dumps({"ok": True, "files": len(document["files"])}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
