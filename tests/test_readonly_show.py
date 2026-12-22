"""Tests for the opt-in readonly_show API mode."""

import json
from pathlib import Path

import pytest

from centralmind.config import ServerConfig
from centralmind.sandbox import DenoSandbox

SHOW_PREFIXES = ("aos-s", "aps", "cx", "gateways")
SERIAL = "SG03KN5092"
VALID_CMD = "show interface 1/1/15 error-statistics"


def _show_path(prefix: str) -> str:
    return f"/network-troubleshooting/v1/{prefix}/{SERIAL}/showCommands"


@pytest.fixture
def deno_path():
    """Get path to Deno binary."""
    home = Path.home()
    deno_in_home = home / ".deno" / "bin" / "deno"
    if deno_in_home.exists():
        return str(deno_in_home)
    import shutil
    deno_in_path = shutil.which("deno")
    if deno_in_path:
        return deno_in_path
    pytest.skip("Deno not found")


def _sandbox(deno_path, api_mode):
    return DenoSandbox(
        deno_path=deno_path,
        timeout=5,
        api_mode=api_mode,
        api_host="127.0.0.1",
    )


async def _exec(sandbox, js: str):
    return await sandbox.run_execute(js, "test-token", api_host="127.0.0.1")


class TestReadonlyShowConfig:
    def test_default_config_api_mode_is_readonly(self):
        assert ServerConfig.model_fields["centralmind_api_mode"].default == "readonly"

    def test_unknown_mode_rejected(self, deno_path):
        with pytest.raises(ValueError, match="Invalid api_mode"):
            DenoSandbox(deno_path=deno_path, api_mode="not-a-mode")

    def test_readonly_show_accepted(self, deno_path):
        sandbox = _sandbox(deno_path, "readonly_show")
        assert sandbox.api_mode == "readonly_show"
        assert sandbox.allowed_methods == ["GET", "POST"]


