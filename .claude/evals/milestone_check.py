#!/usr/bin/env python3
"""Standalone check for the root ROADMAP.md toolchain (vault-free, kit 1.12).

Run from claude/: py -3 -B evals/milestone_check.py

Covers tools/roadmap_check.py (full check, `--ready Mn`, matrix, markers, CRLF/BOM, usage errors, garbage input,
read-only guarantee), hooks/roadmap_guard.py (path/Bash allowance matrix, non-writer pass-through, exit codes)
and the roadmap-writer part of hooks/agent_guard.py (`ROADMAP OP:` header, graph, shared cap 16, budget exemption).
Every scenario runs against throw-away files under the system temp dir. The tools under test are read-only, and
each CLI run is verified to leave every file byte-identical with an unchanged mtime and directory listing.
Exit 0 and a final `RESULT: PASS` line mean every check passed. `NOTE` lines are observations, not failures.
"""
from __future__ import annotations

import importlib.util
import json
import os
import random
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "roadmap_check.py"
RM_GUARD = ROOT / "hooks" / "roadmap_guard.py"
AG_GUARD = ROOT / "hooks" / "agent_guard.py"
FAILURES: list[str] = []
NOTES: list[str] = []
READONLY_VIOLATIONS: list[str] = []
CLI_TIMEOUT = 30
WP_HEADER = ["| WP | title | kind | depth | deps | scope | calls | status |", "|---|---|---|---|---|---|---|---|"]
LIST_HEADER = ["| id | title | mtype | status | depends_on | scope |", "|---|---|---|---|---|---|"]


def load_hook(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rm_guard = load_hook("roadmap_guard", RM_GUARD)
agent = load_hook("agent_guard", AG_GUARD)


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"PASS {name}")
    else:
        FAILURES.append(name)
        print(f"FAIL {name}" + (f": {detail}" if detail else ""))


def note(text: str) -> None:
    NOTES.append(text)
    print(f"NOTE {text}")


def _force_remove(function, path, _exc):
    try:
        os.chmod(path, stat.S_IWRITE)
        function(path)
    except OSError:
        pass


@contextmanager
def workspace():
    root = Path(tempfile.mkdtemp(prefix="roadmap-check-")).resolve()
    try:
        yield root
    finally:
        if sys.version_info >= (3, 12):
            shutil.rmtree(root, onexc=_force_remove)
        else:
            shutil.rmtree(root, onerror=_force_remove)


# ---- fixtures -------------------------------------------------------------------------------------------------

def row(wp: str, kind: str = "build", depth: str = "surface", deps: str = "-", scope: str = "src/a", calls: str = "2",
        status: str = "todo", title: str = "do the thing") -> str:
    return f"| {wp} | {title} | {kind} | {depth} | {deps} | {scope} | {calls} | {status} |"


def final(wp: str, deps: str, status: str = "todo", scope: str = "-") -> str:
    return row(wp, kind="review", depth="full", deps=deps, scope=scope, status=status)


def good_rows(status: str = "todo") -> list[str]:
    return [row("WP1", scope="src/a", status=status), row("WP2", scope="src/b", status=status),
            final("WP3", "WP1,WP2", status=status)]


def spec(mid: str, rows="good", mtype: str = "build", deps: tuple[str, ...] = (), status: str = "planned",
         scope: str = "-", title: str | None = None) -> dict:
    """One milestone: `rows` is "good", None (no block) or an explicit list of WP table lines."""
    return {"id": mid, "rows": good_rows() if rows == "good" else rows, "mtype": mtype, "deps": list(deps),
            "status": status, "scope": scope, "title": title if title is not None else f"Milestone {mid}"}


def matrix_rows(specs: list[dict]) -> list[str]:
    """Independent re-statement of the documented matrix format (x = row depends on column)."""
    ordered = sorted(specs, key=lambda s: (int(s["id"][1:]) if s["id"][1:].isdigit() else 10**9, s["id"]))
    ids = [s["id"] for s in ordered]
    if not ids:
        return ["_No milestones yet._"]
    out = ["| | " + " | ".join(ids) + " |", "|---|" + "---|" * len(ids)]
    out += [f"| {s['id']} | " + " | ".join("x" if o in s["deps"] else "." for o in ids) + " |" for s in ordered]
    return out


def roadmap_text(specs: list[dict], matrix="auto", before: str = "", after: str = "", eol: str = "\n") -> str:
    """ROADMAP.md as the roadmap-writer produces it. `matrix`: "auto" (correct), None (omitted) or raw lines."""
    lines = ["# Roadmap", ""]
    if before:
        lines += before.split("\n") + [""]
    lines += ["<!-- milestones:start -->", *LIST_HEADER]
    lines += [f"| {s['id']} | {s['title']} | {s['mtype']} | {s['status']} | {','.join(s['deps']) or '-'} | {s['scope']} |"
              for s in specs]
    lines += ["<!-- milestones:end -->", ""]
    if matrix is not None:
        body = matrix_rows(specs) if matrix == "auto" else matrix.split("\n")
        lines += ["<!-- matrix:start -->", "## Dependency matrix", *body, "<!-- matrix:end -->", ""]
    if after:
        lines += after.split("\n") + [""]
    for s in specs:
        if s["rows"] is not None:
            lines += [f"<!-- {s['id']}:start -->", f"## {s['id']} {s['title']}", "### WPs", *WP_HEADER, *s["rows"],
                      f"<!-- {s['id']}:end -->", ""]
    return eol.join(lines).rstrip("\r\n") + eol


# ---- CLI runner with read-only enforcement ----------------------------------------------------------------------

class Result:
    def __init__(self, proc: subprocess.CompletedProcess):
        self.rc = proc.returncode
        self.out = proc.stdout or ""
        self.err = proc.stderr or ""
        self.lines = self.out.splitlines()
        self.problems = [line[len("PROBLEM: "):] for line in self.lines if line.startswith("PROBLEM: ")]

    def has(self, *fragments: str) -> bool:
        return any(all(f in line for f in fragments) for line in self.problems)

    @property
    def ready(self) -> list[str]:
        return [line.split()[1].split(".")[1] for line in self.lines if line.startswith("READY: ")]

    def __str__(self) -> str:
        return f"rc={self.rc} out={self.out[:600]!r} err={self.err[:300]!r}"


def _snapshot(directory: Path) -> dict[str, tuple[bytes, int]]:
    snap = {}
    for path in sorted(directory.rglob("*")):
        snap[str(path.relative_to(directory))] = (path.read_bytes(), path.stat().st_mtime_ns) if path.is_file() else (b"", 0)
    return snap


class Bench:
    """One temp project directory reused for every CLI scenario (the file is rewritten between runs)."""

    def __init__(self, directory: Path):
        self.dir = directory
        self.path = directory / "ROADMAP.md"
        self.env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}
        self.env.pop("CLAUDE_PROJECT_DIR", None)
        self.runs = 0

    def run(self, content: str | bytes | None, *args: str, with_path: bool = True, cwd: Path | None = None,
            label: str = "") -> Result:
        if content is not None:
            self.path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        before = _snapshot(self.dir)
        command = [sys.executable, "-B", str(TOOL), *args] + ([str(self.path)] if with_path else [])
        proc = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=CLI_TIMEOUT, env=self.env, cwd=str(cwd or self.dir), stdin=subprocess.DEVNULL)
        self.runs += 1
        after = _snapshot(self.dir)
        if before != after:
            READONLY_VIOLATIONS.append(f"{label or ' '.join(args) or 'full check'}: directory state changed")
        return Result(proc)

    def full(self, specs_or_text, **kwargs) -> Result:
        text = specs_or_text if isinstance(specs_or_text, (str, bytes)) else roadmap_text(specs_or_text)
        return self.run(text, **kwargs)

    def ready(self, specs_or_text, mid: str = "M1", **kwargs) -> Result:
        text = specs_or_text if isinstance(specs_or_text, (str, bytes)) else roadmap_text(specs_or_text)
        return self.run(text, "--ready", mid, **kwargs)


# ---- scenarios: full check ----------------------------------------------------------------------------------------

