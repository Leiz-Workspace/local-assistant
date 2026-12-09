"""code.run on the real pinned venv (ADR-209 §5.6, E5): the data stack works and stays bounded.

These cases fail (not skip) when the venv built by scripts/setup_code_venv.py is missing or
stale, unless AEVRA_CODE_VENV_OPTIONAL=1 marks a host that cannot have it.
"""

import asyncio
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from apps.harness.code_tool import run_code_tool
from src.application.services.code_intent import code_inputs
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.code_sandbox import CodePolicy, CodeRunner
from tests.code_run_support import real_venv, requires_sandbox, sandboxed

pytestmark = requires_sandbox


@pytest.fixture(scope="module")
def venv():
    return real_venv()


@pytest.fixture
def store(tmp_path):
    opened = ArtifactStore(tmp_path / "state", free_reserve_bytes=0)
    yield opened
    opened.close()


def test_the_data_stack_computes(venv):
    code = (
        "import numpy as np, pandas as pd, sympy as sp\n"
        "x = sp.symbols('x')\n"
        "print(sp.integrate(x**2, (x, 0, 3)))\n"
        "print(float(np.std([2, 4, 4, 4, 5, 5, 7, 9])))\n"
        "print(int(pd.DataFrame({'a': [1, 2, 3]}).a.sum()))\n"
        "import openpyxl, docx, pptx, reportlab, matplotlib\n"
        "print('imports ok')\n"
    )
    result = sandboxed(venv, code, policy=CodePolicy())
    assert result.status == "completed", result.stderr[-400:]
    assert result.stdout.decode().split("\n")[:4] == ["9", "2.0", "6", "imports ok"]


def test_e5_numpy_allocation_hits_the_memory_limit(venv):
    result = sandboxed(venv, "import numpy as np\nnp.ones(10**10)\nprint('ALLOCATED')")
    assert result.status == "memory_limit"
    assert b"ALLOCATED" not in result.stdout


def test_venv_is_read_only_inside(venv):
    code = (
        "import os, numpy\n"
        "try:\n"
        "    open(os.path.join(os.path.dirname(numpy.__file__), 'x.py'), 'w')\n"
        "except OSError as error:\n"
        "    print('refused', error.errno)\n"
    )
    result = sandboxed(venv, code, policy=CodePolicy())
    assert result.stdout.decode().startswith("refused")


@pytest.mark.asyncio
async def test_chart_from_an_attached_csv_becomes_a_png_artifact(venv, store):
    owner, run_id = uuid4(), uuid4()
    source = store.put(
        owner,
        b"month,revenue\n1,10\n2,14\n3,9\n4,20\n",
        name="sales.csv",
        kind="files",
        source="upload",
    )
    runner = CodeRunner(venv)
    assert await runner.probe(), runner.reason
    code = (
        "import pandas as pd\n"
        "import matplotlib.pyplot as plt\n"
        "frame = pd.read_csv('/work/in/sales.csv')\n"
        "print(int(frame.revenue.sum()))\n"
        "frame.plot(x='month', y='revenue')\n"
        "plt.savefig('/work/out/revenue.png')\n"
    )
    inputs = code_inputs(
        [SimpleNamespace(name="sales.csv", content="-", file_id=UUID(source["id"]))],
        lambda file_id: (source["name"], source["size"]),
    )
    inline = code_inputs(
        [
            SimpleNamespace(
                name="sales.csv",
                content="month,revenue\n1,10\n2,14\n3,9\n4,20\n",
                file_id=None,
            )
        ]
    )
    try:
        result = await run_code_tool(
            runner,
            store,
            owner,
            run_id,
            {"code": code, "files": [source["id"]]},
            inputs=inputs,
        )
        # The same CSV sent inline (under 64 KB) is materialized from the request text.
        again = await run_code_tool(
            runner,
            store,
            owner,
            uuid4(),
            {"code": code, "files": ["inline-1"]},
            inputs=inline,
        )
    finally:
        await runner.close()
    assert "stdout:\n53" in result.text
    assert "stdout:\n53" in again.text
    assert "/work/in/sales.csv (id=inline-1)" in again.text
    assert [row["name"] for row in result.artifacts] == ["revenue.png"]
    assert result.artifacts[0]["media_type"] == "image/png"
    assert result.display["files"][0]["state"] == "stored"
    assert not runner.slot.locked()


def test_probe_completes_well_within_its_bound(venv):
    async def scenario():
        runner = CodeRunner(venv)
        try:
            async with asyncio.timeout(runner.policy.probe_seconds + 5):
                return await runner.probe(), runner.reason
        finally:
            await runner.close()

    assert asyncio.run(scenario()) == (True, "ready")
