"""A recording or video among the files of a chat turn: read by its transcript, counted in minutes.

Its speech is written down in the background (``recording_jobs``), never within a turn, so a turn
puts the minutes it is asked about first and says how far the transcript goes.
"""

import math

from apps.harness.turn_pages import KeptFile
from src.application.services.page_text import UNREAD, SavedPages, grouped
from src.application.services.recording_text import (
    meant_items,
    prepared,
    progress,
    recording_content,
)

# What is kept of a recording is a few lines of text; only a file as small is looked up.
STUB_SUFFIX, STUB_BYTES = ".txt", 1024
# Asked besides in the closed question of a turn that holds a recording.
RECORDING_QUESTION = (
    "\nSome of these files are recordings, counted in minutes. With named, first and last are then "
    "the minutes meant: phút 12 is 12 to 12; từ phút 30 đến phút 40 is 30 to 40; 1 giờ 5 phút is "
    "65 to 65; of 61 minutes, the last five are 57 to 61. Copy those words into words as well. A "
    "question on what somebody said or decided, without a time, is whole."
)
# Behind the question for the unit, when pictures of another file have two ways to be numbered.
RECORDING_UNIT = " minute: a minute of a recording."


def heard_words(told):
    """What ``progress`` says of a recording that is not finished: "mới chép lời được 24/61 phút"."""
    words = []
    if told["done"] < told["minutes"]:
        words.append(f"mới chép lời được {told['done']}/{told['minutes']} phút")
    if told["seen"] < told["frames"]:
        words.append(f"mới xem {told['seen']}/{told['frames']} hình")
    return " và ".join(words)


class Recording(KeptFile):
    """One recording of the request with what was written down of it by now.

    Its items are stretches of about three minutes of speech and chosen frames of a video.
    """

    # The turn itself reads no item of it, and never waits for one.
    readable = False
    silent = False

    @property
    def name(self):
        """The name the user gave the recording; its text is kept under that and ".txt"."""
        return self.item.name.removesuffix(STUB_SUFFIX)

    @property
    def behind(self):
        """Whether something of it is still to be heard or seen."""
        return not prepared(self.saved.record) or bool(self.saved.numbers(UNREAD))

    @property
    def most_named(self):
        """How many minutes of a named range count: all, since none of them is read now."""
        return self.count()

    def progress(self):
        """Its minutes and frames, and how many of each are done."""
        return progress(self.saved.record, self.saved.saved)

    def told(self):
        """What the closed question says of it."""
        return {"minutes": self.count()}

    def count(self, unit=None):
        """How many minutes it has."""
        return self.progress()["minutes"]

    def meant(self, number, unit="minute"):
        """The items around a minute the user names."""
        return meant_items(self.saved.record, number)

    def asks(self, number):
        """Whether the page worker reads this item: a frame, never speech."""
        return self.saved.items[number]["why"] == "frame"

    def shown(self, limit, asked=()):
        """The item with the transcript known now, within ``limit`` bytes."""
        content, info = recording_content(self.item.name, self.saved, asked, limit)
        return self.sent.model_copy(
            update={"content": content, "cut": info["truncated"]}
        )

    def places(self, numbers):
        """Where items are, in minutes as the time marks count them: "phút 42–48"."""
        minutes = set()
        for number in numbers:
            place = self.saved.items[number]["place"]
            first = int(place.get("from", place.get("at")) // 60)
            last = math.ceil(place.get("to", 0) / 60)
            minutes.update(range(first, max(first + 1, last)))
        ranges = grouped(sorted(minutes))
        return "phút " + ", ".join(f"{first}–{last + 1}" for first, last in ranges)

    def left_words(self):
        """What the host says of it when it is not finished."""
        return heard_words(self.progress())

    def missing_words(self, named, left):
        """What of it the answer could not use, or "".

        ``named`` says whether the message named minutes, ``left`` are their items not done yet.
        """
        if not named or not prepared(self.saved.record):
            return self.left_words()
        frames = [number for number in left if self.asks(number)]
        speech = [number for number in left if number not in frames]
        words = [f"chưa chép lời {self.places(speech)}"] if speech else []
        if frames:
            words.append(f"chưa xem hình ở {self.places(frames)}")
        return " và ".join(words)


def kept_recording(store, owner, row, item, sent):
    """The ``Recording`` a kept ``.txt`` stands for, or None for any other file.

    ``row`` is its manifest, ``item`` the file as the model reads it and ``sent`` that of the
    request. It is taken before anything was heard: the answer then says so. This reads the disk.
    """
    if (
        item.copy
        or not row["name"].lower().endswith(STUB_SUFFIX)
        or row["size"] > STUB_BYTES
    ):
        return None
    saved = SavedPages.of(store, owner, row["sha256"])
    if saved is None or not saved.recording:
        return None
    return Recording(item, row["sha256"], saved, [], sent)
