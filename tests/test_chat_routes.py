"""Test the exchange of conversations between devices on the real routes (ADR-255)."""

import json
import logging

import pytest

from tests.test_chat_store import DAY, NOW, chat_row, message
from tests.test_memory_routes import code, state_client
from tests.test_product_harness import PREFIX, bearer

CHATS = PREFIX + "/chats"


@pytest.fixture
def app(auth_settings, tmp_path):
    """The composed app with a state directory, and the credentials of two accounts."""
    with state_client(tmp_path) as client:
        client.app.state.chat_store.reserve = 0
        yield client, auth_settings


def call(app, path, body, index=0, status=200):
    """Send one request as an account and return its answer."""
    client, settings = app
    headers = bearer(settings, index)
    if path != "list":
        body = {"owner": owner_of(app, index)} | body
    response = client.post(f"{CHATS}/{path}", headers=headers, json=body)
    assert response.status_code == status, response.text
    return response.json()


def owner_of(app, index=0):
    """The account as the list names it."""
    return call(app, "list", {}, index)["owner"]


class Device:
    """What a browser does: rows with stamps, noted deletions and rounds of exchange."""

    def __init__(self, app, clock=0):
        """Start without conversations; ``clock`` is how wrong this device's clock is."""
        self.app, self.wrong, self.time = app, clock, 0
        self.chats, self.rows, self.synced, self.gone = {}, {}, {}, []
        # What was written here since the last finished exchange, as (chat, message).
        self.mine = set()
        self.between = self.stop = None

    def now(self):
        """The time by this device."""
        self.time += 1
        return NOW + self.time + self.wrong

    def write(self, identifier, text, chat="c1"):
        """Write or edit one message."""
        old = self.rows.get(identifier, message(identifier, "", chat=chat))
        self.rows[identifier] = old | dict(content=text, savedAt=self.now())
        self.chats[chat] = chat_row(chat, savedAt=self.now())
        self.mine.add((chat, identifier))

    def remove(self, identifier, chat="c1"):
        """Delete one message."""
        del self.rows[identifier]
        self.gone.append((chat, identifier))

    def remove_chat(self, chat="c1"):
        """Delete one conversation."""
        self.chats.pop(chat)
        self.rows = {k: row for k, row in self.rows.items() if row["convId"] != chat}
        self.gone.append((chat, None, self.synced.pop(chat, (None, 0))[1]))

    def of(self, chat):
        """The messages of one conversation."""
        return [row for row in self.rows.values() if row["convId"] == chat]

    def round(self):
        """Exchange everything that is new here or there."""
        listing = call(self.app, "list", {})
        if not listing["on"]:
            return
        whole = [(row[0], row[2]) for row in self.gone if row[1] is None]
        if whole:
            call(self.app, "delete", {"chats": whole})
        gone = [(row[0], row[1]) for row in self.gone if row[1]]
        self.gone = []
        there = {
            name: (rev, at) for name, rev, at in call(self.app, "list", {})["chats"]
        }
        for chat in {*self.chats, *there, *(chat for chat, _ in gone)}:
            rev, deleted = there.get(chat, (None, None))
            mine = any(key == chat for key, _ in self.mine)
            if deleted and not mine:
                self.chats.pop(chat, None)
                self.rows = {
                    k: row for k, row in self.rows.items() if row["convId"] != chat
                }
                continue
            names = [name for key, name in gone if key == chat]
            if mine or names or self.synced.get(chat) != (listing["store"], rev):
                self.exchange(chat, names, bool(deleted))

    def exchange(self, chat, gone, back):
        """Merge one conversation until nothing is left."""
        written, more = set(self.mine), True
        while more:
            body = dict(id=chat, back=back, chat=self.chats.get(chat), gone=gone)
            body["have"] = [[row["id"], row["savedAt"]] for row in self.of(chat)]
            answer = call(self.app, "merge", body)
            more, back = answer["more"], False
            self.chats[chat] = answer["chat"] or self.chats[chat]
            self.rows |= {row["id"]: row for row in answer["messages"]}
            for name in answer["gone"]:
                del self.rows[name]
        if self.stop:
            return
        if self.between:
            self.between()
        done, rev = answer["done"], answer["rev"]
        same = []
        for name in answer["want"]:
            body = dict(id=chat, base=rev, messages=[self.rows[name]])
            part = call(self.app, "messages", body)
            same.append(part["same"])
            rev = part["rev"]
        if done or all(same):
            self.synced[chat] = answer["store"], rev
            self.mine -= {key for key in written if key[0] == chat}


