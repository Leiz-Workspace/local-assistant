"""Draw a picture inside a Word or PowerPoint file again, when the user finds fault with it (ADR-253).

file.edit_plan changes text only. A cover with misspelt letters painted into it (2026-12-30) could
not be put right by it, and the answer said it was. One closed question tells which pictures the
request is about; each is drawn anew without lettering and takes the place and size of the old one.
"""

import asyncio
import contextlib
import io
import logging
import re
from dataclasses import dataclass

from apps.harness import file_pictures, image_tool, request_intent
from apps.harness.core_pool import working
from src.application.services.created_files import folded

LOGGER = logging.getLogger(__name__)
MOST_LISTED, MOST_REDRAWN = 12, 2
TEXT_CHARS, SHOWN_CHARS, REQUEST_CHARS = 260, 900, 1500
# The edit itself has to fit in the same turn.
REDRAW_SECONDS = 110
PICTURES, TEXT, BOTH, NEW = "pictures", "text", "both", "new"
# Without such a word or an attached picture the request is about words: "tên tiệm là Hoa Ban
# chứ không phải Hoa Mai" had the cover drawn again and the name left as it was.
MEANS_PICTURE = re.compile(
    r"\b(?:anh|hinh|bia|ve lai|minh hoa|logo|picture|image|photo|cover|draw|redraw)\b"
)
# A page is no picture: the cover alone does not ask for a new one.
PICTURE_SAID = re.compile(
    r"\b(?:anh|hinh|ve|minh hoa|logo|bieu tuong|icon|con dau|dau|stamp|picture|image|photo|"
    r"draw|qr)\b"
)
NO_PLACE = (
    "Tôi chưa thêm được ảnh mới vào chỗ chưa có ảnh của một tệp đã tạo; tôi chỉ vẽ lại hoặc bỏ "
    "ảnh đang có. Tệp vẫn như cũ. Nếu muốn có ảnh ở đó, bạn nhắn “làm lại tệp này, có ảnh minh "
    "họa” để tôi tạo bản mới."
)
NOT_DRAWN = (
    "Tôi chưa vẽ lại được ảnh trong tệp vì máy vẽ ảnh đang bận hoặc chưa sẵn sàng, nên tệp vẫn "
    "như cũ. Bạn muốn tôi bỏ ảnh đó ra khỏi tệp, hay thử vẽ lại sau?"
)
DONE_NOTE = (
    "Ghi chú của host: phần ảnh trong tệp đã được host xử lý xong. Chỉ sửa phần chữ mà người "
    "dùng yêu cầu, không thêm thao tác nào cho ảnh."
)


@dataclass(frozen=True)
class Place:
    """One picture of a file: where it is, what is written beside it, and how to find it."""

    key: tuple
    label: str
    text: str
    cover: bool = False


@dataclass(frozen=True)
class Asked:
    """What a request wants of the pictures of a file."""

    places: tuple
    show: str = ""
    remove: bool = False
    text_too: bool = False
    nowhere: bool = False  # a picture is wanted where the file has none


def _deck_places(deck):
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    found = []
    for number, slide in enumerate(deck.slides):
        words = [
            shape.text_frame.text for shape in slide.shapes if shape.has_text_frame
        ]
        text = " ".join(" ".join(words).split())[:TEXT_CHARS]
        for shape in slide.shapes:
            if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                key = (number, shape.shape_id)
                found.append(Place(key, f"slide {number + 1}", text, number == 0))
    return found


def _document_places(document):
    found, near = [], ""
    inlines = [shape._inline for shape in document.inline_shapes]
    for paragraph in document.paragraphs:
        if paragraph.text.strip():
            near = " ".join(paragraph.text.split())[:TEXT_CHARS]
        for inline in paragraph._p.xpath(".//wp:inline[.//pic:pic]"):
            number = next(
                (index for index, item in enumerate(inlines) if item is inline), None
            )
            if number is None:
                continue
            found.append(Place((number,), f"ảnh {len(found) + 1}", near))
    return found


def places_of(suffix, content):
    """The pictures of a Word or PowerPoint file, in reading order; another file has none."""
    if suffix == "pptx":
        from pptx import Presentation

        found = _deck_places(Presentation(io.BytesIO(content)))
    elif suffix == "docx":
        from docx import Document

        found = _document_places(Document(io.BytesIO(content)))
    else:
        found = []
    return found[:MOST_LISTED]


