"""Which files the assistant created an edit request means (ADR-222 §14).

An upload is mounted on every later turn. A file the assistant made is mounted only when the
user's own latest message asks to change it, so an ordinary question after a created file
keeps the turn it had. Only message text and stored names are read, never file or tool text.

Pure functions: no store, no logging, no I/O.
"""

from __future__ import annotations

import re
import unicodedata

from src.application.services.code_intent import FILE_CODE_SUFFIXES, file_suffix
from src.application.services.file_claim_guard import fold
from src.application.services.file_edit_intent import QUOTED_SPAN, asks_edit
from src.application.services.file_storage_policy import PLAIN_TEXT_SUFFIXES
from src.application.services.file_turn_answer import ANSWER_CLAUSE, DONE_CLAIM
from src.application.services.file_turn_route import wants_edit
from src.application.services.output_naming import (
    HOST_LABEL,
    OLD_BASE_BYTES,
    clean_base,
    RESULT_LABEL,
    name_tokens,
    split_suffix,
    utf8_cut,
)

# A shorter stem ("a.docx") names a file only together with its suffix.
STEM_CHARS = 4
# Words for a file itself, matched on folded text.
FILE_WORDS = re.compile(
    r"\b(?:file|tep|word|excel|powerpoint|docx|xlsx|pptx|slide|sheet|van ban|tai lieu|"
    r"bang tinh|document|spreadsheet|presentation)\b"
)
# Words for a part of a file. They mean the created file only right after the answer that
# gave it. Accented text is matched accented: "có" is not "cỡ", "từ" is not "tủ".
PART_WORDS = (
    r"câu(?! hỏi| chuyện| trả lời)|dòng|hàng|cột|ô|mục|đoạn|phần|trang|bảng|tiêu đề|"
    r"chữ|nội dung|điều|khoản|cuối|đầu|thành"
)
PART = re.compile(
    rf"\b(?:{PART_WORDS}|row|column|cell|title|heading|paragraph|section)\b"
)
PART_PLAIN = re.compile(
    rf"\b(?:{fold(PART_WORDS)}|row|column|cell|title|heading|paragraph|section)\b"
)
PICTURE_WORD = re.compile(r"\b(?:anh|hinh|picture|image|photo|ban trinh chieu)\b")
PICTURE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")
# "chuyển file word đó sang pdf" asks for another format, which no edit can give.
CONVERTS = re.compile(
    r"\b(?:chuyen|doi|convert|xuat|export)\b[^.\n]*\b(?:sang|thanh|ra|to|as|into)\s+"
    r"(?:(?:file|tep|dang|dinh dang|a|an)\s+)*"
    r"(?:pdf|word|excel|powerpoint|docx|xlsx|pptx|csv|markdown|md|html|txt)\b"
)
# The user means the first version, not the newest one.
FIRST_VERSION = re.compile(r"\b(?:goc|ban dau|ban cu|original)\b")
ANSWER_FILE = re.compile(
    r"\b(?:tep|file|van ban|tai lieu|slide|ban trinh chieu|bai trinh chieu|bang tinh|word|"
    r"excel|powerpoint)\b|\.(?:docx|xlsx|pptx)\b",
    re.IGNORECASE,
)
# "Gửi lại slide cho tôi đi", and an answer that says it was done.
ASKS_FILE_AGAIN = re.compile(
    r"\b(?:gui|dua|cho (?:toi|minh|em|anh|chi) (?:xin )?|send|resend)\b(?: \S+){0,4}? ?"
    r"\b(?:lai|again|tep|file|slide|word|excel|powerpoint)\b"
)
SAYS_SENT = re.compile(
    r"\b(?:da|vua) (?:(?:duoc|kip) )?(?:gui|dinh kem|xuat)\b|\bco the tai (?:xuong|ve)\b|"
    r"\b(?:sent|attached|resent)\b"
)
# "Tệp bạn đã gửi" speaks of the user's own file.
USER_SENT = re.compile(
    r"\b(?:ban|anh|chi) (?:da |vua |moi )?(?:gui|dinh kem|tai len)\b"
)
# The same without the words for a text itself.
FILE_ITSELF = re.compile(r"\b(?:tep|file)\b|\.(?:docx|xlsx|pptx)\b", re.IGNORECASE)
# An Office file name as an answer shows it: quoted, bold or in a code span.
SHOWN_NAME = re.compile(
    r"[\"“`*]([^\"“”`*\r\n]{1,180}\.(?:docx|xlsx|pptx))(?=[\"”`*])", re.IGNORECASE
)
POINTS_AT_FILE = re.compile(
    r"^(?:(?:(?:trong|cua|theo)\s+)?(?:tep|file|tai lieu|van ban|(?:dieu|muc|phan)\s+\d+)"
    r"[\s,:]+)+"
)
FILE_NAME = re.compile(r"[^\r\n]{1,180}\.(?:docx|xlsx|pptx)", re.IGNORECASE)
OFFERS_FILE = re.compile(r"\b(?:tai|the ben duoi|download)\b")
# The host's own status line of an earlier turn, which a model may copy.
STATUS_COPY = re.compile(r"^\W*(?:trich\W+)?tep moi: *[`\"]")
# "Bạn muốn sửa tệp nào?", "tôi cần biết tên của tệp": the answer asks for the file itself.
WHICH_FILE = re.compile(
    r"\b(?:tep|file)\b(?: \S+){0,3}? (?:nao|gi)\b|\bten (?:\S+ ){0,2}?(?:tep|file)\b|"
    r"\b(?:which|what) file\b|\b(?:dinh kem|gui|tai) (?:\S+ ){0,3}?(?:tep|file)\b"
)
PLAIN_NOTE = (
    "[Host] Lượt này không tạo và không sửa tệp nào. Trả lời thẳng câu hỏi ngay trong khung "
    "chat; không nói đã thêm vào tệp hay có tệp để tải."
)
NO_NEW_FILE_ANSWER = (
    "Lượt này không có tệp nào được tạo hay sửa. Bạn hãy hỏi lại, và nói rõ nếu muốn đưa nội "
    "dung vào tệp."
)
NO_FILE_ANSWER = (
    "Lượt này tôi chưa sửa được tệp nào và không có tệp mới, vì không mở được tệp bạn muốn "
    "sửa trong cuộc trò chuyện này. Hãy đính kèm tệp đó rồi gửi lại yêu cầu."
)
NOTHING_SENT_ANSWER = (
    "Câu trả lời này chưa kèm tệp nào. Tôi không tìm thấy tệp bạn muốn nhận lại trong cuộc trò "
    "chuyện này; bạn mở câu trả lời đã tạo tệp để tải, hoặc nói rõ nội dung để tôi tạo lại."
)


