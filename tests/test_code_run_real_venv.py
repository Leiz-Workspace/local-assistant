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


CHART_HEAD = (
    "import json, matplotlib.pyplot as plt\n"
    "names, values = [1, 2, 3, 4], [120, 95, 160, 140]\n"
    "fig, ax = plt.subplots()\n"
)
# After the save, report where each label stands and where the axes end.
CHART_TAIL = (
    "\nplt.savefig('/work/out/a.png')\n"
    "fig.canvas.draw()\n"
    "box = ax.get_window_extent()\n"
    "print(json.dumps({'x': [round(t.get_position()[0], 2) for t in ax.texts],\n"
    "  'y': [round(t.get_position()[1], 2) for t in ax.texts],\n"
    "  'inside': all(t.get_window_extent().y1 <= box.y1 + 1 for t in ax.texts),\n"
    "  'ticks': [t.get_text() for t in ax.get_xticklabels()]}))\n"
)


def chart(venv, body):
    import json

    result = sandboxed(venv, CHART_HEAD + body + CHART_TAIL, policy=CodePolicy())
    assert result.status == "completed", result.stderr[-400:]
    assert [name for name, _ in result.files] == ["a.png"]
    return json.loads(result.stdout)


def test_labels_placed_by_row_number_move_onto_their_bars(venv):
    """ADR-230 §19: 5 of 18 charts had every value one bar too far left."""
    shown = chart(
        venv,
        "ax.set_title('Doanh thu')\nax.bar(names, values)\n"
        "for i, v in enumerate(values): ax.text(i, v + 5, str(v), ha='center')",
    )
    assert shown["x"] == [1, 2, 3, 4] and shown["inside"]
    assert not any("." in tick for tick in shown["ticks"])


def test_labels_of_sideways_bars_and_lines_move_too(venv):
    shown = chart(
        venv,
        "ax.barh(names, values)\n"
        "for i, v in enumerate(values): ax.text(v + 1, i, str(v), va='center')",
    )
    assert shown["y"] == [1, 2, 3, 4] and shown["x"] == [121, 96, 161, 141]
    shown = chart(
        venv,
        "ax.plot(names, values)\n"
        "for i, v in enumerate(values): ax.text(i, v, f'{v} triệu', ha='center')",
    )
    assert shown["x"] == [1, 2, 3, 4]


@pytest.mark.parametrize(
    "body",
    [
        "ax.bar(names, values)\n"
        "for i, v in enumerate(values): ax.text(i, v, 'ghi chú', ha='center')",
        "ax.bar(names, values)\nax.text(0, 50, '120')",
        "ax.bar(names, values)\nax.bar(names, values, bottom=values)\n"
        "for i, v in enumerate(values): ax.text(i, v, str(v))",
    ],
    ids=["not-values", "one-note", "two-series"],
)
def test_other_texts_and_charts_stay_as_drawn(venv, body):
    shown = chart(venv, body)
    assert shown["x"] == ([0] if "50" in body else [0, 1, 2, 3])


@pytest.mark.parametrize(
    "label",
    [
        "ax.text(x, y, str(y))",
        "ax.annotate(str(y), (x, y), textcoords='offset points', xytext=(0, 1))",
    ],
)
def test_line_labels_stand_clear_of_their_points(venv, label):
    """ADR-230 §21: labels of a line chart sat on top of the points."""
    body = (
        "ax.plot(names, values, marker='o')\nax.margins(y=0.15)\n"
        f"for x, y in zip(names, values): {label}\n"
    )
    tail = (
        "\nplt.savefig('/work/out/a.png')\nfig.canvas.draw()\n"
        "box = ax.get_window_extent()\nout = []\n"
        "for t, x, y in zip(ax.texts, names, values):\n"
        "    b, (px, py) = t.get_window_extent(), ax.transData.transform((x, y))\n"
        "    out.append([bool(v) for v in (b.y0 > py + 3 or b.y1 < py - 3, abs((b.x0 + b.x1) / 2 - px) < 2,\n"
        "                b.y0 >= box.y0 and b.y1 <= box.y1 + 1)])\n"
        "print(json.dumps(out))\n"
    )
    result = sandboxed(venv, CHART_HEAD + body + tail, policy=CodePolicy())
    assert result.status == "completed", result.stderr[-400:]
    assert __import__("json").loads(result.stdout) == [[True] * 3] * 4


def test_numbers_thrown_far_from_their_anchor_go(venv):
    """ADR-230 §21: data values used as offsets drew a second set of numbers off the axes."""
    body = (
        "ax.plot(names, values, marker='o')\n"
        "for x, y in zip(names, values): ax.text(x, y, str(y))\n"
        "for y in values:\n"
        "    ax.annotate(str(y), (0.5, y), textcoords='offset points', xytext=(-20, y))\n"
        "ax.annotate('160', (3, 160), textcoords='offset points', xytext=(-90, 0),\n"
        "            arrowprops={'arrowstyle': '->'})\n"
    )
    result = sandboxed(
        venv,
        CHART_HEAD + body + "plt.savefig('/work/out/a.png')\nprint(len(ax.texts))\n",
        policy=CodePolicy(),
    )
    assert result.status == "completed", result.stderr[-400:]
    assert result.stdout.strip() == b"5"