def settle(*devices):
    """Let every device exchange until nothing can change any more."""
    for _ in range(3):
        for device in devices:
            device.round()
    first = devices[0]
    for device in devices[1:]:
        assert device.rows == first.rows and device.chats == first.chats
    return {name: row["content"] for name, row in first.rows.items()}


@pytest.fixture
def devices(app):
    """Two browsers of one account that share one conversation."""
    call(app, "list", {"start": True})
    one, two = Device(app), Device(app)
    one.write("m1", "một")
    one.write("m2", "hai")
    assert settle(one, two) == {"m1": "một", "m2": "hai"}
    return one, two


def new_on_both(one, two):
    """Each writes in the same conversation and in one of its own."""
    one.write("x1", "của một")
    two.write("x2", "của hai")
    two.write("y1", "riêng", "c2")
    return {"m1": "một", "m2": "hai", "x1": "của một", "x2": "của hai", "y1": "riêng"}


def same_message(one, two):
    """Both edit one message; the later edit stays."""
    one.write("m1", "sửa trước")
    two.time = one.time + 10
    two.write("m1", "sửa sau")
    return {"m1": "sửa sau", "m2": "hai"}


def message_deleted(one, two):
    """A deleted message does not come back from the other device."""
    one.remove("m2")
    return {"m1": "một"}


def chat_deleted(one, two):
    """A deleted conversation goes everywhere."""
    one.remove_chat()
    return {}


def deleted_but_continued(one, two):
    """Somebody went on with it offline, on a device whose clock is a day behind."""
    two.wrong = -DAY
    one.remove_chat()
    one.round()
    two.write("m3", "viết tiếp")
    return {"m1": "một", "m2": "hai", "m3": "viết tiếp"}


def deleted_long_after_the_other_went_on(one, two):
    """Deleted without a network; the other device had already gone on with it for days."""
    two.write("m3", "viết tiếp")
    two.round()
    one.remove_chat()
    return {"m1": "một", "m2": "hai", "m3": "viết tiếp"}


def write_between(one, two):
    """The other device writes after this one has merged and before it sends."""
    one.write("x1", "của một")
    two.write("x2", "của hai")

    def once():
        """Let the other device go in between, once."""
        one.between = None
        two.round()

    one.between = once
    return {"m1": "một", "m2": "hai", "x1": "của một", "x2": "của hai"}


def closed_midway(one, two):
    """The page is closed after the merge; its message goes with a later round."""
    one.write("x1", "của một")
    one.stop = True
    one.round()
    one.stop = False
    return {"m1": "một", "m2": "hai", "x1": "của một"}


def store_deleted_and_started_again(one, two):
    """Deleting the copy of the server deletes nothing on any device."""
    call(one.app, "delete", {"store": True})
    one.round()
    two.round()
    assert len(one.rows) == len(two.rows) == 2
    call(one.app, "list", {"start": True})
    return {"m1": "một", "m2": "hai"}


@pytest.mark.parametrize(
    "story",
    [
        new_on_both,
        same_message,
        message_deleted,
        chat_deleted,
        deleted_but_continued,
        deleted_long_after_the_other_went_on,
        write_between,
        closed_midway,
        store_deleted_and_started_again,
    ],
)
def test_two_devices_end_up_equal_and_lose_nothing(devices, story):
    wanted = story(*devices)
    assert settle(*devices) == wanted


def test_an_account_reaches_only_its_own_store(app, caplog):
    caplog.set_level(logging.INFO)
    assert call(app, "list", {})["on"] is False
    assert code_of(app, "merge", {"id": "c1", "chat": chat_row("c1")}, 409) == (
        "chat_store_off"
    )
    mine = Device(app)
    call(app, "list", {"start": True})
    mine.write("m1", "Chuyện riêng của tôi")
    mine.round()
    other = call(app, "list", {}, index=1)
    assert other["on"] is False and other["owner"] != call(app, "list", {})["owner"]
    call(app, "list", {"start": True}, index=1)
    call(app, "merge", {"id": "c1"}, index=1, status=404)
    whole = {"chats": [("c1", 9)]}
    assert call(app, "delete", whole, index=1) == {"deleted": 0}
    assert call(app, "delete", whole) == {"deleted": 1}
    assert "Chuyện riêng" not in caplog.text and "Kho" not in caplog.text