# The same when the file was sent earlier and the store holds it no more (ADR-252).
GONE_FILE_ANSWER = (
    "Lượt này tôi chưa sửa được tệp nào và không có tệp mới, vì {names} không còn được lưu "
    "trên máy nữa. Hãy đính kèm lại tệp rồi gửi lại yêu cầu."
)
# Under an answer that gives the corrected text of a file the chat holds as text only.
TEXT_EDIT_NOTE = (
    "\n\n**Lưu ý:** lượt này không có tệp mới để tải về; tệp bạn đã gửi vẫn như cũ."
)
# After the answer: the earlier file to edit found no place beside the newer ones (ADR-252).
UNPLACED_FILE_NOTE = (
    "**Lưu ý:** lượt này chưa mở được {names} để sửa, vì một lượt chỉ mở được {limit} tệp và "
    "các tệp mới hơn đã chiếm hết chỗ. Hãy đính kèm lại riêng tệp đó rồi gửi lại yêu cầu."
)
# The same for a file the store holds no more, while other files of the chat are open.
GONE_FILE_NOTE = (
    "**Lưu ý:** {names} không còn được lưu trên máy nữa nên lượt này không mở được. Muốn sửa "
    "tệp đó, hãy đính kèm lại rồi gửi lại yêu cầu."
)
UNKEPT_FILE_NOTE = (
    "Lưu ý: lượt này chưa có tệp nào được sửa và không có tệp mới, vì máy chủ không còn giữ "
    "tệp gốc. Hãy đính kèm lại tệp rồi gửi lại yêu cầu."
)
UNEDITABLE_FILE_NOTE = (
    "Lưu ý: lượt này không có tệp nào được tạo hay sửa. Aevra sửa được tệp Word (.docx), "
    "Excel (.xlsx), PowerPoint (.pptx), tệp chữ và tệp mã nguồn."
)


def skipped_file_note(names) -> str:
    """Why no attached file of these names could be edited, for the end of an answer."""
    office = any(name.lower().endswith((".docx", ".xlsx", ".pptx")) for name in names)
    return UNKEPT_FILE_NOTE if office else UNEDITABLE_FILE_NOTE


def folded(text):
    """``fold`` of any value, with one space between words."""
    return " ".join(fold(str(text or "")).split())


