"""The owner's settings for the whole installation: internet access and keeping uploads.

One small private file, ``settings.json``, is read on every question, so a change
counts at once and also for outside apps with an API key. Without the file both are on. A file
that cannot be trusted (links, another owner, open permissions, unknown content) turns both off
until the owner saves the settings again; startup never fails because of it.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import threading
from dataclasses import dataclass, replace
from pathlib import Path

LOGGER = logging.getLogger(__name__)
FILE_NAME = "settings.json"
# Written first, then moved over FILE_NAME; harness_history knows both names in its directory.
DRAFT_NAME = "settings.json.new"
SCHEMA_VERSION = 1
MAX_BYTES = 4096
INTERNET_OFF_TEXT = "Chủ máy đã tắt mục “Cho Aevra ra mạng” trong Cài đặt nên Aevra không tìm hay mở trang web."
# Codes a refused web request may carry; an API reply adds INTERNET_OFF_TEXT to them.
INTERNET_OFF_CODES = frozenset({"internet_off", "fetch_disabled"})


class SettingsError(Exception):
    """The settings file could not be written."""


@dataclass(frozen=True)
class HarnessSettings:
    """The two switches of the Settings page."""

    internet: bool = True
    keep_uploads: bool = True


STRICT = HarnessSettings(internet=False, keep_uploads=False)


def parse(raw):
    """Return the settings a file holds or raise ValueError."""
    value = json.loads(raw)
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "internet", "keep_uploads"}
        or type(value["schema_version"]) is not int
        or value["schema_version"] != SCHEMA_VERSION
        or type(value["internet"]) is not bool
        or type(value["keep_uploads"]) is not bool
    ):
        raise ValueError("settings_invalid")
    return HarnessSettings(value["internet"], value["keep_uploads"])


class HarnessSettingsStore:
    """Read and replace the settings file of one directory."""

    def __init__(self, root):
        self.root = Path(root)
        self._lock = threading.RLock()

    def read(self) -> HarnessSettings:
        """The settings as they are on disk now."""
        try:
            descriptor = os.open(
                self.root / FILE_NAME,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
            )
        except FileNotFoundError:
            return HarnessSettings()
        except OSError:
            LOGGER.error("harness_settings_unreadable")
            return STRICT
        try:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
                or info.st_size > MAX_BYTES
            ):
                raise ValueError("settings_unsafe")
            return parse(os.read(descriptor, MAX_BYTES + 1))
        except (OSError, ValueError, RecursionError):
            LOGGER.error("harness_settings_invalid")
            return STRICT
        finally:
            os.close(descriptor)

    def change(self, **values: bool) -> None:
        """Store only the given settings; the other one keeps what the file says now."""
        with self._lock:
            self.write(replace(self.read(), **values))

    def write(self, settings: HarnessSettings) -> None:
        """Replace the file in one step, so a reader sees the old or the new settings."""
        raw = json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "internet": settings.internet,
                "keep_uploads": settings.keep_uploads,
            }
        ).encode()
        draft = self.root / DRAFT_NAME
        with self._lock:
            try:
                draft.unlink(missing_ok=True)
                descriptor = os.open(
                    draft,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                )
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(draft, self.root / FILE_NAME)
                directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError:
                raise SettingsError("settings_unavailable") from None
        LOGGER.info(
            "harness_settings_changed internet=%s keep_uploads=%s",
            settings.internet,
            settings.keep_uploads,
        )


def current(app) -> HarnessSettings:
    """The settings of a composed app; an app without a state directory has the defaults."""
    store = getattr(getattr(app, "state", None), "user_settings", None)
    return HarnessSettings() if store is None else store.read()


def internet_on(app) -> bool:
    """Whether Aevra may search the web and open pages."""
    return current(app).internet


def keep_uploads_on(app) -> bool:
    """Whether a verified upload is kept for later turns."""
    return current(app).keep_uploads
