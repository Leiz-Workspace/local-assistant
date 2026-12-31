"""The office templates in PostgreSQL beside the JSON files (ADR-239)."""

import copy
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.application.services import document_templates, editions, template_catalog
from src.infrastructure.repositories import template_store
from src.infrastructure.repositories.template_store import TemplateStore, row_of


@pytest.fixture(autouse=True)
def nothing_added():
    """Every test starts and ends with the files alone."""
    template_catalog.install([])
    yield
    template_catalog.install([])


class Sessions:
    """Stand in for the session factory: answers by statement, and records what is written."""

    def __init__(self, exists=True, held=(), added=(), fail=False):
        """Keep the answers of the fake database."""
        self.exists, self.held, self.rows, self.fail = exists, held, added, fail
        self.written, self.reads = [], 0

    def __call__(self):
        """A session is the object itself."""
        if self.fail:
            raise ConnectionError("no database")
        return self

    async def __aenter__(self):
        """Enter a session or a transaction."""
        return self

    async def __aexit__(self, *_):
        """Leave it."""

    def begin(self):
        """A transaction of the session."""
        return self

    async def scalar(self, _):
        """Whether the table exists."""
        return self.exists

    async def execute(self, statement, values=None):
        """Answer the two readings and record every writing."""
        said = str(statement)
        if said == template_store.PRESENT:
            return SimpleNamespace(all=lambda: list(self.held))
        if said == template_store.ADDED:
            self.reads += 1
            return SimpleNamespace(all=lambda: list(self.rows))
        self.written.append((said, values))
        return SimpleNamespace(rowcount=1)


def own(kind="sheet", **changes):
    """A template of the owner, made from a bundled one."""
    body = copy.deepcopy(next(iter(template_catalog.bundled(kind).values())))
    return {**body, **changes}


def added(kind, body):
    """One row as PostgreSQL returns it."""
    return SimpleNamespace(kind=kind, body=body)


@pytest.mark.asyncio
async def test_the_first_start_copies_every_template():
    """All four libraries go into the table, each with its digest and editions."""
    sessions = Sessions()
    assert await TemplateStore(sessions).start()
    ((_, rows),) = sessions.written
    count = sum(len(template_catalog.bundled(kind)) for kind in template_catalog.KINDS)
    assert len(rows) == count and {row["origin"] for row in rows} == {"bundled"}
    assert {row["kind"] for row in rows} == set(template_catalog.KINDS)


@pytest.mark.asyncio
async def test_a_later_start_writes_only_what_changed():
    """An unchanged row is left alone, a changed one written, a dropped one removed."""
    rows = [
        row_of(kind, body, "bundled")
        for kind in template_catalog.KINDS
        for body in template_catalog.bundled(kind).values()
    ]
    held = [
        SimpleNamespace(**{k: row[k] for k in ("kind", "id", "sha256")}) for row in rows
    ]
    held[0].sha256 = "0" * 64
    held.append(SimpleNamespace(kind="sheet", id="mau-da-bo", sha256="1" * 64))
    sessions = Sessions(held=held)
    assert await TemplateStore(sessions).start()
    (_, saved), (_, gone) = sessions.written
    assert [row["id"] for row in saved] == [rows[0]["id"]]
    assert [row["id"] for row in gone] == ["mau-da-bo"]


@pytest.mark.asyncio
@pytest.mark.parametrize("sessions", [Sessions(exists=False), Sessions(fail=True)])
async def test_without_the_table_the_files_are_used(sessions):
    """No migration yet, or no database: the app keeps the JSON templates and starts."""
    store = TemplateStore(sessions)
    assert not await store.start()
    await store.refresh()
    assert sessions.reads == 0
    assert template_catalog.usable("sheet") == editions.allowed(
        template_catalog.bundled("sheet")
    )


@pytest.mark.asyncio
async def test_an_added_template_joins_and_takes_precedence():
    """A new id is added; the id of a bundled template replaces it; a bad one is refused."""
    first = own()
    rows = [
        added("sheet", {**first, "id": "mau-cua-toi"}),
        added("sheet", {**first, "name": "Tên tôi đặt"}),
        added("sheet", {"id": "hong"}),
    ]
    assert await TemplateStore(Sessions(added=rows)).start()
    usable = template_catalog.usable("sheet")
    assert usable["mau-cua-toi"] and usable[first["id"]]["name"] == "Tên tôi đặt"
    assert "hong" not in usable


@pytest.mark.asyncio
async def test_added_templates_are_read_at_most_once_a_minute():
    """A file made right after another does not ask the database again."""
    now = [0.0]
    sessions = Sessions()
    store = TemplateStore(sessions, clock=lambda: now[0])
    await store.start()
    await store.refresh()
    assert sessions.reads == 1
    now[0] = 61
    await store.refresh()
    assert sessions.reads == 2


@pytest.mark.asyncio
async def test_only_a_sound_template_is_saved():
    """The command checks a template before it reaches the table."""
    sessions = Sessions()
    store = TemplateStore(sessions)
    with pytest.raises(Exception):
        await store.add("sheet", {"id": "hong"})
    assert not sessions.written
    await store.add("sheet", own(id="mau-cua-toi"))
    assert sessions.written[0][1]["origin"] == "user"


def test_the_administrative_edition_sees_only_its_templates(monkeypatch):
    """The split asked for on 2026-12-28 is one setting away."""
    monkeypatch.setenv("ASSISTANT_EDITION", "hanh_chinh")
    # A person's CV and a company profile are no papers of an office.
    own = {"cv-xin-viec", "ho-so-nang-luc"}
    assert (
        set(template_catalog.usable("word")) == set(document_templates.library()) - own
    )
    assert set(template_catalog.usable("writing")) == {
        "giao-an-trung-hoc",
        "giao-an-tieu-hoc",
        "giao-an-mam-non",
        "giao-an-trai-nghiem",
        "de-kiem-tra",
        "phieu-bai-tap",
        "de-cuong-on-tap",
        "bai-thu-hoach",
        "bao-cao-thi-nghiem",
        "bai-phat-bieu",
        "kich-ban-mc",
        "tai-lieu-dai",
    }
    assert template_catalog.usable("deck") == {}
    monkeypatch.setenv("ASSISTANT_EDITION", "la")
    assert editions.active() == "ca_nhan"


@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("TEMPLATE_STORE_TEST_URL"),
    reason="needs a throwaway PostgreSQL at revision 0007",
)
async def test_the_store_on_a_real_database():
    """Copy, add, read, remove, with the runtime role's own grants."""
    from src.infrastructure.database.connection import (
        create_database_engine,
        create_session_factory,
    )

    engine = create_database_engine(os.environ["TEMPLATE_STORE_TEST_URL"])
    try:
        store = TemplateStore(create_session_factory(engine))
        assert await store.start()
        name = f"mau-{uuid4().hex[:8]}"
        await store.add("writing", own("writing", id=name))
        await store.refresh(force=True)
        assert name in template_catalog.usable("writing")
        assert await store.remove("writing", name)
        assert not await store.remove("writing", name)
        assert await store.start() and await store.added() == []
    finally:
        await engine.dispose()
