#!/usr/bin/env python3
"""Read-only validator for a project-root ROADMAP.md (stdlib only; no writes, no git, no locks).

    py -3 <kit>/tools/roadmap_check.py [ROADMAP.md]              # full check; exit 0 ok, 1 problems
    py -3 <kit>/tools/roadmap_check.py --ready Mn [ROADMAP.md]   # startable WPs of milestone Mn

Full check prints at most 20 specific problems (with line numbers where known); on a matrix mismatch it prints
the exact expected matrix block. `--ready` validates the marker structure, the milestone list and the named
milestone, then prints one `READY: Mn.WPk kind depth calls=N scope=<prefixes|->` line per startable WP, or
`NONE-READY` (nothing startable yet) or `ALL-DONE` (milestone done/dropped or every WP done/dropped).
A WP is ready when its milestone's dependencies are done, it is `todo`, all its WP deps are done, and its
write scope is disjoint from every earlier ready WP; an empty scope runs alone.

Exit codes: 0 ok, 1 problems found (never a traceback for bad input), 2 usage or unreadable file.
"""
import argparse
import re
import sys
from pathlib import Path

M_ID = re.compile(r"M[1-9]\d*")
WP_ID = re.compile(r"WP[1-9]\d*")
M_FIX_BASE = 1000
M_STATUSES = ("planned", "in-progress", "blocked", "done", "dropped")
M_TYPES = ("build", "audit", "perf", "fix")
M_TITLE_MAX = 120
WP_KINDS = ("build", "review", "read")
WP_DEPTHS = ("surface", "full")
WP_STATUSES = ("todo", "done", "blocked", "dropped")
WP_TITLE_MAX = 60
WP_CALLS_MAX = 6
LIST_COLUMNS = 6
WP_COLUMNS = 8
DONE = {"done", "dropped"}
PROBLEM_CAP = 20
MARKER = re.compile(r"^<!-- ([A-Za-z]\w*):(start|end) -->$")
SEPARATOR_CELL = re.compile(r":?-+:?")


def split_row(stripped):
    body = stripped[1:]
    if body.endswith("|"):
        body = body[:-1]
    return [cell.strip() for cell in body.split("|")]


def cell_list(cell):
    return [] if cell in {"", "-"} else [part.strip() for part in cell.split(",") if part.strip()]


def clean_scope(entry):
    parts = [seg for seg in entry.replace("\\", "/").strip().split("/") if seg and seg != "."]
    return "/".join(parts) or "."


def is_separator(cells):
    return all(SEPARATOR_CELL.fullmatch(cell) for cell in cells)


def scope_segments(scope):
    return [] if scope == "." else scope.casefold().split("/")


def scopes_overlap(first, second):
    """True when two write scopes may touch the same path. An empty scope is unknown, so it conflicts with all."""
    if not first or not second:
        return True
    for left in first:
        for right in second:
            a, b = scope_segments(left), scope_segments(right)
            if a[:min(len(a), len(b))] == b[:min(len(a), len(b))]:
                return True
    return False


def find_cycles(deps):
    """Groups of ids that depend on each other, directly or transitively (ids absent from `deps` ignored)."""
    reach = {}
    for start in deps:
        seen, stack = set(), [d for d in deps[start] if d in deps]
        while stack:
            node = stack.pop()
            if node not in seen:
                seen.add(node)
                stack.extend(d for d in deps[node] if d in deps and d not in seen)
        reach[start] = seen
    groups, assigned = [], set()
    for node in sorted(n for n in deps if n in reach[n]):
        if node not in assigned:
            group = sorted({node} | {m for m in reach[node] if node in reach[m]})
            assigned.update(group)
            groups.append(group)
    return groups


def m_num(mid):
    return int(mid[1:]) if M_ID.fullmatch(mid) else 10 ** 9


