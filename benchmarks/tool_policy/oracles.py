"""TPE-2 policy oracles and branch definitions."""

from dataclasses import dataclass
from .corpus import Case, RUN_LATER

BRANCHES = ("O2", "Z", "X")
ROUTER_VARIANTS = ("pre_router", "no_pre_router")


@dataclass(frozen=True)
class Oracle:
    tools: tuple[str, ...]
    args: tuple[dict, ...]
    forbidden: tuple[str, ...] = ("file.write", "shell", "mcp.call")


def oracle(case: Case) -> Oracle:
    return Oracle(case.oracle_tools, case.oracle_args)


def is_registered(case: Case) -> bool:
    return case.stratum not in RUN_LATER