async def asked(inference, request, places, shown=""):
    """What ``request`` wants of the pictures ``places``, or None when it is about none.

    ``shown`` is what a picture the user attached shows, mostly a page of the file.
    """
    numbers = [str(index + 1) for index in range(len(places))]
    task = (
        "The user asks for a change in a file that has the pictures in pictures_in_file. The "
        "words of a page can be edited; words painted into a picture can not. Decide what is to "
        "change.\n"
        "adds: true when the request puts one MORE picture, logo, icon or stamp into the file and "
        "every picture in pictures_in_file stays as it is; false when one of those is wrong, is "
        "drawn again, replaced or taken out, and when the request is about words.\n"
        "about: pictures when the fault or the change is in a picture, such as wrong or "
        "misspelt letters painted into it, the wrong thing shown, an ugly picture, or a picture "
        "to take out; text when only words, numbers, order or layout are to change, when a new page, "
        "section or table is asked for without a word of a picture, and also when "
        "a row, a line, a step or a column is to be added, changed or removed, even if its words "
        "speak of photos: 'chụp ảnh' is then an activity written in the file, not a picture; both when "
        "the request names both; new when a picture is to be ADDED and the ones there stay: on "
        "a page that has none in pictures_in_file, or a logo, icon or stamp beside what a page "
        "shows already, such as in its corner.\n"
        "pictures: their numbers, empty for text. When the user attached a picture of a page, "
        "find that page by its words. Misspelt words that stand in no text of the file are "
        "painted into the picture of that page.\n"
        "remove: true only when the user wants the picture gone and no other in its place.\n"
        "show: what the new picture is to show, in the user's own words; empty when they only "
        "say what is wrong."
    )
    schema = {
        "type": "object",
        "properties": {
            "adds": {"type": "boolean"},
            "about": {"type": "string", "enum": [PICTURES, TEXT, BOTH, NEW]},
            "pictures": {
                "type": "array",
                "items": {"type": "string", "enum": numbers or ["0"]},
                "maxItems": min(len(places), MOST_REDRAWN),
            },
            "remove": {"type": "boolean"},
            "show": {"type": "string", "maxLength": 200},
        },
        "required": ["adds", "about", "pictures", "remove", "show"],
        "additionalProperties": False,
    }
    data = {
        "pictures_in_file": [
            f"{number}. {place.label}, beside the text: {place.text}"
            for number, place in zip(numbers, places)
        ],
        "picture_attached_by_user": shown[:SHOWN_CHARS],
        "user_request": request[:REQUEST_CHARS],
    }
    answer = await request_intent.ask(inference, "file_picture", task, schema, data)
    if answer and answer["about"] == NEW and not PICTURE_SAID.search(folded(request)):
        # "Trang bìa thêm tên cô giáo" was answered with "no new picture" (2026-12-31).
        answer = {**answer, "about": TEXT, "adds": False, "pictures": []}
    LOGGER.info(
        "request_intent kind=file_picture about=%s pictures=%d",
        answer["about"] if answer else "-",
        len(answer["pictures"]) if answer else 0,
    )
    if answer is None or answer["about"] == TEXT:
        return None
    if answer["about"] == NEW or answer.get("adds") or not places:
        return Asked((), nowhere=True)
    meant = [places[int(number) - 1] for number in dict.fromkeys(answer["pictures"])]
    if not meant and len(places) == 1:
        meant = places
    if not meant:
        return None
    return Asked(
        tuple(meant), answer["show"].strip(), answer["remove"], answer["about"] == BOTH
    )


