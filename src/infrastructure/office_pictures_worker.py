"""Find the pictures of an untrusted Office package and hand out one of them, under hard limits."""

import hashlib
import io
import json
import logging
import os
import resource
import struct
import sys
import warnings

logger = logging.getLogger(__name__)
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
# A tracked deletion in a Word file; the text view leaves its text out too.
DELETED = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}del"
CELL_PICTURES = "xl/richData/richValueRel.xml"
# The shapes, groups and Word frames around a picture, and where each keeps its own hidden mark.
SHAPES = tuple(
    "{*}" + name for name in "pic sp grpSp graphicFrame wsp wgp inline anchor".split()
)
MARKS = ("{*}docPr", "{*}cNvPr") + tuple(
    f"{{*}}nv{name}Pr/{{*}}cNvPr" for name in ("Pic", "Sp", "GrpSp", "GraphicFrame")
)
FRAMES = ("{*}spPr/{*}xfrm", "{*}grpSpPr/{*}xfrm", "{*}xfrm")
EMU_PER_HALF_POINT = 6350
# Excel's key for the position of a cell's picture in CELL_PICTURES.
LOCAL_IMAGE = "_rvRel:LocalImageIdentifier"


def read_xml(package, part, suffix):
    """The element tree of one verified part."""
    from src.infrastructure.ooxml_tree import parse_verified_xml

    return parse_verified_xml(package.read(part), f"{suffix}_limits_exceeded")


def related(package, part, kind, suffix):
    """Map the relationship ids of one kind ("/image") in a part to package members."""
    from src.infrastructure.file_content_verifier import resolve_target

    folder, _, name = part.rpartition("/")
    rels = f"{folder}/_rels/{name}.rels"
    if rels not in package.namelist():
        return {}
    return {
        item.get("Id"): resolve_target(folder, item.get("Target", ""))
        for item in read_xml(package, rels, suffix).iterchildren("*")
        if item.get("Type", "").endswith(kind)
    }


def references(root, targets):
    """(node, target) for every attribute that refers to one of the targets, in document order."""
    for node in root.iter("*") if targets else ():
        for name, value in node.attrib.items():
            if name.startswith(R) and value in targets:
                yield node, targets[value]


def referenced(root, targets):
    """(node, target) of the pictures an element shows, in document order.

    Left out are a picture whose deletion is tracked and second forms of a picture: the
    Fallback beside a Choice that holds one, and the SVG inside an a:blip naming its PNG.
    """
    copies = {
        fallback
        for fallback in (root.iter(MC + "Fallback") if targets else ())
        for choice in fallback.itersiblings(MC + "Choice", preceding=True)
        if any(references(choice, targets))
    }
    return [
        (node, target)
        for node, target in references(root, targets)
        if not any(
            parent.tag == DELETED or parent in copies
            for parent in node.iterancestors(DELETED, MC + "Fallback")
        )
        and not (
            node.tag.endswith("}svgBlip")
            and any(blip.get(R + "embed") for blip in node.iterancestors("{*}blip"))
        )
    ]


def marked_hidden(node):
    """Whether the picture, or a shape around it, is switched off in the file."""
    from src.infrastructure.pptx_content import TRUE

    return any(
        own.get("hidden") in TRUE
        for shape in node.iterancestors(*SHAPES)
        for own in map(shape.find, MARKS)
        if own is not None
    )


def lengths(node):
    """(width, height) an element gives in EMU, or None."""
    try:
        return int(node.get("cx")), int(node.get("cy"))
    except (AttributeError, TypeError, ValueError):
        return None


def unseen(length):
    """Whether a side is so short that text in the picture is no larger than hidden text."""
    from src.infrastructure.office_hidden import SIZE_MAX_HALF_POINTS

    return length <= SIZE_MAX_HALF_POINTS * EMU_PER_HALF_POINT


def too_small(size):
    """Whether a picture drawn at this size, if one is given, shows nothing to read."""
    return size is not None and unseen(min(size))


def drawn_size(node):
    """The size at which the shapes around a picture draw it, or None; groups scale it."""
    size = None
    for shape in node.iterancestors(*SHAPES):
        frame = next((f for f in map(shape.find, FRAMES) if f is not None), None)
        if frame is None:
            continue
        outer, inner = lengths(frame.find("{*}ext")), lengths(frame.find("{*}chExt"))
        if inner is None:
            size = outer or size
        elif size and outer and all(inner):
            size = tuple(s * o / i for s, o, i in zip(size, outer, inner))
    return size