class TestReadonlyShowPolicy:
    @pytest.mark.asyncio
    async def test_readonly_rejects_show_post(self, deno_path):
        sandbox = _sandbox(deno_path, "readonly")
        paths = json.dumps([_show_path(p) for p in SHOW_PREFIXES])
        body = json.dumps({"commands": [VALID_CMD]})
        result = await _exec(sandbox, f'''async () => {{
            const paths = {paths};
            const body = {body};
            const errors = [];
            for (const path of paths) {{
                try {{
                    await central.request({{method: "POST", path, body}});
                    errors.push(path + " allowed");
                }} catch (e) {{
                    if (!e.message.includes("not allowed")) errors.push(path + ": " + e.message);
                }}
            }}
            return {{errors}};
        }}''')
        assert result.get("errors") == []

    @pytest.mark.asyncio
    async def test_rejects_other_endpoints_and_methods(self, deno_path):
        sandbox = _sandbox(deno_path, "readonly_show")
        cases = [
            {"method": "POST", "path": f"/network-troubleshooting/v1/cx/{SERIAL}/reboot",
             "body": {"commands": [VALID_CMD]}},
            {"method": "POST", "path": "/network-monitoring/v1/switches/X/update-port",
             "body": {"commands": [VALID_CMD]}},
            {"method": "PUT", "path": _show_path("cx"), "body": {"commands": [VALID_CMD]}},
            {"method": "PATCH", "path": _show_path("cx"), "body": {"commands": [VALID_CMD]}},
            {"method": "DELETE", "path": _show_path("cx")},
        ]
        result = await _exec(sandbox, f'''async () => {{
            const cases = {json.dumps(cases)};
            const errors = [];
            for (const c of cases) {{
                try {{
                    await central.request(c);
                    errors.push(c.method + " " + c.path + " allowed");
                }} catch (e) {{
                    const msg = e.message;
                    const postBlocked = c.method === "POST" && msg.startsWith("readonly_show:");
                    const methodBlocked = c.method !== "POST" && msg.includes("not allowed");
                    if (!postBlocked && !methodBlocked) errors.push(c.method + " " + c.path + ": " + msg);
                }}
            }}
            return {{errors}};
        }}''')
        assert result.get("errors") == [], result

    @pytest.mark.asyncio
    async def test_rejects_path_bypasses(self, deno_path):
        sandbox = _sandbox(deno_path, "readonly_show")
        good = _show_path("cx")
        paths = [
            "/network-troubleshooting/v1/cx/../" + SERIAL + "/showCommands",
            "/network-troubleshooting/v1/cx/%2e%2e/" + SERIAL + "/showCommands",
            "/network-troubleshooting/v1/cx/%2f" + SERIAL + "/showCommands",
            "/network-troubleshooting/v1/cx/%5c" + SERIAL + "/showCommands",
            "/network-troubleshooting\\v1\\cx\\" + SERIAL + "\\showCommands",
            "//network-troubleshooting/v1/cx/" + SERIAL + "/showCommands",
            "https://evil.example/network-troubleshooting/v1/cx/" + SERIAL + "/showCommands",
            good + "?x=1",
            good + "#frag",
            good + "/",
            f"/network-troubleshooting/v1/cx/{SERIAL}/showCommands/async-operations/1",
            f"/network-troubleshooting/v1/switches/{SERIAL}/showCommands",
            f"/network-troubleshooting/v1/cx/{SERIAL}/SHOWCOMMANDS",
            f"network-troubleshooting/v1/cx/{SERIAL}/showCommands",
        ]
        body = json.dumps({"commands": [VALID_CMD]})
        result = await _exec(sandbox, f'''async () => {{
            const paths = {json.dumps(paths)};
            const body = {body};
            const errors = [];
            for (const path of paths) {{
                try {{
                    await central.request({{method: "POST", path, body}});
                    errors.push(path + " allowed");
                }} catch (e) {{
                    if (!e.message.startsWith("readonly_show:")) errors.push(path + ": " + e.message);
                }}
            }}
            return {{errors}};
        }}''')
        assert result.get("errors") == [], result

    @pytest.mark.asyncio
    async def test_rejects_bad_bodies(self, deno_path):
        sandbox = _sandbox(deno_path, "readonly_show")
        path = _show_path("cx")
        bodies = {
            "string body": "commands",
            "commands missing": {},
            "commands not array": {"commands": "show version"},
            "empty array": {"commands": []},
            "21 items": {"commands": ["show version"] * 21},
            "non-string item": {"commands": [1]},
            "empty string": {"commands": [""]},
            "configure": {"commands": ["configure terminal"]},
            "reload": {"commands": ["reload"]},
            "erase": {"commands": ["erase startup-config"]},
            "write": {"commands": ["write memory"]},
            "bare show": {"commands": ["show"]},
            "newline": {"commands": ["show version\nreload"]},
            "cr": {"commands": ["show version\r"]},
            "line separator": {"commands": ["show version\u2028reload"]},
            "paragraph separator": {"commands": ["show version\u2029reload"]},
            "next line": {"commands": ["show version\u0085reload"]},
            "nbsp": {"commands": ["show version\u00a0reload"]},
            "semicolon": {"commands": ["show version; reload"]},
            "and": {"commands": ["show version && reload"]},
            "pipe": {"commands": ["show version | include x"]},
            "redirect": {"commands": ["show version > /tmp/x"]},
            "dollar": {"commands": ["show version $(reload)"]},
            "backtick": {"commands": ["show version `reload`"]},
            "extra property": {"commands": [VALID_CMD], "extra": 1},
        }
        result = await _exec(sandbox, f'''async () => {{
            const path = {json.dumps(path)};
            const named = {json.dumps(bodies)};
            const errors = [];
            try {{
                await central.request({{method: "POST", path}});
                errors.push("missing body allowed");
            }} catch (e) {{
                if (!e.message.startsWith("readonly_show:")) errors.push("missing body: " + e.message);
            }}
            try {{
                await central.request({{method: "POST", path, body: null}});
                errors.push("null body allowed");
            }} catch (e) {{
                if (!e.message.startsWith("readonly_show:")) errors.push("null body: " + e.message);
            }}
            for (const [name, body] of Object.entries(named)) {{
                try {{
                    await central.request({{method: "POST", path, body}});
                    errors.push(name + " allowed");
                }} catch (e) {{
                    if (!e.message.startsWith("readonly_show:")) errors.push(name + ": " + e.message);
                }}
            }}
            return {{errors}};
        }}''')
        assert result.get("errors") == [], result

    @pytest.mark.asyncio
    async def test_allows_get_and_valid_show_posts(self, deno_path):
        sandbox = _sandbox(deno_path, "readonly_show")
        posts = [_show_path(p) for p in SHOW_PREFIXES]
        body = json.dumps({"commands": [VALID_CMD]})
        result = await _exec(sandbox, f'''async () => {{
            const posts = {json.dumps(posts)};
            const body = {body};
            const errors = [];
            const calls = [{{method: "GET", path: "/network-monitoring/v1/switches"}}];
            for (const path of posts) calls.push({{method: "POST", path, body}});
            for (const c of calls) {{
                try {{
                    await central.request(c);
                    errors.push(c.method + " " + c.path + ": allowed without error");
                }} catch (e) {{
                    if (!e.message.includes("fetch failed")) {{
                        errors.push(c.method + " " + c.path + ": " + e.message);
                    }}
                }}
            }}
            return {{errors}};
        }}''')
        assert result.get("errors") == [], result
