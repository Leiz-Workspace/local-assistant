"""Manage `aevra-` keys for outside apps on this machine (ADR-229): create, list, revoke, rotate.

The key file is private (0600) and holds only digests. A new key is printed once, on stdout, and
never stored or logged. Every change rewrites the file atomically, so the running app sees it on
its next request without a restart.
"""

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from apps.harness import api_keys

DEFAULT_FILE = Path.home() / ".config" / "aevra" / "stacks" / "api-keys.json"


class KeyAdminError(Exception):
    """A finite, value-free reason a key command was refused."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def add_parsers(sub):
    """Register `aevra keys …` on the CLI's subcommand parser."""
    keys = sub.add_parser(
        "keys", help="create, list, revoke or rotate aevra- keys for outside apps"
    ).add_subparsers(dest="action", required=True)
    for name in ("create", "list", "revoke", "rotate"):
        command = keys.add_parser(name)
        command.add_argument("--file", type=Path, default=None)
        if name == "create":
            command.add_argument("--name", required=True)
            command.add_argument("--expires-days", type=int, default=None)
            command.add_argument(
                "--rate",
                type=int,
                default=api_keys.DEFAULT_RATE,
                help="requests/minute",
            )
            command.add_argument(
                "--concurrency",
                type=int,
                default=api_keys.DEFAULT_CONCURRENCY,
                help="chat turns at once",
            )
        if name in {"revoke", "rotate"}:
            command.add_argument("id")
        if name == "list":
            command.add_argument("--json", dest="keys_json", action="store_true")


def key_file(args):
    """The key file: --file, else ASSISTANT_API_KEYS_FILE, else the stack config default."""
    chosen = args.file or os.environ.get(api_keys.FILE_ENV) or DEFAULT_FILE
    path = Path(chosen).expanduser()
    if not path.is_absolute():
        raise KeyAdminError("api_keys_file_relative")
    return path


def read_records(path):
    """Return the stored records, or () when the file does not exist yet."""
    try:
        _, data = api_keys.read_private(path)
    except FileNotFoundError:
        return ()
    except (OSError, ValueError):
        raise KeyAdminError("api_keys_file_permissions") from None
    try:
        return api_keys.parse_document(data)
    except ValueError:
        raise KeyAdminError("api_keys_file_invalid") from None


def write_records(path, records):
    """Replace the file atomically with mode 0600 in its own (0700) directory."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    document = {"version": 1, "keys": [row.as_json() for row in records]}
    data = (json.dumps(document, indent=2) + "\n").encode()
    descriptor, temporary = tempfile.mkstemp(prefix=".api-keys-", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as target:
            target.write(data)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def now_text():
    """The current instant, UTC, to the second."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def mint(name, principal, *, expires, rate, concurrency, taken):
    """Return (key, record) for a fresh key whose id is not in `taken`."""
    while True:
        key, key_id = api_keys.new_key()
        if key_id not in taken:
            break
    record = api_keys.KeyRecord(
        key_id,
        name,
        principal,
        api_keys.digest_of(key),
        now_text(),
        expires,
        False,
        rate,
        concurrency,
    )
    return key, record


def create(path, args):
    """Add one key with a new principal of its own; return its stdout text."""
    if api_keys.NAME.fullmatch(args.name) is None:
        raise KeyAdminError("api_key_name_invalid")
    if not 1 <= args.rate <= api_keys.MAX_RATE:
        raise KeyAdminError("api_key_rate_invalid")
    if not 1 <= args.concurrency <= api_keys.MAX_CONCURRENCY:
        raise KeyAdminError("api_key_concurrency_invalid")
    expires = None
    if args.expires_days is not None:
        if not 1 <= args.expires_days <= 3650:
            raise KeyAdminError("api_key_expiry_invalid")
        moment = datetime.now(timezone.utc) + timedelta(days=args.expires_days)
        expires = moment.replace(microsecond=0).isoformat()
    records = read_records(path)
    if len(records) >= api_keys.MAX_KEYS:
        raise KeyAdminError("api_keys_full")
    key, record = mint(
        args.name,
        uuid4(),
        expires=expires,
        rate=args.rate,
        concurrency=args.concurrency,
        taken={row.key_id for row in records},
    )
    write_records(path, (*records, record))
    return key_notice(key, record)


def key_notice(key, record):
    """The one-time output of a new key."""
    return (
        f"{key}\n\n"
        f"id={record.key_id} name={record.name} principal={record.principal}\n"
        "Khóa chỉ hiện một lần này; Aevra chỉ lưu bản băm. Lưu nó vào kho bí mật của app.\n"
    )


def find(records, key_id):
    """The record with this id, or a refusal."""
    for row in records:
        if row.key_id == key_id:
            return row
    raise KeyAdminError("api_key_not_found")


def revoke(path, args):
    """Mark one key revoked; the running app refuses it on the next request."""
    records = read_records(path)
    target = find(records, args.id)
    kept = tuple(
        row.__class__(**{**row.__dict__, "revoked": True})
        if row.key_id == target.key_id
        else row
        for row in records
    )
    write_records(path, kept)
    return f"revoked id={target.key_id} name={target.name}\n"


def rotate(path, args):
    """Revoke one key and mint a replacement with the same name, principal and limits."""
    records = read_records(path)
    target = find(records, args.id)
    if target.revoked:
        raise KeyAdminError("api_key_revoked")
    key, record = mint(
        target.name,
        target.principal,
        expires=target.expires,
        rate=target.rate_per_minute,
        concurrency=target.concurrency,
        taken={row.key_id for row in records},
    )
    kept = tuple(
        row.__class__(**{**row.__dict__, "revoked": True})
        if row.key_id == target.key_id
        else row
        for row in records
    )
    write_records(path, (*kept, record))
    return key_notice(key, record)


def listing(path, args):
    """List keys without any digest or secret."""
    rows = []
    for row in read_records(path):
        state = "revoked" if row.revoked else "expired" if row.expired() else "active"
        rows.append(
            {
                "id": row.key_id,
                "name": row.name,
                "principal": str(row.principal),
                "state": state,
                "created": row.created,
                "expires": row.expires,
                "rate_per_minute": row.rate_per_minute,
                "concurrency": row.concurrency,
            }
        )
    if args.keys_json:
        return json.dumps(rows, indent=2) + "\n"
    if not rows:
        return "Chưa có khóa nào.\n"
    lines = [
        f"{row['id']}  {row['state']:<7}  {row['name']}  rate={row['rate_per_minute']}/phút"
        f"  đồng thời={row['concurrency']}  hết hạn={row['expires'] or 'không'}"
        for row in rows
    ]
    return "\n".join(lines) + "\n"


def keys_command(args):
    """Run one `aevra keys` action; exit 0 on success, 2 with a finite code on refusal."""
    actions = {"create": create, "list": listing, "revoke": revoke, "rotate": rotate}
    try:
        path = key_file(args)
        sys.stdout.write(actions[args.action](path, args))
    except KeyAdminError as error:
        sys.stderr.write(f"aevra keys: {error.code}\n")
        return 2
    return 0
