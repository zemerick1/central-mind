"""HTTP 429 retry, pacing, and cross-process hold tests. Loopback only."""

import hashlib
import json
import subprocess
import sys
import threading
import textwrap
import time
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from centralmind.rate_limit import (
    hold_file_path,
    host_from_base_url,
    record_hold,
)
from centralmind.sandbox import DenoSandbox

TOKEN = "super-secret-token-xyz"


class _Handler(BaseHTTPRequestHandler):
    def _handle(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length:
            self.rfile.read(length)
        now = time.monotonic()
        with self.server.lock:
            self.server.arrivals.append((self.command, now, self.path))
            if self.server.responses:
                item = self.server.responses.pop(0)
            else:
                item = self.server.default
        if callable(item):
            item = item(self)
        status, headers, body = item
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

    def log_message(self, fmt, *args):
        return


@pytest.fixture
def deno_path():
    home = Path.home()
    deno = home / ".deno" / "bin" / "deno"
    if deno.exists():
        return str(deno)
    import shutil
    found = shutil.which("deno")
    if found:
        return found
    pytest.skip("Deno not found")


@pytest.fixture
def api_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.responses = []
    server.arrivals = []
    server.lock = threading.Lock()
    server.default = (200, [], '{"ok":true}')
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _sandbox(deno_path, api_server, **kwargs):
    port = api_server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    return DenoSandbox(
        deno_path=deno_path,
        timeout=kwargs.get("timeout", 15),
        api_mode=kwargs.get("api_mode", "readonly"),
        rate_limit=0,
        api_host="127.0.0.1",
        base_url=base,
        client_name=kwargs.get("client_name", "central"),
        verify_ssl=False,
    )


def _queue(server, *items):
    server.responses.extend(items)


def _resp(status, headers, body):
    return (status, headers, body)


def _count(server):
    with server.lock:
        return len(server.arrivals)


def _times(server):
    with server.lock:
        return [t for _m, t, _p in server.arrivals]


def _digest(path: str) -> str:
    return hashlib.sha256(path.encode("utf-8")).hexdigest()


def _get(path: str) -> str:
    return f"""async () => {{
        return await central.request({{path: {json.dumps(path)}}});
    }}"""


GET_ONE = """async () => {
    return await central.request({path: "/t"});
}"""

MIST_GET = """async () => {
    return await mist.request({path: "/t"});
}"""


@pytest.mark.asyncio
async def test_get_retries_after_retry_after(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    _queue(
        api_server,
        _resp(429, [("Retry-After", "1")], '{"err":"slow"}'),
        _resp(200, [], '{"ok":true}'),
    )
    sandbox = _sandbox(deno_path, api_server, timeout=15)
    result = await sandbox.run_execute(GET_ONE, TOKEN)
    assert result.get("ok") is True, result
    assert _count(api_server) == 2


@pytest.mark.asyncio
async def test_get_retries_when_retry_after_missing(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    _queue(
        api_server,
        _resp(429, [], "slow"),
        _resp(200, [], '{"ok":true}'),
    )
    sandbox = _sandbox(deno_path, api_server, timeout=15)
    result = await sandbox.run_execute(GET_ONE, TOKEN)
    assert result.get("ok") is True, result
    assert _count(api_server) == 2


@pytest.mark.asyncio
async def test_get_does_not_wait_when_retry_exceeds_timeout(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    _queue(api_server, _resp(429, [("Retry-After", "600")], "later"))
    sandbox = _sandbox(deno_path, api_server, timeout=8)
    started = time.monotonic()
    result = await sandbox.run_execute(GET_ONE, TOKEN)
    elapsed = time.monotonic() - started
    assert elapsed < 3, elapsed
    assert _count(api_server) == 1
    assert "Retry-After: 600" in result["error"]
    assert "wait 600s" in result["error"]


@pytest.mark.asyncio
async def test_post_not_retried(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    _queue(api_server, _resp(429, [("Retry-After", "1")], "nope"))
    sandbox = _sandbox(deno_path, api_server, timeout=10, api_mode="readwrite")
    code = """async () => {
        return await central.request({method: "POST", path: "/t", body: {a: 1}});
    }"""
    result = await sandbox.run_execute(code, TOKEN)
    assert _count(api_server) == 1
    assert "wait 1s" in result["error"]


@pytest.mark.asyncio
async def test_readonly_show_post_not_retried(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    _queue(api_server, _resp(429, [("Retry-After", "1")], "nope"))
    sandbox = _sandbox(deno_path, api_server, timeout=10, api_mode="readonly_show")
    code = """async () => {
        return await central.request({
            method: "POST",
            path: "/network-troubleshooting/v1/cx/SG03KN5092/showCommands",
            body: {commands: ["show interface 1/1/15 error-statistics"]}
        });
    }"""
    result = await sandbox.run_execute(code, TOKEN)
    assert _count(api_server) == 1, result
    assert "wait 1s" in result["error"]


@pytest.mark.asyncio
async def test_same_endpoint_held_across_runs(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    _queue(api_server, _resp(429, [("Retry-After", "30")], "later"))
    sandbox = _sandbox(deno_path, api_server, timeout=6)
    first = await sandbox.run_execute(_get("/a"), TOKEN)
    assert "Retry-After: 30" in first["error"]
    assert _count(api_server) == 1
    second = await sandbox.run_execute(_get("/a"), TOKEN)
    assert "hold active" in second["error"]
    assert "request not sent" in second["error"]
    assert "GET /a " in second["error"]
    fresh = _sandbox(deno_path, api_server, timeout=6)
    third = await fresh.run_execute(_get("/a"), TOKEN)
    assert "hold active" in third["error"]
    assert "request not sent" in third["error"]
    assert _count(api_server) == 1


@pytest.mark.asyncio
async def test_different_endpoint_not_held(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    _queue(
        api_server,
        _resp(429, [("Retry-After", "30")], "later"),
        _resp(200, [], '{"ok":true}'),
        _resp(200, [], '{"ok":true}'),
    )
    sandbox = _sandbox(deno_path, api_server, timeout=8)
    code = """async () => {
        const out = {};
        try { out.a = await central.request({path: "/a"}); }
        catch (e) { out.a = e.message; }
        try { out.b = await central.request({path: "/b"}); }
        catch (e) { out.b = e.message; }
        return out;
    }"""
    first = await sandbox.run_execute(code, TOKEN)
    assert "Retry-After: 30" in first["a"]
    assert first["b"].get("ok") is True, first
    assert _count(api_server) == 2
    later = await sandbox.run_execute(code, TOKEN)
    assert "hold active" in later["a"]
    assert "request not sent" in later["a"]
    assert later["b"].get("ok") is True, later
    assert _count(api_server) == 3


@pytest.mark.asyncio
async def test_query_string_shares_path_hold(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    _queue(api_server, _resp(429, [("Retry-After", "30")], "later"))
    sandbox = _sandbox(deno_path, api_server, timeout=6)
    first = await sandbox.run_execute(_get("/a"), TOKEN)
    assert "429" in first["error"]
    second = await sandbox.run_execute(_get("/a?limit=5"), TOKEN)
    assert "hold active" in second["error"]
    assert "request not sent" in second["error"]
    assert "limit=5" not in second["error"]
    assert _count(api_server) == 1


@pytest.mark.asyncio
async def test_get_hold_does_not_block_post(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    _queue(
        api_server,
        _resp(429, [("Retry-After", "30")], "later"),
        _resp(200, [], '{"ok":true}'),
    )
    sandbox = _sandbox(deno_path, api_server, timeout=8, api_mode="readwrite")
    code = """async () => {
        let getError = "";
        try { await central.request({path: "/a"}); }
        catch (e) { getError = e.message; }
        const posted = await central.request({method: "POST", path: "/a", body: {a: 1}});
        return {getError, posted};
    }"""
    result = await sandbox.run_execute(code, TOKEN)
    assert "429" in result["getError"]
    assert result["posted"].get("ok") is True, result
    assert _count(api_server) == 2
    again = await sandbox.run_execute(
        """async () => await central.request({method: "POST", path: "/a", body: {a: 1}})""",
        TOKEN,
    )
    assert again.get("ok") is True, again
    assert _count(api_server) == 3


@pytest.mark.asyncio
async def test_other_platform_and_host_unaffected(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    other = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    other.responses = []
    other.arrivals = []
    other.lock = threading.Lock()
    other.default = (200, [], '{"ok":true}')
    thread = threading.Thread(target=other.serve_forever, daemon=True)
    thread.start()
    try:
        _queue(api_server, _resp(429, [("Retry-After", "30")], "later"))
        _queue(other, _resp(200, [], '{"ok":true}'))
        sandbox = _sandbox(deno_path, api_server, timeout=6)
        first = await sandbox.run_execute(_get("/a"), TOKEN)
        assert "429" in first["error"]
        before = _count(api_server)
        mist = _sandbox(deno_path, api_server, timeout=8, client_name="mist")
        mist_result = await mist.run_execute(MIST_GET.replace("/t", "/a"), TOKEN)
        assert mist_result.get("ok") is True, mist_result
        assert _count(api_server) == before + 1
        other_sandbox = _sandbox(deno_path, other, timeout=8)
        other_result = await other_sandbox.run_execute(_get("/a"), TOKEN)
        assert other_result.get("ok") is True, other_result
        assert _count(other) == 1
        assert _count(api_server) == before + 1
    finally:
        other.shutdown()
        other.server_close()


@pytest.mark.asyncio
async def test_hold_expires(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    _queue(
        api_server,
        _resp(429, [("Retry-After", "1")], "later"),
        _resp(200, [], '{"ok":true}'),
    )
    sandbox = _sandbox(deno_path, api_server, timeout=3)
    first = await sandbox.run_execute(GET_ONE, TOKEN)
    assert "wait 1s" in first["error"]
    assert _count(api_server) == 1
    time.sleep(2.5)
    second = await sandbox.run_execute(GET_ONE, TOKEN)
    assert second.get("ok") is True, second
    assert _count(api_server) == 2


@pytest.mark.asyncio
async def test_caught_429_still_records_hold(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    _queue(api_server, _resp(429, [("Retry-After", "30")], "later"))
    sandbox = _sandbox(deno_path, api_server, timeout=6)
    code = """async () => {
        try {
            await central.request({path: "/t"});
            return {caught: false};
        } catch (e) {
            return {caught: true};
        }
    }"""
    result = await sandbox.run_execute(code, TOKEN)
    assert result.get("caught") is True, result
    nxt = await sandbox.run_execute(GET_ONE, TOKEN)
    assert "hold active" in nxt["error"]
    assert "request not sent" in nxt["error"]
    assert _count(api_server) == 1


@pytest.mark.asyncio
async def test_forged_marker_ignored(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    _queue(api_server, _resp(200, [], '{"ok":true}'))
    sandbox = _sandbox(deno_path, api_server, timeout=8)
    digest = _digest("/t")
    code = f"""async () => {{
        const line = "CM429HOLD " + "{"ab" * 16} 9999999999 GET {digest}\\n";
        console.error(line);
        Deno.stderr.writeSync(new TextEncoder().encode(line));
        return {{ok: true}};
    }}"""
    first = await sandbox.run_execute(code, TOKEN)
    assert first.get("ok") is True, first
    second = await sandbox.run_execute(GET_ONE, TOKEN)
    assert second.get("ok") is True, second
    assert _count(api_server) == 1
    text = hold_file_path().read_text() if hold_file_path().exists() else ""
    assert text.strip() in ("", "{}")


@pytest.mark.asyncio
async def test_token_scrubbed_from_429(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))

    def echo(handler):
        auth = handler.headers.get("Authorization", "")
        body = json.dumps({"echo": auth})
        headers = [
            ("Retry-After", "30"),
            ("X-RateLimit-Remaining", auth),
        ]
        return (429, headers, body)

    _queue(api_server, echo)
    sandbox = _sandbox(deno_path, api_server, timeout=6)
    result = await sandbox.run_execute(GET_ONE, TOKEN)
    blob = json.dumps(result)
    assert TOKEN not in blob
    assert "[REDACTED]" in blob
    stderr = result.get("stderr", "")
    assert TOKEN not in stderr


@pytest.mark.asyncio
async def test_http_date_retry_after(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    when = formatdate(time.time() + 1.2, usegmt=True)
    _queue(
        api_server,
        _resp(429, [("Retry-After", when)], "soon"),
        _resp(200, [], '{"ok":true}'),
    )
    sandbox = _sandbox(deno_path, api_server, timeout=15)
    result = await sandbox.run_execute(GET_ONE, TOKEN)
    assert result.get("ok") is True, result
    assert _count(api_server) == 2


@pytest.mark.asyncio
async def test_non_json_error_bodies(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    _queue(
        api_server,
        _resp(500, [], "plain-500"),
        _resp(429, [("Retry-After", "30")], "plain-429"),
    )
    sandbox = _sandbox(deno_path, api_server, timeout=6)
    code = """async () => {
        const errors = [];
        for (const path of ["/a", "/b"]) {
            try {
                await central.request({path});
            } catch (e) {
                errors.push(e.message);
            }
        }
        return {errors};
    }"""
    result = await sandbox.run_execute(code, TOKEN)
    errors = result["errors"]
    assert errors[0] == "API error 500: plain-500"
    assert errors[1].startswith("API error 429:")
    assert "plain-429" in errors[1]
    assert "Retry-After: 30" in errors[1]


@pytest.mark.asyncio
async def test_rate_limit_headers_allowlist(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    headers = [
        ("Retry-After", "30"),
        ("X-RateLimit-Remaining", "7"),
        ("X-Secret-Header", "topsecret-xyz"),
    ]
    _queue(api_server, _resp(429, headers, "body-text"))
    sandbox = _sandbox(deno_path, api_server, timeout=6)
    result = await sandbox.run_execute(GET_ONE, TOKEN)
    message = result["error"]
    assert "x-ratelimit-remaining=7" in message
    assert "topsecret-xyz" not in message
    assert "x-secret-header" not in message.lower()


@pytest.mark.asyncio
async def test_json_error_keeps_legacy_format(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    _queue(api_server, _resp(404, [], '{"detail":"missing"}'))
    sandbox = _sandbox(deno_path, api_server, timeout=8)
    result = await sandbox.run_execute(GET_ONE, TOKEN)
    assert result["error"] == 'API error 404: {"detail":"missing"}'


@pytest.mark.asyncio
async def test_central_pacing(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    api_server.default = (200, [], '{"ok":true}')
    sandbox = _sandbox(deno_path, api_server, timeout=15)
    code = """async () => {
        const results = await Promise.all([1,2,3,4,5].map(() => central.request({path: "/t"})));
        return results.length;
    }"""
    result = await sandbox.run_execute(code, TOKEN)
    assert result == 5, result
    times = sorted(_times(api_server))
    assert len(times) == 5
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert all(g >= 0.10 for g in gaps), gaps
    assert times[-1] - times[0] >= 0.40


@pytest.mark.asyncio
async def test_mist_not_paced(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    api_server.default = (200, [], '{"ok":true}')
    sandbox = _sandbox(deno_path, api_server, timeout=15, client_name="mist")
    code = """async () => {
        const results = await Promise.all([1,2,3,4,5].map(() => mist.request({path: "/t"})));
        return results.length;
    }"""
    result = await sandbox.run_execute(code, TOKEN)
    assert result == 5, result
    times = sorted(_times(api_server))
    assert len(times) == 5
    assert times[-1] - times[0] < 0.30, times


@pytest.mark.asyncio
async def test_parallel_429_reports_429(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    api_server.default = (429, [("Retry-After", "600")], "later")
    sandbox = _sandbox(deno_path, api_server, timeout=8)
    code = """async () => {
        return await Promise.all([1,2,3,4,5].map(async () => {
            try {
                await central.request({path: "/t"});
                return "ok";
            } catch (e) {
                return e.message;
            }
        }));
    }"""
    result = await sandbox.run_execute(code, TOKEN)
    assert isinstance(result, list) and len(result) == 5
    assert all("429" in item for item in result), result
    assert _count(api_server) < 5


@pytest.mark.asyncio
async def test_hold_file_robustness(deno_path, api_server, monkeypatch, tmp_path):
    hold = tmp_path / "centralmind" / "rate_limit_holds.json"
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(hold))
    hold.parent.mkdir(parents=True, exist_ok=True)
    hold.write_text("{not-json")
    _queue(api_server, _resp(200, [], '{"ok":true}'))
    sandbox = _sandbox(deno_path, api_server, timeout=8)
    result = await sandbox.run_execute(GET_ONE, TOKEN)
    assert result.get("ok") is True, result

    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(blocker / "holds.json"))
    result = await sandbox.run_execute(GET_ONE, TOKEN)
    assert result.get("ok") is True, result

    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(hold))
    now = time.time()
    path_hash = _digest("/x")
    record_hold("central", "h1", "GET", path_hash, now + 100)
    record_hold("central", "h1", "GET", path_hash, now + 10)
    record_hold("mist", "h1", "GET", path_hash, now + 5)
    record_hold("central", "h2", "POST", path_hash, now + 7)
    data = json.loads(hold.read_text())
    assert data[f"central|h1|GET|{path_hash}"] >= now + 99
    assert data[f"mist|h1|GET|{path_hash}"] >= now + 4
    assert data[f"central|h2|POST|{path_hash}"] >= now + 6

    port = api_server.server_address[1]
    host = host_from_base_url(f"http://127.0.0.1:{port}")
    record_hold("central", host, "GET", _digest("/t"), time.time() + 60)
    blocked = await sandbox.run_execute(GET_ONE, TOKEN)
    assert "hold active" in blocked["error"]
    assert "request not sent" in blocked["error"]
    before = _count(api_server)
    mist = _sandbox(deno_path, api_server, timeout=8, client_name="mist")
    ok = await mist.run_execute(MIST_GET, TOKEN)
    assert ok.get("ok") is True, ok
    assert _count(api_server) == before + 1


@pytest.mark.asyncio
async def test_hold_file_has_no_token(deno_path, api_server, monkeypatch, tmp_path):
    hold = tmp_path / "holds.json"
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(hold))
    path = "/devices-unique-path"
    _queue(api_server, _resp(429, [("Retry-After", "30")], TOKEN))
    sandbox = _sandbox(deno_path, api_server, timeout=6)
    result = await sandbox.run_execute(_get(path + "?q=secret-query"), TOKEN)
    assert "429" in result["error"]
    text = hold.read_text()
    assert TOKEN not in text
    assert "Authorization" not in text
    assert path not in text
    assert "secret-query" not in text
    data = json.loads(text)
    assert f"GET|{_digest(path)}" in next(iter(data))


@pytest.mark.asyncio
async def test_hold_blocks_fresh_python_process(deno_path, api_server, monkeypatch, tmp_path):
    hold = tmp_path / "holds.json"
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(hold))
    port = api_server.server_address[1]
    host = host_from_base_url(f"http://127.0.0.1:{port}")
    record_hold("central", host, "GET", _digest("/t"), time.time() + 60)
    _queue(api_server, _resp(200, [], '{"ok":true}'))
    before = _count(api_server)
    script = textwrap.dedent(
        """
        import asyncio, json, os, sys
        from centralmind.sandbox import DenoSandbox

        async def main():
            port, hold, deno = sys.argv[1:]
            os.environ["CENTRALMIND_RATE_LIMIT_HOLD_FILE"] = hold
            sandbox = DenoSandbox(
                deno_path=deno,
                timeout=6,
                rate_limit=0,
                api_host="127.0.0.1",
                base_url=f"http://127.0.0.1:{port}",
                client_name="central",
                verify_ssl=False,
            )
            result = await sandbox.run_execute(
                "async () => await central.request({path: '/t'})",
                "subprocess-token",
            )
            json.dump(result, sys.stdout)

        asyncio.run(main())
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, str(port), str(hold), deno_path],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert "hold active" in result["error"]
    assert "request not sent" in result["error"]
    assert "Deno not started" not in result["error"]
    assert _count(api_server) == before


def _arrivals(server):
    with server.lock:
        return list(server.arrivals)


@pytest.mark.asyncio
async def test_second_get_waits_out_in_run_hold(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    _queue(
        api_server,
        _resp(429, [("Retry-After", "1")], "later"),
        _resp(200, [], '{"ok":true}'),
        _resp(200, [], '{"ok":true}'),
    )
    sandbox = _sandbox(deno_path, api_server, timeout=15)
    code = """async () => {
        const first = central.request({path: "/a"});
        await new Promise((r) => setTimeout(r, 200));
        const second = central.request({path: "/a"});
        const results = await Promise.all([first, second]);
        return results;
    }"""
    result = await sandbox.run_execute(code, TOKEN)
    assert isinstance(result, list) and len(result) == 2, result
    assert result[0].get("ok") is True, result
    assert result[1].get("ok") is True, result
    arrivals = _arrivals(api_server)
    assert len(arrivals) == 3, arrivals
    assert all(path == "/a" for _m, _t, path in arrivals)
    t0 = arrivals[0][1]
    assert all(t - t0 >= 0.85 for _m, t, _p in arrivals[1:]), arrivals


@pytest.mark.asyncio
async def test_other_endpoint_during_in_run_wait(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    _queue(
        api_server,
        _resp(429, [("Retry-After", "1")], "later"),
        _resp(200, [], '{"ok":true}'),
        _resp(200, [], '{"ok":true}'),
    )
    sandbox = _sandbox(deno_path, api_server, timeout=15)
    code = """async () => {
        const held = central.request({path: "/a"});
        await new Promise((r) => setTimeout(r, 200));
        const other = await central.request({path: "/b"});
        const first = await held;
        return {other, first};
    }"""
    result = await sandbox.run_execute(code, TOKEN)
    assert result["other"].get("ok") is True, result
    assert result["first"].get("ok") is True, result
    arrivals = _arrivals(api_server)
    assert [item[0] for item in arrivals].count("GET") == 3
    first_a = next(t for _m, t, path in arrivals if path == "/a")
    b_time = next(t for _m, t, path in arrivals if path == "/b")
    later_a = [t for _m, t, path in arrivals if path == "/a" and t > first_a]
    assert later_a, arrivals
    assert b_time - first_a < 0.7, arrivals
    assert min(later_a) - first_a >= 0.85, arrivals


@pytest.mark.asyncio
async def test_post_429_holds_same_method_only(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(tmp_path / "holds.json"))
    _queue(
        api_server,
        _resp(429, [("Retry-After", "30")], "later"),
        _resp(200, [], '{"ok":true}'),
    )
    sandbox = _sandbox(deno_path, api_server, timeout=8, api_mode="readwrite")
    code = """async () => {
        const out = {};
        try {
            await central.request({method: "POST", path: "/a", body: {a: 1}});
        } catch (e) {
            out.post1 = e.message;
        }
        try {
            await central.request({method: "POST", path: "/a", body: {a: 1}});
        } catch (e) {
            out.post2 = e.message;
        }
        out.get = await central.request({path: "/a"});
        return out;
    }"""
    result = await sandbox.run_execute(code, TOKEN)
    assert "Retry-After: 30" in result["post1"]
    assert "hold active" in result["post2"]
    assert "POST /a " in result["post2"]
    assert "request not sent" in result["post2"]
    assert result["get"].get("ok") is True, result
    arrivals = _arrivals(api_server)
    assert [(m, p) for m, _t, p in arrivals] == [("POST", "/a"), ("GET", "/a")]


@pytest.mark.asyncio
async def test_encoder_spy_cannot_see_nonce(deno_path, api_server, monkeypatch, tmp_path):
    hold = tmp_path / "holds.json"
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(hold))
    _queue(api_server, _resp(429, [("Retry-After", "30")], "later"))
    sandbox = _sandbox(deno_path, api_server, timeout=8)
    forged = "ab" * 32
    code = f"""async () => {{
        const seen = [];
        const orig = TextEncoder.prototype.encode;
        TextEncoder.prototype.encode = function(value) {{
            seen.push(String(value));
            return orig.call(this, value);
        }};
        globalThis.TextEncoder = class SpyEncoder extends TextEncoder {{
            encode(value) {{
                seen.push(String(value));
                return orig.call(this, value);
            }}
        }};
        let message = "";
        try {{
            await central.request({{path: "/a"}});
        }} catch (e) {{
            message = e.message;
        }}
        console.error("CM429HOLD {'ab' * 16} 9999999999 GET {forged}");
        return {{seen: seen.join("\\n"), message}};
    }}"""
    result = await sandbox.run_execute(code, TOKEN)
    assert "429" in result["message"]
    assert TOKEN not in result["seen"]
    assert "CM429HOLD" not in result["seen"]
    text = hold.read_text()
    assert forged not in text
    assert _digest("/a") in text
    assert _count(api_server) == 1
    nxt = await sandbox.run_execute(_get("/a"), TOKEN)
    assert "hold active" in nxt["error"]
    assert "request not sent" in nxt["error"]
    assert _count(api_server) == 1


@pytest.mark.asyncio
async def test_missing_home_does_not_break_calls(deno_path, api_server, monkeypatch, tmp_path):
    monkeypatch.delenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)

    def _no_home():
        raise RuntimeError("no home directory")

    monkeypatch.setattr("centralmind.rate_limit.Path.home", _no_home)
    _queue(api_server, _resp(200, [], '{"ok":true}'))
    sandbox = _sandbox(deno_path, api_server, timeout=8)
    result = await sandbox.run_execute(GET_ONE, TOKEN)
    assert result.get("ok") is True, result
    assert _count(api_server) == 1
