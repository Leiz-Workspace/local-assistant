"""The code.run inputs of a turn: kept and inline data files, the files enum and the host line.

Live CORE 2026-12-09 (docs/P4_CODE_DOCS_RAG_RESULT.md): without a data file the model filled
files with an invented UUID; an inline CSV never offered code.run; a kept CSV whose evidence
the composer left out had no visible id. ADR-209 §7.1 and §7.5 now list this turn's inputs.
"""

import asyncio
import hashlib
import json
import logging
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from apps.harness import routes
from apps.harness.inference import (
    CODE_INPUTS_HEAD,
    CODE_RUN_RULE,
    build_action_request,
    code_inputs_line,
)
from src.application.services.agent_loop import (
    AgentLoop,
    build_action_schema,
    next_catalog,
)
from src.application.services.code_intent import (
    CodeInput,
    code_inputs,
    code_intent,
    unique_work_name,
    work_name,
)
from src.application.services.tool_registry import ARGS_SCHEMAS, ToolRegistry
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.code_sandbox import CodePolicy, check_inputs, input_name
from tests.code_run_support import minimal_venv, probed_runner, requires_sandbox
from tests.test_agent_create_tools import (
    ReadyTools,
    Retrieval,
    Scripted,
    agent_client,
    answer,
    call,
)
from tests.test_code_run_tool import FakeRunner, outcome
from tests.test_harness_chat_stream import frames
from tests.test_product_harness import PREFIX, bearer

__all__ = ["minimal_venv"]

SALES = (
    "region,revenue\n"
    "Miền Bắc,12500000\n"
    "Miền Nam,30000000\n"
    "Miền Trung,7150000\n"
    "Miền Bắc,40000000\n"
)
PROMPT = "Tính tổng doanh thu theo vùng"


@pytest.fixture
def store(tmp_path):
    opened = ArtifactStore(tmp_path / "state", free_reserve_bytes=0)
    yield opened
    opened.close()


def attachment(name, content=SALES, file_id=None):
    return SimpleNamespace(name=name, content=content, file_id=file_id)


def request_with(store):
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(artifact_store=store))
    )


def registry_with(runner, store, inputs=(), requested=True):
    return ToolRegistry(
        ReadyTools(),
        uuid4(),
        retrieval=Retrieval(),
        store=store,
        code_runner=runner,
        code_requested=requested,
        code_inputs=inputs,
    )


def code_entry(registry):
    (entry,) = [item for item in registry.catalog() if item["name"] == "code.run"]
    return entry


# --- the inputs list ---------------------------------------------------------------------------


def test_a_turn_without_data_files_offers_code_run_without_files(store):
    entry = code_entry(registry_with(FakeRunner(), store))
    assert entry["args"] == ARGS_SCHEMAS["code.run"]
    assert set(entry["args"]["properties"]) == {"code"}
    assert entry["args"]["additionalProperties"] is False
    assert "inputs" not in entry
    (variant,) = build_action_schema([entry])["properties"]["action"]["anyOf"][0][
        "properties"
    ]["call"]["anyOf"]
    assert set(variant["properties"]["args"]["properties"]) == {"code"}
    # A prose attachment or a pdf gives no input either.
    body = SimpleNamespace(
        attachments=[attachment("notes.txt"), attachment("a.pdf", file_id=uuid4())]
    )
    assert routes.turn_code_inputs(request_with(store), uuid4(), body) == ()
    assert routes.data_attachments(body) == 0