@pytest.mark.parametrize(
    "path,body",
    [
        ("merge", {"id": "c1", "chat": chat_row("c1")}),
        ("messages", {"id": "m", "base": 1, "messages": [message("x", "a", chat="m")]}),
        ("delete", {"chats": [["c2", 9]]}),
        ("delete", {"store": True}),
    ],
)
def test_a_request_made_for_another_account_is_refused(app, path, body):
    """Somebody else logged in in the same browser while a round of the first one ran."""
    for index in (0, 1):
        call(app, "list", {"start": True}, index)
    call(app, "merge", {"id": "c2", "chat": chat_row("c2")}, index=1)
    before = call(app, "list", {}, index=1)
    refusal = call(app, path, body | {"owner": owner_of(app)}, index=1, status=409)
    assert refusal["detail"]["code"] == "chat_account_changed"
    assert call(app, "list", {}, index=1) == before
    # A page that does not say whom it works for is refused too.
    client, settings = app
    response = client.post(f"{CHATS}/{path}", headers=bearer(settings, 1), json=body)
    assert response.status_code == 422


def code_of(app, path, body, status):
    """The code of a refused request."""
    return call(app, path, body, status=status)["detail"]["code"]


@pytest.mark.parametrize(
    "path,body",
    [
        ("merge", {"id": "../c1", "chat": chat_row("../c1")}),
        ("merge", {"id": "c1", "chat": chat_row("c2")}),
        (
            "messages",
            {"id": "c1", "base": 1, "messages": [message("m1", "bí mật", chat="c2")]},
        ),
        ("messages", {"id": "c1", "base": 1, "messages": [{"content": "bí mật"}]}),
        ("delete", {}),
        ("delete", {"chats": [["c1", 1]], "store": True}),
        ("delete", {"every": True}),
        ("delete", {"chats": [["c1"]]}),
    ],
)
def test_a_wrong_request_is_refused_without_repeating_it(app, path, body):
    client, settings = app
    body = {"owner": owner_of(app)} | body
    response = client.post(f"{CHATS}/{path}", headers=bearer(settings), json=body)
    assert response.status_code == 422 and "bí mật" not in response.text
    assert code(response) == "chat_request_invalid"


def test_a_message_with_ten_files_fits_and_more_than_two_megabytes_does_not(app):
    call(app, "list", {"start": True})
    rev = call(app, "merge", {"id": "c1", "chat": chat_row("c1")})["rev"]
    files = [dict(name=f"{i}.pdf", content="x" * 65536) for i in range(10)]
    row = message("m1", "đọc giúp", attachments=files)
    call(app, "messages", {"id": "c1", "base": rev, "messages": [row]})
    assert call(app, "merge", {"id": "c1"})["messages"] == [row]
    rows = [message(f"m{i}", "x" * 700_000) for i in range(3)]
    client, settings = app
    response = client.post(
        f"{CHATS}/messages",
        headers=bearer(settings) | {"Content-Type": "application/json"},
        content=json.dumps(
            {"owner": owner_of(app), "id": "c1", "base": rev, "messages": rows}
        ),
    )
    assert response.status_code == 413 and code(response) == "request_limit"


@pytest.mark.usefixtures("text_only_unrestricted")
def test_a_text_only_profile_keeps_no_chats_and_is_not_taken_for_a_deleted_store(
    auth_settings, tmp_path, monkeypatch
):
    """Its state directory may be another one, so a second store would start there."""
    monkeypatch.setenv("AEVRA_PROFILE", "unrestricted")
    monkeypatch.setenv("AEVRA_ALLOW_TESTING_PROFILE", "1")
    with state_client(tmp_path) as client:
        answer = call((client, auth_settings), "list", {})
        assert answer["on"] is None and answer["owner"]
        call((client, auth_settings), "list", {"start": True}, status=503)
    assert not list(tmp_path.glob("state-chats/*"))


def test_without_a_state_directory_the_app_starts_and_says_so(auth_settings, tmp_path):
    with state_client(tmp_path, state=False) as client:
        assert client.app.state.chat_store is None
        app = (client, auth_settings)
        # Who is logged in is told all the same, and nobody reads this as a deleted store.
        answer = call(app, "list", {})
        assert answer["on"] is None and answer["owner"]
        for path, body in (("list", {"start": True}), ("delete", {"store": True})):
            refusal = call(app, path, body, status=503)
            assert refusal["detail"]["code"] == "chat_store_unavailable"
