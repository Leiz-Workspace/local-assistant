"""Offline window orchestration around v4 corpus inputs and v3 product phases."""

from __future__ import annotations

import json
from pathlib import Path

from benchmarks.context_har006_v4_product import schedule
from benchmarks.context_har006_v4_tbr import run_generation, run_trb


class JsonSink:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.rows = []

    def write(self, row):
        self.rows.append(row)

    def close(self):
        self.path.write_text("".join(json.dumps(row) + "\\n" for row in self.rows))


async def run_offline_window(inference, transport, tokenizer, inputs, root):
    trb = JsonSink(Path(root) / "trb.jsonl")
    ok = await run_trb(inference, transport, tokenizer, inputs, trb)
    cells = JsonSink(Path(root) / "cells.jsonl")
    await run_generation(inference, transport, inputs, schedule(inputs), cells)
    trb.close()
    cells.close()
    return ok
