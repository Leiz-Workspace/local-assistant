"""Write the pinned MCP config file for the bundled read-only git and filesystem servers (ADR-213 §13).

The file pins each server script by SHA-256 and copies each tool's published inputSchema
verbatim, so ``ASSISTANT_MCP_CONFIG_FILE`` discovery matches the server exactly. Run it
again after editing a server script (the hash changes) and restart the app to load it:

    uv run --no-sync python scripts/mcp_config.py --git-repo ~/Workspace/Server/ai \\
        --fs-root ~/Documents --out ~/.config/aevra/mcp.json

The output is written with mode 0600 and holds no secret; ``--check`` loads it back through
the product loader and builds the registry without starting any server.
"""

import argparse
import hashlib
import importlib.util
import json
import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVERS = ROOT / "src" / "infrastructure" / "mcp_servers"

# identifier -> (script, server keywords, {operation: (suffix, own keywords, description)}).
# Own keywords rank a tool first when only 3 of a server's tools fit one turn.
CATALOG = {
    "git": (
        "git_readonly.py",
        ["git", "commit", "repo", "repository", "kho mã", "lịch sử git", "nhánh git"],
        {
            "git_status": (
                "status",
                ["trạng thái repo", "git status"],
                "Show the branch and short status of the approved git repository; secret-looking paths are never shown.",
            ),
            "git_log": (
                "log",
                ["lịch sử commit", "git log"],
                'List recent commits of the approved git repository, optionally for one path. A path is relative to the repository top (e.g. "src/app.py"); leave it empty for the whole repository; absolute paths and ~ are refused.',
            ),
            "git_show": (
                "show",
                ["chi tiết commit", "git show"],
                "Show one commit of the approved git repository: message and files, or patch; secret-looking paths are omitted.",
            ),
            "git_diff": (
                "diff",
                ["diff", "chưa commit", "thay đổi chưa commit", "git diff"],
                'Show uncommitted or staged changes in the approved git repository; secret-looking paths are omitted. An optional path is relative to the repository top (e.g. "src"); absolute paths and ~ are refused.',
            ),
        },
    ),
    "filesystem": (
        "filesystem_readonly.py",
        # Specific words only: plain "tệp"/"file" are how users talk about uploaded
        # attachments, which must not pull in the local root.
        [
            "thư mục",
            "folder",
            "hệ thống tệp",
            "trên máy",
            "cục bộ",
            "local file",
            "local folder",
        ],
        {
            "list_dir": (
                "list_dir",
                ["liệt kê thư mục"],
                'List one folder under the approved local root, a page at a time (use offset for the next page); secret-looking names are hidden. Paths are relative to that root: "." is the root itself, "notes" a folder in it; absolute paths and ~ are refused, as is .. above the root. Start with "." when the folder is unknown.',
            ),
            "read_text": (
                "read_text",
                [],
                'Read numbered lines of one text file under the approved local root (first 1 MiB of large files). The path is relative to that root, as list_dir shows it (e.g. "README.md" or "notes/plan.txt"); absolute paths and ~ are refused.',
            ),
            "find_text": (
                "find_text",
                ["tìm trong thư mục"],
                'Find lines containing a literal term in text files under the approved local root. path narrows the search to a folder relative to that root ("." searches all of it); absolute paths and ~ are refused.',
            ),
        },
    ),
}


def published_tools(script):
    """The TOOLS list a bundled server publishes, read without running its main block."""
    spec = importlib.util.spec_from_file_location(f"mcp_server_{script.stem}", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return {tool["name"]: tool for tool in module.TOOLS}


def server_row(identifier, folder):
    """One config row for a bundled server bound to one read-only folder."""
    script_name, keywords, operations = CATALOG[identifier]
    script = SERVERS / script_name
    tools = published_tools(script)
    return {
        "identifier": identifier,
        "script": str(script),
        "script_sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
        "args": [os.path.realpath(folder)],
        "keywords": keywords,
        "bindings": [
            {
                "name": f"mcp.{identifier}.{suffix}",
                "operation": operation,
                "effect": "R",
                "description": description,
                "keywords": own,
                "schema": tools[operation]["inputSchema"],
            }
            for operation, (suffix, own, description) in operations.items()
        ],
    }


def build_document(git_repo=None, fs_root=None):
    """The whole config document for the chosen servers."""
    servers = []
    if git_repo is not None:
        if not (Path(git_repo) / ".git").is_dir():
            raise SystemExit("git_repo_must_contain_a_.git_folder")
        servers.append(server_row("git", git_repo))
    if fs_root is not None:
        if not Path(fs_root).is_dir():
            raise SystemExit("fs_root_must_be_a_folder")
        servers.append(server_row("filesystem", fs_root))
    if not servers:
        raise SystemExit("choose_at_least_one_server")
    return {"version": 1, "servers": servers}


def write_private(path, document):
    """Write the document with mode 0600, replacing any earlier file atomically."""
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(document, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    os.replace(temporary, path)
    return path


def check(path):
    """Load the file through the product loader and build the registry (spawns nothing)."""
    sys.path.insert(0, str(ROOT))
    from src.application.services.mcp_runtime import build_registry, load_server_specs

    specs = load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(path)})
    registry = build_registry(uuid.uuid4(), specs)
    return [binding for binding in registry.bindings]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--git-repo", help="repository the git server may read")
    parser.add_argument("--fs-root", help="folder the filesystem server may read")
    parser.add_argument("--out", required=True, help="config file to write (0600)")
    parser.add_argument("--check", action="store_true", help="load it back afterwards")
    arguments = parser.parse_args(argv)
    path = write_private(
        arguments.out, build_document(arguments.git_repo, arguments.fs_root)
    )
    print(f"wrote {path}")
    if arguments.check:
        for name in check(path):
            print(f"binding {name}")
    print("set ASSISTANT_MCP_CONFIG_FILE to this path and restart the app")
    return 0


if __name__ == "__main__":
    sys.exit(main())
