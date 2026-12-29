"""Build the small table of site ranks used to order web search results (ADR-246).

Common Crawl publishes harmonic centrality and PageRank for every registered domain of its web
graph. The published file is 2.4 GB; it is read from the network as a stream and only the best
ranked domains of the world and every .vn domain are kept, in one SQLite file.
"""

import argparse
import os
import sqlite3
import sys
import urllib.request
import zlib
from pathlib import Path

RELEASE = "cc-main-2026-oct-nov-dec"
URL = (
    "https://data.commoncrawl.org/projects/hyperlinkgraph/{0}/domain/"
    "{0}-domain-ranks.txt.gz"
)
OUTPUT = Path.home() / ".cache" / "aevra" / "source-ranks" / "ranks.sqlite"
BEST = 1_000_000
CHUNK = 1 << 20
MAX_BYTES = 4 << 30
LONGEST_LINE = 4096


def lines(response):
    """Yield the text lines of a gzip stream, bounded in size."""
    unzip, rest, read = zlib.decompressobj(31), b"", 0
    while chunk := response.read(CHUNK):
        read += len(chunk)
        if read > MAX_BYTES:
            raise ValueError("source_ranks_too_large")
        while chunk:
            # A gzip file may be several streams, one after another.
            if unzip.eof:
                unzip = zlib.decompressobj(31)
            rest += unzip.decompress(chunk)
            chunk = unzip.unused_data
        *whole, rest = rest.split(b"\n")
        if len(rest) > LONGEST_LINE:
            raise ValueError("source_ranks_line_too_long")
        yield from whole
    if not unzip.eof:
        raise ValueError("source_ranks_incomplete")
    if rest:
        yield rest


def kept(rows, best):
    """Yield (domain, centrality position, PageRank position) of the rows worth keeping."""
    for row in rows:
        if row.startswith(b"#"):
            continue
        fields = row.split(b"\t")
        if len(fields) != 6:
            raise ValueError("source_ranks_row_invalid")
        reverse = fields[4]
        if int(fields[0]) > best and not reverse.startswith(b"vn."):
            continue
        domain = ".".join(reversed(reverse.decode("ascii").split(".")))
        yield domain, int(fields[0]), int(fields[2])


def build(rows, output, best, release):
    """Write the table beside its place and move it there only when it is complete."""
    output.parent.mkdir(parents=True, exist_ok=True)
    partial = output.with_suffix(".partial")
    partial.unlink(missing_ok=True)
    with sqlite3.connect(partial) as store:
        store.execute("PRAGMA journal_mode=OFF")
        store.execute(
            "CREATE TABLE ranks (domain TEXT PRIMARY KEY, centrality INTEGER NOT NULL,"
            " pagerank INTEGER NOT NULL) WITHOUT ROWID"
        )
        store.execute("CREATE TABLE source (release TEXT NOT NULL, domains INTEGER)")
        store.executemany(
            "INSERT OR IGNORE INTO ranks VALUES (?, ?, ?)", kept(rows, best)
        )
        count = store.execute("SELECT count(*) FROM ranks").fetchone()[0]
        store.execute("INSERT INTO source VALUES (?, ?)", (release, count))
    store.close()
    os.replace(partial, output)
    return count


def main():
    """Stream one release into the local table."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", default=RELEASE)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--best", type=int, default=BEST)
    options = parser.parse_args()
    request = urllib.request.Request(
        URL.format(options.release), headers={"User-Agent": "source-ranks/1.0"}
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        count = build(lines(response), options.output, options.best, options.release)
    print(f"source_ranks_built domains={count} path={options.output}")


if __name__ == "__main__":
    sys.exit(main())