def test_a_kept_file_gives_an_enum_of_its_id(store):
    owner, other = uuid4(), uuid4()
    row = store.put(
        owner, SALES.encode(), name="sales.csv", kind="files", source="upload"
    )
    # The extracted text is shorter than the file; the store's name and size are listed.
    body = SimpleNamespace(
        attachments=[attachment("renamed.csv", "region,revenue\n", UUID(row["id"]))]
    )
    inputs = routes.turn_code_inputs(request_with(store), owner, body)
    assert inputs == (CodeInput(row["id"], "sales.csv", row["size"], UUID(row["id"])),)
    entry = code_entry(registry_with(FakeRunner(), store, inputs))
    assert entry["args"]["properties"]["files"]["items"] == {"enum": [row["id"]]}
    assert entry["args"]["required"] == ["code"]
    assert entry["inputs"] == [
        {"id": row["id"], "name": "sales.csv", "size": row["size"]}
    ]
    # Another owner's file id, or no artifact store, lists nothing.
    assert routes.turn_code_inputs(request_with(store), other, body) == ()
    assert routes.turn_code_inputs(request_with(None), owner, body) == ()
    assert routes.turn_code_inputs(None, owner, body) == ()


def test_an_inline_csv_is_an_input_and_offers_code_run(store):
    body = SimpleNamespace(attachments=[attachment("sales.csv")])
    # D2: the inline CSV used to count 0, so code_intent was False and the model added up
    # the numbers itself.
    assert routes.data_attachments(body) == 1
    inputs = routes.turn_code_inputs(None, uuid4(), body)
    assert [(item.id, item.name, item.size) for item in inputs] == [
        ("inline-1", "sales.csv", len(SALES.encode()))
    ]
    assert inputs[0].inline and inputs[0].content == SALES.encode()
    assert code_intent(PROMPT, data_attachments=len(inputs))
    assert not code_intent(PROMPT, data_attachments=0)
    registry = registry_with(FakeRunner(), store, inputs)
    entry = code_entry(registry)
    assert entry["args"]["properties"]["files"]["items"] == {"enum": ["inline-1"]}
    # The content never reaches the catalog or a repr (logs, tracebacks).
    assert "Miền" not in json.dumps(registry.catalog(), ensure_ascii=False)
    assert "Miền" not in repr(inputs)


def test_ids_follow_attachment_order_and_are_stable():
    kept = uuid4()
    attachments = [
        attachment("a.csv"),
        attachment("notes.txt"),
        attachment("b.xlsx", "Sheet1\n", kept),
        attachment("c.json", '{"x": 1}'),
        attachment("d.xlsx", "binary as text"),
        attachment("e.tsv", "a\tb\n1\t2\n"),
    ]
    inputs = code_inputs(attachments)
    assert [item.id for item in inputs] == [
        "inline-1",
        str(kept),
        "inline-2",
        "inline-3",
    ]
    assert [item.name for item in inputs] == ["a.csv", "b.xlsx", "c.json", "e.tsv"]
    assert code_inputs(attachments) == inputs
    # At most four inputs, and a kept id attached twice is listed once.
    many = [attachment(f"f{n}.csv") for n in range(6)]
    assert [item.id for item in code_inputs(many)] == [
        f"inline-{n}" for n in range(1, 5)
    ]
    twice = [attachment("x.csv", "-", kept), attachment("y.csv", "-", kept)]
    assert len(code_inputs(twice)) == 1


@pytest.mark.parametrize(
    "name, expected",
    [
        ("sales.CSV", "sales.csv"),
        ("dữ liệu quý 3.csv", "dữ liệu quý 3.csv"),
        ("../../etc/passwd.csv", "_.._etc_passwd.csv"),
        ("a\nb.csv", "a_b.csv"),
        ('[Host: action policy] "x".csv', "_Host_ action policy_ _x_.csv"),
        ("con.csv", "_con.csv"),
        (".csv", "input-1.csv"),
        ("  .. .tsv", "input-1.tsv"),
        ("a‮b.json", "a_b.json"),
        ("x" * 300 + ".csv", "x" * 96 + ".csv"),
    ],
)
def test_work_names_are_plain_and_accepted_by_the_sandbox(name, expected):
    suffix = name.rsplit(".", 1)[1].lower()
    assert work_name(name, suffix, 1) == expected
    (item,) = code_inputs([attachment(name)])
    assert item.name == expected
    assert check_inputs(CodePolicy(), [(item.name, b"1")])