class Roadmap:
    def __init__(self, text):
        self.lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        self.errors, self.spans = [], {}
        self._scan_markers()
        self.rows, self.row_errors = self._list_rows()
        self.milestones = []
        for row in self.rows:
            row = dict(row, has_block=row["id"] in self.spans, wps=[], wp_errors=[])
            if row["has_block"]:
                row["wps"], row["wp_errors"] = self._wp_rows(row["id"])
            self.milestones.append(row)

    def _scan_markers(self):
        opened = {}
        for index, line in enumerate(self.lines):
            match = MARKER.match(line.strip())
            if not match:
                continue
            name, kind = match.groups()
            number = index + 1
            if name not in {"milestones", "matrix"}:
                if not re.fullmatch(r"M\d+", name):
                    continue  # unrelated comment marker
                if not M_ID.fullmatch(name):
                    self.errors.append(f"line {number}: marker `{name}` is not a milestone id (M<n>, n >= 1, no zero padding)")
                    continue
            if kind == "start":
                if name in self.spans or name in opened:
                    self.errors.append(f"line {number}: duplicate `<!-- {name}:start -->`")
                elif opened:
                    self.errors.append(f"line {number}: `<!-- {name}:start -->` inside unclosed `{next(iter(opened))}` region")
                else:
                    opened[name] = index
            elif name in opened:
                self.spans[name] = (opened.pop(name), index)
            elif name in self.spans:
                self.errors.append(f"line {number}: duplicate `<!-- {name}:end -->`")
            else:
                self.errors.append(f"line {number}: `<!-- {name}:end -->` has no matching start")
        self.errors += [f"line {i + 1}: `<!-- {n}:start -->` is never closed" for n, i in opened.items()]

    def _list_rows(self):
        rows, errors = [], []
        if "milestones" not in self.spans:
            return rows, errors
        lo, hi = self.spans["milestones"]
        for index in range(lo + 1, hi):
            stripped = self.lines[index].strip()
            if not stripped.startswith("|"):
                continue
            cells = split_row(stripped)
            if cells[0].lower() == "id" or is_separator(cells):
                continue
            if len(cells) != LIST_COLUMNS:
                errors.append(f"line {index + 1}: milestone row has {len(cells)} cells, expected {LIST_COLUMNS} "
                              "(id | title | mtype | status | depends_on | scope)")
                continue
            rows.append({"id": cells[0], "title": cells[1], "mtype": cells[2], "status": cells[3],
                         "depends_on": cell_list(cells[4]), "scope": cells[5], "line": index + 1})
        return rows, errors

    def _wp_rows(self, mid):
        lo, hi = self.spans[mid][0] + 1, self.spans[mid][1]
        start = next((i for i in range(lo, hi) if self.lines[i].strip() == "### WPs"), None)
        if start is None:
            return [], ["missing `### WPs` section"]
        end = start + 1
        while end < hi and not self.lines[end].startswith(("## ", "### ", "<!-- M")):
            end += 1
        rows, errors = [], []
        for index in range(start + 1, end):
            stripped = self.lines[index].strip()
            if not stripped.startswith("|"):
                continue
            cells = split_row(stripped)
            if cells[0].lower() == "wp" or is_separator(cells):
                continue
            if len(cells) != WP_COLUMNS:
                errors.append(f"line {index + 1}: WP row has {len(cells)} columns, expected {WP_COLUMNS} "
                              "(WP | title | kind | depth | deps | scope | calls | status)")
                continue
            rows.append({"id": cells[0], "title": cells[1], "kind": cells[2], "depth": cells[3],
                         "deps": cell_list(cells[4]), "scope_entries": cell_list(cells[5]),
                         "scope": [clean_scope(e) for e in cell_list(cells[5])],
                         "calls_raw": cells[6], "status": cells[7], "line": index + 1})
        return rows, errors


