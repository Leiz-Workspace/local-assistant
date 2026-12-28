"""The editions of Aevra a template may be used in (ADR-236, ADR-237, ADR-238).

The app is one today. When it is split into a personal and an administrative one, each sets
``ASSISTANT_EDITION`` and sees only the templates labelled for it.
"""

import os

PERSONAL, ADMINISTRATIVE = "ca_nhan", "hanh_chinh"
EDITIONS = (PERSONAL, ADMINISTRATIVE)


def sound(labels):
    """Whether a template names at least one edition and only known ones."""
    return isinstance(labels, list) and bool(labels) and set(labels) <= set(EDITIONS)


def active():
    """The edition this app runs as; an unknown name falls back to the personal one."""
    name = os.environ.get("ASSISTANT_EDITION", "").strip()
    return name if name in EDITIONS else PERSONAL


def allowed(templates, edition=None):
    """The templates, by id, that an edition may use; the running one unless another is named."""
    edition = edition or active()
    return {key: item for key, item in templates.items() if edition in item["editions"]}
