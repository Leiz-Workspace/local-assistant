"""The text of a file the assistant made earlier, for a question about that file (ADR-253).

2026-12-30: "tổng cộng là bao nhiêu?" about a workbook the app had just made was answered with a
request for a file_id. The model sees the chat, not the file, so the host reads the stored file
and gives its text to the turn as quoted data. Values of formulas come from LibreOffice.
"""

import io
import logging
import tempfile
import zipfile

from apps.harness.code_tool import in_thread
from src.application.services.office_plan_contract import SHEETS
from src.application.services.writing_templates import word_count

LOGGER = logging.getLogger(__name__)
TEXT_CHARS = 9000
HEAD = "File the assistant made earlier in this chat: "
CUT = "\n[the rest of the file is not shown here]"


async def sheet_values(tools, content):
    """The workbook as comma-separated text with every formula worked out, or ""."""
    office = getattr(tools, "office", None)
    if office is None:
        return ""
    with tempfile.TemporaryFile() as source:
        source.write(content)
        source.seek(0)
        made, _ = await office.convert(source, "xlsx", SHEETS)
    if not zipfile.is_zipfile(io.BytesIO(made)):
        return made.decode("utf-8-sig", "replace")
    with zipfile.ZipFile(io.BytesIO(made)) as held:
        return "\n\n".join(
            f"Sheet {name.rsplit('.', 1)[0]}\n{held.read(name).decode('utf-8-sig', 'replace')}"
            for name in held.namelist()
        )


def by_place(lines):
    """Lines of (place, text) with every place named once."""
    told, last = [], None
    for place, line in lines:
        if place != last and place:
            told.append(f"[{place}]")
        last = place
        told.append(line)
    return "\n".join(told)


async def evidence(tools, store, owner, wish, clean=None):
    """The file a question is about as evidence bytes, or None when it can not be read.

    ``clean`` takes orders to an assistant out of its name and text: the copy of a file of the
    user holds what the file held (ADR-251 §3.3).
    """
    from types import SimpleNamespace

    from apps.harness import edit_plan_tool

    chosen = SimpleNamespace(name=wish.name, file_id=wish.identifier, kind="artifacts")
    try:
        source = await edit_plan_tool.resolve_source(store, owner, chosen)
        text = ""
        if source["suffix"] == "xlsx":
            try:
                text = await sheet_values(tools, source["bytes"])
            except Exception as error:
                LOGGER.warning("made_file_values_failed type=%s", type(error).__name__)
        text = text or by_place(
            await in_thread(
                edit_plan_tool.text_lines, source["suffix"], source["bytes"]
            )
        )
    except Exception as error:
        LOGGER.warning("made_file_text_failed type=%s", type(error).__name__)
        return None
    LOGGER.info("made_file_text_read suffix=%s chars=%d", source["suffix"], len(text))
    size = ""
    if source["suffix"] == "docx":
        # "Truyện dài bao nhiêu chữ rồi?" was answered with a guess, 1.500 for 1.693 words.
        words = word_count([line for line in text.splitlines() if line[:1] != "["])
        size = f"\n(Counted by the host: {words} words in the file, tiếng)"
    name = wish.name
    if clean is not None:
        name, text = await clean(name, text)
    if len(text) > TEXT_CHARS:
        text = text[:TEXT_CHARS] + CUT
    return f"{HEAD}{name}{size}\n\n{text}".encode()
