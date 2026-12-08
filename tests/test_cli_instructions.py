"""Drive `aevra instructions ...` and `aevra memory show` against the real composed routes."""

import io
import json
import os
import sys
from types import SimpleNamespace

import pytest

from apps.cli import main as cli
from apps.cli.client import ApiClient, ClientError
from apps.cli.instructions import (
    MAX_INSTRUCTIONS_BYTES,
    edit_instructions,
    editor_command,
    read_instructions,
)
from tests.test_cli_harness_parity import Bridge
from tests.test_memory_routes import state_client
from tests.test_product_harness import PREFIX, bearer


@pytest.fixture
def cli_on(monkeypatch, capsys):
    def invoke(client, token, *argv):
        monkeypatch.setattr(cli, "read_token", lambda path: token)
        monkeypatch.setattr(
            cli,
            "ApiClient",
            lambda url, value: ApiClient(url, value, transport=Bridge(client)),
        )
        code = cli.main(list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return invoke


@pytest.fixture
def app_client(auth_settings, tmp_path):
    with state_client(tmp_path) as client:
        yield client, auth_settings


def global_text(client, settings):
    body = client.get(PREFIX + "/instructions", headers=bearer(settings)).json()
    return body["global"]["text"]


def test_set_show_path_and_clear(app_client, cli_on, tmp_path):
    client, settings = app_client
    token = settings["tokens"][0]
    source = tmp_path / "new.md"
    source.write_text("Luôn trả lời bằng tiếng Việt.", encoding="utf-8")
    code, out, _ = cli_on(client, token, "instructions", "set", "--file", str(source))
    assert code == 0 and json.loads(out) == {"bytes": 40, "state": "ok"}
    code, out, _ = cli_on(client, token, "instructions", "show")
    assert code == 0 and "Luôn trả lời bằng tiếng Việt." in out
    assert "ok, 40/8192 byte" in out
    code, out, _ = cli_on(client, token, "instructions", "path")
    assert code == 0 and out.strip().endswith("AEVRA.md")
    code, out, _ = cli_on(client, token, "--json", "instructions", "show")
    assert json.loads(out)["global"]["text"] == "Luôn trả lời bằng tiếng Việt."
    code, out, _ = cli_on(client, token, "instructions", "clear")
    assert code == 0 and json.loads(out)["state"] == "absent"
    assert global_text(client, settings) == ""


def test_set_from_stdin(app_client, cli_on, monkeypatch):
    client, settings = app_client
    stream = io.TextIOWrapper(
        io.BytesIO("Xưng hô: tôi/bạn.".encode()), encoding="utf-8"
    )
    monkeypatch.setattr(sys, "stdin", stream)
    code, _, _ = cli_on(client, settings["tokens"][0], "instructions", "set", "-")
    assert code == 0 and global_text(client, settings) == "Xưng hô: tôi/bạn."


def test_set_refuses_large_or_non_utf8_files_before_sending(
    app_client, cli_on, tmp_path
):
    client, settings = app_client
    large = tmp_path / "large.md"
    large.write_bytes(b"a" * (MAX_INSTRUCTIONS_BYTES + 1))
    code, _, err = cli_on(
        client, settings["tokens"][0], "instructions", "set", "--file", str(large)
    )
    assert code == 2 and "instructions_too_large" in err
    binary = tmp_path / "binary.md"
    binary.write_bytes(b"\xff\xfe")
    code, _, err = cli_on(
        client, settings["tokens"][0], "instructions", "set", "--file", str(binary)
    )
    assert code == 2 and "instructions_input_invalid" in err
    assert global_text(client, settings) == ""


def test_read_instructions_boundary(tmp_path):
    exact = tmp_path / "exact.md"
    exact.write_bytes(b"a" * MAX_INSTRUCTIONS_BYTES)
    assert len(read_instructions(str(exact))) == MAX_INSTRUCTIONS_BYTES


def write_editor(tmp_path, body):
    script = tmp_path / "editor.py"
    script.write_text(body, encoding="utf-8")
    return f"{sys.executable} {script}"


def test_edit_saves_the_edited_copy_and_removes_it(
    app_client, cli_on, tmp_path, monkeypatch
):
    client, settings = app_client
    client.put(
        PREFIX + "/instructions", headers=bearer(settings), json={"text": "Một."}
    )
    record = tmp_path / "seen.txt"
    editor = write_editor(
        tmp_path,
        "import os, stat, sys\n"
        "path = sys.argv[1]\n"
        f"open({str(record)!r}, 'w').write(path + ' ' + oct(stat.S_IMODE(os.stat(path).st_mode)))\n"
        "text = open(path, encoding='utf-8').read()\n"
        "open(path, 'w', encoding='utf-8').write(text + ' Hai.')\n",
    )
    monkeypatch.setenv("VISUAL", editor)
    code, out, _ = cli_on(client, settings["tokens"][0], "instructions", "edit")
    assert code == 0 and json.loads(out)["changed"] is True
    assert global_text(client, settings) == "Một. Hai."
    path, mode = record.read_text().split()
    assert mode == "0o600"
    assert not os.path.exists(path)


def test_edit_without_change_sends_nothing(app_client, cli_on, tmp_path, monkeypatch):
    client, settings = app_client
    monkeypatch.setenv("VISUAL", write_editor(tmp_path, "pass\n"))
    code, out, _ = cli_on(client, settings["tokens"][0], "instructions", "edit")
    assert code == 0 and json.loads(out) == {"changed": False}


def test_edit_failure_and_concurrent_change(app_client, cli_on, tmp_path, monkeypatch):
    client, settings = app_client
    monkeypatch.setenv("VISUAL", write_editor(tmp_path, "raise SystemExit(3)\n"))
    code, _, err = cli_on(client, settings["tokens"][0], "instructions", "edit")
    assert code == 1 and "editor_failed" in err

    # The file changes while the editor is open: the save is refused, not merged.
    def run(command, check=False):
        client.put(
            PREFIX + "/instructions", headers=bearer(settings), json={"text": "Từ web."}
        )
        with open(command[-1], "w", encoding="utf-8") as handle:
            handle.write("Của tôi.")
        return SimpleNamespace(returncode=0)

    api = ApiClient(
        "http://127.0.0.1:7090", settings["tokens"][0], transport=Bridge(client)
    )
    with pytest.raises(ClientError) as error:
        edit_instructions(api, run=run)
    assert error.value.code == "instructions_changed"
    assert global_text(client, settings) == "Từ web."


def test_edit_refuses_a_truncated_or_unsafe_file():
    class Fake:
        def __init__(self, view):
            self.view, self.writes = view, []

        def request(self, method, path, payload=None):
            if method != "GET":
                self.writes.append(payload)
            return {"global": self.view}

    truncated = Fake({"state": "ok", "text": "a", "truncated": True})
    with pytest.raises(ClientError) as error:
        edit_instructions(truncated, run=None)
    assert error.value.code == "instructions_too_large" and truncated.writes == []
    unsafe = Fake({"state": "unsafe", "text": ""})
    with pytest.raises(ClientError) as error:
        edit_instructions(unsafe, run=None)
    assert error.value.code == "instructions_unsafe" and unsafe.writes == []


def test_editor_command_order(monkeypatch):
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)
    assert editor_command() == ["vi"]
    monkeypatch.setenv("EDITOR", "nano -w")
    assert editor_command() == ["nano", "-w"]
    monkeypatch.setenv("VISUAL", "code --wait")
    assert editor_command() == ["code", "--wait"]


def test_memory_show(app_client, cli_on):
    client, settings = app_client
    token = settings["tokens"][0]
    code, out, _ = cli_on(client, token, "memory", "show")
    assert code == 0 and "0/200 ghi nhớ" in out
    client.post(
        PREFIX + "/memory/entries",
        headers=bearer(settings),
        json={"text": "Tên là Leiz", "kind": "about_user"},
    )
    code, out, _ = cli_on(client, token, "memory", "show")
    assert "Về bạn:\n- Tên là Leiz (bạn thêm/sửa)" in out
    code, out, _ = cli_on(client, token, "--json", "memory", "show")
    assert json.loads(out)["entries"][0]["text"] == "Tên là Leiz"