def too_small_in_group(node):
    """The same for a grouped picture of a Word file or a sheet, where only groups set sizes."""
    grouped = next(node.iterancestors("{*}grpSp", "{*}wgp"), None) is not None
    return grouped and too_small(drawn_size(node))


def slide_pictures(package):
    """(place, member, hidden) of the pictures on the slides, numbered as in the text view."""
    from src.infrastructure.pptx_content import (
        P,
        shape_hidden,
        slide_size,
        slide_targets,
    )

    root = read_xml(package, "ppt/presentation.xml", "pptx")
    targets, size = slide_targets(package), slide_size(root)
    for number, item in enumerate(root.findall(f"{P}sldIdLst/{P}sldId"), 1):
        part = targets[item.get(R + "id")]
        slide = read_xml(package, part, "pptx")
        off = slide.get("show") in ("0", "false")
        for node, member in referenced(slide, related(package, part, "/image", "pptx")):
            hidden = (
                off
                or marked_hidden(node)
                or too_small(drawn_size(node))
                or any(shape_hidden(s, size) for s in node.iterancestors(*SHAPES))
            )
            yield {"slide": number}, member, hidden


def cell_links(package):
    """Map the vm number of a cell to the package member of the picture placed in that cell.

    The way there is cell, value metadata, rich value, position, relationship. A workbook
    whose tables do not agree gives nothing, and its cell pictures count as unreadable.
    """
    parts = (
        "xl/metadata.xml",
        "xl/richData/rdrichvalue.xml",
        "xl/richData/rdrichvaluestructure.xml",
        CELL_PICTURES,
    )
    if not set(parts) <= set(package.namelist()):
        return {}
    metadata, values, shapes, order = (
        read_xml(package, part, "xlsx") for part in parts
    )
    members = related(package, CELL_PICTURES, "/image", "xlsx")
    try:
        rels = [members[item.get(R + "id")] for item in order.iterchildren("*")]
        keys = [
            [key.get("n") for key in shape.iterchildren("*")]
            for shape in shapes.iterchildren("{*}s")
        ]
        rich = []
        for value in values.iterchildren("{*}rv"):
            names = keys[int(value.get("s"))]
            rich.append(
                rels[int(value[names.index(LOCAL_IMAGE)].text)]
                if LOCAL_IMAGE in names
                else None
            )
        kinds = [item.get("name") for item in metadata.iterfind("{*}metadataTypes/*")]
        blocks = [
            int(block.find(".//{*}rvb").get("i"))
            for future in metadata.iterchildren("{*}futureMetadata")
            if future.get("name") == "XLRICHVALUE"
            for block in future.iterchildren("{*}bk")
        ]
        links = {}
        for number, block in enumerate(metadata.iterfind("{*}valueMetadata/{*}bk"), 1):
            for record in block.iterchildren("{*}rc"):
                if kinds[int(record.get("t")) - 1] == "XLRICHVALUE":
                    links[str(number)] = rich[blocks[int(record.get("v"))]]
        return links
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        logger.info("office_cell_pictures_unplaced")
        return {}


def hidden_cells(root):
    """The numbers of the hidden rows and of the hidden columns of a sheet."""
    from src.infrastructure.xlsx_content import (
        S,
        column_hidden,
        column_kinds,
        row_hidden,
    )

    rows = {
        int(row.get("r", "0"))
        for row in root.iterfind(f"{S}sheetData/{S}row")
        if row_hidden(row)
    }
    return rows, column_kinds(column_hidden(root))


def anchor_hidden(anchor, rows, columns):
    """Whether an anchored picture lies in hidden rows or columns only, or has no size to see."""
    start = next(anchor.iter("{*}from"), None)
    end = next(anchor.iter("{*}to"), None)
    for name, cells in (("row", rows), ("col", columns)) if start is not None else ():
        first = last = int(start.findtext(f"{{*}}{name}")) + 1
        if end is not None:
            last = max(first, int(end.findtext(f"{{*}}{name}")) + 1)
            try:
                begin, past = (
                    int(corner.findtext(f"{{*}}{name}Off")) for corner in (start, end)
                )
            except (TypeError, ValueError):
                begin, past = 0, None
            if past is not None and unseen(past - begin if first == last else past):
                if first == last:
                    return True
                # The picture ends where its last row or column starts.
                last -= 1
        if all(number in cells for number in range(first, last + 1)):
            return True
    return too_small(lengths(anchor.find("{*}ext")))


