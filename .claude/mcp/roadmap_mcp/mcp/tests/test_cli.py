"""Tests for the command-line interface: import, export-json, import-json, export-md (M5 WP5), and CLI round-trips (M5 WP7).

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

Commands run in-process through cli.main, with stdout captured as bytes so the LF-only canonical output is checked
exactly. Every invocation passes --db pointing into a temporary directory, so no test touches the real store. The
--db option is placed after the command name because that is the position the module documents for every command.
Repository comparisons read counts from the parser, never hard-coded, because ROADMAP.md changes over time. Temporary
databases are created under the path in the ROADMAP_TEST_SCRATCH environment variable when it is set, otherwise under
the system temp directory.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

_ROADMAP_DIR = Path(__file__).resolve().parent.parent
if str(_ROADMAP_DIR) not in sys.path:
    sys.path.insert(0, str(_ROADMAP_DIR))

import cli  # noqa: E402
import exporter  # noqa: E402
import importer  # noqa: E402
import interchange  # noqa: E402
import store  # noqa: E402

from roadmap_support import repo_roadmap_md  # noqa: E402

SCRATCH_ENV = "ROADMAP_TEST_SCRATCH"
EMPTY_DOCUMENT = '{\n  "format": "roadmap-mcp-interchange",\n  "format_version": 1,\n  "milestones": []\n}\n'
EXIT_OK, EXIT_INPUT, EXIT_USAGE, EXIT_STORE, EXIT_IO = 0, 1, 2, 3, 4


def _scratch_root() -> str | None:
    root = os.environ.get(SCRATCH_ENV)
    if root:
        Path(root).mkdir(parents=True, exist_ok=True)
        return root
    return None


def run_cli(*argv: str, stdin: str | None = None) -> tuple[int, bytes, str]:
    """Run cli.main in-process and return (exit code, raw stdout bytes, stderr text)."""
    out_bytes = io.BytesIO()
    out = io.TextIOWrapper(out_bytes, encoding="utf-8", newline="\n", write_through=True)
    err = io.StringIO()
    with contextlib.ExitStack() as stack:
        stack.enter_context(contextlib.redirect_stdout(out))
        stack.enter_context(contextlib.redirect_stderr(err))
        if stdin is not None:
            stack.enter_context(mock.patch.object(sys, "stdin", io.StringIO(stdin)))
        code = cli.main(list(argv))
    out.flush()
    return code, out_bytes.getvalue(), err.getvalue()


def interchange_doc_with_dependency(depends_on: list[str]) -> str:
    """A one-milestone canonical-shaped document whose milestone depends on the given IDs."""
    wp: dict[str, Any] = {
        "id": "M1.WP1", "seq": 1, "title": "First", "kind": "build", "depth": "surface", "scope": "", "calls": None,
        "status": "todo", "depends_on": [], "caveats": [],
    }
    ms: dict[str, Any] = {
        "id": "M1", "seq": 1, "id_series": "milestone_short", "title": "One", "mtype": "build", "status": "planned",
        "description": "", "next_wp_seq": 2, "depends_on": depends_on, "caveats": [], "wps": [wp],
    }
    return json.dumps({"format": "roadmap-mcp-interchange", "format_version": 1, "milestones": [ms]}, indent=2)


class CliCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="roadmap_cli_", dir=_scratch_root()))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "store.db"

    def open_db(self, path: Path | None = None) -> Any:
        """Open an existing test store for reading, migrating it first as the CLI does."""
        conn = store.connect(path or self.db)
        self.addCleanup(conn.close)
        store.migrate(conn)
        return conn

    def milestone_count(self, path: Path | None = None) -> int:
        return len(store.list_milestones(self.open_db(path)))

    def write(self, name: str, text: str) -> Path:
        path = self.tmp / name
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def import_repo(self, db: Path | None = None) -> None:
        code, _, err = run_cli("import", str(repo_roadmap_md()), "--db", str(db or self.db))
        self.assertEqual(code, EXIT_OK, err)


class ImportCommandTests(CliCase):
    def test_import_default_path_loads_repo_roadmap(self) -> None:
        repo_roadmap_md()  # raises SkipTest when no live ROADMAP.md exists
        code, out, err = run_cli("import", "--db", str(self.db))
        self.assertEqual(code, EXIT_OK, err)
        expected = len(importer.read_legacy_roadmap(repo_roadmap_md()).milestones)
        self.assertEqual(self.milestone_count(), expected)
        self.assertIn(b"imported", out)

    def test_import_reports_counts_and_revision(self) -> None:
        code, out, _ = run_cli("import", str(repo_roadmap_md()), "--db", str(self.db))
        rm = importer.read_legacy_roadmap(repo_roadmap_md())
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(
            out.decode("utf-8").strip(),
            f"imported {len(rm.milestones)} milestones and {len(rm.wps)} WPs from {repo_roadmap_md()} at revision 1",
        )

    def test_malformed_legacy_file_exits_1_and_writes_nothing(self) -> None:
        bad = self.write("bad.md", "# Roadmap\n")
        code, _, err = run_cli("import", str(bad), "--db", str(self.db))
        self.assertEqual(code, EXIT_INPUT)
        self.assertIn("legacy ROADMAP.md is malformed", err)
        self.assertEqual(self.milestone_count(), 0)

    def test_non_utf8_legacy_file_exits_1(self) -> None:
        bad = self.tmp / "latin1.md"
        bad.write_bytes("# Roadmap\n\xff\xfe".encode("latin-1"))
        code, _, err = run_cli("import", str(bad), "--db", str(self.db))
        self.assertEqual(code, EXIT_INPUT)
        self.assertIn("not valid UTF-8", err)

    def test_missing_legacy_file_exits_4(self) -> None:
        code, _, err = run_cli("import", str(self.tmp / "absent.md"), "--db", str(self.db))
        self.assertEqual(code, EXIT_IO)
        self.assertIn("cannot access", err)

    def test_second_import_into_populated_store_exits_3(self) -> None:
        self.import_repo()
        before = self.milestone_count()
        code, _, err = run_cli("import", str(repo_roadmap_md()), "--db", str(self.db))
        self.assertEqual(code, EXIT_STORE)
        self.assertIn("storage_error", err)
        self.assertEqual(self.milestone_count(), before)


class ExportJsonCommandTests(CliCase):
    def test_export_json_to_file_matches_library_bytes(self) -> None:
        self.import_repo()
        out_file = self.tmp / "roadmap.json"
        code, stdout, err = run_cli("export-json", "-o", str(out_file), "--db", str(self.db))
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual(stdout, b"")
        data = out_file.read_bytes()
        self.assertNotIn(b"\r", data)
        self.assertEqual(data.decode("utf-8"), interchange.export_json(self.open_db()))

    def test_export_json_to_stdout_matches_library(self) -> None:
        self.import_repo()
        code, stdout, err = run_cli("export-json", "--db", str(self.db))
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual(stdout.decode("utf-8"), interchange.export_json(self.open_db()))

    def test_export_json_of_empty_store_is_empty_document(self) -> None:
        code, stdout, _ = run_cli("export-json", "--db", str(self.db))
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(stdout.decode("utf-8"), EMPTY_DOCUMENT)

    def test_unwritable_output_exits_4(self) -> None:
        code, _, err = run_cli("export-json", "-o", str(self.tmp), "--db", str(self.db))
        self.assertEqual(code, EXIT_IO)
        self.assertIn("cannot access", err)


class ImportJsonCommandTests(CliCase):
    def test_import_json_from_file_loads_store(self) -> None:
        self.import_repo()
        doc = self.write("roadmap.json", interchange.export_json(self.open_db()))
        target = self.tmp / "target.db"
        code, _, err = run_cli("import-json", str(doc), "--db", str(target))
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual(self.milestone_count(target), self.milestone_count())

    def test_import_json_from_stdin(self) -> None:
        self.import_repo()
        text = interchange.export_json(self.open_db())
        target = self.tmp / "stdin.db"
        code, stdout, err = run_cli("import-json", "-", "--db", str(target), stdin=text)
        self.assertEqual(code, EXIT_OK, err)
        self.assertIn(b"imported JSON document", stdout)
        self.assertEqual(interchange.export_json(self.open_db(target)), text)

    def test_empty_document_imports_cleanly(self) -> None:
        doc = self.write("empty.json", EMPTY_DOCUMENT)
        code, _, err = run_cli("import-json", str(doc), "--db", str(self.db))
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual(self.milestone_count(), 0)

    def test_invalid_document_exits_1_and_writes_nothing(self) -> None:
        bad = self.write("bad.json", "{")
        code, _, err = run_cli("import-json", str(bad), "--db", str(self.db))
        self.assertEqual(code, EXIT_INPUT)
        self.assertIn("invalid JSON document", err)
        self.assertEqual(self.milestone_count(), 0)

    def test_import_into_populated_store_exits_1(self) -> None:
        self.import_repo()
        before = self.milestone_count()
        doc = self.write("empty.json", EMPTY_DOCUMENT)
        code, _, err = run_cli("import-json", str(doc), "--db", str(self.db))
        self.assertEqual(code, EXIT_INPUT)
        self.assertIn("already has milestones", err)
        self.assertEqual(self.milestone_count(), before)

    def test_engine_rejection_exits_3_and_writes_nothing(self) -> None:
        doc = self.write("dangling.json", interchange_doc_with_dependency(["M9"]))
        code, _, err = run_cli("import-json", str(doc), "--db", str(self.db))
        self.assertEqual(code, EXIT_STORE)
        self.assertIn("unknown_id", err)
        self.assertEqual(self.milestone_count(), 0)

    def test_missing_document_exits_4(self) -> None:
        code, _, err = run_cli("import-json", str(self.tmp / "absent.json"), "--db", str(self.db))
        self.assertEqual(code, EXIT_IO)
        self.assertIn("cannot access", err)


class ExportMarkdownCommandTests(CliCase):
    def test_export_md_to_file_matches_library(self) -> None:
        self.import_repo()
        out_file = self.tmp / "ROADMAP.md"
        code, _, err = run_cli("export-md", "-o", str(out_file), "--db", str(self.db))
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual(out_file.read_text(encoding="utf-8"), exporter.export_markdown(self.open_db()))

    def test_export_md_to_stdout_matches_library(self) -> None:
        self.import_repo()
        code, stdout, err = run_cli("export-md", "--db", str(self.db))
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual(stdout.decode("utf-8"), exporter.export_markdown(self.open_db()))

    def test_export_md_of_empty_store_has_no_milestone_rows(self) -> None:
        code, stdout, _ = run_cli("export-md", "--db", str(self.db))
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(stdout.decode("utf-8"), exporter.export_markdown(self.open_db()))
        self.assertNotIn("<!-- M1:start -->", stdout.decode("utf-8"))

    def test_unwritable_output_exits_4(self) -> None:
        code, _, err = run_cli("export-md", "-o", str(self.tmp), "--db", str(self.db))
        self.assertEqual(code, EXIT_IO)
        self.assertIn("cannot access", err)


class CliRoundTripTests(CliCase):
    def test_json_round_trip_through_cli_is_byte_identical(self) -> None:
        source = self.tmp / "source.db"
        target = self.tmp / "target.db"
        self.import_repo(source)
        first = self.tmp / "first.json"
        second = self.tmp / "second.json"
        self.assertEqual(run_cli("export-json", "-o", str(first), "--db", str(source))[0], EXIT_OK)
        self.assertEqual(run_cli("import-json", str(first), "--db", str(target))[0], EXIT_OK)
        self.assertEqual(run_cli("export-json", "-o", str(second), "--db", str(target))[0], EXIT_OK)
        self.assertEqual(first.read_bytes(), second.read_bytes())

    def test_markdown_round_trip_through_cli_preserves_json_export(self) -> None:
        source = self.tmp / "source.db"
        target = self.tmp / "target.db"
        self.import_repo(source)
        md = self.tmp / "ROADMAP.md"
        self.assertEqual(run_cli("export-md", "-o", str(md), "--db", str(source))[0], EXIT_OK)
        code, _, err = run_cli("import", str(md), "--db", str(target))
        self.assertEqual(code, EXIT_OK, err)
        source_json = interchange.export_json(self.open_db(source))
        self.assertEqual(interchange.export_json(self.open_db(target)), source_json)


class UsageTests(CliCase):
    def run_usage(self, *argv: str) -> int:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            cli.main(list(argv))
        return int(ctx.exception.code)

    def test_missing_command_is_usage_error(self) -> None:
        self.assertEqual(self.run_usage(), EXIT_USAGE)

    def test_unknown_command_is_usage_error(self) -> None:
        self.assertEqual(self.run_usage("bogus"), EXIT_USAGE)

    def test_import_json_requires_a_file_argument(self) -> None:
        self.assertEqual(self.run_usage("import-json"), EXIT_USAGE)

    def test_db_option_before_command_is_honoured(self) -> None:
        # The module documents "cli.py [--db PATH] COMMAND". Parsing only: nothing touches a store.
        args = cli._build_parser().parse_args(["--db", "given.db", "export-json"])
        self.assertEqual(args.db, Path("given.db"))


if __name__ == "__main__":
    unittest.main()