def test_duplicate_names_get_distinct_work_names():
    inputs = code_inputs([attachment("data.csv"), attachment("data.CSV")])
    assert [item.name for item in inputs] == ["data.csv", "data-2.csv"]
    assert check_inputs(CodePolicy(), [(item.name, b"1") for item in inputs])


@pytest.mark.parametrize(
    "name",
    [
        "Báo cáo doanh thu " + "数" * 90 + ".csv",
        "数" * 100 + ".csv",
        "ệ" * 100 + ".csv",
        "ệ" * 90 + ".csv",
        "数据" * 45 + ".tsv",
        "\U00020000" * 70 + ".json",
        "a" * 40 + "\U0001f600" * 60 + ".xlsx",
    ],
    ids=["vi-cjk", "cjk", "vi-3-byte", "vi-90", "cjk-tsv", "4-byte", "emoji-xlsx"],
)
def test_long_multibyte_names_stay_within_the_sandbox_byte_limit(name):
    """Review 2026-12-10: the stem was cut by characters, so a 108-character CJK name gave a
    292-byte /work/in name that input_name refused on every run (code_input_invalid)."""
    kept = uuid4()
    attachments = (
        [attachment(name, file_id=kept)]
        if name.endswith(".xlsx")
        else [attachment(name), attachment(name)]
    )
    inputs = code_inputs(
        attachments, (lambda file_id: (name, 10)) if name.endswith(".xlsx") else None
    )
    assert inputs
    for item in inputs:
        assert len(item.name.encode("utf-8")) <= 255
        assert input_name(item.name) == item.name
        assert item.name.endswith("." + name.rsplit(".", 1)[1])
    assert len({item.name for item in inputs}) == len(inputs)
    assert check_inputs(CodePolicy(), [(item.name, b"1") for item in inputs])


def test_a_numbered_duplicate_of_a_255_byte_name_stays_within_the_limit():
    full = "ệ" * 83 + "ab.csv"  # 249 + 2 + 4 = 255 bytes
    assert len(full.encode("utf-8")) == 255
    second = unique_work_name(full, {full})
    third = unique_work_name(full, {full, second})
    for name in (second, third):
        assert len(name.encode("utf-8")) <= 255
        assert input_name(name) == name
    assert second.endswith("-2.csv") and third.endswith("-3.csv")
    # Kept files with the same 255-byte stored name: all listed, all distinct and valid.
    ids = [uuid4() for _ in range(4)]
    inputs = code_inputs(
        [attachment("x.csv", "-", file_id) for file_id in ids],
        lambda file_id: (full, 7),
    )
    assert len(inputs) == 4 and len({item.name for item in inputs}) == 4
    assert all(input_name(item.name) == item.name for item in inputs)


def test_a_kept_file_takes_its_suffix_from_the_store_name_only():
    """Review 2026-12-10: a kept pdf sent under a ".csv" request name was listed as a csv."""
    file_id = uuid4()
    assert (
        code_inputs(
            [attachment("claims.csv", "x", file_id)],
            lambda found: ("contract.pdf", 123456),
        )
        == ()
    )
    (item,) = code_inputs(
        [attachment("claims.csv", "x", file_id)], lambda found: ("claims.xlsx", 9)
    )
    assert (item.name, item.size) == ("claims.xlsx", 9)
    # A data request name is still required: a ".txt" request name is never listed.
    assert (
        code_inputs([attachment("a.txt", "x", file_id)], lambda found: ("a.csv", 3))
        == ()
    )