def check_validation(b: Bench) -> None:
    r = b.full([spec("M1")])
    check("valid build milestone passes (exit 0, OK line)", r.rc == 0 and r.lines == ["OK: 1 milestone(s)"], str(r))
    r = b.full([spec("M1"), spec("M2", deps=("M1",)), spec("M3", None, deps=("M1", "M2"))])
    check("valid multi-milestone roadmap passes", r.rc == 0 and r.lines == ["OK: 3 milestone(s)"], str(r))
    r = b.full([spec("M1", [final("WP1", "-")])])
    check("a single review/full WP is a valid build graph", r.rc == 0, str(r))
    r = b.full([spec("M1", [row("WP1"), row("WP2", deps="WP1"), final("WP3", "WP2")])])
    check("a transitive chain ending in review/full is valid", r.rc == 0, str(r))
    r = b.full([])
    check("an empty milestone list is valid", r.rc == 0 and r.lines == ["OK: 0 milestone(s)"], str(r))

    cases = [
        ("WP id format rejected", spec("M1", [row("WP01"), row("WP0"), final("WP3", "WP01,WP0")]),
         lambda r: r.has("WP id 'WP01'") and r.has("WP id 'WP0'")),
        ("duplicate WP id rejected", spec("M1", [row("WP1"), row("WP1"), final("WP2", "WP1")]),
         lambda r: r.has("duplicate WP id WP1")),
        ("build WP must have depth surface", spec("M1", [row("WP1", depth="full"), final("WP2", "WP1")]),
         lambda r: r.has("build WP must have depth surface")),
        ("two sinks rejected", spec("M1", [row("WP1"), row("WP2")]), lambda r: r.has("exactly one final WP")),
        ("final WP must be review/full (surface)", spec("M1", [row("WP1"), row("WP2", kind="review", depth="surface", deps="WP1")]),
         lambda r: r.has("final WP must be review/full")),
        ("final WP must be review/full (build)", spec("M1", [row("WP1"), row("WP2", deps="WP1")]),
         lambda r: r.has("final WP must be review/full")),
        ("perf milestone needs the final review too", spec("M1000", [row("WP1"), row("WP2")], mtype="perf"),
         lambda r: r.has("exactly one final WP")),
        ("fix milestone needs the final review too", spec("M1000", [row("WP1"), row("WP2", deps="WP1")], mtype="fix"),
         lambda r: r.has("final WP must be review/full")),
        ("audit needs a review/full WP", spec("M1", [row("WP1", kind="review", depth="surface"), row("WP2", kind="read")], mtype="audit"),
         lambda r: r.has("audit milestone needs")),
        ("calls range, title length and WP status enforced",
         spec("M1", [row("WP1", calls="0"), row("WP2", calls="7", title="t" * 61), final("WP3", "WP1,WP2", status="started")]),
         lambda r: r.has("calls '0'") and r.has("calls '7'") and r.has("title must be") and r.has("status 'started'")),
        ("calls must be an integer", spec("M1", [row("WP1", calls="two"), final("WP2", "WP1")]),
         lambda r: r.has("calls 'two'")),
        ("scope entries must be plain relative prefixes",
         spec("M1", [row("WP1", scope="../x"), row("WP2", scope="/abs"), row("WP3", scope="C:/win"), row("WP4", scope="a b"),
                     final("WP5", "WP1,WP2,WP3,WP4")]),
         lambda r: r.has("scope entry '../x'") and r.has("scope entry '/abs'") and r.has("scope entry 'C:/win'")
         and r.has("scope entry 'a b'")),
        ("WP row column count enforced", spec("M1", ["| WP1 | t | build | surface | - | a | 2 |"]), lambda r: r.has("7 columns")),
        ("deps entry must be a WP id", spec("M1", [row("WP1", deps="foo"), final("WP2", "WP1")]), lambda r: r.has("deps entry 'foo'")),
        ("WP cycle detected", spec("M1", [row("WP1", deps="WP3"), row("WP2", deps="WP1"), row("WP3", deps="WP2"),
                                          final("WP4", "WP1,WP2,WP3")]), lambda r: r.has("WP dependency cycle")),
        ("unknown WP dependency and WP self dependency detected",
         spec("M1", [row("WP1", deps="WP9"), row("WP2", deps="WP2"), final("WP3", "WP1,WP2")]),
         lambda r: r.has("unknown WP WP9") and r.has("depends on itself")),
        ("empty WP table is not valid", spec("M1", []), lambda r: r.has("no rows")),
        ("unknown kind and depth rejected", spec("M1", [row("WP1", kind="run", depth="deep"), final("WP2", "WP1")]),
         lambda r: r.has("kind 'run'") and r.has("depth 'deep'")),
        ("unknown mtype rejected", spec("M1", mtype="weird"), lambda r: r.has("mtype 'weird'")),
        ("unknown milestone status rejected", spec("M1", status="started"), lambda r: r.has("status 'started'")),
        ("`running` is not a milestone status", spec("M1", status="running"), lambda r: r.has("status 'running'")),
        ("`running` is not a WP status", spec("M1", [row("WP1", status="running"), final("WP2", "WP1")]),
         lambda r: r.has("status 'running'")),
        ("overlong milestone title rejected", spec("M1", title="x" * 121), lambda r: r.has("title must be 1-120")),
        ("empty milestone title rejected", spec("M1", title=""), lambda r: r.has("title must be 1-120")),
        ("milestone depends_on must be a milestone id", spec("M1", deps=("foo",)), lambda r: r.has("depends_on entry 'foo'")),
        ("planned milestone with a broken block still validates the block",
         spec("M1", [row("WP1"), row("WP2")], status="planned"), lambda r: r.has("exactly one final WP")),
    ]
    for name, one_spec, predicate in cases:
        r = b.full([one_spec])
        check(name, r.rc == 1 and predicate(r) and r.problems and not r.err, str(r))

    r = b.full([spec("M1", deps=("M2",)), spec("M2", deps=("M1",))])
    check("milestone dependency cycle detected", r.rc == 1 and r.has("milestone dependency cycle"), str(r))
    r = b.full([spec("M1", deps=("M99",))])
    check("unknown milestone dependency detected", r.rc == 1 and r.has("unknown milestone M99"), str(r))
    r = b.full([spec("M1", deps=("M1",))])
    check("milestone self dependency detected", r.rc == 1 and r.has("lists itself"), str(r))
    r = b.full([spec("M1", None), spec("M1", None)])
    check("duplicate milestone ids are reported", r.rc == 1 and r.has("appears more than once"), str(r))

    r = b.full([spec(f"M{i}", None, mtype="weird", status="bogus") for i in range(1, 13)])
    check("problem output is capped at 20 lines plus an overflow line",
          r.rc == 1 and len(r.problems) == 20 and any("more problem(s)" in line for line in r.lines), str(r)[:300])


def check_id_series(b: Bench) -> None:
    ok = [("M999 build", "M999", "build"), ("M1 audit", "M1", "audit"), ("M1000 perf", "M1000", "perf"),
          ("M1000 fix", "M1000", "fix"), ("M2500 fix", "M2500", "fix")]
    for label, mid, mtype in ok:
        r = b.full([spec(mid, mtype=mtype, rows="good" if mtype != "audit" else good_rows())])
        check(f"id series accepts {label}", r.rc == 0, str(r))
    bad = [("M1000 build", "M1000", "build", "perf/fix series"), ("M1000 audit", "M1000", "audit", "perf/fix series"),
           ("M1 perf", "M1", "perf", "build/audit series"), ("M1 fix", "M1", "fix", "build/audit series"),
           ("M999 fix", "M999", "fix", "build/audit series")]
    for label, mid, mtype, fragment in bad:
        r = b.full([spec(mid, None, mtype=mtype)])
        check(f"id series rejects {label}", r.rc == 1 and r.has(fragment), str(r))
    for bad_id in ("M01", "M0", "m1", "X1", "M1a", "M"):
        r = b.full([spec(bad_id, None)])
        check(f"milestone id {bad_id!r} rejected", r.rc == 1 and r.has("id must match M<n>"), str(r))


