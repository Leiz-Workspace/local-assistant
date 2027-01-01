"""Follow the drawing operators of PDF pages inside the sandbox and report picture cover and marks."""

import json
import logging
import math
import os
import resource
import sys

logger = logging.getLogger(__name__)
# The page is sampled at the centres of GRID x GRID cells, so strips add up and overlaps do not.
GRID = 20
# Neighbouring strips may meet exactly on a cell centre; rounding must not leave it uncovered.
EDGE = 1e-6
# Forms can repeat each other without end; one page must not use up the time of the others.
MAX_PAGE_OPERATIONS = 100_000
DRAWING = frozenset(
    (b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*", b"sh", b"INLINE IMAGE")
)
TEXT = frozenset((b"Tj", b"TJ", b"'", b'"'))


def multiply(inner, outer):
    """Join two PDF matrices so that ``inner`` is applied first."""
    a, b, c, d, e, f = (float(value) for value in inner)
    p, q, r, s, t, u = outer
    return (
        a * p + b * r,
        a * q + b * s,
        c * p + d * r,
        c * q + d * s,
        e * p + f * r + t,
        e * q + f * s + u,
    )


def grid_matrix(page):
    """Map the visible part of a page onto the grid; a page without an area raises ValueError."""
    sides = []
    for low, high in ((0, 2), (1, 3)):
        crop = sorted((float(page.cropbox[low]), float(page.cropbox[high])))
        media = sorted((float(page.mediabox[low]), float(page.mediabox[high])))
        start, end = max(crop[0], media[0]), min(crop[1], media[1])
        if not start < end:
            raise ValueError("page_without_area")
        sides.append((GRID / (end - start), start))
    (across, left), (up, bottom) = sides
    return (across, 0.0, 0.0, up, -left * across, -bottom * up)


class PageWalk:
    """Collect what one page paints. Its own walk, because pypdf's text visitor restarts the matrix
    inside a form and skips a page without resources."""

    def __init__(self, page):
        """Start with nothing covered and nothing painted."""
        self.page = page
        self.cells = set()
        self.drawn = self.text = self.unclear = False
        self.left = MAX_PAGE_OPERATIONS

    def run(self):
        """Walk the page and its annotations; a page that cannot be followed is unclear, not empty."""
        from src.infrastructure.file_content_verifier import resolved

        try:
            self.walk(
                resolved(self.page.get("/Contents")),
                resolved(self.page.get("/Resources")) or {},
                grid_matrix(self.page),
            )
            # The page picture shows stamps and filled fields, so they are marks as well.
            for note in resolved(self.page.get("/Annots")) or []:
                if "/AP" in resolved(note):
                    self.drawn = True
        except MemoryError:
            raise
        except Exception:
            self.unclear = True
        if self.drawn:
            marks = "some"
        elif self.unclear:
            marks = "unknown"
        else:
            marks = "text" if self.text else "none"
        return {"images": len(self.cells) / GRID**2, "marks": marks}

    def walk(self, content, resources, matrix):
        """Follow the matrix through one content stream and into the forms it uses."""
        from pypdf.generic import ContentStream

        saved = []
        for operands, operator in ContentStream(
            content, self.page.pdf, "bytes"
        ).operations:
            self.left -= 1
            if self.left < 0:
                raise ValueError("too_many_operations")
            if operator == b"q":
                saved.append(matrix)
            elif operator == b"Q" and saved:
                matrix = saved.pop()
            elif operator == b"cm":
                matrix = multiply(operands, matrix)
            elif operator == b"Do":
                self.paint(operands[0], resources, matrix)
            elif operator in TEXT:
                self.text = True
            elif operator in DRAWING:
                self.drawn = True
                if operator == b"INLINE IMAGE":
                    self.cover(matrix)

    def paint(self, name, resources, matrix):
        """Mark a named picture, or walk into a named form with its own matrix and resources."""
        from src.infrastructure.file_content_verifier import resolved

        target = resolved((resolved(resources.get("/XObject")) or {}).get(name))
        kind = resolved(target.get("/Subtype")) if target is not None else None
        if kind == "/Image":
            self.drawn = True
            self.cover(matrix)
        elif kind == "/Form":
            inner = resolved(target.get("/Matrix"))
            self.walk(
                target,
                resolved(target.get("/Resources")) or resources,
                multiply(inner, matrix) if inner else matrix,
            )
        else:
            self.unclear = True

    def cover(self, matrix):
        """Mark the cells whose centre lies in the unit square placed by ``matrix``."""
        a, b, c, d, e, f = matrix
        area = a * d - b * c
        if not area:
            return
        across = (e, e + a, e + c, e + a + c)
        up = (f, f + b, f + d, f + b + d)
        for column in range(
            max(0, math.floor(min(across))), min(GRID, math.ceil(max(across)))
        ):
            for row in range(
                max(0, math.floor(min(up))), min(GRID, math.ceil(max(up)))
            ):
                x, y = column + 0.5 - e, row + 0.5 - f
                if (
                    -EDGE <= (x * d - y * c) / area <= 1 + EDGE
                    and -EDGE <= (y * a - x * b) / area <= 1 + EDGE
                ):
                    self.cells.add((column, row))


def worker_options(arguments):
    """Read the source size bound and the rising page numbers; anything else is refused."""
    from src.application.services.file_storage_policy import DEFAULT_POLICY
    from src.infrastructure.file_verifier import MAX_WORKER_SOURCE_BYTES
    from src.infrastructure.page_probe import valid_numbers

    size, numbers = arguments
    size, numbers = int(size), [int(number) for number in numbers.split(",")]
    if not DEFAULT_POLICY.chunk_bytes <= size <= MAX_WORKER_SOURCE_BYTES or (
        not valid_numbers(numbers)
    ):
        raise ValueError("invalid_probe_options")
    return size, numbers


def main() -> int:
    """Set hard limits before parser imports and never serialize parser exception details."""
    from src.infrastructure.file_verifier import (
        VERIFIER_CPU_SECONDS,
        VERIFIER_MEMORY_BYTES,
    )

    resource.setrlimit(
        resource.RLIMIT_AS, (VERIFIER_MEMORY_BYTES, VERIFIER_MEMORY_BYTES)
    )
    resource.setrlimit(
        resource.RLIMIT_CPU, (VERIFIER_CPU_SECONDS, VERIFIER_CPU_SECONDS + 1)
    )
    resource.setrlimit(resource.RLIMIT_FSIZE, (8 * 1024 * 1024, 8 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
    os.umask(0o077)
    from dataclasses import replace

    from src.application.services.file_storage_policy import (
        DEFAULT_POLICY,
        StoragePolicyError,
    )

    try:
        from pypdf import PdfReader

        from src.infrastructure.file_content_verifier import verify_pdf

        size, numbers = worker_options(sys.argv[1:])
        with os.fdopen(os.dup(0), "rb") as source:
            if os.fstat(source.fileno()).st_size > size:
                raise StoragePolicyError("extraction_limits_exceeded", 413)
            verify_pdf(source, replace(DEFAULT_POLICY, max_file_bytes=size))
            source.seek(0)
            pages = PdfReader(source, strict=True).pages
            result = {
                "pages": [
                    {"page_number": number, **PageWalk(pages[number - 1]).run()}
                    for number in numbers
                ]
            }
    except MemoryError:
        result = {"error": "extraction_limits_exceeded"}
    except StoragePolicyError as error:
        result = {
            "error": "extraction_limits_exceeded"
            if error.code.endswith(("exceeded", "too_large"))
            else "invalid_pdf_content"
        }
    except Exception:
        result = {"error": "invalid_pdf_content"}
    logger.info("page_probe_worker_finished accepted=%s", "pages" in result)
    sys.stdout.write(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