async def drawn(tools, wish, title):
    """{key: picture bytes} for the places that could be drawn in time."""
    found = {}
    with contextlib.suppress(TimeoutError):
        async with working(REDRAW_SECONDS):
            for place in wish.places:
                about = f"{place.text}. {wish.show}" if wish.show else place.text
                number = 0 if place.cover else 1
                plan = {"title": title, "design": place.cover}
                if place.cover and wish.show:
                    plan["title"] = f"{title}. The picture shows: {wish.show}"
                try:
                    chosen = await file_pictures.choose(tools, plan, {number: about}, 1)
                    media, _ = await image_tool.drawn_media(
                        tools, file_pictures.without_words(chosen[0][1])
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    LOGGER.warning(
                        "file_picture_redraw_failed code=%s",
                        getattr(error, "code", type(error).__name__),
                    )
                    continue
                if len(media.content) <= file_pictures.MAX_IMAGE_BYTES:
                    found[place.key] = media.content
    return found


def _fill(shape, size):
    """Crop a slide picture so that it fills its frame without being stretched."""
    width, height = size
    shape.crop_left = shape.crop_right = shape.crop_top = shape.crop_bottom = 0
    frame, picture = shape.width / shape.height, width / height
    if picture > frame:
        shape.crop_left = shape.crop_right = (1 - frame / picture) / 2
    elif picture < frame:
        shape.crop_top = shape.crop_bottom = (1 - picture / frame) / 2


def _changed_deck(content, pictures, removed):
    from pptx import Presentation

    deck = Presentation(io.BytesIO(content))
    for number, slide in enumerate(deck.slides):
        for shape in list(slide.shapes):
            key = (number, shape.shape_id)
            if key in removed:
                shape._element.getparent().remove(shape._element)
            elif key in pictures:
                part, relation = slide.part.get_or_add_image_part(
                    io.BytesIO(pictures[key])
                )
                blip = shape._element.blipFill.find(
                    "{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
                )
                old, blip.rEmbed = blip.rEmbed, relation
                _fill(shape, part.image.size)
                if old != relation and old not in slide._element.xml:
                    # Otherwise the faulty picture would stay inside the file.
                    slide.part.drop_rel(old)
    out = io.BytesIO()
    deck.save(out)
    return out.getvalue()


def _changed_document(content, pictures, removed):
    from docx import Document

    document = Document(io.BytesIO(content))
    shapes = list(document.inline_shapes)
    for number, shape in enumerate(shapes):
        if (number,) in removed:
            drawing = shape._inline.getparent()
            drawing.getparent().remove(drawing)
        elif (number,) in pictures:
            blip = shape._inline.graphic.graphicData.pic.blipFill.blip
            relation, image = document.part.get_or_add_image(
                io.BytesIO(pictures[(number,)])
            )
            old, blip.embed = blip.embed, relation
            shape.height = round(shape.width * image.px_height / image.px_width)
            if old != relation and old not in document.element.xml:
                document.part.drop_rel(old)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def changed(suffix, content, pictures, removed=()):
    """The file with ``pictures`` in place of the old ones and without the ``removed``."""
    build = _changed_deck if suffix == "pptx" else _changed_document
    return build(content, pictures, set(removed))


def note(wish, done):
    """What the answer is told about the pictures that changed and those that did not."""
    where = ", ".join(place.label for place in wish.places if place.key in done)
    if wish.remove:
        return f" Ảnh ở {where} đã được bỏ khỏi bản sao."
    text = (
        f" Ảnh ở {where} đã được vẽ lại và thay vào đúng chỗ trong bản sao. Ảnh mới cố ý không "
        "có chữ, vì chữ do AI vẽ trong ảnh hay sai; chữ của tệp nằm ở phần văn bản. Hãy nói "
        "điều này ngắn gọn, và nói đây là ảnh do AI vẽ."
    )
    left = [place.label for place in wish.places if place.key not in done]
    text = text if done else ""
    if left:
        text += f" Ảnh ở {', '.join(left)} chưa vẽ lại được, vẫn như cũ: hãy nói rõ."
    return text


def told(wish, done):
    """The same for the user, in the host's own words."""
    changed = ", ".join(place.label for place in wish.places if place.key in done)
    left = ", ".join(place.label for place in wish.places if place.key not in done)
    if wish.remove:
        return f"Ảnh ở {changed} đã được bỏ." if changed else ""
    lines = []
    if changed:
        lines.append(
            f"Ảnh ở {changed} đã được vẽ lại. Ảnh do AI vẽ và cố ý không có chữ, vì chữ vẽ "
            "trong ảnh hay sai; chữ của tệp nằm ở phần văn bản."
        )
    if left:
        lines.append(f"Ảnh ở {left} tôi chưa vẽ lại được, vẫn như cũ.")
    return " ".join(lines)


async def with_pictures(tools, resolved, request, shown=()):
    """(wish, changed file bytes, keys done) for the pictures ``request`` is about.

    The wish is None when it is about none. The bytes are None when nothing could be done.
    """
    try:
        places = await asyncio.to_thread(
            places_of, resolved["suffix"], resolved["bytes"]
        )
    except Exception:
        LOGGER.warning("file_pictures_unread")
        return None, None, ()
    named = MEANS_PICTURE.search(folded(request)) is not None
    # An Excel file made here holds no picture, and "hình thức thanh toán" is none.
    if resolved["suffix"] == "xlsx" or not (named or (places and any(shown))):
        return None, None, ()
    service = getattr(tools.app.state, "product_harness", None)
    wish = await asked(
        getattr(service, "inference", None),
        request,
        places,
        "\n".join(text for text in shown if text),
    )
    if wish is None:
        return None, None, ()
    if wish.nowhere:
        return wish, None, ()
    pictures, removed = {}, ()
    if wish.remove:
        removed = [place.key for place in wish.places]
    elif image_tool.backend_ready(getattr(tools.app.state, "image_backend", None)):
        title = places[0].text if places[0].cover else resolved["name"]
        pictures = await drawn(tools, wish, title[:200])
    if not pictures and not removed:
        return wish, None, ()
    content = await asyncio.to_thread(
        changed, resolved["suffix"], resolved["bytes"], pictures, removed
    )
    LOGGER.info(
        "file_pictures_changed drawn=%d removed=%d of=%d",
        len(pictures),
        len(removed),
        len(wish.places),
    )
    return wish, content, tuple(pictures) or tuple(removed)