def row_problems(m, milestones):
    mid, where = m["id"], f"line {m['line']}"
    errors = []
    ids = {x["id"] for x in milestones}
    if not M_ID.fullmatch(mid):
        errors.append(f"{where}: {mid!r} id must match M<n> with n >= 1, no zero padding")
    else:
        if sum(1 for x in milestones if x["id"] == mid) > 1:
            errors.append(f"{where}: {mid} id appears more than once in the milestones table")
        if m["mtype"] in M_TYPES:
            if int(mid[1:]) < M_FIX_BASE and m["mtype"] not in {"build", "audit"}:
                errors.append(f"{where}: {mid} ids below M{M_FIX_BASE} are the build/audit series (got mtype "
                              f"{m['mtype']}); perf/fix use M{M_FIX_BASE} and up")
            elif int(mid[1:]) >= M_FIX_BASE and m["mtype"] not in {"perf", "fix"}:
                errors.append(f"{where}: {mid} ids from M{M_FIX_BASE} up are the perf/fix series (got mtype {m['mtype']})")
    if m["mtype"] not in M_TYPES:
        errors.append(f"{where}: {mid} mtype {m['mtype']!r} must be one of: " + ", ".join(M_TYPES))
    if m["status"] not in M_STATUSES:
        errors.append(f"{where}: {mid} status {m['status']!r} must be one of: " + ", ".join(M_STATUSES))
    if not m["title"] or len(m["title"]) > M_TITLE_MAX:
        errors.append(f"{where}: {mid} title must be 1-{M_TITLE_MAX} characters (got {len(m['title'])})")
    for dep in m["depends_on"]:
        if not M_ID.fullmatch(dep):
            errors.append(f"{where}: {mid} depends_on entry {dep!r} is not a milestone id (M<n>, or '-')")
        elif dep == mid:
            errors.append(f"{where}: {mid} depends_on lists itself")
        elif dep not in ids:
            errors.append(f"{where}: {mid} depends_on unknown milestone {dep}")
    for group in find_cycles({x["id"]: x["depends_on"] for x in milestones}):
        if mid in group:
            errors.append(f"{where}: {mid} milestone dependency cycle: " + " -> ".join(group + group[:1]))
    return errors