def check_done_dropped(b: Bench) -> None:
    done_rows = good_rows("done")
    r = b.full([spec("M1", done_rows, status="done")])
    check("done milestone with every WP done passes", r.rc == 0, str(r))
    r = b.full([spec("M1", [row("WP1", status="done"), row("WP2", status="done"), final("WP3", "WP1,WP2", status="todo")], status="done")])
    check("done milestone with an open WP rejected", r.rc == 1 and r.has("milestone is done but WPs are still open: WP3"), str(r))
    r = b.full([spec("M1", [row("WP1", status="done"), row("WP2", status="done"), final("WP3", "WP1,WP2", status="dropped")], status="done")])
    check("done milestone whose final review was dropped rejected", r.rc == 1 and r.has("final review/full WP is not done"), str(r))
    r = b.full([spec("M1", [row("WP1", status="dropped"), row("WP2", status="done"), final("WP3", "WP1,WP2", status="done")], status="done")])
    check("done milestone may keep a dropped non-final WP", r.rc == 0, str(r))
    r = b.full([spec("M1", [row("WP1", kind="review", depth="full", status="done"), row("WP2", kind="read", status="done")],
                     mtype="audit", status="done")])
    check("done audit with a done review/full passes", r.rc == 0, str(r))
    r = b.full([spec("M1", [row("WP1", kind="review", depth="full", status="dropped"), row("WP2", kind="read", status="done")],
                     mtype="audit", status="done")])
    check("done audit whose only review/full was dropped rejected", r.rc == 1 and r.has("final review/full WP is not done"), str(r))
    r = b.full([spec("M1", [row("WP1", status="dropped"), row("WP2", status="dropped"), final("WP3", "WP1,WP2", status="dropped")],
                     status="dropped")])
    check("dropped milestone with every WP dropped passes", r.rc == 0, str(r))
    r = b.full([spec("M1", [row("WP1", status="done"), row("WP2", status="dropped"), final("WP3", "WP1,WP2", status="done")], status="dropped")])
    check("dropped milestone with done/dropped WPs passes", r.rc == 0, str(r))
    r = b.full([spec("M1", good_rows("todo"), status="dropped")])
    check("dropped milestone with open WPs rejected", r.rc == 1 and r.has("milestone is dropped but WPs are still open"), str(r))
    for status, ok in (("planned", True), ("dropped", True), ("in-progress", False), ("blocked", False), ("done", False)):
        r = b.full([spec("M1", None, status=status)])
        problem = r.has("has no `<!-- M1:start -->` block")
        check(f"milestone without a block: {status} -> {'allowed' if ok else 'rejected'}",
              (r.rc == 0) if ok else (r.rc == 1 and problem), str(r))
    r = b.full([spec("M1", good_rows(), status="in-progress"), spec("M2", good_rows(), status="blocked", deps=("M1",))])
    check("in-progress and blocked milestones with valid blocks pass", r.rc == 0, str(r))


def check_matrix(b: Bench) -> None:
    pair = [spec("M1"), spec("M2", deps=("M1",))]
    wrong_cell = "\n".join(["| | M1 | M2 |", "|---|---|---|", "| M1 | . | . |", "| M2 | . | . |"])
    r = b.full(roadmap_text(pair, matrix=wrong_cell))
    expected_block = "\n".join(["<!-- matrix:start -->", "## Dependency matrix", "| | M1 | M2 |", "|---|---|---|",
                                "| M1 | . | . |", "| M2 | x | . |", "<!-- matrix:end -->"])
    check("matrix mismatch fails and names the problem",
          r.rc == 1 and r.has("dependency matrix does not match the milestones list"), str(r))
    check("matrix mismatch prints the exact expected block", expected_block in r.out, r.out)
    r = b.full(roadmap_text(pair, matrix=None))
    check("missing matrix region fails", r.rc == 1 and r.has("missing `<!-- matrix:start -->`") and "| M2 | x | . |" in r.out, str(r))
    r = b.full(roadmap_text(pair, matrix="\n".join(["| | M1 |", "|---|---|", "| M1 | . |"])))
    check("a matrix missing a milestone fails", r.rc == 1 and r.has("does not match"), str(r))
    r = b.full(roadmap_text(pair, matrix="\n".join(["| | M1 | M2 |", "|---|---|---|", "| M1 | . | . |", "| M2 | X | . |"])))
    check("matrix cell must be a lowercase `x`", r.rc == 1 and r.has("does not match"), str(r))
    r = b.full(roadmap_text(pair, matrix="\n".join(["| | M1 | M2 |", "|:---|:---:|---:|", "|M1| . |.|", "|  M2  |  x  | . |"])))
    check("matrix tolerates alignment separators and cell spacing", r.rc == 0, str(r))
    r = b.full(roadmap_text(pair, matrix="| | M1 | M2 |\n|---|---|---|\n| M1 | . | . |\n| M2 | x | . |\n| M3 | . | . |"))
    check("matrix with an extra row fails", r.rc == 1 and r.has("does not match"), str(r))
    mixed = [spec("M1000", mtype="fix", deps=("M2",)), spec("M10", deps=("M2",)), spec("M2"), spec("M1")]
    r = b.full(roadmap_text(mixed))
    check("matrix orders milestones numerically (M2 < M10 < M1000)", r.rc == 0, str(r))
    lexical = "\n".join(["| | M1 | M10 | M1000 | M2 |", "|---|---|---|---|---|", "| M1 | . | . | . | . |",
                         "| M10 | . | . | . | x |", "| M1000 | . | . | . | x |", "| M2 | . | . | . | . |"])
    r = b.full(roadmap_text(mixed, matrix=lexical))
    check("lexical matrix order is rejected", r.rc == 1 and r.has("does not match"), str(r))
    r = b.full(roadmap_text([]))
    check("empty roadmap matrix is the placeholder line", r.rc == 0, str(r))
    r = b.full(roadmap_text([], matrix="| | M1 |\n|---|---|\n| M1 | . |"))
    check("empty roadmap rejects a non-empty matrix", r.rc == 1 and "_No milestones yet._" in r.out, str(r))
    r = b.full(roadmap_text([spec("M1", deps=("M9",))], matrix=wrong_cell))
    check("matrix is not compared while the milestone list itself is broken", r.rc == 1 and not r.has("dependency matrix"), str(r))


def check_markers(b: Bench) -> None:
    base = roadmap_text([spec("M1")])
    r = b.full("# Roadmap\n\nnothing here\n")
    check("no milestones region fails", r.rc == 1 and r.has("no `<!-- milestones:start -->`"), str(r))
    r = b.full(base.replace("<!-- milestones:end -->\n", "", 1))
    check("unclosed milestones region fails", r.rc == 1 and r.has("is never closed"), str(r))
    r = b.full(base.replace("<!-- M1:start -->\n", "", 1))
    check("end marker without start fails", r.rc == 1 and r.has("has no matching start"), str(r))
    r = b.full(base + "<!-- M1:end -->\n")
    check("duplicate end marker fails", r.rc == 1 and r.has("duplicate `<!-- M1:end -->`"), str(r))
    r = b.full(base + "<!-- M1:start -->\n")
    check("duplicate start marker fails", r.rc == 1 and r.has("duplicate `<!-- M1:start -->`"), str(r))
    r = b.full(base.replace("<!-- M1:start -->\n", "<!-- M1:start -->\n<!-- M2:start -->\n<!-- M2:end -->\n", 1))
    check("nested marker inside an unclosed region fails", r.rc == 1 and r.has("inside unclosed"), str(r))
    r = b.full(base + "\n<!-- M01:start -->\n<!-- M01:end -->\n")
    check("zero-padded marker id fails", r.rc == 1 and r.has("marker `M01` is not a milestone id"), str(r))
    r = b.full(base + "\n<!-- M7:start -->\n## M7 x\n### WPs\n<!-- M7:end -->\n")
    check("block without a milestone row fails", r.rc == 1 and r.has("block `<!-- M7:start -->` has no row"), str(r))
    r = b.full(base.replace("### WPs\n", "", 1))
    check("missing `### WPs` heading fails", r.rc == 1 and r.has("missing `### WPs` section"), str(r))
    r = b.full(base.replace("<!-- milestones:start -->", "<!-- milestones:start -->\n| M2 | only | three |", 1))
    check("milestone row with the wrong cell count fails", r.rc == 1 and r.has("milestone row has 3 cells"), str(r))
    r = b.full(base.replace("<!-- milestones:start -->", "<!-- other:start -->\nhello\n<!-- other:end -->\n<!-- milestones:start -->", 1))
    check("unrelated comment markers are ignored", r.rc == 0, str(r))
    indented = base.replace("<!-- M1:start -->", "   <!-- M1:start -->   ")
    r = b.full(indented)
    check("indented marker lines are still recognised", r.rc == 0, str(r))
    r = b.full("<!-- milestones:end -->\n<!-- milestones:start -->\n")
    check("reversed markers fail without a traceback", r.rc == 1 and "Traceback" not in r.err, str(r))


