"""Deno sandbox for secure JavaScript code execution against Aruba Central API."""

import asyncio
import json
import logging
import os
import platform
import secrets
import signal
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .rate_limit import (
    embedded_holds,
    host_from_base_url,
    record_hold,
    strip_hold_markers,
)

IS_WINDOWS = platform.system() == "Windows"

logger = logging.getLogger(__name__)

# Maximum chars to log for stdout/stderr (security: prevent data leakage)
MAX_LOG_CHARS = 200


def _js_safe_string(value: str) -> str:
    """Safely encode a string for embedding in JavaScript source code."""
    return json.dumps(value)


def _truncate_for_log(text: str, max_chars: int = MAX_LOG_CHARS) -> str:
    """Truncate text for logging to prevent sensitive data leakage."""
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + f"... [truncated, {len(text)} total chars]"


def _scrub_token(text: str, token: str) -> str:
    """Remove API token from text to prevent leakage in errors/logs."""
    if not token:
        return text
    return text.replace(token, "[REDACTED]")


def _scrub_dict(d: Any, token: str) -> Any:
    """Recursively scrub token from all string values in a dict/list."""
    if not token:
        return d
    if isinstance(d, str):
        return _scrub_token(d, token)
    if isinstance(d, dict):
        return {k: _scrub_dict(v, token) for k, v in d.items()}
    if isinstance(d, list):
        return [_scrub_dict(item, token) for item in d]
    return d


def _apply_output_policy(
    stdout_text: str,
    stderr_text: str,
    token_to_scrub: Optional[str],
    hold_ctx: Optional[Tuple[str, str, str]],
) -> tuple[str, str]:
    """Scrub secrets, honor 429 hold markers, and keep the nonce out of output."""
    if token_to_scrub:
        stdout_text = _scrub_token(stdout_text, token_to_scrub)
        stderr_text = _scrub_token(stderr_text, token_to_scrub)
    if hold_ctx:
        nonce, platform, host = hold_ctx
        stderr_text, entries = strip_hold_markers(stderr_text, nonce)
        for method, path_hash, hold_until in entries:
            record_hold(platform, host, method, path_hash, hold_until)
        stdout_text = _scrub_token(stdout_text, nonce)
        stderr_text = _scrub_token(stderr_text, nonce)
    return stdout_text, stderr_text


# Valid API mode → allowed HTTP methods mapping
API_MODE_METHODS = {
    "readonly": ["GET"],
    "readonly_show": ["GET", "POST"],
    "readwrite": ["GET", "POST", "PUT", "PATCH"],
    "all": ["GET", "POST", "PUT", "PATCH", "DELETE"],
}


