"""Disk-backed HTTP 429 holds shared across sandbox processes.

Keys are platform|host|METHOD|sha256(path). The file never stores tokens,
paths, or query strings. Missing, corrupt, or unwritable state is no hold.
"""

import json
import math
import os
import re
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

# Cap the persisted hold so a huge Retry-After cannot block for more than an hour.
MAX_HOLD_SECONDS = 3600
MARKER_PREFIX = "CM429HOLD"


def hold_file_path() -> Path:
    override = os.environ.get("CENTRALMIND_RATE_LIMIT_HOLD_FILE")
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "centralmind" / "rate_limit_holds.json"


def host_from_base_url(base_url: str) -> str:
    """URL host[:port], lowercased. Port is included only when explicit."""
    parsed = urlparse(base_url)
    host = (parsed.hostname or "").lower()
    if parsed.port:
        return f"{host}:{parsed.port}"
    return host


_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


def _storage_key(platform: str, host: str, method: str, path_hash: str) -> str:
    return f"{platform}|{host}|{method}|{path_hash}"


def _load_holds(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    holds = {}
    for key, value in data.items():
        if isinstance(key, str) and isinstance(value, (int, float)) and math.isfinite(value):
            holds[key] = float(value)
    return holds


def embedded_holds(platform: str, host: str, now: Optional[float] = None) -> dict:
    """Unexpired holds for this platform and host, keyed METHOD|sha256. Never raises."""
    now = time.time() if now is None else now
    try:
        stored = _load_holds(hold_file_path())
    except (OSError, ValueError, RuntimeError):
        return {}
    prefix = f"{platform}|{host}|"
    embedded: dict = {}
    for key, until in stored.items():
        if until <= now or not key.startswith(prefix):
            continue
        method, sep, path_hash = key[len(prefix):].partition("|")
        if sep != "|" or method not in _METHODS or _HASH_RE.fullmatch(path_hash) is None:
            continue
        embedded[f"{method}|{path_hash}"] = until
    return embedded


def record_hold(
    platform: str,
    host: str,
    method: str,
    path_hash: str,
    hold_until: float,
) -> None:
    """Persist hold-until if it extends the current unexpired hold. Never raises."""
    if method not in _METHODS or _HASH_RE.fullmatch(path_hash) is None:
        return
    try:
        _record_hold(platform, host, method, path_hash, float(hold_until))
    except (OSError, ValueError, RuntimeError):
        return


def _record_hold(
    platform: str,
    host: str,
    method: str,
    path_hash: str,
    hold_until: float,
) -> None:
    if not math.isfinite(hold_until):
        return
    path = hold_file_path()
    parent = path.parent
    # Only tighten a directory we created. A pre-existing shared parent
    # (for example /tmp when the hold file is /tmp/holds.json) must be left alone.
    created_parent = not parent.exists()
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if created_parent and os.name != "nt":
        os.chmod(parent, 0o700)
    lock_path = Path(str(path) + ".lock")
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None and os.name != "nt":
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        now = time.time()
        holds = {
            key: until
            for key, until in _load_holds(path).items()
            if until > now
        }
        capped_until = min(hold_until, now + MAX_HOLD_SECONDS)
        if capped_until > now:
            key = _storage_key(platform, host, method, path_hash)
            current = holds.get(key)
            # A shorter hold must not replace a longer unexpired one.
            if current is None or capped_until > current:
                holds[key] = capped_until
        payload = json.dumps(holds, separators=(",", ":"))
        tmp_name = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp_name, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            os.write(fd, payload.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        if os.name != "nt":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
        if os.name != "nt":
            os.chmod(path, 0o600)
    finally:
        if fcntl is not None and os.name != "nt":
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(lock_fd)


def strip_hold_markers(stderr: str, nonce: str) -> tuple[str, list[tuple[str, str, float]]]:
    """Drop CM429HOLD lines for this nonce.

    Returns cleaned stderr and (method, sha256, hold-until) entries.
    Lines with a wrong or missing nonce are left unchanged.
    """
    if not stderr:
        return stderr or "", []
    kept: list[str] = []
    found: list[tuple[str, str, float]] = []
    for line in stderr.splitlines(keepends=True):
        parts = line.split()
        if len(parts) >= 2 and parts[0] == MARKER_PREFIX and parts[1] == nonce:
            if len(parts) == 5:
                method, path_hash = parts[3], parts[4]
                try:
                    until = float(parts[2])
                except ValueError:
                    until = None
                if (
                    until is not None
                    and math.isfinite(until)
                    and method in _METHODS
                    and _HASH_RE.fullmatch(path_hash) is not None
                ):
                    found.append((method, path_hash, until))
            continue
        kept.append(line)
    return "".join(kept), found
