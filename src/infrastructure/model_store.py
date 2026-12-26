"""Find large model weights on a second, faster disk, with the checkout's copy as fallback.

ASSISTANT_MODEL_STORE names one absolute directory laid out like models/ (image/<name>,
video/<name>, music/<name>), for example on an NVMe drive (ADR-226 §16). The drive may be
unmounted at any time, so callers look here again for every job and check the pinned manifest
each time: a missing or changed copy means the one under models/ is used.
"""

import logging
import os
from pathlib import Path

LOGGER = logging.getLogger(__name__)
STORE_ENV = "ASSISTANT_MODEL_STORE"


def store_root(environ=None):
    """Return the configured store directory, or None when unset or not an absolute path."""
    source = os.environ if environ is None else environ
    value = source.get(STORE_ENV, "")
    if not value:
        return None
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        LOGGER.warning("model_store_invalid variable=%s", STORE_ENV)
        return None
    return path