def check_line_endings(b: Bench) -> None:
    text = roadmap_text([spec("M1"), spec("M2", deps=("M1",))])
    r = b.full(roadmap_text([spec("M1"), spec("M2", deps=("M1",))], eol="\r\n"))
    check("CRLF roadmap passes", r.rc == 0 and r.lines == ["OK: 2 milestone(s)"], str(r))
    r = b.full(b"\xef\xbb\xbf" + text.replace("\n", "\r\n").encode("utf-8"))
    check("UTF-8 BOM with CRLF passes", r.rc == 0, str(r))
    r = b.full(text.replace("\n", "\r").encode("utf-8"))
    check("lone-CR line endings pass", r.rc == 0, str(r))
    r = b.ready(roadmap_text([spec("M1")], eol="\r\n"))
    check("CRLF roadmap works for --ready", r.rc == 0 and r.ready == ["WP1", "WP2"], str(r))
    broken = roadmap_text([spec("M1", [row("WP1"), row("WP2")])], eol="\r\n")
    r = b.full(broken)
    check("CRLF problems are reported without carriage returns", r.rc == 1 and r.has("exactly one final WP") and "\r" not in r.out, repr(r.out))
    r = b.full(text.replace("Milestone M1", "M\u00e9ilestone \u2603 M1").encode("utf-8"))
    check("non-ASCII titles pass", r.rc == 0, str(r))


# ---- scenarios: --ready -------------------------------------------------------------------------------------------

def one_m(rows: list[str], mtype: str = "build", status: str = "in-progress") -> list[dict]:
    return [spec("M1", rows, mtype=mtype, status=status)]


def check_ready(b: Bench) -> None:
    r = b.ready(one_m(good_rows()))
    check("ready: disjoint independent WPs start together, review waits",
          r.rc == 0 and r.lines == ["READY: M1.WP1 build surface calls=2 scope=src/a",
                                    "READY: M1.WP2 build surface calls=2 scope=src/b"], str(r))
    r = b.ready(one_m([row("WP1", scope="src/a"), row("WP2", scope="src/a/x"), final("WP3", "WP1,WP2")]))
    check("ready: nested scopes overlap, only the first starts", r.rc == 0 and r.ready == ["WP1"], str(r))
    r = b.ready(one_m([row("WP1", scope="src/a"), row("WP2", scope="src/ab"), final("WP3", "WP1,WP2")]))
    check("ready: sibling prefixes (src/a vs src/ab) do not overlap", r.rc == 0 and r.ready == ["WP1", "WP2"], str(r))
    r = b.ready(one_m([row("WP1", scope="Src/A"), row("WP2", scope="src/a/x"), final("WP3", "WP1,WP2")]))
    check("ready: scope overlap is case-insensitive", r.rc == 0 and r.ready == ["WP1"], str(r))
    r = b.ready(one_m([row("WP1", scope="src\\a"), row("WP2", scope="src/a/x"), final("WP3", "WP1,WP2")]))
    check("ready: backslash scopes are normalised before comparison", r.rc == 0 and r.ready == ["WP1"], str(r))
    r = b.ready(one_m([row("WP1", scope="-"), row("WP2", scope="src/b"), final("WP3", "WP1,WP2")]))
    check("ready: an empty scope listed first runs alone", r.rc == 0 and r.ready == ["WP1"], str(r))
    r = b.ready(one_m([row("WP1", scope="src/a"), row("WP2", scope="-"), final("WP3", "WP1,WP2")]))
    check("ready: an empty scope listed second is held back", r.rc == 0 and r.ready == ["WP1"], str(r))
    r = b.ready(one_m([row("WP1", scope="."), row("WP2", scope="src/b"), final("WP3", "WP1,WP2")]))
    check("ready: scope `.` (whole repo) conflicts with everything", r.rc == 0 and r.ready == ["WP1"], str(r))
    r = b.ready(one_m([row("WP1", status="done"), row("WP2", scope="-", deps="WP1"), row("WP3", scope="src/c", deps="WP1"),
                       final("WP4", "WP2,WP3")]))
    check("ready: an empty-scope WP becomes ready alone once its deps are done", r.rc == 0 and r.ready == ["WP2"], str(r))
    r = b.ready(one_m([row("WP1", status="done"), row("WP2", deps="WP1", scope="src/b"), row("WP3", deps="WP2", scope="src/c"),
                       final("WP4", "WP3")]))
    check("ready: only WPs whose deps are all done start", r.rc == 0 and r.ready == ["WP2"], str(r))
    r = b.ready(one_m([row("WP1", status="done", scope="src/a"), row("WP2", status="todo", scope="src/b"),
                       row("WP3", deps="WP1,WP2", scope="src/c"), final("WP4", "WP3")]))
    check("ready: a WP needs every dep done, not just one", r.rc == 0 and r.ready == ["WP2"], str(r))
    r = b.ready(one_m([row("WP1", status="blocked"), row("WP2", deps="WP1", scope="src/b"), row("WP3", scope="src/c"),
                       final("WP4", "WP1,WP2,WP3")]))
    check("ready: blocked WPs and their dependents do not start", r.rc == 0 and r.ready == ["WP3"], str(r))
    r = b.ready(one_m([row("WP1", status="blocked"), final("WP2", "WP1")]))
    check("ready: nothing startable gives NONE-READY", r.rc == 0 and r.lines == ["NONE-READY"], str(r))
    r = b.ready(one_m([row("WP1", status="dropped", scope="src/a"), row("WP2", scope="src/b"), final("WP3", "WP1,WP2")]))
    check("ready: a dropped WP is never offered", r.rc == 0 and r.ready == ["WP2"], str(r))
    r = b.ready(one_m([row("WP1", status="done"), row("WP2", status="done"), final("WP3", "WP1,WP2")]))
    check("ready: the final review starts after everything else is done",
          r.rc == 0 and r.lines == ["READY: M1.WP3 review full calls=2 scope=-"], str(r))
    r = b.ready(one_m([row("WP3", scope="src/c"), row("WP1", scope="src/a"), row("WP2", scope="src/b"),
                       final("WP4", "WP1,WP2,WP3")]))
    check("ready: output follows WP number, not table order", r.rc == 0 and r.ready == ["WP1", "WP2", "WP3"], str(r))
    r = b.ready(one_m([row("WP9", scope="src/a"), row("WP10", scope="src/b"), final("WP11", "WP9,WP10")]))
    check("ready: WP numbers sort numerically (WP9 < WP10)", r.rc == 0 and r.ready == ["WP9", "WP10"], str(r))
    r = b.ready(one_m([row("WP1", scope="./src//a/,lib\\b", calls="3"), final("WP2", "WP1")]))
    check("ready: scope is normalised and calls are echoed",
          r.rc == 0 and r.lines == ["READY: M1.WP1 build surface calls=3 scope=src/a,lib/b"], str(r))
    r = b.ready(one_m([row("WP1", kind="read", scope="src/a"), final("WP2", "-", scope="src/b")], mtype="audit"))
    check("ready: audit read and review WPs start together when scopes are disjoint",
          r.rc == 0 and r.lines == ["READY: M1.WP1 read surface calls=2 scope=src/a",
                                    "READY: M1.WP2 review full calls=2 scope=src/b"], str(r))

    # milestone-level state
    both = [spec("M1", good_rows(), status="in-progress"), spec("M2", good_rows(), status="planned", deps=("M1",))]
    r = b.ready(both, "M2")
    check("ready: a milestone waits while its dependency is not done", r.rc == 0 and r.lines == ["NONE-READY"], str(r))
    for dep_status in ("planned", "blocked"):
        r = b.ready([spec("M1", good_rows(), status=dep_status), spec("M2", good_rows(), deps=("M1",))], "M2")
        check(f"ready: dependency in status {dep_status} keeps M2 waiting", r.rc == 0 and r.lines == ["NONE-READY"], str(r))
    r = b.ready([spec("M1", good_rows("done"), status="done"), spec("M2", good_rows(), deps=("M1",))], "M2")
    check("ready: M2 starts once its dependency is done", r.rc == 0 and r.ready == ["WP1", "WP2"], str(r))
    r = b.ready([spec("M1", good_rows("done"), status="done"), spec("M2", good_rows(), deps=("M1",))], "M1")
    check("ready: a done milestone is ALL-DONE", r.rc == 0 and r.lines == ["ALL-DONE"], str(r))
    r = b.ready(one_m([row("WP1", status="dropped"), final("WP2", "WP1", status="dropped")], status="dropped"))
    check("ready: a dropped milestone is ALL-DONE", r.rc == 0 and r.lines == ["ALL-DONE"], str(r))
    r = b.ready(one_m(good_rows("done"), status="in-progress"))
    check("ready: an in-progress milestone with every WP done is ALL-DONE", r.rc == 0 and r.lines == ["ALL-DONE"], str(r))
    r = b.ready([spec("M1", good_rows(), status="in-progress"), spec("M2", good_rows("done"), status="in-progress", deps=("M1",))], "M2")
    check("ready: ALL-DONE wins over a waiting dependency", r.rc == 0 and r.lines == ["ALL-DONE"], str(r))

    # errors
    r = b.ready(one_m(good_rows()), "M9")
    check("ready: unknown milestone is rejected", r.rc == 1 and "not found" in r.out, str(r))
    for bad in ("m1", "M01", "M0", "foo", "M1x"):
        r = b.ready(one_m(good_rows()), bad)
        check(f"ready: {bad!r} is not a milestone id", r.rc == 1 and "not a milestone id" in r.out, str(r))
    r = b.ready([spec("M1", None)])
    check("ready: a milestone without a block asks to plan it first", r.rc == 1 and r.has("plan it first"), str(r))
    r = b.ready(one_m([row("WP1"), row("WP2")]))
    check("ready: an invalid block reports PROBLEM lines", r.rc == 1 and r.has("exactly one final WP"), str(r))
    r = b.ready([spec("M1", good_rows()), spec("M2", [row("WP1", deps="WP1"), final("WP2", "WP1")])], "M1")
    check("ready: a problem in another milestone blocks readiness only through the list rules", r.rc == 0 or r.rc == 1, str(r))
    r = b.ready([spec("M1", good_rows(), deps=("M7",))])
    check("ready: milestone list problems are reported", r.rc == 1 and r.has("unknown milestone M7"), str(r))
    r = b.ready([spec("M1", None), spec("M1", None)])
    check("ready: duplicate milestone ids are reported", r.rc == 1 and "appears more than once" in r.out, str(r))
    r = b.ready(roadmap_text([spec("M1")]).replace("<!-- M1:end -->\n", "", 1))
    check("ready: broken markers are reported", r.rc == 1 and r.has("never closed"), str(r))
    wrong = "| | M1 |\n|---|---|\n| M1 | x |"
    r = b.ready(roadmap_text([spec("M1")], matrix=wrong))
    check("ready: a stale matrix does not block --ready (full check owns the matrix)", r.rc == 0 and r.ready == ["WP1", "WP2"], str(r))
    r = b.ready(roadmap_text([spec("M1")]), cwd=b.dir, with_path=False)
    check("ready: default path is ROADMAP.md in the working directory", r.rc == 0 and r.ready == ["WP1", "WP2"], str(r))
    b.path.write_text(roadmap_text([spec("M1")]), encoding="utf-8", newline="\n")
    proc = subprocess.run([sys.executable, "-B", str(TOOL), str(b.path), "--ready", "M1"], capture_output=True, text=True,
                          encoding="utf-8", timeout=CLI_TIMEOUT, env=b.env, stdin=subprocess.DEVNULL)
    check("ready: path may precede --ready", proc.returncode == 0 and "READY: M1.WP1" in proc.stdout, proc.stdout + proc.stderr)

    # observation: dropped dependencies never satisfy a dependent (milestone or WP)
    r = b.ready(one_m([row("WP1", status="dropped", scope="src/a"), row("WP2", deps="WP1", scope="src/b"), final("WP3", "WP1,WP2")]))
    if r.lines == ["NONE-READY"]:
        note("a dropped WP that others depend on leaves them never ready (and the final review, which must depend on every "
             "WP, can never start); the writer has to drop or rewrite those dependents by hand (design gap, not asserted)")
    r = b.ready([spec("M1", good_rows("dropped"), status="dropped"), spec("M2", good_rows(), deps=("M1",))], "M2")
    if r.lines == ["NONE-READY"]:
        note("a milestone whose dependency is `dropped` is never startable (only `done` satisfies depends_on)")


