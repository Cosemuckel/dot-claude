"""Tests for path resolution from the environment: ROADMAP_MD_PATH (legacy ROADMAP.md lookup) and ROADMAP_MCP_DB (store).

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

Every file is created under a temporary directory in the system temp location, never in the repository. Environment
changes are made through mock.patch.dict, so they are restored after each test. The store check runs in a subprocess
because store.STORE_PATH is read once, when store.py is imported.
"""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_MCP_DIR = Path(__file__).resolve().parent.parent
if str(_MCP_DIR) not in sys.path:
    sys.path.insert(0, str(_MCP_DIR))

import cli  # noqa: E402

from roadmap_paths import ROADMAP_MD_ENV, RoadmapNotFoundError, find_roadmap_md  # noqa: E402

EXIT_IO = 4
DB_ENV = "ROADMAP_MCP_DB"


def run_cli(*argv: str) -> tuple[int, str]:
    """Run cli.main in-process and return (exit code, stderr text)."""
    err = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
        code = cli.main(list(argv))
    return code, err.getvalue()


class RoadmapMdPathTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="roadmap_paths_")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(ROADMAP_MD_ENV, None)

    def write_roadmap(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "ROADMAP.md"
        path.write_text("# Roadmap\n", encoding="utf-8")
        return path

    def test_override_naming_missing_file_raises(self) -> None:
        missing = self.root / "absent" / "ROADMAP.md"
        os.environ[ROADMAP_MD_ENV] = str(missing)
        with self.assertRaises(RoadmapNotFoundError) as ctx:
            find_roadmap_md(self.root)
        self.assertIn(ROADMAP_MD_ENV, str(ctx.exception))

    def test_override_naming_missing_file_exits_4_via_cli(self) -> None:
        os.environ[ROADMAP_MD_ENV] = str(self.root / "absent" / "ROADMAP.md")
        db = self.root / "store.db"
        code, err = run_cli("import", "--db", str(db))
        self.assertEqual(code, EXIT_IO)
        self.assertIn(ROADMAP_MD_ENV, err)
        self.assertFalse(db.exists(), "a failed import must not open or create the store")

    def test_override_is_honoured_regardless_of_start(self) -> None:
        override = self.write_roadmap(self.root / "elsewhere")
        self.write_roadmap(self.root / "tree")
        os.environ[ROADMAP_MD_ENV] = str(override)
        self.assertEqual(find_roadmap_md(self.root / "tree" / "deep"), override.resolve())

    def test_override_wins_over_nearest_roadmap(self) -> None:
        self.write_roadmap(self.root / "tree")
        override = self.write_roadmap(self.root / "elsewhere")
        os.environ[ROADMAP_MD_ENV] = str(override)
        self.assertEqual(find_roadmap_md(self.root / "tree"), override.resolve())

    def test_empty_override_is_ignored(self) -> None:
        nearest = self.write_roadmap(self.root / "tree")
        os.environ[ROADMAP_MD_ENV] = ""
        self.assertEqual(find_roadmap_md(self.root / "tree"), nearest.resolve())

    def test_nearest_roadmap_is_found_in_a_parent(self) -> None:
        nearest = self.write_roadmap(self.root)
        self.assertEqual(find_roadmap_md(self.root / "a" / "b"), nearest.resolve())

    def test_layout_without_roadmap_md_fails_loudly(self) -> None:
        start = self.root / "a" / "b" / "c"
        start.mkdir(parents=True)
        with self.assertRaises(RoadmapNotFoundError) as ctx:
            find_roadmap_md(start)
        self.assertIn("ROADMAP.md not found", str(ctx.exception))
        self.assertIn(ROADMAP_MD_ENV, str(ctx.exception))


class McpDbPathTests(unittest.TestCase):
    def test_store_path_honours_override_in_a_fresh_process(self) -> None:
        with tempfile.TemporaryDirectory(prefix="roadmap_db_") as tmp:
            root = Path(tmp)
            target = root / "custom" / "store.db"
            env = dict(os.environ)
            env[DB_ENV] = str(target)
            env["PYTHONPATH"] = str(_MCP_DIR)
            proc = subprocess.run(
                [sys.executable, "-c", "import store; print(store.STORE_PATH)"],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), str(target))


if __name__ == "__main__":
    unittest.main()