def names_file(text, name):
    """True when ``text`` holds the file's full name, or its stem when long enough."""
    place = folded(text)
    if name and folded(name) in place:
        return True
    stem = folded(split_suffix(name)[0])
    return len(stem) >= STEM_CHARS and (
        re.search(rf"(?<!\w){re.escape(stem)}(?!\w)", place) is not None
    )


# The words a request uses for the kind of file it means, on folded text.
KIND_WORDS = {
    "docx": re.compile(r"\b(?:word|docx|van ban)\b"),
    "xlsx": re.compile(r"\b(?:excel|xlsx|bang tinh|sheet|spreadsheet)\b"),
    "pptx": re.compile(r"\b(?:powerpoint|pptx|slide|ban trinh chieu|presentation)\b"),
}
NAME_WORDS = 2
# A file name as a request writes it; the last part of a web address is none.
WRITTEN_NAME = re.compile(
    r"(?<![\w/.:@-])[\w.()+-]+\.(?:"
    + "|".join(
        sorted({*FILE_CODE_SUFFIXES, *PLAIN_TEXT_SUFFIXES}, key=len, reverse=True)
    )
    + r")(?!\w)",
    re.IGNORECASE,
)


# "cập nhật theo báo giá": the file named next is where the change comes from. Read right
# before a name, with at most one word between ("theo tệp báo giá").
SOURCE_LEAD = re.compile(
    r"\b(?:theo|khop voi|giong(?: nhu| voi)?|so voi|dua (?:tren|vao)|lay (?:tu|o|trong)|"
    r"according to|based on|match(?:es|ing)?|like|from)(?: \S+)?$"
)


def shared_words(said, name):
    """(length, place) of the most words of a file's name that stand in a row in ``said``."""
    wanted = name_tokens(split_suffix(name)[0])
    best, place = 0, 0
    for start in range(len(wanted)):
        for length in range(best + 1, len(wanted) - start + 1):
            part = wanted[start : start + length]
            found = [
                index
                for index in range(len(said) - length + 1)
                if said[index : index + length] == part
            ]
            if not found:
                break
            best, place = length, found[0]
    return best, place


def name_share(text, name):
    """How much of a file's name stands in a row in ``text``: 1 all of it, 0 no word."""
    if names_file(text, name):
        return 1
    words = name_tokens(split_suffix(name)[0])
    return shared_words(name_tokens(text), name)[0] / len(words) if words else 0


def named_files(text, names):
    """Those of ``names`` that ``text`` speaks of: by the name or NAME_WORDS words of it."""
    said = name_tokens(text)
    return [
        name
        for name in names
        if names_file(text, name) or shared_words(said, name)[0] >= NAME_WORDS
    ]


def meant_file(text, names, known=()):
    """The one of ``names`` the request means, or None when it leaves that open.

    People write "trong hợp đồng", not "hop-dong-thue-kho.docx". The whole name decides
    first, then the most words of a name in a row (at least NAME_WORDS), then the kind of
    file when there is one of it. Quoted text is content, not a name. A request that speaks
    of a second file as well ("cập nhật hợp đồng theo báo giá"), or of one that cannot be
    opened (``known`` holds the names of the conversation), is left open: nothing here tells
    the file to change from the one it is changed by.
    """
    names = list(names)
    closed = [
        name
        for name in known
        # A picture is never the file to change.
        if file_suffix(name, code_files=True)
        and not any(same_file(name, x) for x in names)
    ]
    if any(names_file(text, name) for name in closed):
        return None
    whole = [name for name in names if names_file(text, name)]
    written = WRITTEN_NAME.findall(str(text or ""))
    if written and not (whole or any(same_file(x, y) for x in written for y in names)):
        # "Sửa config.yaml": a file the conversation does not hold.
        return None
    if len(names) == 1:
        return names[0]
    if len(whole) > 1:
        return None
    spoken = QUOTED_SPAN.sub(" ", str(text or ""))
    said = name_tokens(spoken)
    shared = {name: shared_words(said, name) for name in names}
    most = max((length for length, _ in shared.values()), default=0)
    closest = whole or [name for name in names if shared[name][0] == most >= NAME_WORDS]
    plain = folded(spoken)
    kinds = [suffix for suffix, words in KIND_WORDS.items() if words.search(plain)]
    found = [name for name in names if split_suffix(name)[1] in kinds]
    if not closest:
        return found[0] if len(kinds) == 1 and len(found) == 1 else None
    if len(closest) > 1:
        return None
    (chosen,) = closest
    length, place = shared[chosen]
    if SOURCE_LEAD.search(" ".join(said[:place])) or (found and chosen not in found):
        return None
    # Another file is spoken of too when its name shares more words with the rest.
    rest = [*said[:place], "", *said[place + length :]]
    again = max(shared_words(rest, chosen)[0], NAME_WORDS - 1)
    others = (name for name in names if name != chosen)
    return None if any(shared_words(rest, x)[0] > again for x in others) else chosen