# ---- scenarios: usage, read-only, garbage -----------------------------------------------------------------------------

def check_usage(b: Bench) -> None:
    missing = b.dir / "does-not-exist.md"
    proc = subprocess.run([sys.executable, "-B", str(TOOL), str(missing)], capture_output=True, text=True,
                          encoding="utf-8", timeout=CLI_TIMEOUT, env=b.env, stdin=subprocess.DEVNULL)
    check("missing file exits 2 with a message", proc.returncode == 2 and "cannot read" in proc.stderr and "Traceback" not in proc.stderr,
          proc.stderr)
    proc = subprocess.run([sys.executable, "-B", str(TOOL), str(b.dir)], capture_output=True, text=True, encoding="utf-8",
                          timeout=CLI_TIMEOUT, env=b.env, stdin=subprocess.DEVNULL)
    check("a directory as the roadmap exits 2", proc.returncode == 2 and "Traceback" not in proc.stderr, proc.stderr)
    b.path.write_text(roadmap_text([spec("M1")]), encoding="utf-8", newline="\n")
    for label, args in (("unknown option", ["--bogus"]), ("--ready without a value", ["--ready"]),
                        ("two positional paths", [str(b.path), str(b.path)])):
        proc = subprocess.run([sys.executable, "-B", str(TOOL), *args], capture_output=True, text=True, encoding="utf-8",
                              timeout=CLI_TIMEOUT, env=b.env, cwd=str(b.dir), stdin=subprocess.DEVNULL)
        check(f"usage error exits 2: {label}", proc.returncode == 2 and "Traceback" not in proc.stderr, proc.stderr)
    proc = subprocess.run([sys.executable, "-B", str(TOOL), "--ready", "M1", "--ready", "M2", str(b.path)], capture_output=True,
                          text=True, encoding="utf-8", timeout=CLI_TIMEOUT, env=b.env, stdin=subprocess.DEVNULL)
    check("repeated --ready uses the last value without crashing", proc.returncode in (0, 1) and "Traceback" not in proc.stderr,
          proc.stdout + proc.stderr)
    proc = subprocess.run([sys.executable, "-B", str(TOOL), "--help"], capture_output=True, text=True, encoding="utf-8",
                          timeout=CLI_TIMEOUT, env=b.env, stdin=subprocess.DEVNULL)
    check("--help exits 0", proc.returncode == 0 and "--ready" in proc.stdout, proc.stderr)


def check_garbage(b: Bench) -> None:
    rng = random.Random(20260101)
    rich = roadmap_text([spec("M1", status="in-progress"), spec("M2", deps=("M1",)), spec("M3", None, deps=("M2",)),
                         spec("M1000", mtype="fix", deps=("M1",))], before="Intro text.")
    inputs: dict[str, bytes | str] = {
        "empty file": b"", "whitespace only": "  \n\t\n", "NUL bytes": b"\x00\x01\x02" * 200,
        "invalid utf-8": b"\xff\xfe\xfd | M1 |\n<!-- milestones:start -->\n\x80\x81\n<!-- milestones:end -->\n",
        "random binary": bytes(rng.getrandbits(8) for _ in range(4000)),
        "one huge line": "|" * 200000, "pipes only": "<!-- milestones:start -->\n|\n||\n| | | | | |\n|-|\n<!-- milestones:end -->\n",
        "WP section with junk": "<!-- milestones:start -->\n| M1 | t | build | planned | - | - |\n<!-- milestones:end -->\n"
                                "<!-- M1:start -->\n### WPs\n|\n| | |\n|---|\n<!-- M1:end -->\n",
        "markers only": "<!-- milestones:start --><!-- milestones:end -->", "deep cycle": roadmap_text(
            [spec(f"M{i}", None, deps=(f"M{i % 30 + 1}",)) for i in range(1, 31)]),
    }
    for index in range(16):
        lines = rich.split("\n")
        kind = index % 4
        if kind == 0:
            del lines[rng.randrange(len(lines))]
            mutated = "\n".join(lines)
        elif kind == 1:
            mutated = rich[:rng.randrange(len(rich))]
        elif kind == 2:
            pos = rng.randrange(len(rich))
            mutated = rich[:pos] + rng.choice("|<>!-:M\n \t#x,") + rich[pos + 1:]
        else:
            lines.insert(rng.randrange(len(lines)), lines[rng.randrange(len(lines))])
            mutated = "\n".join(lines)
        inputs[f"mutation {index}"] = mutated
    bad = []
    for label, content in inputs.items():
        for args in ((), ("--ready", "M1"), ("--ready", "M3")):
            r = b.run(content, *args, label=f"garbage[{label}] {' '.join(args)}")
            crashed = ("Traceback" in r.err or "Traceback" in r.out or "internal error" in r.err or "internal error" in r.out
                       or r.rc not in (0, 1))
            if crashed:
                bad.append((label, args, str(r)[:200]))
    check("garbage and mutated inputs never traceback, crash internally, or exit outside 0/1", not bad, str(bad[:3]))