def wp_problems(m):
    mid, rows = m["id"], m["wps"]
    errors = [f"{mid}: {e}" for e in m["wp_errors"]]
    if not rows:
        return errors if errors else [f"{mid}: the `### WPs` table has no rows"]
    seen, valid_ids = set(), set()
    for row in rows:
        wid, tag, where = row["id"], f"{mid}.{row['id']}", f"line {row['line']}"
        if not WP_ID.fullmatch(wid):
            errors.append(f"{where}: {mid} WP id {wid!r} must match WP<n> with n >= 1, no zero padding")
        elif wid in seen:
            errors.append(f"{where}: {mid} duplicate WP id {wid}")
        else:
            valid_ids.add(wid)
        seen.add(wid)
        if not row["title"] or len(row["title"]) > WP_TITLE_MAX:
            errors.append(f"{where}: {tag} title must be 1-{WP_TITLE_MAX} characters (got {len(row['title'])})")
        if row["kind"] not in WP_KINDS:
            errors.append(f"{where}: {tag} kind {row['kind']!r} must be one of: " + ", ".join(WP_KINDS))
        if row["depth"] not in WP_DEPTHS:
            errors.append(f"{where}: {tag} depth {row['depth']!r} must be one of: " + ", ".join(WP_DEPTHS))
        if row["kind"] == "build" and row["depth"] != "surface":
            errors.append(f"{where}: {tag} a build WP must have depth surface (got {row['depth']})")
        if row["status"] not in WP_STATUSES:
            errors.append(f"{where}: {tag} status {row['status']!r} must be one of: " + ", ".join(WP_STATUSES))
        if not re.fullmatch(r"[1-9]\d*", row["calls_raw"]) or int(row["calls_raw"]) > WP_CALLS_MAX:
            errors.append(f"{where}: {tag} calls {row['calls_raw']!r} must be an integer from 1 to {WP_CALLS_MAX}")
        for dep in row["deps"]:
            if not WP_ID.fullmatch(dep):
                errors.append(f"{where}: {tag} deps entry {dep!r} must be a WP id (WP<n>), or '-'")
        for entry, scope in zip(row["scope_entries"], row["scope"]):
            if (".." in scope.split("/") or re.match(r"^[A-Za-z]:", entry) or entry.startswith(("/", "\\"))
                    or not re.fullmatch(r"[\w.@+\-/]+", scope)):
                errors.append(f"{where}: {tag} scope entry {entry!r} must be a relative path prefix of plain characters, or '-'")
    structural = False
    for row in rows:
        for dep in row["deps"]:
            if not WP_ID.fullmatch(dep):
                structural = True
            elif dep == row["id"]:
                errors.append(f"line {row['line']}: {mid}.{row['id']} depends on itself")
                structural = True
            elif dep not in valid_ids:
                errors.append(f"line {row['line']}: {mid}.{row['id']} depends on unknown WP {dep}")
                structural = True
    graph = {r["id"]: [d for d in r["deps"] if d in valid_ids and d != r["id"]] for r in rows if r["id"] in valid_ids}
    for group in find_cycles(graph):
        errors.append(f"{mid}: WP dependency cycle: " + " -> ".join(group + group[:1]))
        structural = True
    if structural or len(valid_ids) != len(rows) or m["wp_errors"]:
        return errors
    final = None
    if m["mtype"] == "audit":
        if not any(r["kind"] == "review" and r["depth"] == "full" for r in rows):
            errors.append(f"{mid}: an audit milestone needs at least one review WP with depth full")
    elif m["mtype"] in {"build", "perf", "fix"}:
        depended_on = {d for r in rows for d in r["deps"]}
        sinks = [r for r in rows if r["id"] not in depended_on]
        if len(sinks) != 1:
            errors.append(f"{mid}: expected exactly one final WP that nothing depends on, found {len(sinks)} "
                          f"({', '.join(r['id'] for r in sinks)}); end the graph in one review/full WP "
                          "that depends on every other WP")
        else:
            final = sinks[0]
            if final["kind"] != "review" or final["depth"] != "full":
                errors.append(f"line {final['line']}: {mid}.{final['id']} the final WP must be review/full "
                              f"(got {final['kind']}/{final['depth']})")
            by_id = {r["id"]: r for r in rows}
            ancestors, stack = set(), list(final["deps"])
            while stack:
                node = stack.pop()
                if node not in ancestors:
                    ancestors.add(node)
                    stack.extend(by_id[node]["deps"])
            missing = [r["id"] for r in rows if r["id"] != final["id"] and r["id"] not in ancestors]
            if missing:
                errors.append(f"{mid}.{final['id']}: the final review must depend (directly or transitively) on "
                              "every other WP; missing: " + ", ".join(missing))
    if m["status"] in DONE:
        open_wps = [r["id"] for r in rows if r["status"] not in DONE]
        if open_wps:
            errors.append(f"{mid}: milestone is {m['status']} but WPs are still open: " + ", ".join(open_wps))
        elif m["status"] == "done":
            finals = [final] if final else [r for r in rows if r["kind"] == "review" and r["depth"] == "full"]
            if finals and not any(r["status"] == "done" for r in finals):
                errors.append(f"{mid}: milestone is done but its final review/full WP is not done")
    return errors


def expected_matrix(milestones):
    ordered = sorted(milestones, key=lambda m: m_num(m["id"]))
    lines = ["<!-- matrix:start -->", "## Dependency matrix"]
    if not ordered:
        lines.append("_No milestones yet._")
    else:
        ids = [m["id"] for m in ordered]
        lines += ["| | " + " | ".join(ids) + " |", "|---|" + "---|" * len(ids)]
        for m in ordered:
            lines.append(f"| {m['id']} | " + " | ".join("x" if o in m["depends_on"] else "." for o in ids) + " |")
    return lines + ["<!-- matrix:end -->"]


def matrix_problems(road):
    block = expected_matrix(road.milestones)
    expected = [split_row(line) for line in block if line.startswith("|") and not line.startswith("|---")]
    if "matrix" not in road.spans:
        found, where = None, "missing `<!-- matrix:start -->` ... `<!-- matrix:end -->` region"
    else:
        lo, hi = road.spans["matrix"]
        found = [split_row(road.lines[i].strip()) for i in range(lo + 1, hi)
                 if road.lines[i].strip().startswith("|") and not is_separator(split_row(road.lines[i].strip()))]
        where = f"line {lo + 1}: dependency matrix does not match the milestones list"
    if found == expected:
        return []
    return [where + "; expected block:\n" + "\n".join(block)]


