"""CLI commands for SKILL.md skills (ADR-210 §7.3) and the hidden legacy JSON installations."""

import argparse
import os
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

from apps.cli.client import ClientError
from apps.cli.instructions import editor_command

PREFIX = "/api/v1/harness"
SCOPES = ("user", "workspace", "claude")
MAX_SKILL_FILE_BYTES = 256 * 1024
STATE_TITLES = {
    "ok": "dùng được",
    "shadowed": "bị che",
    "invalid_frontmatter": "frontmatter lỗi",
    "too_large": "quá lớn",
    "symlink": "symlink, bị từ chối",
    "not_owner": "không thuộc bạn",
    "unsafe_permissions": "quyền không an toàn",
    "name_mismatch": "tên không khớp thư mục",
    "scan_limit": "vượt giới hạn quét",
}
SCOPE_TITLES = {
    "user": "Của bạn (~/.config/aevra/skills)",
    "workspace": "Workspace (chỉ đọc)",
    "claude": "~/.claude/skills (chỉ đọc)",
}
PUBLIC_ACTIONS = "{list,show,new,edit,path,remove,migrate}"


def add_parsers(sub):
    """Declare ``aevra skills ...``; the legacy JSON commands stay under a hidden ``legacy``."""
    skills = sub.add_parser(
        "skills", help="list, show, write or migrate SKILL.md skills"
    ).add_subparsers(dest="action", required=True, metavar=PUBLIC_ACTIONS)
    listing = skills.add_parser("list", help="every skill by scope, with its state")
    listing.add_argument("--workspace", help="workspace label or UUID")
    show = skills.add_parser("show", help="print one SKILL.md")
    show.add_argument("name")
    show.add_argument("--scope", choices=SCOPES, default="user")
    show.add_argument("--workspace", help="workspace label or UUID")
    skills.add_parser(
        "new", help="create a user skill in $VISUAL or $EDITOR"
    ).add_argument("name")
    skills.add_parser(
        "edit", help="edit a user skill in $VISUAL or $EDITOR"
    ).add_argument("name")
    skills.add_parser("path", help="where user skills live").add_argument(
        "name", nargs="?"
    )
    skills.add_parser("remove", help="remove a user skill's SKILL.md").add_argument(
        "name"
    )
    migrate = skills.add_parser(
        "migrate", help="turn legacy JSON skills into user SKILL.md files"
    )
    migrate.add_argument("--state-dir", type=Path)
    migrate.add_argument("--skills-dir", type=Path)
    legacy = skills.add_parser("legacy", help=argparse.SUPPRESS).add_subparsers(
        dest="legacy_action", required=True
    )
    legacy.add_parser("list")
    show = legacy.add_parser("show")
    show.add_argument("id", type=UUID)
    show.add_argument("--workspace", type=UUID, required=True)
    review = legacy.add_parser("review")
    review.add_argument("manifest", type=Path)
    review.add_argument("--workspace", type=UUID, required=True)
    install = legacy.add_parser("install")
    install.add_argument("--review", type=UUID, required=True)
    install.add_argument("--sha256", required=True)
    install.add_argument("--workspace", type=UUID, required=True)
    remove = legacy.add_parser("remove")
    remove.add_argument("id", type=UUID)
    remove.add_argument("--workspace", type=UUID, required=True)
    # The legacy entry is left out of the visible choice list.
    skills._choices_actions = [
        action for action in skills._choices_actions if action.dest != "legacy"
    ]


def skill_selector(value):
    """Parse ``--skill name`` or ``--skill scope:name`` into the ChatInput.skill object."""
    scope, separator, name = value.partition(":")
    if not separator:
        scope, name = "user", value
    if scope not in SCOPES or not name:
        raise ClientError("skill_selector_invalid", 2)
    return {"scope": scope, "name": name}


def workspace_id(client, value):
    """Resolve a workspace label or UUID through GET /skills/workspaces."""
    if not value:
        return None
    rows = client.request("GET", PREFIX + "/skills/workspaces")
    matches = [
        row["workspace_id"]
        for row in rows or []
        if row.get("workspace_id") == value or row.get("label") == value
    ]
    if len(matches) != 1:
        raise ClientError("workspace_not_found", 2)
    return matches[0]


def query(workspace):
    return f"?workspace_id={workspace}" if workspace else ""


def skills_text(rows):
    """Human-readable view of GET /skills, grouped by scope."""
    if not rows:
        return (
            "Chưa có skill nào. Tạo bằng `aevra skills new <tên>` hoặc trong Skills "
            "trên web."
        )
    lines = []
    for scope in SCOPES:
        group = [row for row in rows if row.get("scope") == scope]
        if not group:
            continue
        lines.append(f"# {SCOPE_TITLES[scope]}")
        for row in group:
            state = row.get("state")
            note = "" if state == "ok" else f" [{STATE_TITLES.get(state, state)}]"
            if row.get("shadowed_by"):
                note = f" [bị che bởi {row['shadowed_by']}]"
            lines.append(f"/{row.get('name')}{note}: {row.get('description') or ''}")
    return "\n".join(lines)


def edit_text(initial, *, run=subprocess.run, name="SKILL.md"):
    """Edit a private temporary copy of initial; return the saved text."""
    directory = tempfile.mkdtemp(prefix="aevra-skill-")
    path = Path(directory) / name
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(initial.encode("utf-8"))
        result = run([*editor_command(), str(path)], check=False)
        if getattr(result, "returncode", 1) != 0:
            raise ClientError("editor_failed", 1)
        raw = path.read_bytes()
    finally:
        path.unlink(missing_ok=True)
        os.rmdir(directory)
    if len(raw) > MAX_SKILL_FILE_BYTES:
        raise ClientError("skill_too_large", 2)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ClientError("skill_invalid_frontmatter", 2) from None