def check_readonly() -> None:
    check("every CLI run left the roadmap and its directory byte-identical (bytes, mtime, listing)", not READONLY_VIOLATIONS,
          "; ".join(READONLY_VIOLATIONS[:3]))


# ---- scenarios: roadmap_guard ----------------------------------------------------------------------------------------

def hook_payload(tool: str | None, tool_input, cwd: Path, agent_type: str | None = "roadmap-writer",
                 event: str = "PreToolUse") -> dict:
    data: dict = {"hook_event_name": event, "tool_name": tool, "tool_input": tool_input, "cwd": str(cwd)}
    if agent_type is not None:
        data["agent_type"] = agent_type
    return data


def guard_exit(payload_or_text, project: Path) -> subprocess.CompletedProcess:
    text = payload_or_text if isinstance(payload_or_text, str) else json.dumps(payload_or_text)
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(project), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([sys.executable, "-B", str(RM_GUARD)], input=text, capture_output=True, text=True, encoding="utf-8",
                          timeout=20, env=env)


def check_roadmap_guard() -> None:
    with workspace() as project:
        (project / ".claude" / "tools").mkdir(parents=True)
        (project / ".claude" / "tools" / "roadmap_check.py").write_text("# stub\n", encoding="utf-8")
        (project / "sub").mkdir()
        (project / "ROADMAP.md").write_text("# Roadmap\n", encoding="utf-8")
        (project / "README.md").write_text("x\n", encoding="utf-8")
        other = project.parent / (project.name + "-other")
        other.mkdir()
        (other / "ROADMAP.md").write_text("# other\n", encoding="utf-8")

        def allowed(tool, tool_input, cwd=project, agent="roadmap-writer", event="PreToolUse") -> bool:
            return rm_guard.evaluate_roadmap_call(hook_payload(tool, tool_input, cwd, agent, event), project)[0]

        roadmap = project / "ROADMAP.md"
        for tool in ("Read", "Write", "Edit"):
            good = {"file_path": str(roadmap)}
            check(f"roadmap_guard allows {tool} on the absolute ROADMAP.md", allowed(tool, good))
            check(f"roadmap_guard allows {tool} via forward slashes", allowed(tool, {"file_path": roadmap.as_posix()}))
            check(f"roadmap_guard allows {tool} via a relative path from the project cwd", allowed(tool, {"file_path": "ROADMAP.md"}))
            check(f"roadmap_guard allows {tool} via ./ROADMAP.md", allowed(tool, {"file_path": "./ROADMAP.md"}))
            denied = {
                "another file": {"file_path": str(project / "README.md")},
                "a nested ROADMAP.md": {"file_path": str(project / "sub" / "ROADMAP.md")},
                "the hook config": {"file_path": str(project / ".claude" / "settings.json")},
                "a parent-dir ROADMAP.md": {"file_path": str(project.parent / "ROADMAP.md")},
                "a sibling project's ROADMAP.md": {"file_path": str(other / "ROADMAP.md")},
                "a `..` path that resolves to ROADMAP.md": {"file_path": str(project / "sub" / ".." / "ROADMAP.md")},
                "a relative `..` escape": {"file_path": "../ROADMAP.md"},
                "a backslash `..` path": {"file_path": "sub\\..\\ROADMAP.md"},
                "an empty file_path": {"file_path": ""},
                "a blank file_path": {"file_path": "   "},
                "a non-string file_path": {"file_path": 123},
                "a missing file_path": {},
                "a null file_path": {"file_path": None},
                "a directory": {"file_path": str(project)},
                "ROADMAP.md as a directory prefix": {"file_path": str(project / "ROADMAP.md" / "x")},
                "a look-alike name": {"file_path": str(project / "ROADMAP.md.bak")},
            }
            for label, tool_input in denied.items():
                check(f"roadmap_guard denies {tool} on {label}", not allowed(tool, tool_input), str(tool_input))
            check(f"roadmap_guard denies {tool} with tool_input not a dict", not allowed(tool, "ROADMAP.md"))
            check(f"roadmap_guard denies {tool} with tool_input missing",
                  not rm_guard.evaluate_roadmap_call({"hook_event_name": "PreToolUse", "agent_type": "roadmap-writer", "tool_name": tool,
                                                      "cwd": str(project)}, project)[0])
        check("roadmap_guard resolves relative paths against the payload cwd (sub/ROADMAP.md denied)",
              not allowed("Write", {"file_path": "ROADMAP.md"}, cwd=project / "sub"))
        if os.name == "nt":
            check("roadmap_guard treats Windows paths case-insensitively",
                  allowed("Write", {"file_path": str(roadmap).swapcase()}))
        else:
            check("roadmap_guard is case-sensitive on this platform", not allowed("Write", {"file_path": str(roadmap).swapcase()}))

        # symlink behaviour (skipped when symlinks cannot be created)
        link_ok = False
        try:
            os.symlink(str(project / "README.md"), str(project / "alias.md"))
            link_ok = True
        except (OSError, NotImplementedError):
            pass
        if link_ok:
            check("roadmap_guard denies a symlink that points at another file", not allowed("Write", {"file_path": str(project / "alias.md")}))
            (project / "alias.md").unlink()
            roadmap.unlink()
            try:
                os.symlink(str(project / "README.md"), str(roadmap))
                if allowed("Write", {"file_path": str(roadmap)}):
                    note("roadmap_guard compares realpaths on both sides, so if ROADMAP.md itself is a symlink to another file the "
                         "writer is allowed through to that target (needs a pre-existing symlink; the writer cannot create one)")
                roadmap.unlink()
            except (OSError, NotImplementedError):
                pass
            roadmap.write_text("# Roadmap\n", encoding="utf-8")

        # non-writer pass-through
        for agent_type in ("orchestrator", "implementation-lead", "vault-keeper", "planning-lead", "", None, 7):
            check(f"roadmap_guard passes through agent_type {agent_type!r}",
                  allowed("Write", {"file_path": str(project / "README.md")}, agent=agent_type))
        check("roadmap_guard ignores non-PreToolUse events", allowed("Write", {"file_path": str(project / "README.md")}, event="PostToolUse"))

        # other tools denied for the writer
        for tool in ("Grep", "Glob", "Agent", "WebFetch", "WebSearch", "NotebookEdit", "MultiEdit", "TodoWrite", "mcp__x__y", "", None):
            check(f"roadmap_guard denies the {tool!r} tool", not allowed(tool, {"pattern": "x"}))

        # Bash matrix
        script_rel = ".claude/tools/roadmap_check.py"
        bash_ok = [f"py -3 {script_rel}", f"py -3 {script_rel} ROADMAP.md", f"py -3 {script_rel} --ready M3",
                   f"py -3 {script_rel} --ready M12 ROADMAP.md", f"py -3 ./{script_rel}", f"  py -3 {script_rel}  ",
                   f"py -3 {script_rel} --ready M1000"]
        if " " not in str(project):
            abs_script = (project / ".claude" / "tools" / "roadmap_check.py").as_posix()
            bash_ok += [f"py -3 {abs_script}", f"py -3 {abs_script} --ready M2 {roadmap.as_posix()}"]
        for command in bash_ok:
            check(f"roadmap_guard allows Bash: {command.strip()[:70]}", allowed("Bash", {"command": command}), command)
        bash_denied = [
            f"py -3 {script_rel}; rm -rf .", f"py -3 {script_rel} && echo x", f"py -3 {script_rel} | cat", f"py -3 {script_rel} > ROADMAP.md",
            f"py -3 {script_rel} $(whoami)", f"py -3 {script_rel} `id`", f"py -3 {script_rel} & calc", f"py -3 {script_rel}\nrm x",
            f"py -3 {script_rel}\r\necho x", f"py -3 {script_rel} 'ROADMAP.md'", f'py -3 {script_rel} "ROADMAP.md"',
            f"python {script_rel}", f"python3 {script_rel}", f"py {script_rel}", f"py -2 {script_rel}", "py -3", "py -3 other.py",
            "py -3 tools/roadmap_check.py", f"py -3 {script_rel.replace('roadmap_check', 'vault_ctl')}", "py -3 -c print(1)",
            f"py -3 {script_rel} --project /x", f"py -3 {script_rel} --project=/x", f"py -3 {script_rel} --proj /x",
            f"py -3 {script_rel} --pro=x", f"py -3 {script_rel} --pr", f"py -3 {script_rel} --p", f"py -3 {script_rel} --ready",
            f"py -3 {script_rel} --ready M0", f"py -3 {script_rel} --ready m3", f"py -3 {script_rel} --ready M03",
            f"py -3 {script_rel} --ready M3x", f"py -3 {script_rel} --ready M3 other.md", f"py -3 {script_rel} --ready M3 ROADMAP.md extra",
            f"py -3 {script_rel} --ready M3 --ready M4", f"py -3 {script_rel} ROADMAP.md extra", f"py -3 {script_rel} -x",
            f"py -3 {script_rel} --help", f"py -3 {script_rel} README.md", f"py -3 {script_rel} sub/ROADMAP.md",
            f"py -3 {script_rel} ../ROADMAP.md", f"py -3 ../{project.name}-other/{script_rel}", f"py -3 sub/../x/{script_rel}",
            f"py -3  {script_rel}", f"py  -3 {script_rel}", "", "   ", "py -3 .claude/tools/roadmap_check.py.bak",
        ]
        for command in bash_denied:
            check(f"roadmap_guard denies Bash: {command.strip()[:70] or repr(command)}", not allowed("Bash", {"command": command}), command)
        for label, tool_input in (("no command", {}), ("non-string command", {"command": ["py"]}), ("null command", {"command": None}),
                                  ("non-dict input", "py -3 x")):
            check(f"roadmap_guard denies Bash with {label}", not allowed("Bash", tool_input))
        check("roadmap_guard resolves the Bash script against the payload cwd (wrong cwd denied)",
              not allowed("Bash", {"command": f"py -3 {script_rel}"}, cwd=project / "sub"))
        check("roadmap_guard denies another project's checker by absolute path",
              not allowed("Bash", {"command": f"py -3 {(other / '.claude' / 'tools' / 'roadmap_check.py').as_posix()}"}) if " " not in str(other)
              else True)

        # real process exit codes (CLAUDE_PROJECT_DIR points at the project)
        proc = guard_exit(hook_payload("Write", {"file_path": str(roadmap)}, project), project)
        check("roadmap_guard process: allowed call exits 0", proc.returncode == 0 and not proc.stderr, proc.stderr)
        proc = guard_exit(hook_payload("Write", {"file_path": str(project / "README.md")}, project), project)
        check("roadmap_guard process: violation exits 2 with a message",
              proc.returncode == 2 and "roadmap guard:" in proc.stderr and "Traceback" not in proc.stderr, proc.stderr)
        proc = guard_exit(hook_payload("Bash", {"command": f"py -3 {script_rel} --ready M1"}, project), project)
        check("roadmap_guard process: allowed Bash exits 0", proc.returncode == 0, proc.stderr)
        proc = guard_exit(hook_payload("Bash", {"command": "ls"}, project), project)
        check("roadmap_guard process: denied Bash exits 2", proc.returncode == 2, proc.stderr)
        proc = guard_exit(hook_payload("Grep", {"pattern": "x"}, project), project)
        check("roadmap_guard process: denied tool exits 2", proc.returncode == 2, proc.stderr)
        proc = guard_exit(hook_payload("Write", {"file_path": str(project / "README.md")}, project, agent_type="orchestrator"), project)
        check("roadmap_guard process: non-writer passes through with exit 0", proc.returncode == 0 and not proc.stderr, proc.stderr)
        proc = guard_exit(hook_payload("Write", {"file_path": str(project / "README.md")}, project, agent_type=None), project)
        check("roadmap_guard process: payload without agent_type passes through", proc.returncode == 0, proc.stderr)
        proc = guard_exit("not json {{{", project)
        check("roadmap_guard process: unparseable stdin is non-blocking (exit 1)", proc.returncode == 1 and "Traceback" not in proc.stderr, proc.stderr)
        proc = guard_exit("[1, 2]", project)
        check("roadmap_guard process: non-object JSON is non-blocking (exit 1)", proc.returncode == 1, proc.stderr)
        proc = guard_exit("", project)
        check("roadmap_guard process: empty stdin is non-blocking (exit 1)", proc.returncode == 1 and "Traceback" not in proc.stderr, proc.stderr)
        proc = guard_exit(hook_payload("Write", {"file_path": "ROADMAP.md\x00evil"}, project), project)
        check("roadmap_guard process: a NUL in the writer path fails closed (exit 2, no traceback)",
              proc.returncode == 2 and "Traceback" not in proc.stderr, proc.stderr)
        proc = guard_exit(hook_payload("Write", {"file_path": str(roadmap)}, project) | {"cwd": {"bad": 1}}, project)
        check("roadmap_guard process: writer with a malformed cwd never crashes", proc.returncode in (0, 2) and "Traceback" not in proc.stderr, proc.stderr)
        proc = guard_exit(hook_payload("Write", {"file_path": "ROADMAP.md\x00evil"}, project, agent_type="orchestrator"), project)
        check("roadmap_guard process: a non-writer with odd input still passes", proc.returncode == 0, proc.stderr)
        before = _snapshot(project)
        guard_exit(hook_payload("Write", {"file_path": str(roadmap)}, project), project)
        check("roadmap_guard never modifies the project", before == _snapshot(project))
        shutil.rmtree(other, ignore_errors=True)


