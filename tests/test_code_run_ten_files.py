"""One code.run program over every file a message may carry (ADR-209 §7.1, ADR-252)."""

import asyncio
import re
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from apps.harness import request_intent
from apps.harness.code_tool import run_code_tool
from src.application.services import code_intent, tool_registry
from src.application.services.code_intent import code_inputs
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.code_sandbox import CodePolicy
from tests.code_run_support import minimal_venv, probed_runner, requires_sandbox
from tests.test_code_run_tool import FakeRunner, outcome

__all__ = ["minimal_venv"]
ROW = b"thang,tien\n1,%d\n"
SUM_ALL = (
    "import csv, os\n"
    "total = 0\n"
    "for name in sorted(os.listdir('/work/in')):\n"
    "    with open('/work/in/' + name, encoding='utf-8') as source:\n"
    "        total += sum(int(row['tien']) for row in csv.DictReader(source))\n"
    "print('tong', total)\n"
)


@pytest.fixture
def store(tmp_path):
    opened = ArtifactStore(tmp_path / "state", free_reserve_bytes=0)
    yield opened
    opened.close()


def months(store, owner, large=None):
    """Ten kept CSV files, 10 to 100; the ``large`` one has a long note column."""
    rows = []
    for number in range(1, 11):
        content = ROW % (number * 10)
        if number == large:
            content += b"2,0\n" * 5000
        name = f"thang {number}.csv"
        rows.append(store.put(owner, content, name=name, kind="files", source="upload"))
    sizes = {UUID(row["id"]): (row["name"], row["size"]) for row in rows}
    return code_inputs(
        [
            SimpleNamespace(name=row["name"], file_id=UUID(row["id"]), content="-")
            for row in rows
        ],
        sizes.get,
    )


def asked(needed):
    """The answer to "does the message need its files?" as ``run_code_tool`` awaits it."""

    async def must_read():
        return needed

    return must_read


async def run(runner, store, owner, inputs, files, code=SUM_ALL):
    args = {"code": code, "files": [item.id for item in files]}
    return await run_code_tool(runner, store, owner, uuid4(), args, inputs=inputs)


@requires_sandbox
@pytest.mark.asyncio
async def test_a_total_over_ten_files(minimal_venv, store):
    owner = uuid4()
    inputs = months(store, owner)
    runner = await probed_runner(minimal_venv)
    try:
        result = await run(runner, store, owner, inputs, inputs)
    finally:
        await runner.close()
    assert result.display["stdout"] == "tong 550\n"
    assert "Not mounted" not in result.text and "Not opened" not in result.text


@requires_sandbox
@pytest.mark.asyncio
async def test_a_total_over_ten_files_of_which_one_does_not_fit(minimal_venv, store):
    owner = uuid4()
    inputs = months(store, owner, large=3)
    runner = await probed_runner(minimal_venv)
    runner.policy = CodePolicy(max_input_total_bytes=10000, max_input_file_bytes=30000)
    try:
        result = await run(runner, store, owner, inputs, inputs)
        again = await run(
            runner, store, owner, inputs, [i for i in inputs if i.name != "thang 3.csv"]
        )
        runner.policy = CodePolicy(max_input_file_bytes=10000)
        alone = await run(runner, store, owner, inputs, inputs)
    finally:
        await runner.close()
    # The user reads on the card what the total leaves out; the model reads it too.
    note = '[Aevra] Chưa đọc vì các tệp cộng lại quá lớn: "thang 3.csv"\n'
    for found in (result, again, alone):
        assert found.display["stdout"] == note + "tong 520\n"
        assert re.search(r'Not mounted, .*"thang 3.csv" \(\d+ bytes\)\. ', found.text)
        assert "tell the user which files" in found.text


@pytest.mark.asyncio
async def test_a_program_over_a_part_of_many_files_is_told_the_rest(store):
    owner = uuid4()
    inputs = months(store, owner)
    opened = tuple(item.name for item in inputs[:8])
    runner = FakeRunner(outcome(opened=opened), outcome(opened=opened[:1]))
    result = await run(runner, store, owner, inputs, inputs, "print(1)")
    assert 'Not opened by this program: "thang 9.csv", "thang 10.csv".' in result.text
    assert "[Aevra]" not in result.display["stdout"]
    # Up to four files, as every message had before: the observation is as it was.
    result = await run(runner, store, owner, inputs[:4], inputs[:1], "print(1)")
    assert "Not opened" not in result.text


BY_BUILT_NAMES = (
    "import csv\n"
    "total = 0\n"
    "for i in range(1, 11):\n"
    "    with open(f'%sthang {i}.csv', encoding='utf-8') as source:\n"
    "        total += sum(int(row['tien']) for row in csv.DictReader(source))\n"
    "print('tong', total)\n"
)


