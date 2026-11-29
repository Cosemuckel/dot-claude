"""Latency benchmark for the roadmap MCP tool handlers (M6, WP1).

Times server.HANDLERS directly, so each sample covers one handler call: opening the store, the migration check,
the transaction, the projection, and closing the connection. JSON-RPC framing and stdio are not measured.

Every run builds its own roadmap in a temporary database. The real store (roadmap.db beside store.py) is never
opened, because server.connect is replaced for the duration of the run.

Usage, from the repository root:
    py -3 mcp/bench.py
    py -3 mcp/bench.py --iterations 300 --warmup 30 --milestones 20 --wps 15 --target-ms 5

Each tool case runs its warmup calls untimed, then its timed calls, before the next case starts. Write cases run
after the read cases, so the roadmap grows while they run; the seed size is printed with the results.

Exit status: 0 when every case's p95 is below --target-ms, 1 when any case is not, and a traceback with a
non-zero status if a handler raises (a benchmark error is never reported as a timing).
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import math
import sys
import tempfile
import time
from collections import deque
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

# server.py and store.py sit beside this module and are not a package, so the directory goes on sys.path first.
_MODULE_DIR = str(Path(__file__).resolve().parent)
if _MODULE_DIR not in sys.path:
    sys.path.insert(0, _MODULE_DIR)

import server  # noqa: E402
import store  # noqa: E402

DEFAULT_ITERATIONS = 200
DEFAULT_WARMUP = 20
DEFAULT_MILESTONES = 12
DEFAULT_WPS_PER_MILESTONE = 10
# The M6 target from ROADMAP.md ("sub-5ms latency targets"). The gate is applied to p95 per tool.
DEFAULT_TARGET_MS = 5.0

Case = Callable[[int], None]


def _percentile(sorted_samples: list[float], pct: float) -> float:
    # Nearest-rank percentile over a non-empty sorted list.
    rank = max(1, math.ceil(pct / 100 * len(sorted_samples)))
    return sorted_samples[rank - 1]


def _seed(handlers: dict[str, Any], milestones: int, wps_per_milestone: int) -> tuple[str, str]:
    """Create a roadmap through the real add handler, with a dependency chain across milestones and across the
    WPs of each milestone, so the projections and dependency walks do real work.

    Returns the first milestone ID and its first WP ID, which the other cases target.
    """
    first_milestone: str | None = None
    first_wp: str | None = None
    previous_milestone: str | None = None
    for m in range(milestones):
        milestone_args: dict[str, Any] = {"entity": "milestone", "title": f"Bench milestone {m + 1}", "mtype": "build"}
        if previous_milestone is not None:
            milestone_args["depends_on"] = [previous_milestone]
        milestone_id = handlers["roadmap_add"](milestone_args)["row"]["id"]
        previous_wp: str | None = None
        for w in range(wps_per_milestone):
            wp_args: dict[str, Any] = {
                "entity": "wp",
                "title": f"Bench WP {w + 1}",
                "milestone_id": milestone_id,
                "wp_kind": "build",
                "depth": "surface",
            }
            if previous_wp is not None:
                wp_args["depends_on"] = [previous_wp]
            previous_wp = handlers["roadmap_add"](wp_args)["row"]["id"]
            if first_wp is None:
                first_wp = previous_wp
        if first_milestone is None:
            first_milestone = milestone_id
        previous_milestone = milestone_id
    if first_milestone is None or first_wp is None:
        raise RuntimeError("seed produced no milestone or WP; milestones and wps_per_milestone must be at least 1")
    return first_milestone, first_wp


def _build_cases(handlers: dict[str, Any], milestone_id: str, wp_id: str) -> list[tuple[str, Case]]:
    # Each case receives the global call index, so write cases can vary their input and alternate state.
    # Caveat resolve consumes the IDs that caveat attach produced; the cases run in list order, one after another.
    attached: deque[int] = deque()

    def poll_l1(_: int) -> None:
        handlers["roadmap_poll"]({"level": "L1"})

    def poll_l3(_: int) -> None:
        handlers["roadmap_poll"]({"level": "L3"})

    def query_all(_: int) -> None:
        handlers["roadmap_query"]({})

    def query_wp(_: int) -> None:
        handlers["roadmap_query"]({"id": wp_id})

    def plan_scope(i: int) -> None:
        handlers["roadmap_plan"]({"id": milestone_id, "wp_updates": [{"id": wp_id, "scope": f"bench scope {i}"}]})

    def status_toggle(i: int) -> None:
        # The WP starts todo; todo -> blocked -> todo is a legal cycle with no completion gate.
        handlers["roadmap_status"]({"id": wp_id, "status": "blocked" if i % 2 == 0 else "todo"})

    def caveat_attach(i: int) -> None:
        result = handlers["roadmap_caveat"]({"action": "attach", "id": wp_id, "kind": "note", "text": f"bench caveat {i}"})
        attached.append(result["caveat"]["id"])

    def caveat_resolve(_: int) -> None:
        handlers["roadmap_caveat"]({"action": "resolve", "caveat_id": attached.popleft()})

    def add_wp(i: int) -> None:
        handlers["roadmap_add"]({
            "entity": "wp",
            "title": f"Bench added {i}",
            "milestone_id": milestone_id,
            "wp_kind": "build",
            "depth": "surface",
        })

    return [
        ("roadmap_poll L1", poll_l1),
        ("roadmap_poll L3", poll_l3),
        ("roadmap_query all", query_all),
        ("roadmap_query WP", query_wp),
        ("roadmap_plan scope", plan_scope),
        ("roadmap_status WP", status_toggle),
        ("roadmap_caveat attach", caveat_attach),
        ("roadmap_caveat resolve", caveat_resolve),
        ("roadmap_add WP", add_wp),
    ]


def _run_case(name: str, fn: Case, warmup: int, iterations: int) -> dict[str, Any]:
    samples: list[float] = []
    for i in range(warmup + iterations):
        start = time.perf_counter_ns()
        fn(i)
        elapsed_ms = (time.perf_counter_ns() - start) / 1_000_000
        if i >= warmup:
            samples.append(elapsed_ms)
    samples.sort()
    return {
        "tool": name,
        "n": len(samples),
        "p50": _percentile(samples, 50),
        "p95": _percentile(samples, 95),
        "max": samples[-1],
    }


@contextlib.contextmanager
def _isolated_store(db_path: Path) -> Iterator[None]:
    # server._open_store() calls server.connect() with no arguments. Binding a temporary path here keeps the
    # real store untouched for the length of the run.
    original = server.connect
    server.connect = functools.partial(store.connect, db_path)
    try:
        yield
    finally:
        server.connect = original


def run_benchmark(
    *,
    iterations: int,
    warmup: int,
    milestones: int,
    wps_per_milestone: int,
    target_ms: float,
) -> list[dict[str, Any]]:
    """Run every case against a fresh temporary roadmap and return one result row per case.

    Each row has tool, n (timed calls), p50, p95, and max in milliseconds, and passed (p95 < target_ms).
    """
    with tempfile.TemporaryDirectory(prefix="roadmap-bench-") as tmp, _isolated_store(Path(tmp) / "bench.db"):
        handlers = server.HANDLERS
        milestone_id, wp_id = _seed(handlers, milestones, wps_per_milestone)
        results = [
            _run_case(name, fn, warmup, iterations)
            for name, fn in _build_cases(handlers, milestone_id, wp_id)
        ]
    for row in results:
        row["passed"] = row["p95"] < target_ms
    return results


def _format_report(results: list[dict[str, Any]], target_ms: float, milestones: int, wps_per_milestone: int) -> str:
    lines = [
        f"seeded {milestones} milestones x {wps_per_milestone} WPs in a temporary database",
        f"{'tool':<24}{'n':>6}{'p50 ms':>10}{'p95 ms':>10}{'max ms':>10}  result",
    ]
    for row in results:
        verdict = "PASS" if row["passed"] else "FAIL"
        lines.append(
            f"{row['tool']:<24}{row['n']:>6}{row['p50']:>10.3f}{row['p95']:>10.3f}{row['max']:>10.3f}  {verdict}"
        )
    lines.append(f"target: p95 < {target_ms:g} ms for every case")
    return "\n".join(lines)


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _non_negative_int(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return value


def _positive_float(text: str) -> float:
    value = float(text)
    if not value > 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Latency benchmark for the roadmap MCP tool handlers.")
    parser.add_argument("--iterations", type=_positive_int, default=DEFAULT_ITERATIONS, help="timed calls per case")
    parser.add_argument("--warmup", type=_non_negative_int, default=DEFAULT_WARMUP, help="untimed calls per case")
    parser.add_argument("--milestones", type=_positive_int, default=DEFAULT_MILESTONES, help="seeded milestones")
    parser.add_argument("--wps", type=_positive_int, default=DEFAULT_WPS_PER_MILESTONE, help="seeded WPs per milestone")
    parser.add_argument("--target-ms", type=_positive_float, default=DEFAULT_TARGET_MS, help="p95 limit in ms")
    args = parser.parse_args(argv)

    results = run_benchmark(
        iterations=args.iterations,
        warmup=args.warmup,
        milestones=args.milestones,
        wps_per_milestone=args.wps,
        target_ms=args.target_ms,
    )
    print(_format_report(results, args.target_ms, args.milestones, args.wps))
    return 0 if all(row["passed"] for row in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