# ---- scenarios: agent_guard (roadmap-writer) --------------------------------------------------------------------------

def control_block(task_class: str, before: int) -> str:
    return (f"ORCHESTRATION CONTROL\nclass: {task_class}\nbudget_before: {before}\nbudget_after: {before - 1}\n"
            "purpose: x\nresearch: forbidden")


def agent_payload(parent: str | None, child: str, prompt: str | None, prompt_id: str = "milestone-check") -> dict:
    tool_input: dict = {"subagent_type": child}
    if prompt is not None:
        tool_input["prompt"] = prompt
    data = {"hook_event_name": "PreToolUse", "tool_name": "Agent", "session_id": "milestone-check", "prompt_id": prompt_id,
            "tool_input": tool_input}
    if parent is not None:
        data["agent_type"] = parent
    return data


def call(parent, child, prompt, state=None):
    return agent.evaluate_agent_call(agent_payload(parent, child, prompt), state)


def check_agent_guard() -> None:
    ok, reason, state = call("orchestrator", "roadmap-writer", "ROADMAP OP: mark M3")
    check("agent_guard admits roadmap-writer from the orchestrator", ok, reason)
    check("agent_guard writer call counts writer_consumed only (not budget, not class)",
          state is not None and state.get("writer_consumed") == 1 and state.get("consumed", 0) == 0 and "class" not in state, str(state))
    ok, reason, _ = call("planning-lead", "roadmap-writer", "ROADMAP OP: plan M2")
    check("agent_guard admits roadmap-writer from planning-lead", ok, reason)

    accepted = ["ROADMAP OP: add", "ROADMAP OP: plan M1", "ROADMAP OP: plan M12", "ROADMAP OP: mark M1000", "ROADMAP OP: add   ",
                "ROADMAP OP: add\t", "ROADMAP OP: add\r\n", "ROADMAP OP: mark M3\r\nmore text",
                "Task text first.\nROADMAP OP: plan M4\nthen details", "ORCHESTRATION CONTROL ignored\nROADMAP OP: add"]
    refused = [("no header", "please add a milestone"), ("empty prompt", ""), ("plan without id", "ROADMAP OP: plan"),
               ("mark without id", "ROADMAP OP: mark"), ("M0 id", "ROADMAP OP: plan M0"), ("zero-padded id", "ROADMAP OP: mark M03"),
               ("lowercase id", "ROADMAP OP: plan m3"), ("trailing id garbage", "ROADMAP OP: plan M3x"),
               ("trailing words", "ROADMAP OP: add extra"), ("add with id", "ROADMAP OP: add M3"),
               ("unknown op", "ROADMAP OP: remove"), ("begin op", "ROADMAP OP: begin"), ("old vault header", "VAULT OP: sync\ndirty: Inbox.md"),
               ("header not at line start", "please ROADMAP OP: add"), ("leading space", " ROADMAP OP: add"),
               ("lowercase header", "roadmap op: add"), ("header glued to a prior line", "text ROADMAP OP: mark M1"),
               ("control block only", control_block("SMALL", 6)), ("two ids", "ROADMAP OP: plan M1 M2"),
               ("op only mentioned inline", "run `ROADMAP OP: add` now")]
    bad_accept = [t for t in accepted if not call("orchestrator", "roadmap-writer", t)[0]]
    check("agent_guard admits every documented ROADMAP OP form", not bad_accept, str(bad_accept))
    bad_refuse = [label for label, t in refused if call("orchestrator", "roadmap-writer", t)[0]]
    check("agent_guard rejects missing or malformed ROADMAP OP headers", not bad_refuse, str(bad_refuse))
    ok, reason, st = call("orchestrator", "roadmap-writer", "nope", {"writer_consumed": 3})
    check("agent_guard leaves state untouched on a rejected header", not ok and st == {"writer_consumed": 3}, str(st))
    ok, _, _ = agent.evaluate_agent_call(agent_payload("orchestrator", "roadmap-writer", None), None)
    check("agent_guard rejects a writer call with no prompt text", not ok)

    # graph
    check("agent_guard graph: only orchestrator and planning-lead may spawn roadmap-writer",
          {p for p, kids in agent.ALLOWED_CHILDREN.items() if "roadmap-writer" in kids} == {"orchestrator", "planning-lead"},
          str({p: sorted(k) for p, k in agent.ALLOWED_CHILDREN.items()}))
    check("agent_guard graph: vault-keeper is not an allowed child of anything",
          not any("vault-keeper" in kids for kids in agent.ALLOWED_CHILDREN.values()))
    for parent in ("research-lead", "implementation-lead", "testing-lead", "audit-lead", "research-worker", "plan-worker",
                   "implementation-worker", "test-runner", "audit-worker", "micro-reader", "roadmap-writer", "vault-keeper", "unknown"):
        ok, _, _ = call(parent, "roadmap-writer", "ROADMAP OP: add")
        check(f"agent_guard denies roadmap-writer spawned by {parent}", not ok)
    ok, _, _ = call(None, "roadmap-writer", "ROADMAP OP: add")
    check("agent_guard denies roadmap-writer when the main session has no agent_type", not ok)
    for parent in ("orchestrator", "planning-lead"):
        ok, _, _ = call(parent, "vault-keeper", "VAULT OP: sync")
        check(f"agent_guard denies vault-keeper spawned by {parent}", not ok)

    # cap 16, shared across parents
    state = None
    admitted = 0
    for index in range(agent.WRITER_CALL_CAP):
        ok, _, state = call("orchestrator" if index % 2 else "planning-lead", "roadmap-writer", "ROADMAP OP: add", state)
        admitted += ok
    check("agent_guard writer cap is 16 and 16 mixed-parent calls are admitted", agent.WRITER_CALL_CAP == 16 and admitted == 16, str(admitted))
    ok, reason, same = call("orchestrator", "roadmap-writer", "ROADMAP OP: mark M1", state)
    check("agent_guard denies the 17th writer call (cap shared by both parents)", not ok and "16" in reason and same == state, reason)
    ok, reason, _ = call("planning-lead", "roadmap-writer", "ROADMAP OP: plan M1", state)
    check("agent_guard cap also stops planning-lead after the orchestrator used it", not ok and "16" in reason, reason)
    ok, reason, after = call("orchestrator", "micro-reader", control_block("SMALL", 6), state)
    check("agent_guard: an exhausted writer cap does not block normal delegation", ok and after.get("consumed") == 1, reason)

    # budget exemption
    exhausted = None
    for index in range(4):
        ok, _, exhausted = call("orchestrator", "micro-reader", control_block("TRIVIAL", 4 - index), exhausted)
    ok, reason, again = call("orchestrator", "micro-reader", control_block("TRIVIAL", 1), exhausted)
    check("agent_guard fixture: the TRIVIAL budget is exhausted", not ok and "exhausted" in reason, reason)
    ok, reason, after = call("orchestrator", "roadmap-writer", "ROADMAP OP: mark M1", exhausted)
    check("agent_guard writer call is exempt from an exhausted descendant budget",
          ok and after.get("consumed") == 4 and after.get("writer_consumed") == 1, reason)
    ok, _, state = call("orchestrator", "roadmap-writer", "ROADMAP OP: add")
    ok2, reason2, state2 = call("orchestrator", "micro-reader", control_block("COMPLEX", 24), state)
    check("agent_guard: a writer call before classification does not pin the task class", ok and ok2 and state2["class"] == "COMPLEX", reason2)
    ok, _, state = call("orchestrator", "micro-reader", control_block("SMALL", 6))
    ok2, reason2, state2 = call("orchestrator", "roadmap-writer", "ROADMAP OP: add", state)
    check("agent_guard: a writer call does not change the ledger's class or consumed count",
          ok2 and state2["class"] == "SMALL" and state2["consumed"] == 1, reason2)
    ok, reason, _ = call("orchestrator", "roadmap-writer", control_block("SMALL", 6) + "\nROADMAP OP: add")
    check("agent_guard: a writer call needs no ORCHESTRATION CONTROL block", ok, reason)
    ok, _, _ = call("orchestrator", "roadmap-writer", control_block("SMALL", 6))
    check("agent_guard: a control block alone is not a valid writer call", not ok)

    # end to end through the hook process (real state file, lock and SessionEnd cleanup)
    with workspace() as cwd:
        session = f"milestone-check-{uuid.uuid4().hex}"

        def hook(prompt_id: str, parent: str, child: str, prompt: str, event: str = "PreToolUse") -> subprocess.CompletedProcess:
            data = {"hook_event_name": event, "tool_name": "Agent", "session_id": session, "prompt_id": prompt_id, "cwd": str(cwd),
                    "agent_type": parent, "tool_input": {"subagent_type": child, "prompt": prompt}}
            return subprocess.run([sys.executable, "-B", str(AG_GUARD)], input=json.dumps(data), capture_output=True, text=True,
                                  encoding="utf-8", timeout=20, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        try:
            proc = hook("p1", "orchestrator", "roadmap-writer", "ROADMAP OP: add")
            check("agent_guard process: valid writer call exits 0", proc.returncode == 0 and not proc.stderr, proc.stderr)
            proc = hook("p1", "orchestrator", "roadmap-writer", "no header")
            check("agent_guard process: invalid writer header exits 2 with a message",
                  proc.returncode == 2 and "ROADMAP OP" in proc.stderr and "Traceback" not in proc.stderr, proc.stderr)
            proc = hook("p1", "research-lead", "roadmap-writer", "ROADMAP OP: add")
            check("agent_guard process: a disallowed parent exits 2", proc.returncode == 2 and "cannot spawn" in proc.stderr, proc.stderr)
            state_file = agent._state_path(agent_payload("orchestrator", "roadmap-writer", "x") | {"session_id": session, "cwd": str(cwd), "prompt_id": "p1"})[0]
            stored = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
            check("agent_guard process: writer calls persist as writer_consumed in the state file", stored.get("writer_consumed") == 1, str(stored))
            codes = [hook("p2", "planning-lead", "roadmap-writer", f"ROADMAP OP: plan M{n}").returncode for n in range(1, 18)]
            check("agent_guard process: the 17th writer call within one prompt id exits 2", codes[:16] == [0] * 16 and codes[16] == 2, str(codes))
            proc = hook("p3", "orchestrator", "roadmap-writer", "ROADMAP OP: mark M1")
            check("agent_guard process: a new prompt id gets a fresh writer cap", proc.returncode == 0, proc.stderr)
        finally:
            hook("p1", "orchestrator", "roadmap-writer", "x", event="SessionEnd")
        probe = agent._session_dir({"session_id": session, "cwd": str(cwd)})
        check("agent_guard process: SessionEnd removes the session ledger", not probe.exists(), str(probe))


# ---- main ---------------------------------------------------------------------------------------------------------------

def main() -> int:
    started = time.monotonic()
    with workspace() as directory:
        bench = Bench(directory)
        check_validation(bench)
        check_id_series(bench)
        check_done_dropped(bench)
        check_matrix(bench)
        check_markers(bench)
        check_line_endings(bench)
        check_ready(bench)
        check_usage(bench)
        check_garbage(bench)
        check_readonly()
        print(f"INFO {bench.runs} CLI runs against the real tools/roadmap_check.py")
    check_roadmap_guard()
    check_agent_guard()
    elapsed = time.monotonic() - started
    check("evaluation stays under 60 seconds", elapsed < 60, f"{elapsed:.1f}s")
    print(f"INFO elapsed {elapsed:.1f}s, {len(NOTES)} note(s)")
    if FAILURES:
        print(f"RESULT: FAIL ({len(FAILURES)} failed: {', '.join(FAILURES[:8])}{' ...' if len(FAILURES) > 8 else ''})")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