class DenoSandbox:
    """Secure sandbox for executing JavaScript code in Deno."""

    # Maximum output size (1MB) to prevent context flooding
    MAX_OUTPUT_BYTES = 1 * 1024 * 1024

    def __init__(
        self,
        deno_path: str,
        api_host: str = "internal.api.central.arubanetworks.com",
        timeout: int = 30,
        api_mode: str = "readonly",
        rate_limit: int = 30,
        max_concurrent: int = 5,
        obfuscated: bool = False,
        verify_ssl: bool = True,
        client_name: str = "central",
        auth_scheme: str = "Bearer",
        base_url: Optional[str] = None,
    ):
        """Initialize sandbox with path to Deno binary and security settings.
        
        Args:
            deno_path: Path to Deno binary
            api_host: API host for Deno network allowlist
            timeout: Max execution time in seconds
            api_mode: "readonly" (GET), "readonly_show" (GET + POST showCommands only),
                "readwrite" (GET+POST+PUT+PATCH), "all" (includes DELETE)
            rate_limit: Max executions per minute (0 = unlimited)
            max_concurrent: Max parallel Deno processes
            obfuscated: If True, inject de-obfuscation mapping so obfuscated
                paths are translated back to real API paths before fetch.
            verify_ssl: Whether to verify SSL certificates (default: True)
            client_name: The global variable name for the API client in the sandbox (e.g., 'central', 'mist')
            auth_scheme: The authorization header scheme (e.g., 'Bearer', 'Token')
            base_url: The full base URL for API requests (if different from https://api_host)
        """
        self.deno_path = deno_path
        self.api_host = api_host
        self.base_url = base_url
        self.timeout = timeout
        self.api_mode = api_mode
        self.allowed_methods = API_MODE_METHODS.get(api_mode, API_MODE_METHODS["readonly"])
        self.rate_limit = rate_limit
        self.max_concurrent = max_concurrent
        self.obfuscated = obfuscated
        self.verify_ssl = verify_ssl
        self.client_name = client_name
        self.auth_scheme = auth_scheme
        
        # Rate limiting state
        self._request_times: deque = deque()
        # Concurrency semaphore
        self._semaphore = asyncio.Semaphore(max_concurrent)
        
        # Verify Deno exists
        if not Path(deno_path).exists():
            raise FileNotFoundError(f"Deno not found at {deno_path}")
        
        # Validate api_mode
        if api_mode not in API_MODE_METHODS:
            raise ValueError(f"Invalid api_mode: {api_mode}. Must be one of: {list(API_MODE_METHODS.keys())}")
        
        logger.info(f"Sandbox initialized: api_mode={api_mode}, methods={self.allowed_methods}, "
                     f"rate_limit={rate_limit}/min, max_concurrent={max_concurrent}, "
                     f"obfuscated={obfuscated}")

    def _deobfuscation_js(self) -> str:
        """Return JS snippet to de-obfuscate paths, or empty string if not obfuscated."""
        if not self.obfuscated:
            return ""
        from .obfuscator import generate_deobfuscation_js
        return generate_deobfuscation_js()

    def _readonly_show_guard_js(self) -> str:
        """POST path and body policy, injected only in readonly_show mode."""
        if self.api_mode != "readonly_show":
            return ""
        return r"""
      if (upperMethod === "POST") {
        const badPath = typeof path !== "string" || path.length < 2
          || path[0] !== "/" || path[1] === "/";
        if (badPath) {
          throw new Error("readonly_show: path must be a string starting with a single /");
        }
        const forbidden = path.includes("..") || path.includes("\\")
          || path.includes("%") || path.includes("?") || path.includes("#");
        if (forbidden) {
          throw new Error("readonly_show: path contains forbidden characters");
        }
        for (let i = 0; i < path.length; i++) {
          const code = path.charCodeAt(i);
          if (code <= 0x20 || code === 0x7f) {
            throw new Error("readonly_show: path contains whitespace or control characters");
          }
        }
        if (url.origin !== new URL(_baseUrl).origin) {
          throw new Error("readonly_show: request origin does not match the API base URL");
        }
        const showPath = /^\/network-troubleshooting\/v1\/(cx|aps|aos-s|gateways)\/[A-Za-z0-9]+\/showCommands$/;
        if (!showPath.test(url.pathname)) {
          throw new Error("readonly_show: POST is only allowed for showCommands paths");
        }
        const plainBody = body !== null && typeof body === "object"
          && !Array.isArray(body) && Object.getPrototypeOf(body) === Object.prototype;
        if (!plainBody) {
          throw new Error("readonly_show: body must be a plain object");
        }
        const bodyKeys = Object.keys(body);
        const exactKeys = bodyKeys.length === 1 && bodyKeys[0] === "commands"
          && Object.getOwnPropertySymbols(body).length === 0;
        if (!exactKeys) {
          throw new Error("readonly_show: body keys must be exactly [\"commands\"]");
        }
        const commands = body.commands;
        if (!Array.isArray(commands) || commands.length < 1 || commands.length > 20) {
          throw new Error("readonly_show: commands must be an array of 1 to 20 strings");
        }
        for (const element of commands) {
          if (typeof element !== "string") {
            throw new Error("readonly_show: each command must be a string");
          }
          for (let i = 0; i < element.length; i++) {
            const code = element.charCodeAt(i);
            if (code < 0x20 || code > 0x7e) {
              throw new Error("readonly_show: command contains a non-ASCII or non-printable character");
            }
          }
          if (/[;|&`$><]/.test(element)) {
            throw new Error("readonly_show: command contains a forbidden character");
          }
          const c = element.trim();
          if (!/^show\b.+/i.test(c)) {
            throw new Error("readonly_show: each command must be a show command with arguments");
          }
        }
      }
"""

    def _check_rate_limit(self) -> Optional[str]:
        """Check if rate limit is exceeded. Returns error message or None."""
        if self.rate_limit <= 0:
            return None
        
        now = time.monotonic()
        # Remove entries older than 60 seconds
        while self._request_times and (now - self._request_times[0]) > 60:
            self._request_times.popleft()
        
        if len(self._request_times) >= self.rate_limit:
            oldest = self._request_times[0]
            wait_seconds = 60 - (now - oldest)
            return (f"Rate limit exceeded ({self.rate_limit} requests/minute). "
                    f"Try again in {wait_seconds:.0f} seconds.")
        
        self._request_times.append(now)
        return None

    async def _run_deno(
        self,
        js_code: str,
        args: list[str],
        stdin_data: bytes = None,
        token_to_scrub: str = None,
        hold_ctx: Optional[Tuple[str, str, str]] = None,
    ) -> Dict[str, Any]:
        """Run JavaScript code in Deno with specified arguments.
        
        Args:
            js_code: JavaScript code to execute
            args: Deno command line arguments
            stdin_data: Optional data to pipe to stdin (for secure token passing)
            token_to_scrub: Optional token to scrub from all output (security)
            hold_ctx: Optional (nonce, platform, host) for 429 hold markers
        """
        # Check rate limit
        rate_error = self._check_rate_limit()
        if rate_error:
            return {"error": rate_error}
        
        # Acquire concurrency semaphore
        async with self._semaphore:
            return await self._run_deno_inner(
                js_code, args, stdin_data, token_to_scrub, hold_ctx,
            )

    async def _run_deno_inner(
        self,
        js_code: str,
        args: list[str],
        stdin_data: bytes = None,
        token_to_scrub: str = None,
        hold_ctx: Optional[Tuple[str, str, str]] = None,
    ) -> Dict[str, Any]:
        """Inner Deno execution (after rate limit and concurrency checks)."""
        # BUG 2 FIX: Create temp file with secure permissions and write atomically
        # Write content in the same block to prevent TOCTOU race
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".js",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            # Set secure permissions BEFORE writing content (0o600 = owner read/write only)
            # Skip on Windows where POSIX chmod is not supported
            if not IS_WINDOWS:
                os.chmod(tmp_path, 0o600)
            # Write content in the same block (no TOCTOU race)
            tmp.write(js_code)
            tmp.flush()
        
        try:
            # Build Deno command with security flags:
            # --no-prompt: prevent interactive prompts
            # --v8-flags=--max-old-space-size=256: limit heap to 256MB (prevents memory exhaustion attacks)
            # Note: Dynamic imports are still possible but token remains in IIFE closure
            cmd = [
                self.deno_path,
                "run",
                "--no-prompt",
                "--v8-flags=--max-old-space-size=256",
            ]
            if not self.verify_ssl:
                cmd.append("--unsafely-ignore-certificate-errors")
            cmd.extend(args + [tmp_path])
            
            logger.debug(f"Running Deno: {' '.join(cmd)}")
            
            # Execute Deno with stdin pipe if we have data to send
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE if stdin_data else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            
            pid = process.pid
            
            # Wait with timeout
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(input=stdin_data),
                    timeout=self.timeout,
                )
            except asyncio.TimeoutError:
                # SIGTERM first
                process.kill()
                # Wait briefly for graceful termination
                try:
                    await asyncio.wait_for(process.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    # SIGKILL as fallback (cannot be caught)
                    try:
                        if IS_WINDOWS:
                            process.kill()  # On Windows, use process.kill() directly
                        else:
                            os.kill(pid, signal.SIGKILL)
                    except (ProcessLookupError, OSError):
                        pass  # Process already dead
                await process.wait()
                # A hold from a run killed by the timeout is not recorded.
                return {
                    "error": f"Execution timed out after {self.timeout} seconds",
                    "stderr": "",
                }
            
            # Decode output
            stdout_text = stdout.decode("utf-8")
            stderr_text = stderr.decode("utf-8")
            
            # Scrub token, consume 429 markers, and strip the per-run nonce
            # BEFORE any logging or processing.
            stdout_text, stderr_text = _apply_output_policy(
                stdout_text, stderr_text, token_to_scrub, hold_ctx,
            )
            
            # Log stderr if present (truncated for security)
            if stderr_text:
                logger.debug(f"Deno stderr: {_truncate_for_log(stderr_text)}")
            
            # Enforce output size limit to prevent context flooding
            if len(stdout_text) > self.MAX_OUTPUT_BYTES:
                return {
                    "error": f"Output too large ({len(stdout_text)} bytes, max {self.MAX_OUTPUT_BYTES}). "
                             "Filter or summarize results in your code before returning.",
                    "stderr": stderr_text,
                }
            
            # Parse the LAST line of stdout as JSON (ignore any prior console.log output)
            # The wrapper template always outputs the result as the final console.log
            stdout_lines = stdout_text.strip().splitlines()
            
            # Try to find valid JSON starting from the last line, working backwards
            # to handle pretty-printed JSON (multi-line)
            json_text = None
            for i in range(len(stdout_lines)):
                candidate = "\n".join(stdout_lines[i:])
                try:
                    json.loads(candidate)
                    json_text = candidate
                    break
                except json.JSONDecodeError:
                    continue
            
            if json_text is None:
                logger.error(f"No valid JSON found in Deno output")
                logger.error(f"stdout: {_truncate_for_log(stdout_text)}")
                result = {
                    "error": "No valid JSON in output",
                    "stderr": stderr_text,
                    "stdout": stdout_text[:500],
                }
                # Scrub result dict
                if token_to_scrub:
                    result = _scrub_dict(result, token_to_scrub)
                if hold_ctx:
                    result = _scrub_dict(result, hold_ctx[0])
                return result
            
            try:
                result = json.loads(json_text)
                # Scrub token from result dict
                if token_to_scrub:
                    result = _scrub_dict(result, token_to_scrub)
                if hold_ctx:
                    result = _scrub_dict(result, hold_ctx[0])
                return result
            except json.JSONDecodeError as e:
                logger.error(f"Failed to parse Deno output as JSON: {e}")
                logger.error(f"stdout: {_truncate_for_log(stdout_text)}")
                result = {
                    "error": f"Invalid JSON output: {str(e)}",
                    "stderr": stderr_text,
                    "stdout": stdout_text[:500],
                }
                # Scrub result dict
                if token_to_scrub:
                    result = _scrub_dict(result, token_to_scrub)
                if hold_ctx:
                    result = _scrub_dict(result, hold_ctx[0])
                return result
        
        finally:
            # Clean up temp file
            try:
                os.unlink(tmp_path)
            except Exception as e:
                logger.warning(f"Failed to delete temp file {tmp_path}: {e}")

    async def run_search(self, code: str, spec_path: str) -> Dict[str, Any]:
        """Execute JavaScript code with `spec` available as a global.
        
        Args:
            code: JavaScript async arrow function to execute
            spec_path: Path to the resolved OpenAPI spec JSON file
        
        Returns:
            Result of the function execution or error dict
        """
        # Verify spec file exists and get absolute path
        spec_file = Path(spec_path).resolve()
        if not spec_file.exists():
            return {
                "error": f"Spec file not found: {spec_path}",
                "stderr": "",
            }
        
        # Build JavaScript wrapper (use file:// URL for Deno)
        # On Windows, Path.resolve() gives C:\... which needs file:///C:/... format
        if IS_WINDOWS:
            spec_url = spec_file.as_uri()  # Properly handles drive letters
        else:
            spec_url = f"file://{spec_file}"
        js_template = f'''import spec from "{spec_url}" with {{ type: "json" }};

// Freeze output function so user code can't override it
const __output = console.log.bind(console);

const fn = {code};

try {{
  const result = await fn();
  __output(JSON.stringify(result, null, 2));
}} catch(e) {{
  __output(JSON.stringify({{error: e.message, stack: e.stack}}));
}}
'''
        
        # Deno permissions: deny network, allow read for spec only
        deno_args = [
            "--deny-net",
            f"--allow-read={spec_file}",
            "--deny-write",
            "--deny-env",
            "--deny-run",
        ]
        
        return await self._run_deno(js_template, deno_args)

    async def run_execute(
        self,
        code: str,
        api_token: str,
        api_host: Optional[str] = None,
        base_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Execute JavaScript code with the API client available.
        
        Args:
            code: JavaScript async arrow function to execute
            api_token: API authentication token
            api_host: Optional override for the API host (for dynamic targeting)
            base_url: Optional override for the base URL
        
        Returns:
            Result of the function execution or error dict
        """
        # BUG 5: Validate token (prevent header injection via \r\n)
        if not api_token or not api_token.strip():
            return {"error": "API token is empty"}
        if any(c in api_token for c in '\r\n\x00'):
            return {"error": "API token contains invalid characters"}
        
        target_host = api_host or self.api_host
        
        # If api_host was passed as a full URL, extract the hostname for --allow-net
        if "://" in target_host:
            from urllib.parse import urlparse
            parsed = urlparse(target_host)
            target_host = parsed.hostname or target_host

        target_base_url = base_url or self.base_url or f"https://{target_host}"
        rate_host = host_from_base_url(target_base_url)
        seeded_holds = json.dumps(embedded_holds(self.client_name, rate_host))

        # Per-run nonce so user code cannot forge a 429 hold marker. Stdin is
        # the nonce, a newline, then the token. Neither value is embedded in the JS source.
        hold_nonce = secrets.token_hex(16)
        # Sandbox deadline (epoch ms). GET retries must fit before this, with margin.
        deadline_ms = int(time.time() * 1000 + self.timeout * 1000)
        pace_enabled = "true" if self.client_name == "central" else "false"
        
        # Build JavaScript wrapper with API client
        # SECURITY: Token is passed via stdin, NOT embedded in source code
        safe_base_url = _js_safe_string(target_base_url)
        safe_platform = _js_safe_string(self.client_name)
        safe_host = _js_safe_string(rate_host)
        js_methods = json.dumps(self.allowed_methods)
        # IIFE pattern ensures _token is in closure scope, unreachable from user code
        js_template = f'''// Freeze output function so user code can't override it
const __output = console.log.bind(console);
// Captured before user code runs so a replaced Deno.stderr cannot drop hold markers.
const __errWrite = Deno.stderr.writeSync.bind(Deno.stderr);
const __paceEnabled = {pace_enabled};
const __deadlineMs = {deadline_ms};
const __platform = {safe_platform};
const __host = {safe_host};
// Missing, empty, negative, or unparseable Retry-After falls back to 1 second.
const __FALLBACK_WAIT_S = 1;
// Holds are capped at 3600s. The error text still reports the uncapped wait.
const __MAX_HOLD_S = 3600;
const __RETRY_MARGIN_S = 2;
const __MAX_GET_RETRIES = 2;
const __PACE_MS = 125;

// SECURITY: Token read and client object created inside IIFE
// _token and the hold nonce only exist in closure scope, inaccessible to user code
const {self.client_name} = await (async () => {{
  let __nonce = "";
  let _token = "";
  try {{
    const _raw = await new Response(Deno.stdin.readable).text();
    const _nl = _raw.indexOf("\\n");
    if (_nl === -1) {{
      _token = _raw;
    }} else {{
      __nonce = _raw.slice(0, _nl);
      _token = _raw.slice(_nl + 1);
    }}
  }} catch(e) {{
    __output(JSON.stringify({{error: "Failed to read authentication token: " + e.message}}));
    Deno.exit(1);
  }}

  const __holds = {seeded_holds};
  let __paceTail = Promise.resolve();
  let __nextStartMs = 0;

  function __rotr(x, n) {{
    return ((x >>> n) | (x << (32 - n))) >>> 0;
  }}

  function __sha256Hex(str) {{
    const K = new Uint32Array([
      0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
      0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
      0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
      0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
      0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
      0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
      0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
      0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
    ]);
    const msg = new TextEncoder().encode(str);
    const bitLen = msg.length * 8;
    const pad = (64 - ((msg.length + 9) % 64)) % 64;
    const buf = new Uint8Array(msg.length + 1 + pad + 8);
    buf.set(msg);
    buf[msg.length] = 0x80;
    const view = new DataView(buf.buffer);
    view.setUint32(buf.length - 8, Math.floor(bitLen / 0x100000000));
    view.setUint32(buf.length - 4, bitLen >>> 0);
    let h0 = 0x6a09e667, h1 = 0xbb67ae85, h2 = 0x3c6ef372, h3 = 0xa54ff53a;
    let h4 = 0x510e527f, h5 = 0x9b05688c, h6 = 0x1f83d9ab, h7 = 0x5be0cd19;
    const w = new Uint32Array(64);
    for (let i = 0; i < buf.length; i += 64) {{
      for (let t = 0; t < 16; t++) w[t] = view.getUint32(i + t * 4);
      for (let t = 16; t < 64; t++) {{
        const s0 = __rotr(w[t - 15], 7) ^ __rotr(w[t - 15], 18) ^ (w[t - 15] >>> 3);
        const s1 = __rotr(w[t - 2], 17) ^ __rotr(w[t - 2], 19) ^ (w[t - 2] >>> 10);
        w[t] = (w[t - 16] + s0 + w[t - 7] + s1) >>> 0;
      }}
      let a = h0, b = h1, c = h2, d = h3, e = h4, f = h5, g = h6, h = h7;
      for (let t = 0; t < 64; t++) {{
        const S1 = __rotr(e, 6) ^ __rotr(e, 11) ^ __rotr(e, 25);
        const ch = (e & f) ^ (~e & g);
        const t1 = (h + S1 + ch + K[t] + w[t]) >>> 0;
        const S0 = __rotr(a, 2) ^ __rotr(a, 13) ^ __rotr(a, 22);
        const maj = (a & b) ^ (a & c) ^ (b & c);
        const t2 = (S0 + maj) >>> 0;
        h = g; g = f; f = e; e = (d + t1) >>> 0; d = c; c = b; b = a; a = (t1 + t2) >>> 0;
      }}
      h0 = (h0 + a) >>> 0; h1 = (h1 + b) >>> 0; h2 = (h2 + c) >>> 0; h3 = (h3 + d) >>> 0;
      h4 = (h4 + e) >>> 0; h5 = (h5 + f) >>> 0; h6 = (h6 + g) >>> 0; h7 = (h7 + h) >>> 0;
    }}
    return [h0, h1, h2, h3, h4, h5, h6, h7].map((x) => x.toString(16).padStart(8, "0")).join("");
  }}

  function __normalisePath(pathname) {{
    let p = pathname || "/";
    if (p.length > 1 && p.endsWith("/")) p = p.slice(0, -1);
    return p;
  }}

  function __fmtSecs(n) {{
    if (!Number.isFinite(n)) return String(__FALLBACK_WAIT_S);
    const rounded = Math.round(n * 1000) / 1000;
    return String(rounded);
  }}

  // Retry-After is delta-seconds, or an HTTP-date (max(0, date-now) seconds).
  function __retryAfterSeconds(raRaw) {{
    if (raRaw === null || raRaw === undefined) return __FALLBACK_WAIT_S;
    const s = String(raRaw).trim();
    if (s === "") return __FALLBACK_WAIT_S;
    if (/^\\d+(\\.\\d+)?$/.test(s)) {{
      const n = Number(s);
      if (Number.isFinite(n) && n >= 0) return n;
    }}
    const when = Date.parse(s);
    if (!Number.isNaN(when)) {{
      return Math.max(0, (when - Date.now()) / 1000);
    }}
    return __FALLBACK_WAIT_S;
  }}

  function __rateLimitHeaderText(resp) {{
    const parts = [];
    for (const [name, value] of resp.headers) {{
      const n = String(name).toLowerCase();
      if (n.startsWith("ratelimit-") || n.startsWith("x-ratelimit-") || n.startsWith("x-rate-limit-")) {{
        parts.push(name + "=" + value);
      }}
    }}
    return parts.length ? parts.join(", ") : "none";
  }}

  function __format429(resp, bodyText, waitSec, raRaw) {{
    const raShown = (raRaw === null || raRaw === undefined || String(raRaw).trim() === "")
      ? "missing" : String(raRaw);
    return `API error 429: Retry-After: ${{raShown}}; wait ${{__fmtSecs(waitSec)}}s; `
      + `rate-limit headers: ${{__rateLimitHeaderText(resp)}}; body: ${{bodyText}}`;
  }}

  function __armHold(waitSec, method, pathHash) {{
    const capped = Math.min(Math.max(waitSec, 0), __MAX_HOLD_S);
    const untilSec = Date.now() / 1000 + capped;
    const key = method + "|" + pathHash;
    if (!(key in __holds) || untilSec > __holds[key]) __holds[key] = untilSec;
    try {{
      __errWrite(new TextEncoder().encode(
        `CM429HOLD ${{__nonce}} ${{untilSec}} ${{method}} ${{pathHash}}\\n`
      ));
    }} catch (_e) {{
      // Marker is best-effort; the in-run hold still applies.
    }}
  }}

  function __throwIfHeld(method, pathname, pathHash) {{
    const key = method + "|" + pathHash;
    const until = __holds[key];
    if (typeof until !== "number" || until <= Date.now() / 1000) return;
    const secs = Math.max(0, Math.ceil(until - Date.now() / 1000));
    throw new Error(
      `API error 429: rate-limit hold active for ${{method}} ${{pathname}} on ${{__platform}} ${{__host}}; `
      + `retry in ${{secs}}s (request not sent)`
    );
  }}

  function __pace() {{
    if (!__paceEnabled) return Promise.resolve();
    const run = __paceTail.then(async () => {{
      const now = Date.now();
      const startAt = Math.max(now, __nextStartMs);
      __nextStartMs = startAt + __PACE_MS;
      const wait = startAt - now;
      if (wait > 0) await new Promise((r) => setTimeout(r, wait));
    }});
    __paceTail = run.then(() => {{}}, () => {{}});
    return run;
  }}
  
  const __allowedMethods = Object.freeze({js_methods});
  
  return Object.freeze({{
    // Allowed HTTP methods (configured server-side, cannot be bypassed)
    get allowedMethods() {{ return __allowedMethods; }},

    async request({{method = "GET", path, body, params}}) {{
      const _baseUrl = {safe_base_url};
      
      // Enforce allowed HTTP methods (server-side policy)
      const upperMethod = method.toUpperCase();
      if (!__allowedMethods.includes(upperMethod)) {{
        throw new Error(
          `Method ${{upperMethod}} is not allowed. Server is in "${{'{self.api_mode}'}}" mode. ` +
          `Allowed methods: ${{__allowedMethods.join(", ")}}. ` +
          `Contact the admin to change CENTRALMIND_API_MODE if write access is needed.`
        );
      }}
      
{self._deobfuscation_js()}
      const url = new URL(`${{_baseUrl}}${{path}}`);
      
      if (params) {{
        Object.entries(params).forEach(([k, v]) => {{
          if (v !== undefined && v !== null) {{
            url.searchParams.set(k, String(v));
          }}
        }});
      }}
{self._readonly_show_guard_js()}
      const headers = {{
        'Content-Type': 'application/json',
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36'
      }};
      
      if ("{self.auth_scheme}" === "x-api-key") {{
        headers['x-api-key'] = _token.trim();
      }} else if ("{self.auth_scheme}" === "aoscx-cookie") {{
        const parts = _token.split("|||");
        if (parts[0]) headers['Cookie'] = parts[0].trim();
        if (parts[1]) headers['X-Csrf-Token'] = parts[1].trim();
      }} else if ("{self.auth_scheme}" === "x-csrf-token") {{
        headers['x-csrf-token'] = _token.trim();
      }} else {{
        headers['Authorization'] = `{self.auth_scheme} ${{_token}}`.trim();
      }}

      const opts = {{
        method: upperMethod,
        headers: headers,
      }};
      
      if (body && upperMethod !== 'GET') {{
        opts.body = JSON.stringify(body);
      }}

      const __ep = __normalisePath(url.pathname);
      const __pathHash = __sha256Hex(__ep);
      let __retries = 0;
      while (true) {{
        __throwIfHeld(upperMethod, __ep, __pathHash);
        await __pace();
        __throwIfHeld(upperMethod, __ep, __pathHash);

        const resp = await fetch(url.toString(), opts);
        if (resp.status === 429) {{
          const raRaw = resp.headers.get("retry-after");
          const waitSec = __retryAfterSeconds(raRaw);
          const willRetry = upperMethod === "GET"
            && __retries < __MAX_GET_RETRIES
            && (waitSec + __RETRY_MARGIN_S) * 1000 <= (__deadlineMs - Date.now());
          if (!willRetry) __armHold(waitSec, upperMethod, __pathHash);
          const bodyText = await resp.text();
          const message = __format429(resp, bodyText, waitSec, raRaw);
          if (willRetry) {{
            __retries += 1;
            if (waitSec > 0) await new Promise((r) => setTimeout(r, waitSec * 1000));
            continue;
          }}
          throw new Error(message);
        }}
        if (!resp.ok) {{
          const text = await resp.text();
          let parsed;
          let okJson = true;
          try {{
            parsed = JSON.parse(text);
          }} catch (_e) {{
            okJson = false;
          }}
          if (!okJson) throw new Error(`API error ${{resp.status}}: ${{text}}`);
          throw new Error(`API error ${{resp.status}}: ${{JSON.stringify(parsed)}}`);
        }}
        return await resp.json();
      }}
    }}
  }});
}})();

// _token does NOT exist here - it's inside the IIFE closure
// Alias for backward compatibility if mist is used but client is central
{f"const mist = central;" if self.client_name == "central" else ""}
const fn = {code};

try {{
  const result = await fn();
  __output(JSON.stringify(result, null, 2));
}} catch(e) {{
  __output(JSON.stringify({{error: e.message, stack: e.stack}}));
}}
'''
        
        # Deno permissions: allow network for the target host
        deno_args = [
            f"--allow-net={target_host}",
            "--deny-read",
            "--deny-write",
            "--deny-env",
            "--deny-run",
        ]
        
        # Pass nonce and token via stdin and scrub both from all output
        stdin_data = (hold_nonce + "\n" + api_token).encode("utf-8")
        return await self._run_deno(
            js_template,
            deno_args,
            stdin_data=stdin_data,
            token_to_scrub=api_token,
            hold_ctx=(hold_nonce, self.client_name, rate_host),
        )
        
        # Pass token via stdin and scrub from all output
        return await self._run_deno(
            js_template,
            deno_args,
            stdin_data=api_token.encode("utf-8"),
            token_to_scrub=api_token,
        )
