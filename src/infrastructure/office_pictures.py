"""List the pictures an Office file shows and render one of them for the vision reader."""

import json
import logging
import subprocess
import tempfile
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure.file_verifier import sandbox_command
from src.infrastructure.image_normalizer import (
    MAX_DECLARED_PIXELS,
    normalize_image,
    read_reply,
)
from src.infrastructure.native_input import rewind_native_input
from src.infrastructure.office_reading import read_arguments
from src.infrastructure.page_ocr import prepare_page
from src.infrastructure.sandbox_process import run_sandbox

logger = logging.getLogger(__name__)
PICTURES_WALL_SECONDS = 10
# A smaller side is an icon, a bullet or a rule, not something to read.
MIN_PICTURE_SIDE = 120
MAX_PICTURE_BYTES = 20 * 1024 * 1024
MAX_LIST_BYTES = 1024 * 1024
# The verifier admits no more members in a package, so no file lists more pictures.
MAX_PICTURES = 1000
# What a picture's place is counted by; a Word document has no such unit.
PLACES = {"docx": None, "pptx": "slide", "xlsx": "sheet"}


class Picture(BaseModel):
    """One readable picture: its number, place, raster size, real format, digest and visibility."""

    model_config = ConfigDict(strict=True, extra="forbid")

    n: int = Field(ge=1, le=MAX_PICTURES)
    place: dict[str, int | str] | None
    width: int = Field(ge=MIN_PICTURE_SIDE, le=MAX_DECLARED_PIXELS)
    height: int = Field(ge=MIN_PICTURE_SIDE, le=MAX_DECLARED_PIXELS)
    format: Literal["png", "jpg", "webp", "mpo", "gif", "bmp", "tiff", "avif", "heif"]
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    hidden: bool


class PictureList(BaseModel):
    """The worker's whole answer to ``list``."""

    model_config = ConfigDict(strict=True, extra="forbid")

    pictures: list[Picture] = Field(max_length=MAX_PICTURES)
    unreadable: int = Field(ge=0, le=MAX_PICTURES)


def unavailable(suffix):
    """Fail closed on a worker that did not answer as agreed."""
    return StoragePolicyError(f"{suffix}_processing_unavailable", 503)


def refuse(suffix, payload):
    """Raise the finite refusal a worker reply carries, if it is one."""
    errors = {
        f"invalid_{suffix}_content": 415,
        f"{suffix}_limits_exceeded": 413,
        "picture_not_found": 422,
    }
    if isinstance(payload, dict) and set(payload) == {"error"}:
        code = payload["error"]
        if isinstance(code, str) and code in errors:
            raise StoragePolicyError(code, errors[code])
        raise unavailable(suffix)


def run_worker(source, suffix, command, number, max_file_bytes, output):
    """Run one worker command over the retained source FD; its reply is left in output."""
    if suffix not in PLACES:
        raise StoragePolicyError("unsupported_file_type", 415)
    # A file the user gave: links and chart data are accepted, as its text view does.
    options = read_arguments(max_file_bytes, True)
    rewind_native_input(source)
    try:
        result = run_sandbox(
            sandbox_command(
                [
                    "/venv/bin/python",
                    "-m",
                    "src.infrastructure.office_pictures_worker",
                    command,
                    suffix,
                    str(number),
                    *options,
                ]
            ),
            stdin=source,
            stdout=output,
            stderr=subprocess.DEVNULL,
            timeout=PICTURES_WALL_SECONDS,
            env={},
            close_fds=True,
            start_new_session=True,
        )
    except subprocess.TimeoutExpired:
        raise StoragePolicyError(f"{suffix}_processing_timeout", 413) from None
    except OSError:
        raise unavailable(suffix) from None
    finally:
        rewind_native_input(source)
    if result.returncode:
        raise unavailable(suffix)


def list_pictures(source, suffix, *, max_file_bytes):
    """(pictures, unreadable): the readable pictures in reading order, and how many are not.

    A picture is ``{"n", "place", "width", "height", "format", "digest", "hidden"}``; its place
    is ``{"slide": 5}``, ``{"sheet": "..."}`` or, in a Word file, None. A picture shown several
    times is listed once, at the first place where a reader of the file sees it; ``hidden`` says
    that there is no such place. ``unreadable`` counts the pictures no reader
    here opens (SVG, EMF, WMF, damaged or too large); small ones are in neither.
    """
    with tempfile.TemporaryFile() as output:
        run_worker(source, suffix, "list", 0, max_file_bytes, output)
        output.seek(0)
        data = output.read(MAX_LIST_BYTES + 1)
    if len(data) > MAX_LIST_BYTES:
        raise unavailable(suffix)
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        raise unavailable(suffix) from None
    refuse(suffix, payload)
    try:
        found = PictureList.model_validate(payload).model_dump()
    except ValidationError:
        raise unavailable(suffix) from None
    pictures = found["pictures"]
    unit = PLACES[suffix]
    kind = {"slide": int, "sheet": str}.get(unit)
    for number, item in enumerate(pictures, 1):
        place = item["place"]
        if item["n"] != number or (
            place is not None
            if unit is None
            else not place or set(place) != {unit} or type(place[unit]) is not kind
        ):
            raise unavailable(suffix)
    logger.info(
        "office_pictures_listed suffix=%s pictures=%d unreadable=%d",
        suffix,
        len(pictures),
        found["unreadable"],
    )
    return pictures, found["unreadable"]


def picture_page(source, suffix, n, *, max_file_bytes):
    """Render picture ``n`` of ``list_pictures`` as prepare_page renders an uploaded photo.

    A status of 503 or a ``*_timeout`` code means the picture could not be tried now; any
    other refusal stays the same however often it is asked again.
    """
    if type(n) is not int or not 1 <= n <= MAX_PICTURES:
        raise StoragePolicyError("picture_not_found", 422)
    with tempfile.TemporaryFile() as picture, tempfile.TemporaryFile() as converted:
        run_worker(source, suffix, "get", n, max_file_bytes, picture)
        header, size = read_reply(picture)
        refuse(suffix, header)
        if header != {"bytes": size} or not 0 < size <= MAX_PICTURE_BYTES:
            raise unavailable(suffix)
        picture.truncate(size)
        image = normalize_image(picture, converted)
        page = prepare_page(
            picture if image["action"] == "keep" else converted,
            image["format"],
            1,
            "vlm",
        )
    logger.info("office_picture_prepared suffix=%s number=%d", suffix, n)
    return page
