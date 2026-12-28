"""Keep the office templates in PostgreSQL beside the JSON files (ADR-239).

At start the store copies the bundled templates into the table, so the database holds the same
set, and reads the ones the owner added. The app never depends on it: without a database, or
before migration 0007, the JSON files are used alone.
"""

import hashlib
import json
import logging
import time

from sqlalchemy import text

from src.application.services import template_catalog

LOGGER = logging.getLogger(__name__)
REFRESH_SECONDS = 60
EXISTS = "SELECT to_regclass('assistant.office_templates') IS NOT NULL"
PRESENT = "SELECT kind,id,sha256 FROM assistant.office_templates WHERE origin='bundled'"
ADDED = "SELECT kind,body FROM assistant.office_templates WHERE origin='user' ORDER BY kind,id"
SAVE = (
    "INSERT INTO assistant.office_templates (kind,id,origin,body,editions,sha256) VALUES "
    "(:kind,:id,:origin,CAST(:body AS jsonb),:editions,:sha256) "
    "ON CONFLICT (kind,id,origin) DO UPDATE SET body=EXCLUDED.body,editions=EXCLUDED.editions,"
    "sha256=EXCLUDED.sha256,updated_at=now()"
)
REMOVE = "DELETE FROM assistant.office_templates WHERE kind=:kind AND id=:id AND origin=:origin"


def row_of(kind, body, origin):
    """The columns of one template."""
    written = json.dumps(body, ensure_ascii=False, sort_keys=True, allow_nan=False)
    return dict(
        kind=kind,
        id=body["id"],
        origin=origin,
        body=written,
        editions=list(body["editions"]),
        sha256=hashlib.sha256(written.encode()).hexdigest(),
    )


class TemplateStore:
    """Copy bundled templates into the table and read the added ones."""

    def __init__(self, sessions, clock=time.monotonic):
        """Take the app's session factory."""
        self.sessions, self.clock = sessions, clock
        self.ready, self.read_at = False, None

    async def start(self):
        """Bring the table up to date with this release; False leaves the app on the files."""
        try:
            async with self.sessions() as session, session.begin():
                self.ready = bool(await session.scalar(text(EXISTS)))
                if self.ready:
                    await self.copy_bundled(session)
        except Exception as error:
            self.ready = False
            LOGGER.warning("office_templates_offline error=%s", type(error).__name__)
            return False
        if not self.ready:
            LOGGER.info("office_templates_offline reason=no_table")
            return False
        await self.refresh(force=True)
        return True

    async def copy_bundled(self, session):
        """Write new and changed templates, and remove the ones this release dropped."""
        rows = {
            (kind, key): row_of(kind, body, "bundled")
            for kind in template_catalog.KINDS
            for key, body in template_catalog.bundled(kind).items()
        }
        held = {
            (row.kind, row.id): row.sha256
            for row in (await session.execute(text(PRESENT))).all()
        }
        changed = [row for key, row in rows.items() if held.get(key) != row["sha256"]]
        gone = [
            dict(kind=kind, id=key, origin="bundled")
            for kind, key in held.keys() - rows.keys()
        ]
        if changed:
            await session.execute(text(SAVE), changed)
        if gone:
            await session.execute(text(REMOVE), gone)
        LOGGER.info(
            "office_templates_copied total=%d changed=%d removed=%d",
            len(rows),
            len(changed),
            len(gone),
        )

    async def refresh(self, force=False):
        """Read the added templates again when the last reading is a minute old."""
        now = self.clock()
        fresh = self.read_at is not None and now - self.read_at < REFRESH_SECONDS
        if not self.ready or (fresh and not force):
            return
        self.read_at = now
        try:
            async with self.sessions() as session:
                rows = (await session.execute(text(ADDED))).all()
        except Exception as error:
            # The templates read last stay in use.
            LOGGER.warning("office_templates_unread error=%s", type(error).__name__)
            return
        refused = template_catalog.install([(row.kind, row.body) for row in rows])
        LOGGER.info("office_templates_read added=%d refused=%d", len(rows), refused)

    async def add(self, kind, body):
        """Save one template of the owner after the check of its kind."""
        template_catalog.checked(kind, body)
        async with self.sessions() as session, session.begin():
            await session.execute(text(SAVE), row_of(kind, body, "user"))

    async def remove(self, kind, identifier):
        """Delete one template of the owner; True when there was one."""
        async with self.sessions() as session, session.begin():
            done = await session.execute(
                text(REMOVE), dict(kind=kind, id=identifier, origin="user")
            )
        return done.rowcount > 0

    async def added(self):
        """The owner's templates as stored."""
        async with self.sessions() as session:
            rows = (await session.execute(text(ADDED))).all()
        return [(row.kind, row.body) for row in rows]
