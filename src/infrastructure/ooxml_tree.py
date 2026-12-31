"""Build an element tree of one already verified OOXML part inside a reader worker."""

from lxml import etree

from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure.file_content_verifier import resolve_target

# libxml2 reports an exhausted address-space budget or its own depth/size guard as a syntax
# error. The part already passed the streaming verifier, so these are reader limits.
RESOURCE_ERRORS = frozenset(
    {etree.ErrorTypes.ERR_NO_MEMORY, etree.ErrorTypes.ERR_RESOURCE_LIMIT}
)


def parse_verified_xml(data, limits_code):
    """Parse without entities, DTD loading, network or huge-tree relaxation.

    A part too large or too dense for the worker's memory raises limits_code (413) instead
    of the generic invalid-content code; genuine syntax errors are re-raised unchanged.
    """
    try:
        return etree.fromstring(
            data,
            parser=etree.XMLParser(
                resolve_entities=False,
                load_dtd=False,
                no_network=True,
                huge_tree=False,
            ),
        )
    except MemoryError:
        raise StoragePolicyError(limits_code, 413) from None
    except etree.XMLSyntaxError as error:
        if error.code in RESOURCE_ERRORS:
            raise StoragePolicyError(limits_code, 413) from None
        raise


def picture_count(package, parts, limits_code):
    """Count the distinct picture files the given parts show; none is opened.

    An SVG is skipped: Office stores it beside the PNG of the same picture.
    """
    members, found = set(package.namelist()), set()
    for part in parts:
        folder, _, name = part.rpartition("/")
        rels = f"{folder}/_rels/{name}.rels"
        if rels not in members:
            continue
        for item in parse_verified_xml(package.read(rels), limits_code):
            if not item.get("Type", "").endswith("/image"):
                continue
            target = resolve_target(folder, item.get("Target", ""))
            if target is not None and not target.lower().endswith(".svg"):
                found.add(target)
    return len(found)
