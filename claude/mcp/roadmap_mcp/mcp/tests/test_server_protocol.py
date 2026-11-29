"""Protocol-layer tests for the roadmap MCP server: framing, initialize, notifications, ping, tools/list, and error mapping (M4 WP5).

Standard library only. Run from the repository root:

    py -3 -m unittest discover -s mcp/tests -v

The tests drive server.serve() with in-memory streams and never touch stdin or stdout. Error codes are written out
literally from the JSON-RPC 2.0 specification and docs/roadmap-mcp-errors-caveats.md section 3, not read from
server.py, so a wrong constant in the server fails here. Tool argument schemas are deliberately not checked; they
are published by the handler work packages. Handlers are replaced per test with mock.patch.dict on server.HANDLERS,
so the tests do not depend on which handlers are registered.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import server  # noqa: E402
from store import StoreError  # noqa: E402

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602

NEWEST_PROTOCOL_VERSION = "2025-06-18"
TOOL_NAMES = {
    "roadmap_poll",
    "roadmap_add",
    "roadmap_plan",
    "roadmap_status",
    "roadmap_caveat",
    "roadmap_query",
}
READ_ONLY_TOOLS = {"roadmap_poll", "roadmap_query"}


def _frame(message: Any) -> bytes:
    # ensure_ascii=False exercises the UTF-8 decoding path of the server.
    return json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"


def _serve(data: bytes) -> bytes:
    writer = io.BytesIO()
    server.serve(io.BytesIO(data), writer)
    return writer.getvalue()


def _responses(data: bytes) -> list[dict[str, Any]]:
    return [json.loads(line) for line in _serve(data).split(b"\n") if line]


def _single(message: Any) -> dict[str, Any]:
    responses = _responses(_frame(message))
    if len(responses) != 1:
        raise AssertionError(f"expected exactly one response, got {len(responses)}: {responses!r}")
    return responses[0]


def _request(method: str, params: Any = None, request_id: Any = 1) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def _tool_result(params: Any, request_id: Any = 1) -> dict[str, Any]:
    response = _single(_request("tools/call", params, request_id))
    if "result" not in response:
        raise AssertionError(f"tools/call returned no result: {response!r}")
    return response["result"]


def _envelope(result: dict[str, Any]) -> dict[str, Any]:
    # Tool errors ride inside a text content item whose text is the JSON envelope.
    content = result["content"]
    if len(content) != 1 or content[0]["type"] != "text":
        raise AssertionError(f"expected one text content item: {content!r}")
    return json.loads(content[0]["text"])


class FramingTests(unittest.TestCase):
    def test_each_message_gets_one_newline_terminated_ascii_line(self) -> None:
        data = _frame(_request("ping", request_id=1)) + _frame(_request("ping", request_id=2))
        raw = _serve(data)
        self.assertTrue(raw.endswith(b"\n"))
        self.assertTrue(raw.isascii())
        lines = raw.split(b"\n")
        self.assertEqual(lines[-1], b"")
        self.assertEqual(len(lines), 3)
        self.assertEqual([json.loads(line)["id"] for line in lines[:2]], [1, 2])

    def test_blank_lines_and_crlf_endings_are_skipped_or_accepted(self) -> None:
        data = b"\n   \n" + _frame(_request("ping", request_id=3)).rstrip(b"\n") + b"\r\n\r\n"
        responses = _responses(data)
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0]["id"], 3)

    def test_final_message_without_newline_is_answered(self) -> None:
        data = json.dumps(_request("ping", request_id=4)).encode("utf-8")
        responses = _responses(data)
        self.assertEqual([r["id"] for r in responses], [4])

    def test_non_ascii_id_is_escaped_on_output(self) -> None:
        raw = _serve(_frame(_request("ping", request_id="ü")))
        self.assertTrue(raw.isascii())
        self.assertEqual(json.loads(raw)["id"], "ü")

    def test_empty_stream_writes_nothing(self) -> None:
        self.assertEqual(_serve(b""), b"")


class InitializeTests(unittest.TestCase):
    def test_known_protocol_versions_are_echoed(self) -> None:
        for version in server.PROTOCOL_VERSIONS:
            with self.subTest(version=version):
                response = _single(_request("initialize", {"protocolVersion": version}))
                self.assertEqual(response["result"]["protocolVersion"], version)

    def test_unknown_protocol_version_answers_with_newest(self) -> None:
        response = _single(_request("initialize", {"protocolVersion": "1999-01-01"}))
        self.assertEqual(response["result"]["protocolVersion"], NEWEST_PROTOCOL_VERSION)

    def test_missing_or_non_string_protocol_version_answers_with_newest(self) -> None:
        for params in ({}, {"protocolVersion": 5}, {"protocolVersion": None}):
            with self.subTest(params=params):
                response = _single(_request("initialize", params))
                self.assertEqual(response["result"]["protocolVersion"], NEWEST_PROTOCOL_VERSION)

    def test_initialize_without_params_succeeds(self) -> None:
        response = _single(_request("initialize"))
        self.assertIn("result", response)
        self.assertNotIn("error", response)

    def test_result_declares_tools_capability_and_server_info(self) -> None:
        result = _single(_request("initialize", {"protocolVersion": NEWEST_PROTOCOL_VERSION}))["result"]
        self.assertEqual(result["capabilities"], {"tools": {}})
        self.assertEqual(result["serverInfo"]["name"], "roadmap")
        self.assertIsInstance(result["serverInfo"]["version"], str)


class NotificationTests(unittest.TestCase):
    def assertSilent(self, message: Any) -> None:
        self.assertEqual(_serve(_frame(message)), b"")

    def test_initialized_notification_gets_no_response(self) -> None:
        self.assertSilent({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def test_unknown_method_notification_gets_no_response(self) -> None:
        self.assertSilent({"jsonrpc": "2.0", "method": "notifications/unknown"})

    def test_failing_notifications_get_no_response(self) -> None:
        # Each of these would be an error if it carried an id; without one it must stay silent.
        self.assertSilent({"jsonrpc": "2.0", "method": "tools/call", "params": {}})
        self.assertSilent({"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "roadmap_missing"}})
        self.assertSilent({"jsonrpc": "2.0", "method": "ping", "params": [1]})
        self.assertSilent({"jsonrpc": "2.0", "method": 5})

    def test_response_to_server_request_gets_no_response(self) -> None:
        self.assertSilent({"jsonrpc": "2.0", "id": 5, "result": {}})

    def test_notification_does_not_suppress_following_response(self) -> None:
        data = _frame({"jsonrpc": "2.0", "method": "notifications/initialized"}) + _frame(_request("ping", request_id=6))
        responses = _responses(data)
        self.assertEqual(responses, [{"jsonrpc": "2.0", "id": 6, "result": {}}])


class PingTests(unittest.TestCase):
    def test_ping_returns_empty_result_with_same_id(self) -> None:
        self.assertEqual(_single(_request("ping", request_id=7)), {"jsonrpc": "2.0", "id": 7, "result": {}})

    def test_ping_accepts_null_id(self) -> None:
        self.assertEqual(_single(_request("ping", request_id=None)), {"jsonrpc": "2.0", "id": None, "result": {}})


class ToolsListTests(unittest.TestCase):
    def setUp(self) -> None:
        self.result = _single(_request("tools/list"))["result"]
        self.tools = self.result["tools"]

    def test_result_contains_only_tools_key(self) -> None:
        self.assertEqual(set(self.result), {"tools"})

    def test_lists_exactly_the_six_roadmap_tools(self) -> None:
        self.assertEqual(len(self.tools), 6)
        self.assertEqual({tool["name"] for tool in self.tools}, TOOL_NAMES)

    def test_each_tool_has_description_schema_object_and_read_only_hint(self) -> None:
        for tool in self.tools:
            with self.subTest(tool=tool.get("name")):
                self.assertIsInstance(tool["name"], str)
                self.assertTrue(tool["description"])
                self.assertIsInstance(tool["inputSchema"], dict)
                self.assertIsInstance(tool["annotations"]["readOnlyHint"], bool)

    def test_read_only_hints_mark_poll_and_query_only(self) -> None:
        hints = {tool["name"]: tool["annotations"]["readOnlyHint"] for tool in self.tools}
        for name, read_only in hints.items():
            with self.subTest(tool=name):
                self.assertEqual(read_only, name in READ_ONLY_TOOLS)

    def test_params_are_optional(self) -> None:
        response = _single(_request("tools/list", {}))
        self.assertEqual(len(response["result"]["tools"]), 6)


class JsonRpcErrorTests(unittest.TestCase):
    def assertRpcError(self, response: dict[str, Any], code: int, request_id: Any) -> None:
        self.assertEqual(response["jsonrpc"], "2.0")
        self.assertEqual(response["id"], request_id)
        self.assertNotIn("result", response)
        self.assertEqual(response["error"]["code"], code)
        self.assertIsInstance(response["error"]["message"], str)

    def test_invalid_json_is_parse_error_with_null_id(self) -> None:
        responses = _responses(b"{not json\n")
        self.assertEqual(len(responses), 1)
        self.assertRpcError(responses[0], PARSE_ERROR, None)

    def test_non_standard_constants_are_parse_errors(self) -> None:
        for literal in (b"NaN", b"Infinity", b"-Infinity"):
            with self.subTest(literal=literal):
                data = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":' + literal + b"}\n"
                self.assertRpcError(_responses(data)[0], PARSE_ERROR, None)

    def test_invalid_utf8_is_parse_error(self) -> None:
        self.assertRpcError(_responses(b"\xff\xfe\n")[0], PARSE_ERROR, None)

    def test_deeply_nested_json_is_parse_error_and_session_continues(self) -> None:
        # json.loads raises RecursionError for this input; it must become a parse error, and the next line must
        # still be served.
        data = b"[" * 100000 + b"\n" + _frame(_request("ping", request_id=7))
        responses = _responses(data)
        self.assertEqual(len(responses), 2)
        self.assertRpcError(responses[0], PARSE_ERROR, None)
        self.assertEqual(responses[1]["id"], 7)
        self.assertIn("result", responses[1])

    def test_batch_array_is_invalid_request(self) -> None:
        batch = [_request("ping", request_id=1), _request("ping", request_id=2)]
        self.assertRpcError(_single(batch), INVALID_REQUEST, None)

    def test_non_object_messages_are_invalid_request(self) -> None:
        for raw in (b"5\n", b'"ping"\n', b"null\n", b"true\n"):
            with self.subTest(raw=raw):
                self.assertRpcError(_responses(raw)[0], INVALID_REQUEST, None)

    def test_wrong_or_missing_jsonrpc_version_is_invalid_request(self) -> None:
        for message in (
            {"jsonrpc": "1.0", "id": 1, "method": "ping"},
            {"id": 1, "method": "ping"},
        ):
            with self.subTest(message=message):
                self.assertRpcError(_single(message), INVALID_REQUEST, None)

    def test_invalid_id_type_is_invalid_request(self) -> None:
        # Booleans, floats, and containers are not valid JSON-RPC ids.
        for bad_id in (True, 1.5, {}, []):
            with self.subTest(id=bad_id):
                message = {"jsonrpc": "2.0", "id": bad_id, "method": "ping"}
                self.assertRpcError(_single(message), INVALID_REQUEST, None)

    def test_non_string_method_is_invalid_request_with_request_id(self) -> None:
        message = {"jsonrpc": "2.0", "id": 3, "method": 5}
        self.assertRpcError(_single(message), INVALID_REQUEST, 3)

    def test_unknown_method_is_method_not_found(self) -> None:
        self.assertRpcError(_single(_request("resources/list", request_id=4)), METHOD_NOT_FOUND, 4)

    def test_method_names_are_case_sensitive(self) -> None:
        self.assertRpcError(_single(_request("Ping", request_id=8)), METHOD_NOT_FOUND, 8)

    def test_non_object_params_are_invalid_params(self) -> None:
        for params in ([1], "x", None):
            with self.subTest(params=params):
                message = {"jsonrpc": "2.0", "id": 5, "method": "ping", "params": params}
                self.assertRpcError(_single(message), INVALID_PARAMS, 5)


class ToolEnvelopeErrorTests(unittest.TestCase):
    def test_unknown_tool_returns_unknown_tool_envelope(self) -> None:
        result = _tool_result({"name": "roadmap_missing", "arguments": {}})
        self.assertIs(result["isError"], True)
        envelope = _envelope(result)
        self.assertIs(envelope["ok"], False)
        self.assertEqual(envelope["error"]["code"], "unknown_tool")
        self.assertIsInstance(envelope["error"]["message"], str)
        self.assertIs(envelope["error"]["retryable"], False)
        self.assertEqual(envelope["error"]["details"], {"tool": "roadmap_missing"})

    def test_missing_or_non_string_tool_name_is_invalid_input(self) -> None:
        for params in ({}, {"name": 7}, {"name": None}):
            with self.subTest(params=params):
                result = _tool_result(params)
                self.assertIs(result["isError"], True)
                envelope = _envelope(result)
                self.assertEqual(envelope["error"]["code"], "invalid_input")
                self.assertIs(envelope["error"]["retryable"], False)
                self.assertEqual(envelope["error"]["details"], {"field": "name", "reason": "must be a string"})

    def test_non_object_arguments_are_invalid_input(self) -> None:
        for arguments in ([1], "x", 3):
            with self.subTest(arguments=arguments):
                envelope = _envelope(_tool_result({"name": "roadmap_poll", "arguments": arguments}))
                self.assertEqual(envelope["error"]["code"], "invalid_input")
                self.assertIs(envelope["error"]["retryable"], False)
                self.assertEqual(envelope["error"]["details"], {"field": "arguments", "reason": "must be an object"})

    def test_registered_tool_without_handler_returns_internal_error(self) -> None:
        with mock.patch.dict(server.HANDLERS, {}, clear=True):
            result = _tool_result({"name": "roadmap_poll", "arguments": {}})
        self.assertIs(result["isError"], True)
        envelope = _envelope(result)
        self.assertEqual(envelope["error"]["code"], "internal_error")
        self.assertIs(envelope["error"]["retryable"], False)
        self.assertEqual(envelope["error"]["details"], {})


class HandlerDispatchTests(unittest.TestCase):
    def test_handler_result_is_returned_as_json_text_without_error_flag(self) -> None:
        def handler(arguments: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True, "echo": arguments}

        with mock.patch.dict(server.HANDLERS, {"roadmap_poll": handler}, clear=True):
            result = _tool_result({"name": "roadmap_poll", "arguments": {"level": "wp"}})
        self.assertIs(result["isError"], False)
        self.assertEqual(_envelope(result), {"ok": True, "echo": {"level": "wp"}})

    def test_null_or_absent_arguments_are_passed_as_empty_object(self) -> None:
        seen: list[dict[str, Any]] = []

        def handler(arguments: dict[str, Any]) -> dict[str, Any]:
            seen.append(arguments)
            return {"ok": True}

        with mock.patch.dict(server.HANDLERS, {"roadmap_query": handler}, clear=True):
            _tool_result({"name": "roadmap_query", "arguments": None})
            _tool_result({"name": "roadmap_query"})
        self.assertEqual(seen, [{}, {}])

    def test_store_error_maps_onto_envelope_attributes(self) -> None:
        def handler(_arguments: dict[str, Any]) -> dict[str, Any]:
            raise StoreError("illegal_transition", "wp M3.WP6 cannot move from done to blocked",
                             retryable=False, details={"entity": "wp", "id": "M3.WP6", "from": "done", "to": "blocked"})

        with mock.patch.dict(server.HANDLERS, {"roadmap_status": handler}, clear=True):
            result = _tool_result({"name": "roadmap_status", "arguments": {}})
        self.assertIs(result["isError"], True)
        self.assertEqual(
            _envelope(result),
            {
                "ok": False,
                "error": {
                    "code": "illegal_transition",
                    "message": "wp M3.WP6 cannot move from done to blocked",
                    "retryable": False,
                    "details": {"entity": "wp", "id": "M3.WP6", "from": "done", "to": "blocked"},
                },
            },
        )

    def test_retryable_store_error_keeps_retryable_flag(self) -> None:
        def handler(_arguments: dict[str, Any]) -> dict[str, Any]:
            raise StoreError("storage_busy", "database is locked", retryable=True, details={})

        with mock.patch.dict(server.HANDLERS, {"roadmap_add": handler}, clear=True):
            envelope = _envelope(_tool_result({"name": "roadmap_add", "arguments": {}}))
        self.assertEqual(envelope["error"]["code"], "storage_busy")
        self.assertIs(envelope["error"]["retryable"], True)

    def test_unexpected_exception_becomes_generic_internal_error(self) -> None:
        def handler(_arguments: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("secret detail /private/path")

        stderr = io.StringIO()
        with mock.patch.dict(server.HANDLERS, {"roadmap_plan": handler}, clear=True):
            with contextlib.redirect_stderr(stderr):
                result = _tool_result({"name": "roadmap_plan", "arguments": {}})
        self.assertIs(result["isError"], True)
        envelope = _envelope(result)
        self.assertEqual(envelope["error"]["code"], "internal_error")
        self.assertEqual(envelope["error"]["message"], "internal error; see server stderr")
        self.assertIs(envelope["error"]["retryable"], False)
        self.assertEqual(envelope["error"]["details"], {})
        # The cause goes to stderr; the response carries neither the message nor a traceback.
        self.assertNotIn("secret detail", result["content"][0]["text"])
        self.assertNotIn("Traceback", result["content"][0]["text"])
        self.assertIn("RuntimeError", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
