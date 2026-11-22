#!/usr/bin/env python3
"""Offline checks for hooks/cloud_infer.py against a local mock server (stdlib only; no network, FAKE keys only).

Run: py -3 -B claude/evals/cloud_mock_check.py   (prints PASS/FAIL per scenario; exit 0 when nothing failed)

Both providers are served by one loopback http.server thread. Every scenario gets a fresh temp dir (via
CLAUDE_CLOUD_TEST_DIR), fake keys, and a scrubbed environment; the real kit dir and the user's real keys are never
touched or used. Cooldown expiry is simulated by editing the temp state.json (the config minimum cooldown is 10 s).
Live provider behaviour is NOT covered here: `cloud_infer.py smoke` is the user-run live check.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.dont_write_bytecode = True
HOOKS = Path(__file__).resolve().parent.parent / "hooks"
sys.path.insert(0, str(HOOKS))
import cloud_infer  # noqa: E402

KEY_GEMINI = "FAKEKEY_gemini_a1b2c3d4e5f6"
KEY_GROQ = "FAKEKEY_groq_g7h8i9j0k1l2"
KEY_NAMES = ("claude_code_gemini", "CLAUDE_CODE_GEMINI", "claude_code_groq", "CLAUDE_CODE_GROQ")
CLASSIFY_JSON = '{"type":"issue","priority":"high","tags":["login","bug"]}'
FAIL_LINES: list[str] = []


# ------------------------------------------------------------------------------------------ mock server

def ok(text=None):
    return {"status": 200, "text": text}


def err(status, retry_after=None, echo=True):
    return {"status": status, "retry_after": retry_after, "echo": echo}


def slow(seconds):
    return {"status": 200, "delay": seconds}


def redirect(location):
    return {"status": 302, "location": location, "echo": True}


def drip(mode):
    """Slow-loris server: 'body' sends real headers with a huge Content-Length, then one byte per 0.5 s;
    'headers' never finishes the header block (one byte per 0.5 s)."""
    return {"status": 200, "drip": mode}


def _default_text(body: str) -> str:
    if "plain-text summary" in body:
        return '{"summary":"Login fails when the session cookie expires."}'
    if "short title, at most 72" in body:
        return '{"title":"Login error on session expiry"}'
    return CLASSIFY_JSON


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        provider = ("gemini" if ":generateContent" in self.path
                    else "groq" if self.path.endswith("/chat/completions") else "unknown")
        headers = {k.lower(): v for k, v in self.headers.items()}
        reply = self.server.mock.next_reply(provider, {"path": self.path, "headers": headers, "body": body,
                                                       "requestline": self.requestline})
        status = reply.get("status", 200)
        if reply.get("drip"):
            self._drip(reply["drip"])
            return
        if reply.get("raw") is not None:
            data = reply["raw"]
        elif status == 200:
            text = reply["text"] if reply.get("text") is not None else _default_text(body)
            payload = ({"candidates": [{"content": {"parts": [{"text": text}]}}]} if provider == "gemini"
                       else {"choices": [{"message": {"content": text}}]})
            data = json.dumps(payload).encode()
        elif reply.get("echo", True):
            # hostile server: reflects everything it received into the error body
            data = json.dumps({"error": {"message": "mock error", "echo_headers": headers,
                                         "echo_request_line": self.requestline, "echo_body": body}}).encode()
        else:
            data = b'{"error":"mock"}'
        try:
            if reply.get("delay"):
                time.sleep(reply["delay"])
            self.send_response(status)
            if reply.get("retry_after") is not None:
                self.send_header("Retry-After", str(reply["retry_after"]))
            if reply.get("location"):
                self.send_header("Location", reply["location"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:  # the client gave up (timeout test)
            pass

    do_GET = do_POST

    def _drip(self, mode):
        mock = self.server.mock
        with mock.lock:
            mock.drip_threads.append(threading.current_thread())
        if mode == "body":
            head = b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\nContent-Length: 1000000\r\n\r\n"
            stream = iter(lambda: b" ", None)
        else:
            head = b""
            stream = iter(b"HTTP/1.0 200 OK\r\nX-Pad: " + b"a" * 4000)
        try:
            if head:
                self.wfile.write(head)
            started = time.monotonic()
            for piece in stream:
                if mock.drip_stop.is_set() or time.monotonic() - started > 30:
                    break
                self.wfile.write(bytes([piece]) if isinstance(piece, int) else piece)
                mock.drip_stop.wait(0.5)
        except OSError:  # the client gave up
            pass


class Mock:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests: list[dict] = []
        self.queues: dict[str, list] = {}
        self.defaults: dict[str, dict] = {}
        self.drip_stop = threading.Event()
        self.drip_threads: list[threading.Thread] = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.daemon_threads = True
        self.server.mock = self
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def reset(self):
        with self.lock:
            self.requests, self.queues, self.defaults = [], {}, {}
            self.drip_stop, self.drip_threads = threading.Event(), []

    def next_reply(self, provider, request):
        with self.lock:
            self.requests.append({"provider": provider, **request})
            queue = self.queues.get(provider)
            return queue.pop(0) if queue else self.defaults.get(provider, {"status": 200})

    def close(self):
        self.server.shutdown()
        self.server.server_close()


# ---------------------------------------------------------------------------------------------- harness

class CheckFailed(Exception):
    pass


def cfg(order=None, timeout_s=3, deadline_s=20, rpm=None, rpd=None, cooldown_s=None, **top):
    config = {"deadline_s": deadline_s, **top}
    if order:
        config["order"] = order
    config["providers"] = {p: {"timeout_s": timeout_s, **({"rpm": rpm} if rpm else {}),
                               **({"rpd": rpd} if rpd else {}), **({"cooldown_s": cooldown_s} if cooldown_s else {})}
                           for p in cloud_infer.PROVIDERS}
    return config


def note(n):
    return f"Login page throws a 500 error when the session cookie expires. Case {n}."


class Ctx:
    def __init__(self, tmp: Path, mock: Mock, foreign: Mock):
        self.tmp, self.mock, self.foreign = tmp, mock, foreign

    def expect(self, cond, detail=""):
        if not cond:
            raise CheckFailed(str(detail)[:300])

    def infer(self, task, text, config=None):
        return cloud_infer.infer(task, text, config=cfg() if config is None else config)

    def hits(self, provider=None):
        return len([r for r in self.mock.requests if provider in (None, r["provider"])])

    def cloud_path(self, name):
        return self.tmp / ".cloud" / name

    def state(self):
        return json.loads(self.cloud_path("state.json").read_text(encoding="utf-8"))

    def drop_key(self, provider):
        for name in cloud_infer.KEY_ENV[provider]:
            os.environ.pop(name, None)


@contextlib.contextmanager
def patched(obj, name, value):
    original = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, original)


def reset_env(base_env, tmp, mock):
    os.environ.clear()
    os.environ.update(base_env)
    os.environ.update({"CLAUDE_CLOUD_TEST": "1", "CLAUDE_CLOUD_TEST_DIR": str(tmp),
                       "CLAUDE_CLOUD_TEST_GEMINI_URL": mock.url, "CLAUDE_CLOUD_TEST_GROQ_URL": mock.url,
                       "claude_code_gemini": KEY_GEMINI, "claude_code_groq": KEY_GROQ})


SCENARIOS = []


def scenario(fn):
    SCENARIOS.append(fn)
    return fn


# ------------------------------------------------------------------------------------------- scenarios

@scenario
def happy_path_gemini(c):
    r = c.infer("classify", note(1))
    c.expect(set(r) == {"ok", "provider", "task", "result", "code", "cached", "latency_ms"}, sorted(r))
    c.expect(r["ok"] and r["provider"] == "gemini" and r["code"] == "ok" and not r["cached"], r)
    c.expect(r["result"] == {"type": "issue", "priority": "high", "tags": ["login", "bug"]}, r)
    c.expect(c.hits("gemini") == 1 and c.hits("groq") == 0, c.hits())
    request = c.mock.requests[0]
    body = json.loads(request["body"])
    c.expect(":generateContent" in request["path"] and "generationConfig" in body, request["path"])
    s = c.infer("summarize", note(1))
    t = c.infer("title", note(1))
    c.expect(s["ok"] and s["result"] == {"summary": "Login fails when the session cookie expires."}, s)
    c.expect(t["ok"] and t["result"] == {"title": "Login error on session expiry"}, t)


@scenario
def happy_path_groq(c):
    c.drop_key("gemini")
    r = c.infer("classify", note(2))
    c.expect(r["ok"] and r["provider"] == "groq" and r["result"]["type"] == "issue", r)
    c.expect(c.hits("gemini") == 0 and c.hits("groq") == 1, c.hits())
    request = c.mock.requests[0]
    body = json.loads(request["body"])
    c.expect(request["path"].endswith("/openai/v1/chat/completions") and len(body["messages"]) == 2
             and body["response_format"] == {"type": "json_object"}, request["path"])


@scenario
def title_sanitized_locally(c):
    c.mock.defaults["gemini"] = ok('{"title":"Fix \\"login\\" bug \\u2014 now! `<b>`"}')
    r = c.infer("title", note(3))
    c.expect(r["ok"] and re.fullmatch(r"[A-Za-z0-9 .,:()/#+=@_'-]+", r["result"]["title"]), r)
    c.expect(len(r["result"]["title"]) <= 72, r)


@scenario
def gemini_5xx_falls_through_to_groq(c):
    c.mock.defaults["gemini"] = err(503)
    r = c.infer("classify", note(4))
    c.expect(r["ok"] and r["provider"] == "groq", r)
    c.expect(c.hits("gemini") == 2 and c.hits("groq") == 1, f"gemini={c.hits('gemini')} groq={c.hits('groq')}")


@scenario
def both_fail_reports_last_code(c):
    c.mock.defaults["gemini"] = err(403)
    c.mock.defaults["groq"] = err(500)
    r = c.infer("classify", note(5))
    c.expect(r["ok"] is False and r["provider"] is None and r["result"] is None and r["code"] == "http_5xx", r)
    c.expect(c.hits("gemini") == 1 and c.hits("groq") == 2, f"gemini={c.hits('gemini')} groq={c.hits('groq')}")


@scenario
def retry_once_on_5xx_then_succeed(c):
    c.mock.queues["gemini"] = [err(500), ok()]
    r = c.infer("classify", note(6), cfg(order=["gemini"]))
    c.expect(r["ok"] and r["provider"] == "gemini" and c.hits("gemini") == 2, r)


@scenario
def retry_after_honoured_when_small(c):
    c.mock.queues["gemini"] = [err(429, retry_after=1), ok()]
    started = time.monotonic()
    r = c.infer("classify", note(7), cfg(order=["gemini"]))
    elapsed = time.monotonic() - started
    c.expect(r["ok"] and c.hits("gemini") == 2, r)
    c.expect(elapsed >= 0.9, f"elapsed {elapsed:.2f}s: Retry-After not honoured")


@scenario
def long_retry_after_skips_to_next_provider(c):
    c.mock.defaults["gemini"] = err(429, retry_after=60)
    started = time.monotonic()
    r = c.infer("classify", note(8))
    c.expect(r["ok"] and r["provider"] == "groq" and c.hits("gemini") == 1, r)
    c.expect(time.monotonic() - started < 5, "slept on a long Retry-After")
    only = c.infer("classify", note(9), cfg(order=["gemini"]))
    c.expect(only["code"] == "http_429" and c.hits("gemini") == 2, only)


@scenario
def timeout(c):
    c.mock.defaults["gemini"] = slow(1.6)
    started = time.monotonic()
    r = c.infer("classify", note(10), cfg(order=["gemini"], timeout_s=1, deadline_s=1))
    c.expect(r["ok"] is False and r["code"] == "timeout" and r["provider"] is None, r)
    c.expect(time.monotonic() - started < 3, "timeout not enforced")


@scenario
def breaker_opens_and_recovers(c):
    c.mock.defaults["gemini"] = err(403)
    for n in range(3):
        r = c.infer("classify", note(20 + n), cfg(order=["gemini"], cooldown_s=10))
        c.expect(r["code"] == "http_other", r)
    c.expect(c.hits("gemini") == 3, c.hits())
    opens = c.state()["providers"]["gemini"]["open_until"] - time.time()
    c.expect(0 < opens <= 11, f"open_until offset {opens}")
    r = c.infer("classify", note(30), cfg(order=["gemini"], cooldown_s=10))
    c.expect(r["code"] == "breaker_open" and c.hits("gemini") == 3, r)
    r = c.infer("classify", note(31))  # default order: gemini skipped without HTTP, groq serves
    c.expect(r["ok"] and r["provider"] == "groq" and c.hits("gemini") == 3, r)
    state = c.state()
    state["providers"]["gemini"]["open_until"] = time.time() - 1  # simulate the cooldown elapsing
    c.cloud_path("state.json").write_text(json.dumps(state), encoding="utf-8")
    c.mock.defaults["gemini"] = ok()
    r = c.infer("classify", note(32), cfg(order=["gemini"], cooldown_s=10))
    c.expect(r["ok"] and r["provider"] == "gemini" and c.hits("gemini") == 4, r)
    c.expect(c.state()["providers"]["gemini"]["fails"] == 0, "success did not reset the failure count")


@scenario
def rpm_quota_blocks_without_http(c):
    one = cfg(order=["gemini"], rpm=1)
    c.expect(c.infer("classify", note(40), one)["ok"], "first call")
    r = c.infer("classify", note(41), one)
    c.expect(r["code"] == "quota" and r["ok"] is False and c.hits() == 1, r)
    both = cfg(rpm=1)
    r = c.infer("classify", note(42), both)  # gemini over quota -> groq serves
    c.expect(r["ok"] and r["provider"] == "groq" and c.hits("gemini") == 1 and c.hits("groq") == 1, r)
    r = c.infer("classify", note(43), both)
    c.expect(r["code"] == "quota" and c.hits() == 2, r)


@scenario
def rpd_quota_blocks_without_http(c):
    one = cfg(order=["groq"], rpd=1)
    c.expect(c.infer("classify", note(50), one)["ok"], "first call")
    r = c.infer("classify", note(51), one)
    c.expect(r["code"] == "quota" and c.hits() == 1, r)


@scenario
def bad_schema_is_not_cached(c):
    one = cfg(order=["gemini"])
    for reply in (ok('{"type":"bogus","priority":"high","tags":[]}'), ok("not json at all"),
                  ok('{"type":"issue","priority":"high","tags":["Has Space!"]}')):
        c.mock.queues["gemini"] = [reply]
        r = c.infer("classify", note(60), one)
        c.expect(r["ok"] is False and r["code"] == "bad_schema" and r["result"] is None, r)
    c.expect(c.hits("gemini") == 3, c.hits())
    cache = c.cloud_path("cache.json")
    c.expect(not cache.exists() or json.loads(cache.read_text(encoding="utf-8")) == {}, "invalid output was cached")
    c.cloud_path("state.json").unlink()  # bad_schema counts toward the breaker (3 so far); start clean
    c.mock.defaults["gemini"] = {"status": 200, "raw": b"{}"}
    r = c.infer("classify", note(60), one)  # well-formed HTTP 200 with the wrong shape
    c.expect(r["code"] == "bad_schema" and c.hits("gemini") == 4, r)
    for task, text in (("nope", note(61)), ("classify", None), ("classify", 123)):
        r = c.infer(task, text, one)
        c.expect(r["ok"] is False and r["code"] == "bad_schema" and c.hits("gemini") == 4, r)


@scenario
def cache_hit_makes_no_request(c):
    first = c.infer("classify", note(70))
    second = c.infer("classify", note(70))
    c.expect(first["ok"] and not first["cached"] and second["ok"] and second["cached"], (first, second))
    c.expect(second["result"] == first["result"] and c.hits() == 1, c.hits())


@scenario
def cache_is_bounded_and_expires(c):
    small = cfg(order=["gemini"], cache_max_entries=3)
    for n in range(5):
        c.expect(c.infer("classify", note(80 + n), small)["ok"], n)
        time.sleep(0.03)
    c.expect(len(json.loads(c.cloud_path("cache.json").read_text(encoding="utf-8"))) <= 3, "cache exceeded max")
    c.expect(c.infer("classify", note(84), small)["cached"], "newest entry should be cached")
    c.expect(not c.infer("classify", note(80), small)["cached"], "oldest entry should have been evicted")
    ttl = cfg(order=["gemini"], cache_ttl_s=60)
    c.expect(c.infer("classify", note(90), ttl)["ok"], "ttl first")
    hits_before = c.hits()
    c.expect(c.infer("classify", note(90), ttl)["cached"] and c.hits() == hits_before, "ttl hit")
    cache = json.loads(c.cloud_path("cache.json").read_text(encoding="utf-8"))
    for entry in cache.values():
        entry["ts"] -= 3600
    c.cloud_path("cache.json").write_text(json.dumps(cache), encoding="utf-8")
    r = c.infer("classify", note(90), ttl)
    c.expect(r["ok"] and not r["cached"] and c.hits() == hits_before + 1, "expired entry was served")
    off = cfg(order=["gemini"], cache_ttl_s=0)
    c.infer("classify", note(91), off)
    c.expect(not c.infer("classify", note(91), off)["cached"], "cache_ttl_s=0 must disable the cache")


@scenario
def corrupt_cache_state_and_config_tolerated(c):
    (c.tmp / ".cloud").mkdir(parents=True, exist_ok=True)
    c.cloud_path("cache.json").write_text("garbage{", encoding="utf-8")
    c.cloud_path("state.json").write_text("[1, 2]", encoding="utf-8")
    c.cloud_path("usage.jsonl").write_text("junk\n[1]\n{\"ok\": true}\n", encoding="utf-8")
    c.expect(c.infer("classify", note(100))["ok"], "corrupt cache/state")
    c.cloud_path("cache.json").write_text(json.dumps({"abc": 5, "def": {"result": "x"}}), encoding="utf-8")
    c.cloud_path("state.json").write_text(json.dumps({"providers": {"gemini": 7, "groq": {"minute": "x"}}}),
                                          encoding="utf-8")
    c.expect(c.infer("classify", note(101))["ok"], "wrong-typed cache/state")
    c.expect(isinstance(c.state(), dict), "state.json not rewritten as an object")
    c.expect(isinstance(cloud_infer.usage_summary(), dict), "usage_summary")
    (c.tmp / "cloud.json").write_text("{not json", encoding="utf-8")
    r = cloud_infer.infer("classify", note(102))  # config=None reads the temp cloud.json
    c.expect(r["ok"] and cloud_infer.load_config()["config_error"], r)
    (c.tmp / "cloud.json").write_text(json.dumps({"providers": {"gemini": {"rpm": "ten"}}, "order": ["nope"]}),
                                      encoding="utf-8")
    r = cloud_infer.infer("classify", note(103))
    c.expect(r["ok"] and "rpm" in cloud_infer.load_config()["config_error"], r)


@scenario
def off_switches_send_nothing(c):
    os.environ["CLAUDE_CLOUD_DISABLE"] = "1"
    r = c.infer("classify", note(110))
    c.expect(r["code"] == "disabled" and r["ok"] is False, r)
    del os.environ["CLAUDE_CLOUD_DISABLE"]
    (c.tmp / "cloud.json").write_text('{"enabled": false}', encoding="utf-8")
    r = cloud_infer.infer("classify", note(111))
    c.expect(r["code"] == "disabled", r)
    r = c.infer("classify", note(112), {"enabled": False})
    c.expect(r["code"] == "disabled", r)
    (c.tmp / "cloud.json").unlink()
    c.drop_key("gemini")
    c.drop_key("groq")
    r = c.infer("classify", note(113))
    c.expect(r["code"] == "no_key" and r["ok"] is False, r)
    c.expect(c.hits() == 0, f"{c.hits()} requests sent while off")


SYNTH_NOTE = "\n".join([
    "Login page throws a 500 error when the session cookie expires.",
    "gemini key AIzaSyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q",
    "groq key gsk_A1b2C3d4E5f6G7h8I9j0K1l2M3",
    "openai key sk-proj1234567890abcdefghijklmnop",
    "github ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij",
    "slack xoxb-1234567890-abcdefghijkl",
    "aws AKIAIOSFODNN7EXAMPLE",
    "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123_-xyz",
    "Authorization: Bearer q1w2e3r4t5y6u7i8o9p0",
    "token=hunter2hunter2 and api_key = SECRETVALUE9999",
    'password: "correct horse battery"',
    "contact alice.smith@example.com",
    "see C:\\Users\\alice\\Documents\\notes.md and /home/alice/project/data.txt and \\\\SRVNAME01\\share\\file.txt",
    f"live values {KEY_GEMINI} and {KEY_GROQ}",
])
SYNTH_NEEDLES = ("SyA1b2C3d4", "gsk_A1b2", "sk-proj1234", "ghp_ABCDEFGH", "xoxb-1234", "AKIAIOSFODNN7", "eyJhbGci",
                 "q1w2e3r4t5y6", "hunter2", "horse", "SECRETVALUE9999", "alice", "example.com", "Documents",
                 "SRVNAME01", "/home/", "FAKEKEY")


@scenario
def redaction_removes_secrets_from_request_body(c):
    for provider in cloud_infer.PROVIDERS:
        r = c.infer("classify", SYNTH_NOTE, cfg(order=[provider]))
        c.expect(r["ok"] and r["provider"] == provider, r)
    c.expect(c.hits("gemini") == 1 and c.hits("groq") == 1, c.hits())
    for request in c.mock.requests:
        body = request["body"]
        c.expect("Login page throws" in body and "<redacted>" in body, f"{request['provider']}: body not sent/redacted")
        leaked = [n for n in SYNTH_NEEDLES if n in body]
        c.expect(not leaked, f"{request['provider']} body leaked {leaked}")
    c.expect("<path>" in c.mock.requests[0]["body"] and "<email>" in c.mock.requests[0]["body"], "no path/email marker")


@scenario
def pem_note_is_refused(c):
    pem = "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END " + "RSA PRIVATE KEY-----"
    r = c.infer("classify", f"Deploy notes. {pem} More text.")
    c.expect(r["ok"] is False and r["code"] == "refused_pem" and c.hits() == 0, r)


@scenario
def key_only_in_the_correct_header(c):
    for provider, key in (("gemini", KEY_GEMINI), ("groq", KEY_GROQ)):
        c.expect(c.infer("classify", note(120), cfg(order=[provider]))["ok"], provider)
    gemini, groq = c.mock.requests
    c.expect(gemini["headers"].get("x-goog-api-key") == KEY_GEMINI and "authorization" not in gemini["headers"], gemini["headers"].keys())
    c.expect(groq["headers"].get("authorization") == f"Bearer {KEY_GROQ}" and "x-goog-api-key" not in groq["headers"], groq["headers"].keys())
    for request, key, header in ((gemini, KEY_GEMINI, "x-goog-api-key"), (groq, KEY_GROQ, "authorization")):
        c.expect("FAKEKEY" not in request["path"] and "FAKEKEY" not in request["body"]
                 and "FAKEKEY" not in request["requestline"], f"{request['provider']}: key outside header")
        others = {k: v for k, v in request["headers"].items() if k != header}
        c.expect(not any("FAKEKEY" in v for v in others.values()), f"{request['provider']}: key in another header")


@scenario
def base_url_override_is_test_only_and_loopback_only(c):
    mock_url = c.mock.url
    del os.environ["CLAUDE_CLOUD_TEST"]
    for provider in cloud_infer.PROVIDERS:
        c.expect(cloud_infer._origin(provider) == cloud_infer.REAL_ORIGIN[provider], f"{provider}: override honoured without CLAUDE_CLOUD_TEST")
    os.environ["CLAUDE_CLOUD_TEST"] = "1"
    foreign = ("http://example.invalid:9", "https://evil.example.com", "http://127.0.0.1.evil.com:9",
               "http://localhost.evil.com:9", "http://127.0.0.1@evil.example.com", "ftp://127.0.0.1:9",
               "http://[::1]:9", "file:///tmp/x", "", "garbage")
    for url in foreign:
        os.environ["CLAUDE_CLOUD_TEST_GEMINI_URL"] = url
        c.expect(cloud_infer._origin("gemini") == cloud_infer.REAL_ORIGIN["gemini"], f"foreign origin honoured: {url!r}")
    os.environ["CLAUDE_CLOUD_TEST_GROQ_URL"] = mock_url.replace("127.0.0.1", "localhost") + "/ignored/path"
    c.expect(cloud_infer._origin("groq") == mock_url.replace("127.0.0.1", "localhost"), "localhost origin not honoured")
    # End to end with the HTTP layer stubbed so nothing can leave the machine: the endpoint chosen must be the real one.
    seen = []

    def stub(url, headers, body, timeout):
        seen.append(url)
        raise cloud_infer._ProviderError("net_error", "stubbed")
    os.environ["CLAUDE_CLOUD_TEST_GEMINI_URL"] = "http://example.invalid:9"
    os.environ["CLAUDE_CLOUD_TEST_GROQ_URL"] = mock_url
    del os.environ["CLAUDE_CLOUD_TEST"]
    with patched(cloud_infer, "_post_json", stub), patched(cloud_infer, "_kit_dir", lambda: c.tmp):
        r = c.infer("classify", note(130))  # _kit_dir pinned: without the test flag the real kit dir would be used
    c.expect(r["code"] == "net_error" and len(seen) == 2, (r, seen))
    c.expect(seen[0].startswith(cloud_infer.REAL_ORIGIN["gemini"]) and seen[1].startswith(cloud_infer.REAL_ORIGIN["groq"]), seen)
    c.expect(c.hits() == 0, "the mock was contacted although the override must be ignored")


@scenario
def redirects_are_not_followed(c):
    for opener in (ORIGINAL_OPENER, cloud_infer._DIRECT_OPENER):
        c.expect(any(isinstance(h, cloud_infer._NoRedirect) for h in opener.handlers),
                 "module opener has no redirect refusal")
    c.mock.defaults["gemini"] = redirect(c.foreign.url + "/steal")
    r = c.infer("classify", note(140), cfg(order=["gemini"]))
    c.expect(r["ok"] is False and r["code"] == "http_other", r)
    c.expect(c.hits("gemini") == 1, c.hits())
    c.expect(len(c.foreign.requests) == 0, "client followed a redirect to another host")


@scenario
def state_dir_is_self_ignoring_and_metadata_only(c):
    c.expect(c.infer("classify", note(150))["ok"], "call")
    c.expect("*" in c.cloud_path(".gitignore").read_text(encoding="utf-8").split(), ".cloud/.gitignore missing '*'")
    rows = [json.loads(line) for line in c.cloud_path("usage.jsonl").read_text(encoding="utf-8").splitlines()]
    c.expect(len(rows) == 1 and set(rows[0]) == {"ts", "task", "provider", "ok", "code", "latency_ms", "cached"}, rows)
    c.expect("Login" not in c.cloud_path("usage.jsonl").read_text(encoding="utf-8"), "note text in usage.jsonl")
    leftovers = [p.name for p in (c.tmp / ".cloud").iterdir() if p.suffix == ".tmp" or p.name == "state.lock"]
    c.expect(not leftovers, leftovers)


def _scan(c, haystacks):
    problems = []
    for label, text in haystacks:
        if "FAKEKEY" in text:
            problems.append(label)
    return problems


@scenario
def leak_test_hostile_server_echoes_headers(c):
    c.mock.defaults["gemini"] = err(403)
    c.mock.defaults["groq"] = err(500)
    out, errbuf, returned = io.StringIO(), io.StringIO(), []
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errbuf):
        returned.append(c.infer("classify", note(160)))              # both providers fail
        c.mock.defaults["gemini"] = err(429, retry_after=60)
        c.mock.defaults["groq"] = ok()
        returned.append(c.infer("classify", note(161)))              # gemini 429, groq serves
        c.mock.defaults["gemini"] = redirect(c.foreign.url)
        returned.append(c.infer("classify", note(162)))
        cloud_infer.main(["smoke"])
        cloud_infer.main(["status"])
    done = subprocess.run([sys.executable, "-B", str(HOOKS / "cloud_infer.py"), "status"], capture_output=True,
                          text=True, encoding="utf-8", env=dict(os.environ), timeout=60, stdin=subprocess.DEVNULL)
    c.expect(done.returncode == 0, done.stderr[-200:])
    echoed = [r for r in c.mock.requests if "FAKEKEY" in json.dumps(r["headers"])]
    c.expect(echoed, "mock never received a key; the leak test would be vacuous")
    haystacks = [("stdout", out.getvalue()), ("stderr", errbuf.getvalue()), ("status stdout", done.stdout),
                 ("status stderr", done.stderr), ("returned", json.dumps(returned))]
    for path in (c.tmp).rglob("*"):
        if path.is_file():
            haystacks.append((f"file {path.relative_to(c.tmp).as_posix()}", path.read_bytes().decode("latin-1")))
    c.expect(any(label.endswith("usage.jsonl") for label, _ in haystacks), "usage.jsonl missing")
    bad = _scan(c, haystacks)
    c.expect(not bad, f"fake key found in: {bad}")
    c.expect(len(c.foreign.requests) == 0, "redirect followed")
    for line in c.cloud_path("usage.jsonl").read_text(encoding="utf-8").splitlines():
        c.expect(set(json.loads(line)) == {"ts", "task", "provider", "ok", "code", "latency_ms", "cached"}, line)


@scenario
def cli_status_shows_key_presence_as_booleans(c):
    c.drop_key("groq")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cloud_infer.main(["status"])
    data = json.loads(out.getvalue())
    c.expect(code == 0 and data["providers"]["gemini"]["key_present"] is True
             and data["providers"]["groq"]["key_present"] is False, data["providers"])
    c.expect("FAKEKEY" not in out.getvalue(), "key value in status output")
    c.expect(c.hits() == 0, "status made a request")


@scenario
def cli_smoke_and_clear_cache_use_mock_only(c):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cloud_infer.main(["smoke"])
        cleared = cloud_infer.main(["clear-cache"])
    report = json.loads(out.getvalue().split("cache cleared")[0])
    c.expect(code == 0 and cleared == 0, (code, out.getvalue()[-200:]))
    c.expect(report["gemini"]["schema_valid"] == 3 and report["groq"]["schema_valid"] == 3, report)
    c.expect(c.hits("gemini") == 3 and c.hits("groq") == 3, c.hits())
    c.expect("FAKEKEY" not in out.getvalue(), "key value in smoke output")


@scenario
def cli_has_no_text_or_file_input_path(c):
    source = (HOOKS / "cloud_infer.py").read_text(encoding="utf-8")
    c.expect("sys.stdin" not in source and "fileinput" not in source, "module reads stdin")
    flags = set()
    for argv in (["-h"], ["status", "-h"], ["smoke", "-h"], ["clear-cache", "-h"]):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.suppress(SystemExit):
            cloud_infer.main(argv)
        flags |= set(re.findall(r"--[a-z][a-z-]*", buf.getvalue()))
    c.expect(flags <= {"--help", "--bench"}, sorted(flags))
    for bad in (["status", "--text", "x"], ["smoke", "--file", "f"], ["smoke", "x"], ["status", "note.md"],
                ["classify", "x"], ["smoke", "--bench", "--text=x"]):
        code = None
        with contextlib.redirect_stderr(io.StringIO()):
            try:
                cloud_infer.main(bad)
            except SystemExit as exc:
                code = exc.code
        c.expect(code == 2, f"{bad} was accepted (exit {code})")
    c.expect(c.hits() == 0, "a rejected invocation sent a request")


def _cloud_files_text(c):
    return "\n".join(path.read_bytes().decode("latin-1").lower() for path in (c.tmp / ".cloud").rglob("*") if path.is_file())


@scenario
def model_output_carrying_a_secret_is_rejected(c):
    one = cfg(order=["gemini"])
    os.environ["claude_code_gemini"] = "FAKEKEY/gem+ini=a1b2c3"  # a key whose URL-encoded form differs
    live = os.environ["claude_code_gemini"]
    cases = [
        ("title", '{"title":"ZEBRAMARK use FAKEKEY/gem+ini=a1b2c3 now"}'),
        ("title", '{"title":"ZEBRAMARK use fakekey_gem ini a1b2c3 now"}'),                  # not the key: must pass below
        ("summarize", '{"summary":"ZEBRAMARK see FAKEKEY%2Fgem%2Bini%3Da1b2c3 for details"}'),
        ("summarize", '{"summary":"ZEBRAMARK see fakekey/GEM+ini=A1B2C3 for details"}'),
        ("summarize", '{"summary":"ZEBRAMARK see FAKEKEY/gem+\\n ini=a1b2c3 for details"}'),
        ("title", '{"title":"ZEBRAMARK Bearer FAKEKEYgemini1234 header"}'),
        ("title", '{"title":"ZEBRAMARK AIzaSyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q"}'),
        ("title", '{"title":"ZEBRAMARK AIZASYA1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6Q"}'),
        ("summarize", '{"summary":"ZEBRAMARK gsk_A1b2C3d4E5f6G7h8I9j0K1l2M3 and ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij"}'),
        ("summarize", '{"summary":"ZEBRAMARK eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123_-xyz"}'),
    ]
    rejected = 0
    for task, reply in cases:
        c.cloud_path("state.json").unlink(missing_ok=True)  # keep the breaker closed between attempts
        c.mock.queues["gemini"] = [ok(reply)]
        r = c.infer(task, note(300 + rejected), one)
        if "fakekey_gem ini" in reply:
            c.expect(r["ok"] and r["code"] == "ok", ("harmless look-alike was rejected", r))
            continue
        rejected += 1
        c.expect(r["ok"] is False and r["code"] == "bad_schema" and r["result"] is None, (reply[:60], r))
        c.expect("fakekey" not in json.dumps(r).lower() and "zebramark" not in json.dumps(r).lower(), r)
    c.expect(rejected == len(cases) - 1, rejected)
    files = _cloud_files_text(c)
    for needle in ("fakekey/gem", "fakekey%2fgem", "aizasya1b2", "gsk_a1b2", "ghp_abcdef", "eyjhbgci", "bearer"):
        c.expect(needle not in files, f"{needle!r} reached .cloud/")
    cache = json.loads(c.cloud_path("cache.json").read_text(encoding="utf-8")) if c.cloud_path("cache.json").exists() else {}
    c.expect(len(cache) == 1, f"only the harmless look-alike may be cached, got {len(cache)}")
    for name in ("usage.jsonl", "state.json"):
        c.expect("zebramark" not in c.cloud_path(name).read_text(encoding="utf-8").lower(), f"result text reached {name}")
    # bad_schema from a rejected output counts toward the breaker like any other bad_schema
    c.cloud_path("state.json").unlink()
    for n in range(3):
        c.mock.queues["gemini"] = [ok('{"summary":"ZEBRAMARK ' + live + '"}')]
        c.infer("summarize", note(320 + n), one)
    c.expect(c.state()["providers"]["gemini"]["open_until"] > time.time(), "rejections did not open the breaker")
    c.expect(live not in c.cloud_path("state.json").read_text(encoding="utf-8"), "key in state.json")


def _slow_loris(c, mode):
    c.mock.defaults["gemini"] = drip(mode)
    started = time.monotonic()
    r = c.infer("classify", note(330), cfg(order=["gemini"], timeout_s=10, deadline_s=2))
    elapsed = time.monotonic() - started
    c.expect(r["ok"] is False and r["code"] == "timeout" and r["result"] is None, r)
    c.expect(elapsed < 3.5, f"{mode} drip: infer took {elapsed:.1f}s with deadline_s=2")
    c.expect(c.hits("gemini") == 1, f"retried after the deadline passed ({c.hits('gemini')} requests)")
    c.mock.drip_stop.set()
    with c.mock.lock:
        servers = list(c.mock.drip_threads)
    c.expect(servers, "the mock never started dripping; the test would be vacuous")
    for thread in servers:
        thread.join(5)
    c.expect(not any(t.is_alive() for t in servers), "mock drip threads still running")
    end = time.monotonic() + 5
    while time.monotonic() < end and any(t.name == "cloud-infer-http" and t.is_alive() for t in threading.enumerate()):
        time.sleep(0.05)
    c.expect(not any(t.name == "cloud-infer-http" and t.is_alive() for t in threading.enumerate()),
             "client worker thread outlived the server")


@scenario
def slow_loris_body_drip_respects_total_deadline(c):
    _slow_loris(c, "body")


@scenario
def slow_loris_header_drip_respects_total_deadline(c):
    _slow_loris(c, "headers")


@scenario
def proxy_env_is_bypassed_for_loopback_mock(c):
    import socket
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    listener.settimeout(0.1)
    port = listener.getsockname()[1]
    connections = []
    stop = threading.Event()

    def accept_loop():
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
                connections.append(1)
                conn.close()
            except OSError:
                continue

    threading.Thread(target=accept_loop, daemon=True).start()
    env = dict(os.environ)
    for name in ("NO_PROXY", "no_proxy"):
        env.pop(name, None)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env[name] = f"http://127.0.0.1:{port}"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    script = ("import sys, json; sys.path.insert(0, sys.argv[1]); import cloud_infer; "
              "r = cloud_infer.infer('classify', 'Login page throws a 500 error when the session cookie expires.'); "
              "print(json.dumps({'ok': r['ok'], 'code': r['code']}))")
    try:
        done = subprocess.run([sys.executable, "-B", "-c", script, str(HOOKS)], capture_output=True, text=True,
                              encoding="utf-8", env=env, timeout=60, stdin=subprocess.DEVNULL)
    finally:
        stop.set()
        listener.close()
    c.expect(done.returncode == 0, done.stderr[-200:])
    c.expect(json.loads(done.stdout) == {"ok": True, "code": "ok"}, done.stdout[-200:])
    c.expect(c.hits("gemini") == 1, c.hits())
    c.expect(not connections, f"{len(connections)} connection(s) went to the env proxy")


@scenario
def redactor_covers_json_auth_case_paths_and_key_forms(c):
    os.environ["claude_code_gemini"] = "FAKEKEY/gem+ini=a1b2c3"
    live = os.environ["claude_code_gemini"]
    cases = [
        ('{"api_key": "abcd1234efgh5678"}', "abcd1234efgh"),
        ('{"client_secret":"s3cr3tvalue999","x":1}', "s3cr3tvalue"),
        ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpw"),
        ("authorization: Token abc123def456ghi", "abc123def"),
        ('"Authorization": "Bearer q1w2e3r4t5y6u7i8"', "q1w2e3r4"),
        ("key AIZASYA1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6Q here", "A1B2C3D4E5F6G7H8"),
        (f"upper {live.upper()} lower {live.lower()}", "A1B2C3"),
        (f"upper {live.upper()} lower {live.lower()}", "a1b2c3"),
        ("encoded FAKEKEY%2Fgem%2Bini%3Da1b2c3 and FAKEKEY%2fgem%2bini%3da1b2c3", "gem"),
        ("open C:\\Users\\John Smith\\My Docs\\file.txt please", "Smith"),
        ('open "C:\\Users\\John Smith\\My Docs\\file.txt" please', "Docs"),
        ("see \\\\fileserver01\\share\\team docs\\plan.txt", "fileserver01"),
        ("see \\\\fileserver01\\share\\team docs\\plan.txt", "plan"),
    ]
    for text, needle in cases:
        out = cloud_infer.redact(text)
        c.expect(needle not in out, f"{needle!r} survived in {out!r}")
    prose = "Login page throws a 500 error when the session cookie expires."
    c.expect(cloud_infer.redact(prose) == prose, "plain prose was altered")


@scenario
def docs_name_clear_cache_and_redaction_gaps(c):
    doc = (HOOKS.parent / "docs" / "CLOUD.md").read_text(encoding="utf-8")
    c.expect("clear-cache" in doc, "docs/CLOUD.md does not list clear-cache")
    c.expect("residual" in doc.lower(), "docs/CLOUD.md does not name the redaction residual risks")


# ----------------------------------------------------------------------------------------------- runner

ORIGINAL_OPENER = cloud_infer._OPENER


def main() -> int:
    real_env = dict(os.environ)
    banned = {n.lower() for n in KEY_NAMES}
    base_env = {k: v for k, v in real_env.items() if k.lower() not in banned and not k.lower().startswith("claude_cloud_")}
    cloud_infer.random = types.SimpleNamespace(uniform=lambda a, b: 0.05, randrange=random.randrange)
    mock, foreign = Mock(), Mock()
    root = Path(tempfile.mkdtemp(prefix="cloud-mock-check-"))
    try:
        for index, fn in enumerate(SCENARIOS):
            tmp = root / f"s{index}"
            tmp.mkdir()
            mock.reset()
            foreign.reset()
            reset_env(base_env, tmp, mock)
            label = fn.__name__.replace("_", " ")
            try:
                fn(Ctx(tmp, mock, foreign))
                print(f"PASS: {label}")
            except CheckFailed as exc:
                print(f"FAIL: {label} ({exc})")
                FAIL_LINES.append(label)
            except Exception as exc:  # a scenario crashing is a failure, never a pass
                print(f"FAIL: {label} (unexpected {type(exc).__name__}: {str(exc)[:200]})")
                FAIL_LINES.append(label)
    finally:
        os.environ.clear()
        os.environ.update(real_env)
        mock.close()
        foreign.close()
        shutil.rmtree(root, ignore_errors=True)
    print("RESULT: " + (f"PASS ({len(SCENARIOS)} scenarios)" if not FAIL_LINES
                        else f"FAIL ({len(FAIL_LINES)}): " + "; ".join(FAIL_LINES)))
    return 1 if FAIL_LINES else 0


if __name__ == "__main__":
    sys.exit(main())