def names_part(text):
    """True when the request names a part of a file, or quotes the text to change."""
    if QUOTED_SPAN.search(text):
        return True
    typed = " ".join(unicodedata.normalize("NFC", text).lower().split())
    return (PART_PLAIN if fold(typed) == typed else PART).search(typed) is not None


def may_mean_file(text):
    """True when the message has a word for a file, a part of one or a picture in it."""
    spoken = folded(QUOTED_SPAN.sub(" ", str(text or "")))
    return bool(
        FILE_WORDS.search(spoken) or PICTURE_WORD.search(spoken) or names_part(text)
    )


DOWNLOADS = re.compile(r"\b(?:tai (?:ve|xuong)|download)\b")


def asks_for_file(text):
    """True when the message has a word for a file, or for sending or loading one."""
    spoken = folded(text)
    return any(
        pattern.search(spoken) for pattern in (FILE_WORDS, ASKS_FILE_AGAIN, DOWNLOADS)
    )


def other_file_attached(attachments):
    """True when a file other than a picture is attached: that file is then the one meant.

    A picture is not: it was the screenshot of the deck to put right (2026-12-30).
    """
    return any(
        not str(getattr(item, "name", "")).lower().endswith(PICTURE_SUFFIXES)
        for item in attachments or ()
    )


def asks_created_edit(text, names, previous="", creating=False) -> bool:
    """True when ``text`` asks to edit one of the created files ``names``.

    ``previous`` is the assistant's last answer and ``creating`` whether the message asks for
    a new file, which only a named created file overrides.
    """
    if not isinstance(text, str) or not names or not wants_edit(text):
        return False
    if CONVERTS.search(folded(text)):
        return False
    if any(names_file(text, name) for name in names):
        return True
    if creating:
        return False
    if FILE_WORDS.search(folded(QUOTED_SPAN.sub(" ", text))):
        return True
    return names_part(text) and any(names_file(previous, name) for name in names)


def version_key(name):
    """What the versions of one file share: its stem without the host's label, and suffix.

    Accents count: "luong Hạ.csv" and "luong Hà.csv" are two files.
    """
    stem, suffix = split_suffix(unicodedata.normalize("NFC", str(name)))
    return " ".join(HOST_LABEL.sub("", stem).casefold().split()), suffix


def same_file(written, name) -> bool:
    """True when ``written`` is a file's name, or its end, as people and models write it.

    Accents, separators and the host's label of a copy do not count: "tinh-luong.py" is
    "tinh_luong - bản sửa.py".
    """
    (stem, suffix), (full, kind) = version_key(written), version_key(name)
    end, words = name_tokens(stem), name_tokens(full)
    return suffix == kind and bool(end) and words[-len(end) :] == end


def is_edited_copy(name) -> bool:
    """True for the host's name of an edited copy, "a - bản sửa 2.csv".

    Not for a file a program made, nor for an edited copy of one.
    """
    stem, _ = split_suffix(unicodedata.normalize("NFC", str(name)))
    label = HOST_LABEL.search(stem)
    return label is not None and RESULT_LABEL not in label[0]


def copy_sources(rows):
    """{id of an edited copy: id of the upload it was made from}, of ``rows`` newest first.

    A row is (id, kind, name) and, for a copy, the ``edited_from`` of its manifest, which
    decides. Only a copy without that record goes by its name: the host opened the newest
    upload of the name, so that is the first one after it here.
    """
    uploads = {str(row[0]): row[0] for row in rows if row[1] == "files"}
    found = {}
    for place, (identifier, kind, name, *record) in enumerate(rows):
        if kind == "files" or not is_edited_copy(name):
            continue
        if record and record[0]:
            source = uploads.get(str(record[0]))
        else:
            key = version_key(name)
            source = next(
                (
                    row[0]
                    for row in rows[place + 1 :]
                    if row[1] == "files" and version_key(row[2]) == key
                ),
                None,
            )
        if source is not None:
            found[identifier] = source
    return found


