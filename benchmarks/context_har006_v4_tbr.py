"""V4 T-RB wrapper over the frozen v3 product path."""

from __future__ import annotations

import time
from benchmarks import context_har006_v3 as v3


async def run_trb(
    inference,
    transport,
    tokenizer,
    inputs,
    sink,
    *,
    deadline=None,
    clock=time.monotonic,
):
    return await v3.trb_phase(
        inference,
        transport,
        tokenizer,
        inputs,
        sink,
        deadline=deadline or clock() + 10800,
        clock=clock,
    )


async def run_generation(
    inference, transport, inputs, cells, sink, *, deadline=None, clock=time.monotonic
):
    return await v3.generation_phase(
        inference,
        transport,
        inputs,
        cells,
        sink,
        deadline=deadline or clock() + 10800,
        clock=clock,
    )
