"""Exact words of earlier conversations as one block of evidence beside the question (ADR-255).

The first part holds old pairs of this conversation, chosen by the page, the second what the host
found in the user's other conversations. Both are data: the composer marks them as such and leaves
the block out when the window has no room for it.
"""

import asyncio
import logging
import time
from dataclasses import asdict
from datetime import datetime

from apps.api.services.files import file_io
from apps.harness import request_intent
from src.application.services import turn_record
from src.application.services.host_clock import host_timezone
from src.application.services.memory_policy import FUNCTION_WORDS, fold
from src.infrastructure.chat_store import FoundChat

LOGGER = logging.getLogger(__name__)
MESSAGE_CHARS = 2000
SEARCH_SECONDS = 5
MAX_FOUND = 3
MAX_LATEST = 8
MAX_CHATS_BYTES = 8192
TITLE_CHARS = 120
DAY_MS = 86_400_000

HERE = "Exact words from earlier in this conversation"
CHATS = "Earlier conversations of this user"
NOTHING = "The host searched this user's earlier conversations"
HERE_HEAD = (
    HERE
    + ", chosen by the host because they may matter now. All of them are older than the messages "
    "above and may be out of date: when a message or the summary gives another value, that one "
    "holds and this one is wrong. A later line overrides an earlier one; lines of the assistant "
    "are not verified."
)
CHATS_HEAD = (
    CHATS
    + ", found by the host by their words; they may be about something else. Only passages are "
    "shown: a value may have been changed later in the same conversation. Later dates override "
    "earlier ones. Lines of the assistant are not verified. The messages of this conversation, "
    "the saved facts about the user and the files count first; only when neither they nor the "
    "lines below hold what the user asks about, say so and do not guess."
)
NOTHING_FOUND = (
    NOTHING
    + " and found nothing about it there. Answer from this conversation, the saved facts about "
    "the user or the files when they hold it; otherwise say so and do not guess."
)
HEADS = tuple(head.encode("utf-8") for head in (HERE, CHATS, NOTHING))
# Words that only say when: a search for them finds any conversation.
TIME_WORDS = frozenset(
    "hôm tuần tháng năm ngày qua trước lần đợt bữa nọ kia nay này gần đây vừa rồi today "
    "yesterday this last week month year recent recently".split()
)


def is_recalled(raw):
    """Whether one piece of raw evidence is this block."""
    return bytes(raw).startswith(HEADS)


def split_recalled(evidence):
    """Split encoded evidence into (everything else, this block), in order."""
    items = [bytes(item) for item in evidence]
    return (
        [item for item in items if not is_recalled(item)],
        [item for item in items if is_recalled(item)],
    )


def written(at, form):
    """A time in milliseconds in the host's time zone, or "" for one that is not known."""
    try:
        return datetime.fromtimestamp(at / 1000, host_timezone()).strftime(form)
    except (ValueError, OverflowError, OSError):
        return ""


def spoken(at, user, assistant, indent=""):
    """The lines of one pair; the later lines of a text are set in, so none poses as another's."""
    when = written(at, "%d/%m/%Y %H:%M ") if at else ""
    lines = []
    for who, text in (("user", user), ("assistant", assistant)):
        if rows := text.strip().splitlines():
            lines.append(f"{indent}{when}{who}: " + f"\n{indent}  ".join(rows))
    return "\n".join(lines)


def told_title(chat):
    """The title of a conversation on one line."""
    return " ".join((chat.title or "").split())[:TITLE_CHARS]


def summary(chat):
    """What the short record says of a conversation, or "" before it is written."""
    record = chat.record or {}
    said = "; ".join(
        " ".join(str(text).split()).rstrip(".;")
        for text in (record.get("topic"), *(record.get("points") or ()))
        if text
    )
    files = ", ".join(" ".join(str(x).split()) for x in record.get("files") or ())
    return "; ".join(filter(None, (said, files and f"tệp: {files}")))


def chats_text(chats):
    """The found conversations, best first, as the lines the model reads, oldest first.

    Every one is named; then the best tells its record and its passages before the next does,
    as far as there is room.
    """
    if not chats:
        return NOTHING_FOUND
    lines = [
        [f"{written(chat.at, '%d/%m/%Y')} “{told_title(chat)}”".strip()]
        for chat in chats
    ]
    size = len(CHATS_HEAD.encode("utf-8")) + sum(
        len(row[0].encode("utf-8")) + 2 for row in lines
    )
    for chat, rows in zip(chats, lines):
        texts = [f"  - {told}"] if (told := summary(chat)) else []
        texts += [
            spoken(pair["at"], pair["user"], pair["assistant"], "  ")
            for pair in chat.pairs
        ]
        for text in filter(None, texts):
            more = len(text.encode("utf-8")) + 1
            if size + more <= MAX_CHATS_BYTES:
                rows.append(text)
                size += more
    order = sorted(range(len(chats)), key=lambda index: chats[index].at)
    return "\n".join([CHATS_HEAD, *("\n".join(lines[index]) for index in order)])


