"""Drive the real CLI tool and assets commands against the real composed harness routes (fake CORE, no models)."""

import json
import os
import stat
from io import BytesIO

import httpx
import pytest
from docx import Document
from fastapi.testclient import TestClient
from test_chat_tools import INJECTION, search_service
from test_harness_document_tools import PLAN, Core, client_for
from test_search_pipeline import hit

from apps.cli import main as cli
from apps.cli.client import ApiClient
from src.application.ports.search import SearchBatch
from tests.test_cli_harness_parity import Bridge

needs_sandbox = pytest.mark.skipif(
    not os.path.exists("/usr/bin/bwrap"), reason="needs /usr/bin/bwrap"
)


@pytest.fixture
def cli_on(monkeypatch, capsys):
    """Run the CLI with one principal's bearer against a TestClient; return exit code and output."""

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


def test_cli_search_runs_the_host_tool_and_one_sealed_core_call(
    auth_settings, tmp_path, cli_on
):
    """`aevra search` reaches the same /chat tool path as the web; CORE gets no tools key."""
    core = Core("Theo [S1], Atlas cần G-17.")
    with client_for(tmp_path, core) as client:
        client.app.state.web_search_service = search_service(
            SearchBatch("fixture", (hit(snippet=INJECTION),))
        )
        code, out, err = cli_on(
            client, auth_settings["tokens"][0], "search", "Atlas", "release"
        )
    assert code == 0 and out == "Theo [S1], Atlas cần G-17.\n"
    assert "/search: xong" in err
    assert "[S1] Atlas release — https://example.org/atlas" in err
    assert len(core.payloads) == 1
    payload = core.payloads[0]
    assert not {"tools", "tool_choice", "functions"} & set(payload)
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "<|im_start|>" not in serialized and "</tool_response>" not in serialized


def test_cli_tool_refusal_keeps_the_server_code(auth_settings, tmp_path, cli_on):
    """A /read of a missing file ends with the route's finite code and no CORE call."""
    core = Core("unused")
    with client_for(tmp_path, core) as client:
        code, out, err = cli_on(
            client, auth_settings["tokens"][0], "read", "khong-co.pdf"
        )
    assert code == 6 and out == ""
    assert json.loads(err.splitlines()[-1]) == {"error": "read_file_not_found"}
    assert core.payloads == []


@needs_sandbox
def test_cli_docx_saves_the_artifact_and_assets_commands_find_it(
    auth_settings, tmp_path, cli_on
):
    """/docx through the CLI stores a verified DOCX; list, show and get see it; another owner cannot."""
    core = Core(PLAN)
    saved = tmp_path / "saved"
    saved.mkdir()
    first, second = auth_settings["tokens"]
    with client_for(tmp_path, core) as client:
        code, out, err = cli_on(
            client, first, "docx", "Biên bản cuộc họp", "--save-to", str(saved)
        )
        assert code == 0, err
        assert "Tệp mới: Biên bản họp.docx" in err
        written = saved / "Biên bản họp.docx"
        assert stat.S_IMODE(written.stat().st_mode) == 0o600
        document = Document(BytesIO(written.read_bytes()))
        assert [p.text for p in document.paragraphs][:2] == [
            "Biên bản họp",
            "Thống nhất lịch triển khai.",
        ]
        # The plan call and the answer call both stayed sealed.
        assert all(
            not {"tools", "tool_choice"} & set(payload) for payload in core.payloads
        )

        code, out, _ = cli_on(client, first, "--json", "assets", "list")
        listing = json.loads(out)
        assert code == 0 and len(listing["items"]) == 1
        row = listing["items"][0]
        assert row["name"] == "Biên bản họp.docx" and row["tool"] == "doc.create_docx"

        code, out, _ = cli_on(client, first, "assets", "show", row["id"])
        assert code == 0 and json.loads(out)["sha256"] == row["sha256"]

        target = tmp_path / "copy.docx"
        code, out, _ = cli_on(
            client, first, "assets", "get", row["id"], "-o", str(target)
        )
        assert code == 0 and json.loads(out)["sha256"] == row["sha256"]
        assert target.read_bytes() == written.read_bytes()

        code, out, _ = cli_on(client, first, "assets", "list")
        assert code == 0 and out.splitlines()[0].endswith("Biên bản họp.docx")

        # Another principal sees nothing and cannot download by id.
        code, out, _ = cli_on(client, second, "--json", "assets", "list")
        assert json.loads(out)["items"] == []
        code, _, err = cli_on(
            client, second, "assets", "get", row["id"], "-o", str(tmp_path / "x.docx")
        )
        assert code == 6 and '"artifact_not_found"' in err
        assert not (tmp_path / "x.docx").exists()


def test_cli_assets_without_a_state_directory(auth_settings, tmp_path, cli_on):
    """With no harness state directory the store is unavailable, reported as such."""
    from fastapi import FastAPI

    from apps.harness.inference import ProductInference
    from apps.harness.main import compose
    from tests.test_product_harness import fixture_assets

    app = compose(
        FastAPI(),
        inference=ProductInference(transport=httpx.MockTransport(Core("x"))),
        asset_root=fixture_assets(tmp_path),
    )
    with TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    ) as client:
        code, _, err = cli_on(client, auth_settings["tokens"][0], "assets", "list")
    assert code == 6 and '"artifact_store_unavailable"' in err
