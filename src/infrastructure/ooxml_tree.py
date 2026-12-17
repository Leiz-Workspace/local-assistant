"""Build an element tree of one already verified OOXML part inside a reader worker."""

from lxml import etree

from src.application.services.file_storage_policy import StoragePolicyError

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
