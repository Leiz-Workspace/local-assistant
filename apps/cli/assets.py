"""Give the CLI the web's stored artifacts and kept uploads: list, show and verified download (ADR-202)."""

import logging
import os
import re
import unicodedata
from pathlib import Path

from apps.cli.client import ClientError

LOGGER = logging.getLogger(__name__)
PREFIX = "/api/v1/harness"
# Mirrors src/infrastructure/artifact_store.MAX_ITEM_BYTES.
MAX_ARTIFACT_BYTES = 50 * 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 300
NAME_BYTES = 255
SHA256 = re.compile(r"[0-9a-f]{64}")
UNSAFE_NAME = re.compile(r'[/\\:*?"<>|\x00-\x1f\x7f-\x9f]')
RESERVED_NAMES = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])$", re.IGNORECASE)


def collection(files):
    """Name the store collection: kept uploads or artifacts."""
    return "files" if files else "artifacts"


def list_assets(client, *, files=False):
    """Return the owner's artifacts or kept uploads, newest first, with quota usage."""
    return client.request("GET", f"{PREFIX}/{collection(files)}")


def show_asset(client, identifier, *, files=False):
    """Return one owned manifest; absent and foreign identifiers both answer 404."""
    return client.request("GET", f"{PREFIX}/{collection(files)}/{identifier}")


def checked_manifest(row, identifier):
    """Require the manifest fields a verified download relies on."""
    if (
        not isinstance(row, dict)
        or row.get("id") != str(identifier)
        or not isinstance(row.get("name"), str)
        or not row["name"]
        or type(row.get("size")) is not int
        or not 0 < row["size"] <= MAX_ARTIFACT_BYTES
        or not isinstance(row.get("sha256"), str)
        or SHA256.fullmatch(row["sha256"]) is None
    ):
        raise ClientError("invalid_server_response", 6)
    return row


def local_name(name):
    """Turn a stored name into one safe local file name: no directories, controls or hidden prefix."""
    text = unicodedata.normalize("NFC", str(name)).replace("\\", "/").rsplit("/", 1)[-1]
    text = UNSAFE_NAME.sub("_", text).strip().strip(".").strip()
    dot = text.rfind(".")
    suffix = text[dot:] if 0 < dot and len(text) - dot <= 16 else ""
    stem = text[: len(text) - len(suffix)] if suffix else text
    if RESERVED_NAMES.match(stem.split(".")[0]):
        stem = "_" + stem
    while stem and len((stem + suffix).encode("utf-8")) > NAME_BYTES:
        stem = stem[:-1]
    stem = stem.rstrip(" .")
    return (stem or "aevra-tep") + suffix


def target_path(output, name):
    """Resolve -o: an existing directory receives the stored name, anything else is the file itself."""
    output = Path(output)
    if output.is_dir() and not output.is_symlink():
        return output / local_name(name)
    if not output.parent.is_dir():
        raise ClientError("output_dir_missing", 2)
    return output


def free_path(directory, name):
    """Return directory/name, or "stem (2).ext" and so on when that name is taken."""
    base = local_name(name)
    dot = base.rfind(".")
    stem, suffix = (base[:dot], base[dot:]) if dot > 0 else (base, "")
    for number in range(1, 100):
        candidate = directory / (base if number == 1 else f"{stem} ({number}){suffix}")
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
    raise ClientError("output_exists", 5)


def download_artifact(client, identifier, output, *, exact=True):
    """Save one artifact to a new private file after checking its size and sha256 against the manifest.

    The file is created exclusively (never overwritten, final symlink not followed) with mode 0600 and
    removed again on any failure, interruption included. With exact=False a taken name gets a number.
    """
    row = checked_manifest(
        client.request("GET", f"{PREFIX}/artifacts/{identifier}"), identifier
    )
    target = (
        target_path(output, row["name"])
        if exact
        else free_path(Path(output), row["name"])
    )
    try:
        descriptor = os.open(
            target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
    except FileExistsError:
        raise ClientError("output_exists", 5) from None
    try:
        with os.fdopen(descriptor, "wb") as sink:
            digest, size = client.download(
                f"{PREFIX}/artifacts/{identifier}/content",
                sink,
                limit=row["size"],
                timeout=DOWNLOAD_TIMEOUT_SECONDS,
            )
        if size != row["size"] or digest != row["sha256"]:
            raise ClientError("artifact_integrity_failed", 6)
    except BaseException:
        Path(target).unlink(missing_ok=True)
        LOGGER.warning("cli_artifact_download_failed")
        raise
    LOGGER.info("cli_artifact_saved bytes=%d", size)
    return dict(
        id=row["id"],
        name=row["name"],
        media_type=row.get("media_type"),
        size=size,
        sha256=digest,
        output=str(Path(target).absolute()),
    )


def asset_lines(listing, *, files=False):
    """Render a listing for a person: one line per item and the quota line."""
    items = listing.get("items") if isinstance(listing, dict) else None
    if not isinstance(items, list):
        raise ClientError("invalid_server_response", 6)
    label = "tệp đã tải lên" if files else "artifact"
    if not items:
        lines = [f"Chưa có {label} nào."]
    else:
        lines = [
            "  ".join(
                str(value)
                for value in (
                    row.get("id"),
                    human_size(row.get("size")),
                    row.get("created_at"),
                    row.get("tool") or row.get("source"),
                    row.get("name"),
                )
                if value
            )
            for row in items
            if isinstance(row, dict)
        ]
    used, quota = listing.get("used_bytes"), listing.get("quota_bytes")
    if type(used) is int and type(quota) is int:
        lines.append(f"Đã dùng {human_size(used)} / {human_size(quota)}")
    return "\n".join(lines)


def human_size(value):
    """Short byte count for listings."""
    if type(value) is not int or value < 0:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return "?"
