"""ADR-221 PR 2: the offline index timing helper uses the production service with fakes only."""

import asyncio
import itertools
import json
import shutil

import pytest

from benchmarks import index_timing


def test_synthetic_text_is_deterministic_and_sized():
    first = index_timing.synthetic_text(8)
    assert first == index_timing.synthetic_text(8)
    assert 8 * 1024 <= len(first) < 8 * 1024 + 256
    assert "Báo cáo" in first.decode()


def test_samples_refuse_unsupported_types_and_bad_sizes(tmp_path):
    image = tmp_path / "a.png"
    image.write_bytes(b"x")
    with pytest.raises(SystemExit, match="index_type_unsupported"):
        index_timing.samples([image], 0)
    with pytest.raises(SystemExit, match="--text-kib"):
        index_timing.samples([], index_timing.MAX_TEXT_KIB + 1)
    with pytest.raises(SystemExit, match="--text-kib"):
        index_timing.samples([], -1)
    note = tmp_path / "ghi chú.TXT"
    note.write_bytes(b"alpha")
    assert index_timing.samples([note], 0) == [("txt", b"alpha")]
    assert [item[0] for item in index_timing.samples([note], 1)] == ["txt", "md"]


def test_measure_reports_each_file_without_names(tmp_path):
    ticks = itertools.count(0, 0.5)
    items = [
        ("md", index_timing.synthetic_text(16)),
        ("txt", b"   \n"),  # empty text: refused, still reported
        ("csv", b"a,b\n1,2\n"),
    ]
    rows = asyncio.run(
        index_timing.measure(items, tmp_path / "work", clock=lambda: next(ticks))
    )
    assert [row["sample"] for row in rows] == [1, 2, 3]
    assert [row["state"] for row in rows] == ["active", "failed", "active"]
    assert rows[1]["error"] == "index_source_empty"
    assert rows[0]["chunks"] >= 8 and rows[0]["chunk_max_bytes"] == 2048
    assert {row["seconds"] for row in rows} == {0.5}
    result = index_timing.report(rows)
    assert result["encoder"] == "fake" and result["vectors"] == "fake"
    assert result["total_seconds"] == 1.5 and result["max_seconds"] == 0.5
    text = json.dumps(result, ensure_ascii=False)
    assert "sample-" not in text and "Báo cáo" not in text


@pytest.mark.skipif(not shutil.which("bwrap"), reason="needs the bwrap sandbox")
def test_main_times_the_fixtures_offline(tmp_path, capsys):
    out = tmp_path / "report.json"
    assert (
        index_timing.main(
            ["--text-kib", "4", "--workdir", str(tmp_path), "--json", str(out)]
        )
        == 0
    )
    result = json.loads(out.read_text())
    assert json.loads(capsys.readouterr().out) == result
    assert [row["suffix"] for row in result["files"]] == ["pdf", "docx", "xlsx", "md"]
    assert {row["state"] for row in result["files"]} == {"active"}
    # The throwaway store is removed.
    assert sorted(path.name for path in tmp_path.iterdir()) == ["report.json"]


def test_the_helper_never_imports_live_clients():
    source = (index_timing.ROOT / "benchmarks/index_timing.py").read_text()
    for name in (
        "httpx",
        "qdrant_client",
        "QdrantIngestion",
        "QwenIngestion",
        "hvac",
        "requests",
    ):
        assert name not in source