def sheet_pictures(package):
    """(place, member, hidden) of the pictures on the sheets, by row and column of their corner.

    A cell picture whose sheet cannot be told comes last, with no place.
    """
    from src.infrastructure.xlsx_content import (
        S,
        coordinate,
        sheet_states,
        workbook_parts,
    )

    links, states = cell_links(package), sheet_states(package)
    for identifier, name, part, root in workbook_parts(package):
        found, off = [], identifier in states
        drawings = related(package, part, "/drawing", "xlsx")
        rows, columns = hidden_cells(root) if drawings or links else ((), ())
        for _, drawing in referenced(root, drawings):
            targets = related(package, drawing, "/image", "xlsx")
            for anchor in read_xml(package, drawing, "xlsx").iterchildren("*"):
                corner = next(anchor.iter("{*}from"), None)
                # An absolute anchor names no cell; it goes before those that do.
                row, column = (
                    (0, 0)
                    if corner is None
                    else (
                        int(corner.findtext("{*}row")) + 1,
                        int(corner.findtext("{*}col")) + 1,
                    )
                )
                shown_at = referenced(anchor, targets)
                away = bool(shown_at) and anchor_hidden(anchor, rows, columns)
                found += [
                    (
                        row,
                        column,
                        member,
                        away or marked_hidden(node) or too_small_in_group(node),
                    )
                    for node, member in shown_at
                ]
        for cell in root.iter(S + "c") if links else ():
            member = links.get(cell.get("vm"))
            if member is not None:
                column, row = coordinate(cell.get("r", ""))
                found.append((row, column, member, row in rows or column in columns))
        for _, _, member, hidden in sorted(found, key=lambda item: item[:2]):
            yield {"sheet": name}, member, off or hidden
    for member in related(package, CELL_PICTURES, "/image", "xlsx").values():
        # Also those placed above: this says nothing of where a reader sees them.
        yield None, member, True


def text_pictures(package):
    """(place, member, hidden) of the pictures in the text of a Word file, which has no places."""
    from src.infrastructure.docx_content import DocxStyles, W, run_hidden

    part = "word/document.xml"
    targets = related(package, part, "/image", "docx")
    shown_at = referenced(read_xml(package, part, "docx"), targets)
    styles = DocxStyles(package) if shown_at else None
    for node, member in shown_at:
        hidden = marked_hidden(node) or too_small_in_group(node)
        for run in node.iterancestors(W + "r"):
            paragraph = next(run.iterancestors(W + "p"), None)
            # Colour and letter size, the other kinds, do not hide a picture.
            hidden = hidden or (
                paragraph is not None and run_hidden(run, paragraph, styles) == "vanish"
            )
        for frame in node.iterancestors("{*}inline", "{*}anchor"):
            hidden = hidden or too_small(lengths(frame.find("{*}extent")))
        yield None, member, hidden


def shown(package, suffix):
    """(place, member, hidden) of every picture of the content, repeats included, in order."""
    if suffix == "pptx":
        yield from slide_pictures(package)
    elif suffix == "xlsx":
        yield from sheet_pictures(package)
    else:
        yield from text_pictures(package)


def measure(data):
    """(format, width, height) from a picture's header, or None when no reader here opens it."""
    from PIL import Image

    from src.infrastructure.image_normalizer import MAX_DECLARED_PIXELS
    from src.infrastructure.image_normalizer_worker import (
        LABELS,
        OPEN_FORMATS,
        register_heif,
    )

    Image.MAX_IMAGE_PIXELS = MAX_DECLARED_PIXELS
    formats = OPEN_FORMATS + (("HEIF",) if register_heif() else ())
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=formats) as image:
                return LABELS[image.format], *image.size
    except MemoryError:
        raise
    except Exception:
        return None


def seen_pictures(package, found):
    """(members, digests) of the pictures a reader sees somewhere; digests only when needed."""
    from src.infrastructure.office_pictures import MAX_PICTURE_BYTES

    members = {member for _, member, hidden in found if not hidden}
    if all(member in members for _, member, _ in found):
        return members, set()
    return members, {
        hashlib.sha256(package.read(member)).hexdigest()
        for member in members
        if package.getinfo(member).file_size <= MAX_PICTURE_BYTES
    }