def skill_path(name):
    return PREFIX + "/skills/user/" + quote(name, safe="")


def new_skill(client, name, *, run=subprocess.run):
    from src.infrastructure.skill_library import skill_template

    text = edit_text(skill_template(name), run=run)
    saved = client.request("PUT", skill_path(name), {"text": text, "sha256_base": None})
    return {"created": name, "state": saved.get("state")}


def edit_skill(client, name, *, run=subprocess.run):
    current = client.request("GET", skill_path(name))
    if not isinstance(current, dict) or current.get("text") is None:
        raise ClientError("skill_unsafe_permissions", 5)
    text = edit_text(current["text"], run=run)
    if text == current["text"]:
        return {"changed": False}
    saved = client.request(
        "PUT", skill_path(name), {"text": text, "sha256_base": current.get("sha256")}
    )
    return {"changed": True, "state": saved.get("state")}


def remove_skill(client, name):
    current = client.request("GET", skill_path(name))
    sha256 = current.get("sha256") if isinstance(current, dict) else None
    if not sha256:
        raise ClientError("skill_conflict", 1)
    return client.request("DELETE", skill_path(name) + f"?sha256_base={sha256}")


def migrate(state_dir, skills_dir):
    """Write ~/.config/aevra/skills/<id>/SKILL.md for each legacy JSON record (ADR-210 §7.3).

    Idempotent and never overwrites: an existing user skill of the same name is skipped.
    Permissions are dropped (skills grant nothing) and reported.
    """
    from src.application.ports.skill_source import SkillLibraryError
    from src.application.services.skill_contract import SkillError, parse_manifest
    from src.infrastructure.skill_library import SkillLibrary, migrated_text
    from src.infrastructure.skill_store import SkillStore, SkillStoreError

    if state_dir is None:
        raise ClientError("state_dir_required", 2)
    try:
        store = SkillStore(state_dir)
    except SkillStoreError:
        raise ClientError("skill_store_unavailable", 5) from None
    try:
        records = store.load()
    except SkillStoreError:
        raise ClientError("skill_store_unavailable", 5) from None
    finally:
        store.close()
    library = SkillLibrary(config_root=skills_dir)
    report = {
        "migrated": [],
        "skipped_existing": [],
        "failed": 0,
        "dropped_permissions": {},
    }
    for record in records:
        try:
            manifest = parse_manifest(record["manifest"].encode("utf-8"))
        except (SkillError, UnicodeError):
            report["failed"] += 1
            continue
        text = migrated_text(
            manifest.identifier,
            manifest.description,
            manifest.version,
            manifest.instructions,
        )
        try:
            library.write_user(manifest.identifier, text, None)
        except SkillLibraryError as error:
            if error.code == "skill_exists":
                report["skipped_existing"].append(manifest.identifier)
            else:
                report["failed"] += 1
            continue
        report["migrated"].append(manifest.identifier)
        report["dropped_permissions"][manifest.identifier] = list(manifest.permissions)
    return report


def legacy_command(client, args):
    """The pre-ADR-210 JSON installation commands, kept for /runs and HAR-008."""
    from apps.cli.main import read_text

    action = args.legacy_action
    if action == "list":
        return client.request("GET", PREFIX + "/skills/installations")
    if action == "show":
        return client.request(
            "GET",
            PREFIX + f"/skills/installations/{args.id}?workspace_id={args.workspace}",
        )
    if action == "review":
        return client.request(
            "POST",
            PREFIX + "/skills/reviews",
            dict(
                workspace_id=str(args.workspace),
                manifest=read_text(args.manifest, 32768),
            ),
        )
    if action == "install":
        return client.request(
            "POST",
            PREFIX + "/skills/installations",
            dict(
                workspace_id=str(args.workspace),
                review_id=str(args.review),
                sha256=args.sha256,
            ),
        )
    return client.request(
        "DELETE",
        PREFIX + f"/skills/installations/{args.id}?workspace_id={args.workspace}",
    )


def skills_command(client, args, *, run=subprocess.run):
    """Dispatch ``aevra skills ...``."""
    from src.infrastructure.skill_library import default_config_root

    action = args.action
    if action == "legacy":
        return legacy_command(client, args)
    if action == "path":
        root = default_config_root()
        return str(root / args.name / "SKILL.md") if args.name else str(root)
    if action == "migrate":
        state = args.state_dir or os.environ.get("ASSISTANT_HARNESS_STATE_DIR")
        return migrate(
            Path(state) if state else None, args.skills_dir or default_config_root()
        )
    if action == "list":
        workspace = workspace_id(client, args.workspace)
        rows = client.request("GET", PREFIX + "/skills" + query(workspace))
        if args.json or not isinstance(rows, list):
            return rows
        return skills_text(rows)
    if action == "show":
        workspace = workspace_id(client, args.workspace)
        body = client.request(
            "GET",
            PREFIX
            + f"/skills/{args.scope}/{quote(args.name, safe='')}"
            + query(workspace),
        )
        if args.json or not isinstance(body, dict):
            return body
        head = (
            f"# /{body.get('name')} ({body.get('scope')}, "
            f"{STATE_TITLES.get(body.get('state'), body.get('state'))}): "
            f"{body.get('path_hint')}"
        )
        return head + "\n" + (body.get("text") or "")
    if action == "new":
        return new_skill(client, args.name, run=run)
    if action == "edit":
        return edit_skill(client, args.name, run=run)
    if action == "remove":
        return remove_skill(client, args.name)
    raise ClientError("unsupported_command", 2)
