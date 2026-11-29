"""End-to-end stdio test for the roadmap MCP server (M4 WP7).

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

Launches a real child process with `python -I -B`, speaks newline-delimited JSON-RPC over its stdin and stdout, and
runs initialize -> notifications/initialized -> tools/list -> tools/call. server.py has no store-location switch,
so the child is started through a small bootstrap that sets store.STORE_PATH to a temporary file and then runs
server.py itself as __main__ with runpy. server.py is not modified. The real roadmap.db is checked before and after
the run and must not change.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import server  # noqa: E402
import store  # noqa: E402

SCRATCH_ENV = "ROADMAP_TEST_SCRATCH"
SERVER_FILE = _ROOT / "server.py"
REAL_DB = store.STORE_PATH
EXPECTED_TOOLS = {"roadmap_poll", "roadmap_status", "roadmap_add", "roadmap_plan", "roadmap_caveat", "roadmap_query"}

# Runs in the child before server.py. -I already removed the script directory from sys.path, so the root is added
# explicitly; the patched store module is then the one server.py imports.
BOOTSTRAP = (
    "import pathlib, runpy, sys\n"
    "root, db = sys.argv[1], sys.argv[2]\n"
    "sys.path.insert(0, root)\n"
    "import store\n"
    "store.STORE_PATH = pathlib.Path(db)\n"
    "runpy.run_path(root + '/server.py', run_name='__main__')\n"
)


def _snapshot(path: Path) -> tuple[bool, int | None, int | None]:
    if not path.exists():
        return (False, None, None)
    stat = path.stat()
    return (True, stat.st_mtime_ns, stat.st_size)


class StdioEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = os.environ.get(SCRATCH_ENV) or None
        if scratch is not None:
            os.makedirs(scratch, exist_ok=True)
        self.tmp_dir = tempfile.mkdtemp(prefix="roadmap-stdio-test-", dir=scratch)
        self.addCleanup(shutil.rmtree, self.tmp_dir, ignore_errors=True)
        self.db_path = Path(self.tmp_dir) / "roadmap.db"

    def run_session(self, messages: list[bytes]) -> subprocess.CompletedProcess[bytes]:
        command = [sys.executable, "-I", "-B", "-c", BOOTSTRAP, str(_ROOT), str(self.db_path)]
        stdin = b"\n".join(messages) + b"\n"
        return subprocess.run(command, input=stdin, capture_output=True, timeout=60, check=False)

    def test_initialize_tools_list_and_tool_call_over_stdio(self) -> None:
        real_before = _snapshot(REAL_DB)
        requested = server.PROTOCOL_VERSIONS[0]
        messages = [
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": requested,
                        "capabilities": {},
                        "clientInfo": {"name": "stdio-test", "version": "0"},
                    },
                }
            ),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "roadmap_add",
                        "arguments": {"entity": "milestone", "title": "Foundations", "mtype": "build"},
                    },
                }
            ),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "roadmap_poll", "arguments": {"level": "L0"}},
                }
            ),
            "{not json",
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "no/such/method"}),
        ]
        completed = self.run_session([m.encode("ascii") for m in messages])

        self.assertEqual(completed.returncode, 0, msg=completed.stderr.decode("utf-8", "replace"))
        self.assertEqual(completed.stderr, b"", msg="server wrote to stderr")
        lines = [line for line in completed.stdout.split(b"\n") if line]
        self.assertEqual(len(lines), 6, msg="notification must not produce a response")
        responses: list[dict[str, Any]] = [json.loads(line.decode("ascii")) for line in lines]
        for response in responses:
            self.assertEqual(response["jsonrpc"], "2.0")

        init = responses[0]
        self.assertEqual(init["id"], 1)
        self.assertEqual(init["result"]["protocolVersion"], requested)
        self.assertEqual(init["result"]["serverInfo"]["name"], "roadmap")
        self.assertIn("tools", init["result"]["capabilities"])

        listed = responses[1]
        self.assertEqual(listed["id"], 2)
        names = {tool["name"] for tool in listed["result"]["tools"]}
        self.assertTrue(EXPECTED_TOOLS.issubset(names), msg=f"missing tools: {EXPECTED_TOOLS - names}")

        added = responses[2]
        self.assertEqual(added["id"], 3)
        self.assertIs(added["result"]["isError"], False)
        added_payload = json.loads(added["result"]["content"][0]["text"])
        self.assertIs(added_payload["ok"], True)
        self.assertEqual(added_payload["row"]["id"], "M1")

        polled = responses[3]
        self.assertEqual(polled["id"], 4)
        self.assertIs(polled["result"]["isError"], False)
        polled_payload = json.loads(polled["result"]["content"][0]["text"])
        # One milestone insert bumps the revision once (see test_store_crud), so a fresh database polls at 1.
        self.assertEqual(polled_payload["revision"], 1)
        self.assertEqual([m["id"] for m in polled_payload["milestones"]], ["M1"])

        parse_error = responses[4]
        self.assertIsNone(parse_error["id"])
        self.assertEqual(parse_error["error"]["code"], -32700)

        unknown = responses[5]
        self.assertEqual(unknown["id"], 5)
        self.assertEqual(unknown["error"]["code"], -32601)

        # The write went to the temporary database, and the real roadmap.db was not touched.
        self.assertTrue(self.db_path.exists())
        self.assertEqual(_snapshot(REAL_DB), real_before)


if __name__ == "__main__":
    unittest.main()