@requires_sandbox
@pytest.mark.asyncio
@pytest.mark.parametrize("folder", ["", "/work/in/"])
@pytest.mark.parametrize("files", [None, "one", "names"])
async def test_names_the_program_builds_itself_open(minimal_venv, store, folder, files):
    """Trial 2026-12-31: a file was mounted only when its whole name stood in the code."""
    owner = uuid4()
    inputs = months(store, owner)
    args = {"code": BY_BUILT_NAMES % folder}
    if files:
        listed = [inputs[0].id] if files == "one" else [item.name for item in inputs]
        args["files"] = listed
    runner = await probed_runner(minimal_venv)
    try:
        result = await run_code_tool(
            runner, store, owner, uuid4(), args, inputs=inputs, must_read=asked(True)
        )
    finally:
        await runner.close()
    assert result.display["stdout"] == "tong 550\n"
    assert sorted(result.opened) == sorted(item.name for item in inputs)


@requires_sandbox
@pytest.mark.asyncio
async def test_a_program_with_made_up_figures_is_told(minimal_venv, store):
    """Trial 2026-12-31: a chart was drawn from figures the model typed."""
    owner = uuid4()
    inputs = months(store, owner)
    typed = "open('bieu do.txt', 'w').write('x')\nprint(sum([517, 233, 991]))"
    runner = await probed_runner(minimal_venv)
    try:
        for must_read in (True, False, None):
            result = await run_code_tool(
                runner,
                store,
                owner,
                uuid4(),
                {"code": typed},
                inputs=inputs,
                must_read=None if must_read is None else asked(must_read),
            )
            told = result.display.get("unchecked") == "517, 233, 991"
            assert told is bool(must_read) and result.opened == ()
            assert ("Figures not checked: " in result.text) is told
            assert len(result.artifacts) == 1 and "1741" in result.text
    finally:
        await runner.close()


@pytest.mark.asyncio
async def test_a_failed_or_unknown_run_is_not_called_unread(store):
    owner = uuid4()
    inputs = months(store, owner)
    runner = FakeRunner(outcome(), outcome("error", opened=()))
    for _ in range(2):
        result = await run_code_tool(
            runner,
            store,
            owner,
            uuid4(),
            {"code": "x"},
            inputs=inputs,
            must_read=asked(True),
        )
        assert "unchecked" not in result.display


@requires_sandbox
@pytest.mark.asyncio
async def test_a_file_opens_by_the_name_the_user_gave_it(minimal_venv, store):
    """The mount leaves out signs such as "&", and the model reads the user's own name."""
    owner = uuid4()
    names = ["Quý 1 & 2.csv", "T1 #3.csv", "A'B.csv", "sales[2026].csv", "2.csv"]
    ids = [
        UUID(
            store.put(
                owner, ROW % (10**place), name=name, kind="files", source="upload"
            )["id"]
        )
        for place, name in enumerate(names)
    ]
    inputs = code_inputs(
        [SimpleNamespace(name=n, file_id=i, content="-") for n, i in zip(names, ids)],
        {i: (n, 20) for n, i in zip(names, ids)}.get,
    )
    code = (
        f"for name in {names!r}:\n    print(open(name).read().split(',')[-1].strip())"
    )
    runner = await probed_runner(minimal_venv)
    try:
        result = await run(runner, store, owner, inputs, [], code)
    finally:
        await runner.close()
    assert result.display["stdout"].split() == ["1", "10", "100", "1000", "10000"]


@pytest.mark.parametrize(
    ("said", "needed"), [("files", True), ("elsewhere", False), (None, None)]
)
def test_core_says_whether_the_figures_stand_in_the_files(monkeypatch, said, needed):
    async def ask(inference, kind, question, schema, data):
        assert data["files"] == ["thang 1.csv"] and "user_message" in data
        return None if said is None else {"figures": said}

    monkeypatch.setattr(request_intent, "ask", ask)
    question = request_intent.needs_files(
        None, "Lãi 7% của 100 triệu?", ["thang 1.csv"]
    )
    assert asyncio.run(question) is needed


def test_the_model_can_list_all_ten_files(store):
    """An eleventh entry is admitted, so a longer list is refused rather than cut."""
    ids = [item.id for item in months(store, uuid4())]
    files = tool_registry.code_run_args_schema(ids)["properties"]["files"]
    assert files["items"]["enum"] == ids and files["maxItems"] == 11
    assert CodePolicy().max_input_files == 10


def test_a_short_listing_still_says_files_were_not_mounted(monkeypatch):
    """Long names take the room of the list, not of the note (ADR-222 §10)."""
    large = [
        SimpleNamespace(id=str(number), name=f"{'x' * 90}{number}.docx", size=24 << 20)
        for number in range(8)
    ]
    monkeypatch.setattr(tool_registry, "FILE_CODE_DESCRIPTION_BYTES", 900)
    left = code_intent.fitting_inputs(large)[1]
    text = tool_registry.file_code_description(large)
    assert left and f"; {len(left)} files not mounted" in text