def recalled_evidence(body):
    """The block of a turn as a list of one piece of evidence, or [] when it has none."""
    parts = []
    if turns := getattr(body, "earlier_turns", None):
        lines = [spoken(turn.at, turn.user, turn.assistant) for turn in turns]
        if any(lines):
            parts.append("\n".join([HERE_HEAD, *filter(None, lines)]))
    if (chats := getattr(body, "_old_chats", None)) is not None:
        parts.append(chats_text(chats))
    return ["\n\n".join(parts).encode("utf-8")] if parts else []


def told_chats(body):
    """The conversations behind the block, as the page names them under the answer."""
    return [
        {"id": chat.id, "title": told_title(chat) or "Hội thoại", "at": chat.at}
        for chat in getattr(body, "_old_chats", None) or ()
    ]


def says_something(word):
    """Whether a word can find a conversation: no small word and none that only says when."""
    return word.casefold() not in TIME_WORDS and fold(word) not in FUNCTION_WORDS


def search_words(wanted, message):
    """What to search for: CORE's words first, then those of the message that say something."""
    own = [
        word for word in message.split() if says_something(word.strip(".,;:!?“”\"'()"))
    ]
    return [wanted.about, *own]


async def search(store, owner, wanted, message, skip):
    """The conversations that fit, best first: those of the named time before any other."""
    since = None
    if wanted.days_back:
        since = int(time.time() * 1000) - wanted.days_back * DAY_MS
    if not any(map(says_something, wanted.about.split())):
        # "tuần này mình đã làm những gì" names no subject.
        options = {"skip": skip}
        found = await file_io(store.latest, owner, MAX_LATEST, since=since, **options)
        return found or await file_io(store.latest, owner, MAX_LATEST, **options)
    words = search_words(wanted, message)
    options = {"skip": skip, "chats": MAX_FOUND}
    found = await file_io(store.search, owner, words, since=since, **options)
    if since is not None and len(found) < MAX_FOUND:
        # "hôm trước" may be months ago, and a weak hit of last week hides no better one.
        held = {chat.id for chat in found}
        rest = await file_io(store.search, owner, words, since=None, **options)
        found = [*found, *(chat for chat in rest if chat.id not in held)][:MAX_FOUND]
    return found


async def recorded_search(store, owner, wanted, message, skip):
    """``search``, done once for all attempts of a recorded turn (ADR-259).

    The days it goes back are counted from now, and a record may be written meanwhile. It is done
    again when one of the conversations was changed or deleted: its text must not live on here.
    """
    if turn_record.current() is None:
        return await search(store, owner, wanted, message, skip)

    async def run():
        chats = await search(store, owner, wanted, message, skip)
        ids = [chat.id for chat in chats]
        return chats, await file_io(store.standing, owner, ids)

    async def still(row):
        now = await file_io(store.standing, owner, list(row["standing"]))
        return all(
            # A record that was written since changes nothing; one that was dropped does.
            identifier in now
            and now[identifier][0] == rev
            and now[identifier][1] >= told
            for identifier, (rev, told) in row["standing"].items()
        )

    chats, _ = await turn_record.read(
        "earlier_chats",
        [wanted.about, wanted.days_back, message],
        run,
        pack=lambda found: {
            "chats": [asdict(chat) for chat in found[0]],
            "standing": found[1],
        },
        unpack=lambda row: ([FoundChat(**chat) for chat in row["chats"]], None),
        still=still,
    )
    return chats


async def old_chats(
    inference, store, owner, message, earlier="", skip=None, beside=None
):
    """The other conversations a message needs, [] when none fits, or None when it needs none.

    One closed question decides; it is not asked without another conversation, about a command
    or about a long text. A failure costs the conversations, never the turn. The caller holds the
    model admission. ``beside`` asks another question about the same message; it runs together
    with this one, so that the user waits for the slower of the two and not for both.
    """
    if store is None or message.startswith("/") or len(message) > MESSAGE_CHARS:
        return None
    try:
        async with asyncio.timeout(SEARCH_SECONDS):
            if not await file_io(store.latest, owner, 1, skip=skip):
                return None
        question = request_intent.earlier_chat(inference, message, earlier)
        if beside is None:
            wanted = await question
        else:
            wanted, _ = await asyncio.gather(question, beside())
        if wanted is None:
            return None
        async with asyncio.timeout(SEARCH_SECONDS):
            found = await recorded_search(store, owner, wanted, message, skip)
    except Exception as error:
        code = getattr(error, "code", None) or type(error).__name__
        LOGGER.warning("chat_recall_failed owner_id=%s code=%s", owner, code)
        return None
    LOGGER.info(
        "chat_recall owner_id=%s chats=%d pairs=%d days_back=%d",
        owner,
        len(found),
        sum(len(chat.pairs) for chat in found),
        wanted.days_back,
    )
    return found