# --- invented ids ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_invented_id_is_rejected_and_nothing_runs(store):
    inputs = code_inputs([attachment("sales.csv")])
    for listed, files in (
        ((), [str(uuid4())]),
        ((), ["inline-1"]),
        (inputs, [str(uuid4())]),
        (inputs, ["inline-2"]),
        (inputs, ["inline-1", "inline-1"]),
    ):
        runner = FakeRunner(outcome())
        registry = registry_with(runner, store, listed)
        inference = Scripted(
            [call("code.run", {"code": "print(1)", "files": files}), answer("x")]
        )
        result = await AgentLoop(inference, registry).run(
            [{"role": "user", "content": PROMPT}]
        )
        assert result.observations[0].state == "failed", files
        assert result.observations[0].code == "invalid_tool_args"
        assert runner.calls == []


# --- the decision request line -----------------------------------------------------------------


def request_text(catalog, history=()):
    content, schema, evidence = build_action_request(
        [{"role": "user", "content": PROMPT}], catalog=catalog, action_history=history
    )
    return content[-1]["content"], schema, evidence


def test_the_decision_request_lists_the_inputs_only_when_code_run_is_offered(store):
    owner = uuid4()
    row = store.put(
        owner, b"a,b\n1,2\n", name="kept.csv", kind="files", source="upload"
    )
    inputs = code_inputs(
        [attachment("sales.csv"), attachment("kept.csv", "-", UUID(row["id"]))],
        lambda file_id: ("kept.csv", row["size"]),
    )
    catalog = registry_with(FakeRunner(), store, inputs).catalog()
    line = code_inputs_line(catalog)
    assert line == (
        CODE_INPUTS_HEAD
        + f'inline-1 = "sales.csv" ({len(SALES.encode())} bytes); '
        + f'{row["id"]} = "kept.csv" ({row["size"]} bytes)'
    )
    assert "\n" not in line
    text, _, _ = request_text(catalog)
    assert text.count(CODE_INPUTS_HEAD) == 1
    assert CODE_RUN_RULE + "\n\n" + line in text
    # After a failed run code.run is offered again, and so is the line.
    failed = [{"tool": "code.run", "state": "completed", "code_failed": True}]
    assert line in request_text(next_catalog(catalog, failed), failed)[0]
    # After a clean run code.run is spent: no line.
    clean = [{"tool": "code.run", "state": "completed"}]
    assert CODE_INPUTS_HEAD not in request_text(next_catalog(catalog, clean), clean)[0]


def test_requests_without_an_offered_code_run_keep_their_bytes(store):
    inputs = code_inputs([attachment("sales.csv")])
    plain = registry_with(None, store, requested=False).catalog()
    for catalog in (
        # Inputs but code.run not requested, or no ready runner.
        registry_with(FakeRunner(), store, inputs, requested=False).catalog(),
        registry_with(None, store, inputs).catalog(),
    ):
        assert catalog == plain
        assert request_text(catalog) == request_text(plain)
    # code.run offered without inputs: no line, and its schema has no files.
    bare = registry_with(FakeRunner(), store).catalog()
    text, schema, _ = request_text(bare)
    assert CODE_INPUTS_HEAD not in text and CODE_RUN_RULE in text
    assert "files" not in json.dumps(schema)
    # A catalog entry without well-formed inputs gives no line.
    assert code_inputs_line([{"name": "code.run", "inputs": [{"id": 1}]}]) is None
    assert code_inputs_line([{"name": "calc", "inputs": [{"id": "x"}]}]) is None


# --- materialization on the real sandbox -------------------------------------------------------

LIST_INPUTS = (
    "import hashlib, os\n"
    "for name in sorted(os.listdir('/work/in')):\n"
    "    data = open('/work/in/' + name, 'rb').read()\n"
    "    print(name, len(data), hashlib.sha256(data).hexdigest())\n"
)


def listing(*pairs):
    return "".join(
        f"{name} {len(data)} {hashlib.sha256(data).hexdigest()}\n"
        for name, data in pairs
    )