def newest_versions(rows, text, same_name=False):
    """``rows`` as ``copy_sources`` reads them, without the versions a later one replaced.

    An older version stays when the request writes its full name or asks for the first one.
    An upload gives way to a later upload of its name and to its own edited copies. A file a
    program made from the upload ("ban-hang.csv", "ban-hang - kết quả.csv") may hold a part
    of it and replaces only what programs made. With ``same_name`` such a file does not even
    hide an upload of the very same name.
    """
    sources, said = copy_sources(rows), folded(text)
    first = FIRST_VERSION.search(said) is not None
    kept, taken, replaced = [], set(), set()
    for row in rows:
        identifier, kind, name = row[:3]
        source, key = sources.get(identifier), version_key(name)
        if kind == "files":
            versions = {identifier, ("files", key)}
            older = versions & replaced
        else:
            versions = {("made", key) if source is None else source}
            older = versions & replaced or (
                is_edited_copy(name) and ("files", key) in replaced
            )
            # The host cuts a long name before its label. "… Chi hội Phụ - bản sửa" was not
            # known as a version of "… Chi hội Phụ nữ", and the next edit lost the first one
            # (2026-12-31).
            base = clean_base(split_suffix(name)[0])
            cuts = {base, utf8_cut(base, OLD_BASE_BYTES)}
            short = {("cut", folded(cut), key[1]) for cut in cuts}
            if source is None and is_edited_copy(name):
                versions.add(("cut", folded(base), key[1]))
            elif source is None:
                older = older or short & replaced
        replaced |= versions
        whole = kind == "files" or source is not None
        shown = (whole and same_name, " ".join(name.casefold().split()))
        if shown in taken or (older and not first and folded(name) not in said):
            continue
        taken.add(shown)
        kept.append(row)
    return kept


def claims_file_edit(request, answer, picture=False) -> bool:
    """True when a file edit was asked and a clause of the answer says a file was changed.

    Beside a ``picture`` "văn bản" is the text that stands in it, and the answer gives it.
    """
    pattern, asked = FILE_ITSELF if picture else ANSWER_FILE, str(request or "")
    about = pattern.search(folded(request)) or (not picture and names_part(asked))
    if not about or not (asks_edit(request) or wants_edit(asked)):
        return False
    return any(
        DONE_CLAIM.search(" ".join(re.findall(r"\w+", folded(clause))))
        and pattern.search(folded(clause))
        for clause in ANSWER_CLAUSE.split(str(answer or "").replace("*", ""))
    )


def claims_file_sent(request, answer) -> bool:
    """True when a file was asked for again and the answer says that it was given.

    Read only on a turn that stored and sent no file.
    """
    if not ASKS_FILE_AGAIN.search(folded(request)):
        return False
    for clause in ANSWER_CLAUSE.split(str(answer or "").replace("*", "")):
        words = " ".join(re.findall(r"\w+", folded(clause)))
        if SAYS_SENT.search(words) and not USER_SENT.search(words):
            return True
    return False


def is_status_copy(line) -> bool:
    """True for a line that reads like the host's status line for a stored file."""
    return STATUS_COPY.search(folded(line)) is not None


def names_known_file(shown, texts) -> bool:
    """Whether shown words are the name of a file, as in "**tệp Hop dong.docx**"."""
    shown = POINTS_AT_FILE.sub("", shown)
    return any(
        isinstance(text, str) and FILE_NAME.fullmatch(text) and shown == folded(text)
        for text in texts
    )


def offers_unknown_file(answer, texts) -> bool:
    """True when the answer offers a file that no message of the conversation names.

    Read only on a turn that stored no file: a copied status line, or a new Office name in a
    clause that says it was made or can be downloaded, is then never true.
    """
    known = folded(" ".join(text for text in texts if isinstance(text, str)))
    known = f"{known} {known.replace(chr(92), '')}"
    for line in str(answer or "").splitlines():
        if is_status_copy(line):
            return True
        for clause in ANSWER_CLAUSE.split(line):
            words = " ".join(re.findall(r"\w+", folded(clause)))
            if not (DONE_CLAIM.search(words) or OFFERS_FILE.search(words)):
                continue
            if any(
                name not in known and not names_known_file(name, texts)
                for name in map(folded, SHOWN_NAME.findall(clause.replace("\\", "")))
            ):
                return True
    return False


def asks_which_file(answer) -> bool:
    """True when an answer asks the user which file to edit, or to send it."""
    return "?" in str(answer or "") and WHICH_FILE.search(fold(answer)) is not None


def plain_messages(messages):
    """The conversation to ask once more: no copied status line, and the host's note."""
    plain = []
    for item in messages:
        content = item["content"]
        if item["role"] == "assistant":
            lines = [x for x in content.splitlines() if not is_status_copy(x)]
            content = "\n".join(lines).strip() or "Đã xong."
        plain.append({**item, "content": content})
    plain[-1]["content"] += f"\n\n{PLAIN_NOTE}"
    return plain