def pictures(package, suffix):
    """Yield (item, bytes) for each distinct picture to read and None for each unreadable one.

    A picture that is hidden at one place and seen at another counts where it is seen.
    """
    from src.infrastructure.office_pictures import MAX_PICTURE_BYTES, MIN_PICTURE_SIDE

    found = list(shown(package, suffix))
    seen, seen_digests = seen_pictures(package, found)
    members, digests, number = set(), set(), 0
    for place, member, hidden in found:
        if member in members or (hidden and member in seen):
            continue
        members.add(member)
        if package.getinfo(member).file_size > MAX_PICTURE_BYTES:
            yield None
            continue
        data = package.read(member)
        digest = hashlib.sha256(data).hexdigest()
        if digest in digests or (hidden and digest in seen_digests):
            continue
        digests.add(digest)
        raster = measure(data)
        if raster is None:
            yield None
            continue
        label, width, height = raster
        if min(width, height) < MIN_PICTURE_SIDE:
            continue
        if suffix == "xlsx" and place is None:
            yield None
            continue
        number += 1
        yield (
            dict(
                n=number,
                place=place,
                width=width,
                height=height,
                format=label,
                digest=digest,
                hidden=hidden,
            ),
            data,
        )


def answer(package, suffix, command, number):
    """The reply bytes: the JSON list, or one picture followed by its length-suffixed trailer."""
    from src.application.services.file_storage_policy import StoragePolicyError
    from src.infrastructure.office_pictures import MAX_LIST_BYTES

    if command == "list":
        # The bytes go at once: only the descriptions of the pictures are kept.
        found = [entry and entry[0] for entry in pictures(package, suffix)]
        items = [item for item in found if item is not None]
        reply = json.dumps(
            {"pictures": items, "unreadable": len(found) - len(items)},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(reply) > MAX_LIST_BYTES:
            raise StoragePolicyError(f"{suffix}_limits_exceeded", 413)
        return reply
    for entry in pictures(package, suffix):
        if entry is not None and entry[0]["n"] == number:
            return entry[1] + trailer({"bytes": len(entry[1])})
    raise StoragePolicyError("picture_not_found", 422)


def trailer(header):
    """A JSON header and its length, as image_normalizer.read_reply expects them."""
    data = json.dumps(header, separators=(",", ":")).encode("ascii")
    return data + struct.pack(">Q", len(data))


def main():
    """Apply kernel budgets before opening the package, then publish the reply or a finite error."""
    from src.infrastructure.file_verifier import (
        VERIFIER_CPU_SECONDS,
        VERIFIER_MEMORY_BYTES,
    )
    from src.infrastructure.office_pictures import MAX_PICTURE_BYTES

    output_cap = MAX_PICTURE_BYTES + 8192
    resource.setrlimit(
        resource.RLIMIT_AS, (VERIFIER_MEMORY_BYTES, VERIFIER_MEMORY_BYTES)
    )
    resource.setrlimit(
        resource.RLIMIT_CPU, (VERIFIER_CPU_SECONDS, VERIFIER_CPU_SECONDS + 1)
    )
    resource.setrlimit(resource.RLIMIT_FSIZE, (output_cap, output_cap))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
    os.umask(0o077)
    from src.application.services.file_storage_policy import StoragePolicyError

    command, suffix, number = sys.argv[1:4]
    error = None
    try:
        import zipfile

        from src.infrastructure.file_content_verifier import verify_ooxml
        from src.infrastructure.office_reading import read_policy

        policy, reading = read_policy(sys.argv[4:])
        with os.fdopen(os.dup(0), "rb") as source:
            if not 0 < os.fstat(source.fileno()).st_size <= policy.max_file_bytes:
                raise StoragePolicyError(f"{suffix}_limits_exceeded", 413)
            verify_ooxml(source, suffix, policy, reading)
            source.seek(0)
            with zipfile.ZipFile(source) as package:
                reply = answer(package, suffix, command, int(number))
    except MemoryError:
        error = f"{suffix}_limits_exceeded"
    except StoragePolicyError as refusal:
        if refusal.code == "picture_not_found":
            error = refusal.code
        elif refusal.code.endswith(("exceeded", "too_large")):
            error = f"{suffix}_limits_exceeded"
        else:
            error = f"invalid_{suffix}_content"
    except Exception:
        error = f"invalid_{suffix}_content"
    if error is not None:
        reply = (
            json.dumps({"error": error}, separators=(",", ":")).encode("ascii")
            if command == "list"
            else trailer({"error": error})
        )
    with os.fdopen(os.dup(1), "r+b") as output:
        output.seek(0)
        output.truncate()
        output.write(reply)
    logger.info("office_pictures_worker_finished error=%s", error or "-")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