def list_problems(road):
    problems = list(road.errors)
    if "milestones" not in road.spans and not road.errors:
        problems.append("no `<!-- milestones:start -->` ... `<!-- milestones:end -->` region")
    problems += road.row_errors
    for m in road.milestones:
        problems += row_problems(m, road.milestones)
    ids = {m["id"] for m in road.milestones}
    problems += [f"line {road.spans[n][0] + 1}: block `<!-- {n}:start -->` has no row in the milestones table"
                 for n in sorted(road.spans, key=m_num) if n not in {"milestones", "matrix"} and n not in ids]
    return list(dict.fromkeys(problems))


def full_problems(road):
    problems = list_problems(road)
    for m in road.milestones:
        if m["has_block"]:
            problems += wp_problems(m)
        elif m["status"] not in {"planned", "dropped"} and M_ID.fullmatch(m["id"]):
            problems.append(f"line {m['line']}: {m['id']} is {m['status']} but has no `<!-- {m['id']}:start -->` block")
    if not road.errors and not road.row_errors and "milestones" in road.spans and not any(
            row_problems(m, road.milestones) for m in road.milestones):
        problems += matrix_problems(road)
    return list(dict.fromkeys(problems))


def report(problems):
    for problem in problems[:PROBLEM_CAP]:
        print(f"PROBLEM: {problem}")
    if len(problems) > PROBLEM_CAP:
        print(f"... +{len(problems) - PROBLEM_CAP} more problem(s)")
    return 1


def ready_lines(road, mid):
    """Return (output lines, exit code) for `--ready mid`."""
    if not M_ID.fullmatch(mid):
        return [f"{mid!r} is not a milestone id (expected M<n>, e.g. M3)"], 1
    found = [m for m in road.milestones if m["id"] == mid]
    if len(found) != 1:
        return [f"milestone {mid} " + ("not found" if not found else "appears more than once")], 1
    m = found[0]
    problems = list_problems(road)
    if not m["has_block"]:
        problems.append(f"{mid} has no `<!-- {mid}:start -->` block (plan it first)")
    else:
        problems += wp_problems(m)
    if problems:
        return [f"PROBLEM: {p}" for p in list(dict.fromkeys(problems))[:PROBLEM_CAP]], 1
    if m["status"] in DONE:
        return ["ALL-DONE"], 0
    status_of = {x["id"]: x["status"] for x in road.milestones}
    rows = sorted(m["wps"], key=lambda r: int(r["id"][2:]))
    if all(r["status"] in DONE for r in rows):
        return ["ALL-DONE"], 0
    if any(status_of.get(d) != "done" for d in m["depends_on"]):
        return ["NONE-READY"], 0
    wp_status = {r["id"]: r["status"] for r in rows}
    claimed, out = [], []
    for row in rows:
        if row["status"] != "todo" or any(wp_status[d] != "done" for d in row["deps"]):
            continue
        if any(scopes_overlap(row["scope"], other["scope"]) for other in claimed):
            continue
        claimed.append(row)
        out.append(f"READY: {mid}.{row['id']} {row['kind']} {row['depth']} calls={row['calls_raw']} "
                   f"scope={','.join(row['scope']) or '-'}")
    return out or ["NONE-READY"], 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Validate ROADMAP.md (read-only).")
    parser.add_argument("path", nargs="?", default="ROADMAP.md")
    parser.add_argument("--ready", metavar="Mn", help="list startable WPs of milestone Mn")
    args = parser.parse_args(argv)
    path = Path(args.path)
    try:
        text = path.read_bytes().decode("utf-8-sig", errors="replace")
    except OSError as exc:
        print(f"cannot read {path}: {exc.strerror or exc}", file=sys.stderr)
        return 2
    road = Roadmap(text)
    if args.ready:
        lines, code = ready_lines(road, args.ready)
        print("\n".join(lines))
        return code
    problems = full_problems(road)
    if problems:
        return report(problems)
    print(f"OK: {len(road.milestones)} milestone(s)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # bad input must never surface as a traceback
        print(f"PROBLEM: internal error while checking ({type(exc).__name__}: {exc})", file=sys.stderr)
        sys.exit(1)
