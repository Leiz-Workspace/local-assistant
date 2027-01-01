"""The builder of the site rank table (ADR-246)."""

import gzip
import io
import sqlite3

import pytest

from scripts import build_source_ranks as ranks

HEADER = b"#harmonicc_pos\t#harmonicc_val\t#pr_pos\t#pr_val\t#host_rev\t#n_hosts\n"


def row(position, reverse):
    """One line of the published file."""
    return b"%d\t1.0\t%d\t0.1\t%s\t3\n" % (position, position + 5, reverse)


def table(path):
    """The rows of a built table."""
    with sqlite3.connect(path) as store:
        return store.execute("SELECT * FROM ranks ORDER BY centrality").fetchall()


def test_best_domains_and_every_vietnamese_one_are_kept(tmp_path):
    first = gzip.compress(HEADER + row(1, b"com.google") + row(2, b"org.wikipedia"))
    # A file of several gzip streams is read to its end.
    second = gzip.compress(row(9, b"com.nobody") + row(10, b"vn.vnexpress.www"))
    output = tmp_path / "a" / "ranks.sqlite"
    lines = ranks.lines(io.BytesIO(first + second))
    assert ranks.build(lines, output, 2, "test") == 3
    assert table(output) == [
        ("google.com", 1, 6),
        ("wikipedia.org", 2, 7),
        ("www.vnexpress.vn", 10, 15),
    ]
    assert not output.with_suffix(".partial").exists()


@pytest.mark.parametrize(
    "raw, code",
    [
        (gzip.compress(row(1, b"com.a"))[:-9], "source_ranks_incomplete"),
        (gzip.compress(b"1\t2\n"), "source_ranks_row_invalid"),
        (gzip.compress(b"x" * 9000), "source_ranks_line_too_long"),
    ],
    # Compressed data holds the time; workers of one run must find tests of the same names.
    ids=["incomplete", "row", "long line"],
)
def test_a_bad_file_leaves_the_old_table(tmp_path, raw, code):
    output = tmp_path / "ranks.sqlite"
    output.write_bytes(b"old")
    with pytest.raises(ValueError, match=code):
        ranks.build(ranks.lines(io.BytesIO(raw)), output, 2, "test")
    assert output.read_bytes() == b"old"
