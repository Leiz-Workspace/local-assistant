"""List, add, remove or export the office templates the owner keeps in PostgreSQL (ADR-239).

    DATABASE_URL=... python scripts/office_templates.py list
    DATABASE_URL=... python scripts/office_templates.py add sheet my_template.json
    DATABASE_URL=... python scripts/office_templates.py remove sheet my-template
    DATABASE_URL=... python scripts/office_templates.py export folder/

A file holds one template, or ``{"templates": [...]}`` like the files in configs/. The app reads
an added template within a minute, without a restart.
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.application.services import template_catalog  # noqa: E402
from src.infrastructure.database.connection import (  # noqa: E402
    create_database_engine,
    create_session_factory,
)
from src.infrastructure.repositories.template_store import TemplateStore  # noqa: E402


def bodies(path):
    """The templates of one file."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in ("templates", "designs", "outlines"):
        if key in data:
            return data[key]
    return [data]


async def run(options):
    """Carry out one command and return the exit code."""
    engine = create_database_engine()
    try:
        store = TemplateStore(create_session_factory(engine))
        if options.command == "add":
            rows = bodies(options.file)
            for body in rows:
                template_catalog.checked(options.kind, body)
            for body in rows:
                await store.add(options.kind, body)
                print(f"added {options.kind} {body['id']}")
        elif options.command == "remove":
            done = await store.remove(options.kind, options.id)
            print("removed" if done else "not found")
            return 0 if done else 1
        else:
            rows = await store.added()
            for kind, body in rows:
                print(f"{kind} {body['id']} {body['name']}")
                if options.command == "export":
                    target = Path(options.folder) / f"{kind}-{body['id']}.json"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(
                        json.dumps(body, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8",
                    )
            print(f"{len(rows)} added templates")
        return 0
    finally:
        await engine.dispose()


def main(arguments=None):
    """Read the command line."""
    parser = argparse.ArgumentParser(description="Office templates in PostgreSQL")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    commands.add_parser("export").add_argument("folder")
    for name, last in (("add", "file"), ("remove", "id")):
        command = commands.add_parser(name)
        command.add_argument("kind", choices=template_catalog.KINDS)
        command.add_argument(last)
    return asyncio.run(run(parser.parse_args(arguments)))


if __name__ == "__main__":
    raise SystemExit(main())