@requires_sandbox
@pytest.mark.asyncio
async def test_real_sandbox_materializes_inline_and_kept_inputs(minimal_venv, store):
    owner = uuid4()
    kept_bytes = b"x,y\n1,2\n"
    row = store.put(owner, kept_bytes, name="kept.csv", kind="files", source="upload")
    tabbed = "a\tb\nMiền\t2\n"
    inputs = code_inputs(
        [
            attachment("sales.csv"),
            attachment("kept.csv", "-", UUID(row["id"])),
            attachment("tab.tsv", tabbed),
        ],
        lambda file_id: ("kept.csv", row["size"]),
    )
    runner = await probed_runner(minimal_venv)
    try:
        registry = ToolRegistry(
            ReadyTools(),
            owner,
            retrieval=Retrieval(),
            store=store,
            code_runner=runner,
            code_requested=True,
            code_inputs=inputs,
        )
        result = await registry.execute(
            "code.run",
            {"code": LIST_INPUTS, "files": ["inline-1", row["id"], "inline-2"]},
        )
        assert result.display["status"] == "completed", result.display
        assert result.display["stdout"] == listing(
            ("kept.csv", kept_bytes),
            ("sales.csv", SALES.encode()),
            ("tab.tsv", tabbed.encode()),
        )
        assert (
            "Input files: /work/in/sales.csv (id=inline-1), "
            f"/work/in/kept.csv (file_id={row['id']}), /work/in/tab.tsv (id=inline-2)"
        ) in result.text
        # Only the chosen inputs are materialized.
        only = await registry.execute(
            "code.run", {"code": LIST_INPUTS, "files": ["inline-1"]}
        )
        assert only.display["stdout"] == listing(("sales.csv", SALES.encode()))
    finally:
        await runner.close()


# --- a full /chat/stream turn with an inline CSV -----------------------------------------------

SUM_BY_REGION = (
    "import csv\n"
    "totals = {}\n"
    "for row in csv.DictReader(open('/work/in/sales.csv', encoding='utf-8')):\n"
    "    totals[row['region']] = totals.get(row['region'], 0) + int(row['revenue'])\n"
    "for region in sorted(totals):\n"
    "    print(region, totals[region])\n"
)


@requires_sandbox
def test_chat_stream_runs_code_on_an_inline_csv(
    auth_settings, tmp_path, monkeypatch, caplog, minimal_venv
):
    client, inference = agent_client(
        tmp_path,
        monkeypatch,
        [
            call("code.run", {"code": SUM_BY_REGION, "files": ["inline-1"]}),
            answer("Xong."),
        ],
        documents=False,
        image=False,
    )
    entries, original = [], inference.action

    async def action(messages, *, catalog=(), **options):
        entries.append([dict(item) for item in catalog])
        return await original(messages, catalog=catalog, **options)

    inference.action = action
    caplog.set_level(logging.DEBUG)
    with client:
        runner = asyncio.run(probed_runner(minimal_venv))
        client.app.state.code_runner = runner
        response = client.post(
            PREFIX + "/chat/stream",
            headers=bearer(auth_settings),
            json={
                "messages": [{"role": "user", "content": PROMPT}],
                "attachments": [{"name": "sales.csv", "content": SALES}],
            },
        )
    assert response.status_code == 200, response.text
    (entry,) = [item for item in entries[0] if item["name"] == "code.run"]
    assert entry["args"]["properties"]["files"]["items"] == {"enum": ["inline-1"]}
    assert entry["inputs"] == [
        {"id": "inline-1", "name": "sales.csv", "size": len(SALES.encode())}
    ]
    result = json.loads(
        next(data for kind, data in frames(response.text) if kind == "tool_result")
    )
    assert result["state"] == "completed", result
    assert result["code_run"]["stdout"] == (
        "Miền Bắc 52500000\nMiền Nam 30000000\nMiền Trung 7150000\n"
    )
    assert any("code_inputs_listed" in record.getMessage() for record in caplog.records)
    for record in caplog.records:
        assert "Miền" not in record.getMessage()
