"""Write a private voice manifest from the pinned B3 template and existing artifacts, never modifying them."""

import argparse
import hashlib
import json
import logging
import os
import re
import stat
import sys
from pathlib import Path

LOGGER = logging.getLogger(__name__)
PROJECT = Path(__file__).resolve().parents[1]
TEMPLATE = PROJECT / "data/backups/d74-main-integration-adr178/manifest-template.json"
TEMPLATE_SHA256 = "0d3f371bc3fc12bbebb7d952a35eb78f4a82fe872b278b6925bb1461fe1f839a"
PROTECTED = PROJECT / "data/backups"
MAX_TEMPLATE = 16 * 1024**2
CODE = re.compile(r"voice_[a-z_]{1,48}")
# Voice code that must be bound even when it postdates the B3 template.
VOICE_SOURCES = (
    "src/infrastructure/voice/*.py",
    "src/application/ports/voice.py",
    "src/application/services/voice_pipeline.py",
    "src/application/services/voice_session.py",
    "src/application/services/gpu_admission.py",
    "apps/harness/voice.py",
    "scripts/voice_manifest.py",
)
# Evidence-only template entries; the product runtime never imports them.
NON_RUNTIME = {"tests", "benchmarks", "docs"}
PURPOSE_ARGUMENTS = {"product": "personal_local_product"}
DESCRIPTION = (
    "Personal local voice manifest (dictation and read-aloud) written by "
    "scripts/voice_manifest.py from the pinned B3 template; artifacts fully hashed at write time."
)


class ManifestRefused(ValueError):
    """Report one finite refusal code without file contents or secrets."""


def voice_manifest():
    """Import the runtime manifest validator, adding the project root when run as a file."""
    if str(PROJECT) not in sys.path:
        sys.path.insert(0, str(PROJECT))
    from src.infrastructure.voice import manifest

    return manifest


def read_template(path, expected_sha):
    """Read the bounded template without following links and refuse any changed byte."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise ManifestRefused("voice_template_unreadable") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_TEMPLATE:
            raise ManifestRefused("voice_template_unreadable")
        raw = os.read(descriptor, MAX_TEMPLATE + 1)
    finally:
        os.close(descriptor)
    if hashlib.sha256(raw).hexdigest() != expected_sha:
        raise ManifestRefused("voice_template_changed")
    try:
        value = json.loads(raw)
    except ValueError:
        raise ManifestRefused("voice_template_invalid") from None
    manifest = voice_manifest()
    if (
        type(value) is not dict
        or value.get("pins") != manifest.PINS
        or type(value.get("paths")) is not dict
        or set(value["paths"]) != manifest.PATHS
        or type(value.get("inventory")) is not dict
        or not value["inventory"]
        or type(value.get("source_sha256")) is not dict
        or type(value.get("reading_binding")) is not dict
    ):
        raise ManifestRefused("voice_template_invalid")
    return value


def safe_relative(name):
    """Reject absolute or parent-escaping relative names from the template."""
    if type(name) is not str:
        raise ManifestRefused("voice_template_path")
    relative = Path(name)
    if not relative.parts or relative.is_absolute() or ".." in relative.parts:
        raise ManifestRefused("voice_template_path")
    return relative


def hash_artifact(path, expected):
    """Fully hash one regular artifact read-only and return its stat signature if unchanged."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise ManifestRefused("voice_artifact_changed") from None
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_size != expected["bytes"]:
            raise ManifestRefused("voice_artifact_changed")
        digest = hashlib.sha256()
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            while chunk := stream.read(8 * 1024**2):
                digest.update(chunk)
        after = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    signature = voice_manifest().stat_signature
    if (
        digest.hexdigest() != expected["sha256"]
        or signature(before) != signature(after)
        or os.lstat(path).st_ino != after.st_ino
    ):
        raise ManifestRefused("voice_artifact_changed")
    return dict(sha256=expected["sha256"], **signature(after))


def hash_inventory(inventory):
    """Re-hash every template artifact and add the stat signatures Prepare compares (ADR-201 D4)."""
    result = {}
    for directory, entries in inventory.items():
        base = Path(directory)
        if (
            type(directory) is not str
            or not base.is_absolute()
            or base.is_symlink()
            or not base.is_dir()
            or type(entries) is not dict
        ):
            raise ManifestRefused("voice_inventory_root")
        actual = {
            str(path.relative_to(base))
            for path in base.rglob("*")
            if path.is_file() or path.is_symlink()
        }
        if actual != set(entries):
            raise ManifestRefused("voice_inventory_set_changed")
        rows = {}
        for name in sorted(entries):
            info = entries[name]
            path = base / safe_relative(name)
            if type(info) is not dict:
                raise ManifestRefused("voice_template_invalid")
            if "target" in info:
                if not path.is_symlink() or os.readlink(path) != info["target"]:
                    raise ManifestRefused("voice_inventory_link")
                rows[name] = {"target": info["target"]}
            else:
                rows[name] = hash_artifact(path, info)
        result[directory] = rows
    return result


def source_set(template_sources, project):
    """Hash the template's runtime source names plus current voice code, limited to files present under project."""
    names = {
        str(relative)
        for relative in map(safe_relative, template_sources)
        if relative.parts[0] not in NON_RUNTIME
    }
    for pattern in VOICE_SOURCES:
        names.update(str(p.relative_to(project)) for p in project.glob(pattern))
    file_sha = voice_manifest().file_sha
    return {
        name: file_sha(project / name)
        for name in sorted(names)
        if (project / name).is_file() and not (project / name).is_symlink()
    }


def build_manifest(
    purpose,
    *,
    template=TEMPLATE,
    expected_sha=TEMPLATE_SHA256,
    project=PROJECT,
):
    """Build the manifest value: pins, paths and reading binding copied, artifacts and sources re-hashed."""
    if purpose not in PURPOSE_ARGUMENTS:
        raise ManifestRefused("voice_manifest_purpose")
    value = read_template(template, expected_sha)
    purpose_name = PURPOSE_ARGUMENTS[purpose]
    return dict(
        description=DESCRIPTION,
        purpose=purpose_name,
        production_activation=voice_manifest().PURPOSES[purpose_name],
        pins=value["pins"],
        paths=value["paths"],
        inventory=hash_inventory(value["inventory"]),
        source_sha256=source_set(value["source_sha256"], Path(project)),
        reading_binding=value["reading_binding"],
        template_sha256=expected_sha,
        integrity="stat_signature_v1",
    )


def check_output(path, value, template):
    """Refuse targets inside protected artifact trees or in directories other users can write."""
    target = Path(path).absolute()
    parent = target.parent.resolve()
    resolved = parent / target.name
    protected = [PROTECTED.resolve(), Path(template).resolve().parent]
    protected += [Path(root).resolve() for root in value["inventory"]]
    if any(resolved.is_relative_to(root) for root in protected):
        raise ManifestRefused("voice_output_protected")
    info = os.stat(parent)
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ManifestRefused("voice_output_directory")
    if resolved.is_symlink() or (resolved.exists() and not resolved.is_file()):
        raise ManifestRefused("voice_output_directory")
    return resolved


def write_manifest(path, value, *, template=TEMPLATE):
    """Write the manifest atomically with mode 0600 and return its SHA-256."""
    target = check_output(path, value, template)
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return hashlib.sha256(raw).hexdigest()


def self_check(path):
    """Load the written manifest with the product validator and its stat-signature check."""
    manifest = voice_manifest()
    settings = manifest.VoiceManifest.load(
        path, purposes=(manifest.PRODUCT,), stat_cache=True
    )
    try:
        settings.verify()
    finally:
        settings.close()


def main(argv=None):
    """Write one manifest and print only finite counts and its digest."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--purpose", required=True, choices=sorted(PURPOSE_ARGUMENTS))
    parser.add_argument("--output", required=True)
    parser.add_argument("--template", default=str(TEMPLATE))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    written = None
    try:
        value = build_manifest(args.purpose, template=args.template)
        sha = write_manifest(args.output, value, template=args.template)
        written = Path(args.output)
        self_check(written)
    except (ValueError, OSError) as error:
        code = error.args[0] if error.args else None
        if type(code) is not str or not CODE.fullmatch(code):
            code = "voice_manifest_failed"
        if written is not None:
            written.unlink(missing_ok=True)
        LOGGER.error("voice_manifest_refused code=%s", code)
        return 2
    artifacts = sum(len(rows) for rows in value["inventory"].values())
    LOGGER.info(
        "voice_manifest_written purpose=%s roots=%d artifacts=%d sources=%d sha256=%s",
        value["purpose"],
        len(value["inventory"]),
        artifacts,
        len(value["source_sha256"]),
        sha,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
