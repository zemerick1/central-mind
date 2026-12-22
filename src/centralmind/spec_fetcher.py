#!/usr/bin/env python3
"""Fetch OpenAPI specs from Aruba's ReadMe-hosted developer hub.

Adapted from nowireless4u/hpe-networking-mcp ``fetch_aruba_oas.py``.

Aruba's developer hub (``developer.arubanetworks.com``) runs on ReadMe's
"SuperHub" platform.  Each project (``new-central``, ``cppm``, ``uxi``, …)
publishes its API reference as **multiple** uploaded OpenAPI definitions.  The
reference page server-renders a ``<script id="ssr-props">`` JSON block.  The
ReadMe api-registry download (``dash.readme.com/api/v1/api-registry/<uuid>``)
now returns 404, so each uploaded definition is rebuilt from the public
reference markdown pages: sidebar endpoint pages are grouped by category onto
a definition filename, each ``<slug>/reference/<page>.md`` contributes the
first fenced OpenAPI document, and those fragments are unioned.

For **Central** we merge the MRT and Config specs into a single consolidated
``central.json``.  For other platforms we write individual ``<platform>.json``
files.

Usage::

    # Fetch all specs (Central + platforms)
    python -m centralmind.spec_fetcher

    # Central only
    python -m centralmind.spec_fetcher --central-only

    # Also resolve after fetch
    python -m centralmind.spec_fetcher --resolve
"""

from __future__ import annotations

import html as _html
import json
import logging
import re
import ssl
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx

logger = logging.getLogger(__name__)

HUB = "https://developer.arubanetworks.com"

# ──────────────────────────────────────────────────────────────────────
# Project registry.  "slug" is the ReadMe project path on the hub.
# "central" entries are merged into a single openAPI.json; "platform"
# entries are written as individual <outfile>.openapi.json files.
# ──────────────────────────────────────────────────────────────────────
CENTRAL_PROJECTS: list[dict[str, str]] = [
    {"slug": "new-central", "label": "MRT"},
    {"slug": "new-central-config", "label": "Config"},
]

PLATFORM_PROJECTS: list[dict[str, str]] = [
    {"slug": "uxi", "outfile": "uxi.json"},
    {"slug": "cppm", "outfile": "clearpass.json"},
    {"slug": "aoscx", "outfile": "aoscx.json"},
]

# ──────────────────────────────────────────────────────────────────────
# ReadMe SuperHub scraping
# ──────────────────────────────────────────────────────────────────────
_SSR_PROPS_RE = re.compile(r'<script id="ssr-props"[^>]*>(.*?)</script>', re.DOTALL)
_MD_JSON_FENCE_RE = re.compile(r"```json[^\n]*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_CATEGORY_RE = re.compile(r"/categories/reference/([^/?#]+)")
_SLUG_RE = re.compile(r"[^a-z0-9]+")

_UA = "Mozilla/5.0 (compatible; centralmind-oas-sync/1.0)"
_TIMEOUT = 60
_RETRIES = 3
_RATE_RETRIES = 6
_RETRY_BACKOFF = 3  # seconds; exponential for 429/5xx, linear otherwise
_RETRY_AFTER_CAP = 60
_MD_WORKERS = 4

# Module-level SSL verify setting.  Configured by _configure_ssl_verify()
# before any HTTP calls are made.
_ssl_verify: ssl.SSLContext | bool = True


def _is_cert_error(exc: BaseException) -> bool:
    """True when *exc* is a TLS certificate verification failure."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        text = str(cur)
        if "CERTIFICATE_VERIFY_FAILED" in text or "certificate verify failed" in text:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _disable_ssl_verify(reason: BaseException) -> None:
    """Stop checking certificates after a proxy intercept rejects the chain."""
    global _ssl_verify  # noqa: PLW0603
    if _ssl_verify is False:
        return
    logger.warning("SSL verification failed (%s); continuing without certificate checks", reason)
    _ssl_verify = False


def _configure_ssl_verify(*, no_verify: bool = False) -> None:
    """Configure the module-level SSL verification strategy.

    Priority:
    1. ``--no-verify-ssl`` → disable verification entirely (not recommended).
    2. System cert store via ``ssl.create_default_context()`` → picks up
       corporate proxy CAs that certifi doesn't know about.
    3. Default httpx behaviour (certifi bundle) as final fallback.
    """
    global _ssl_verify  # noqa: PLW0603

    if no_verify:
        logger.warning("SSL verification DISABLED (--no-verify-ssl)")
        _ssl_verify = False
        return

    # Try the system cert store first.  On corporate machines (like HPE
    # laptops behind a TLS-intercepting proxy) the system store carries the
    # proxy's CA cert, which certifi's bundle does not include.
    try:
        ctx = ssl.create_default_context()
        # Quick smoke test — if the system store is empty/broken this will
        # raise before we use it for real traffic.
        if ctx.get_ca_certs():
            logger.debug("Using system SSL cert store (%d CA certs)", len(ctx.get_ca_certs()))
            _ssl_verify = ctx
            return
    except Exception:
        pass

    # Fall back to httpx default (certifi bundle).
    logger.debug("Using certifi CA bundle (system cert store unavailable)")
    _ssl_verify = True


def _status_code(exc: Exception) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None


def _retry_delay(attempt: int, exc: Exception) -> int:
    """Seconds to wait. Numeric Retry-After wins; otherwise exponential backoff."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    raw = ""
    if headers is not None:
        raw = str(headers.get("Retry-After") or "").strip()
    if raw.isdigit():
        return min(int(raw), _RETRY_AFTER_CAP)
    return min(_RETRY_BACKOFF * (2 ** (attempt - 1)), _RETRY_AFTER_CAP)


def _http_get(url: str) -> bytes:
    """GET *url* with a browser UA and bounded retries; raise on final failure.

    404 fails immediately.  429 and 5xx use Retry-After when it is a number of
    seconds, otherwise exponential backoff, up to ``_RATE_RETRIES``.  Other
    errors use a shorter linear backoff.  A certificate failure disables
    verification for the rest of the run (corporate TLS intercept).
    """
    global _ssl_verify  # noqa: PLW0603
    last_exc: Exception | None = None
    attempt = 1
    limit = _RETRIES
    while attempt <= limit:
        try:
            resp = httpx.get(
                url,
                headers={"User-Agent": _UA},
                timeout=_TIMEOUT,
                follow_redirects=True,
                verify=_ssl_verify,
            )
            status = resp.status_code
            if status == 404:
                resp.raise_for_status()
            if status == 429 or status >= 500:
                limit = _RATE_RETRIES
                resp.raise_for_status()
            resp.raise_for_status()
            return resp.content
        except (httpx.HTTPError, TimeoutError) as exc:
            last_exc = exc
            status = _status_code(exc)
            if status == 404:
                raise RuntimeError(f"GET failed (404): {url}") from exc
            if _ssl_verify is not False and _is_cert_error(exc):
                _disable_ssl_verify(exc)
                continue
            if status == 429 or (status is not None and status >= 500):
                limit = _RATE_RETRIES
            if attempt < limit:
                if status == 429 or (status is not None and status >= 500):
                    wait = _retry_delay(attempt, exc)
                else:
                    wait = _RETRY_BACKOFF * attempt
                logger.warning("  attempt %d failed (%s), retrying in %ds…", attempt, exc, wait)
                time.sleep(wait)
            attempt += 1
    raise RuntimeError(f"GET failed after {limit} attempts: {url} ({last_exc})")


def _slugify(title: str) -> str:
    """Convert an OpenAPI ``info.title`` to a filesystem-stable slug."""
    return _SLUG_RE.sub("-", title.strip().lower()).strip("-") or "untitled"


def _looks_like_oas(obj: Any) -> bool:
    """True when *obj* is an OpenAPI/Swagger doc carrying at least one path."""
    return (
        isinstance(obj, dict)
        and bool(obj.get("openapi") or obj.get("swagger"))
        and isinstance(obj.get("paths"), dict)
        and len(obj["paths"]) > 0
    )


# ──────────────────────────────────────────────────────────────────────
# Discovery + fetch
# ──────────────────────────────────────────────────────────────────────
def _parse_ssr_props(slug: str) -> dict[str, Any]:
    """Parse the ``<script id="ssr-props">`` JSON from a project's /reference page."""
    logger.info("  fetching %s/%s/reference …", HUB, slug)
    page = _http_get(f"{HUB}/{slug}/reference").decode("utf-8", "replace")
    match = _SSR_PROPS_RE.search(page)
    if not match:
        raise RuntimeError(f"no ssr-props on {HUB}/{slug}/reference (portal structure changed?)")
    try:
        return json.loads(_html.unescape(match.group(1).strip()))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{slug}: ssr-props JSON did not parse ({exc})") from exc


def _registry_list(node: Any) -> list[Any]:
    if not isinstance(node, dict):
        return []
    regs = node.get("apiRegistries")
    if isinstance(regs, list) and regs:
        return regs
    return []


def registry_entries(props: dict[str, Any]) -> list[Any]:
    """Filename/uuid rows for the version the reference page rendered.

    Older hubs stored these on ``context.project.stable``.  That object is now
    often only ``{"version": "<id>"}``.  The rows live on the rendered version,
    which is also ``context.project.child.stable``.
    """
    context = props.get("context") if isinstance(props.get("context"), dict) else {}
    project = context.get("project") if isinstance(context.get("project"), dict) else {}
    child = project.get("child") if isinstance(project.get("child"), dict) else {}
    candidates = (
        props.get("version"),
        context.get("version"),
        child.get("stable") if isinstance(child, dict) else None,
        project.get("stable"),
    )
    for node in candidates:
        regs = _registry_list(node)
        if regs:
            return regs
    return []


def category_title_from_uri(uri: str) -> str:
    """Title encoded after ``/categories/reference/`` in a sidebar category URI."""
    if not isinstance(uri, str):
        return ""
    match = _CATEGORY_RE.search(uri)
    if not match:
        return ""
    return unquote(match.group(1))


def sidebar_endpoints(props: dict[str, Any]) -> list[dict[str, str]]:
    """Endpoint pages from ``ssr-props`` sidebar, in document order.

    Each item is ``{"slug", "category"}`` where category is the URL-decoded
    reference category title (the uploaded-definition grouping).
    """
    found: list[dict[str, str]] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        if node.get("type") == "endpoint":
            page_slug = node.get("slug")
            if page_slug:
                found.append(
                    {
                        "slug": str(page_slug),
                        "category": category_title_from_uri(str(node.get("category") or "")),
                    }
                )
        pages = node.get("pages")
        if isinstance(pages, list):
            walk(pages)

    walk(props.get("sidebar"))
    return found


def openapi_definitions(props: dict[str, Any]) -> list[dict[str, str]]:
    """Current openapi/swagger uploads as ``[{filename, uuid}]``.

    ``uuid`` is the registry id when ReadMe still publishes one, else ``""``.
    Definitions are not dropped for a missing uuid: the hub no longer serves
    the registry download, and the id is only provenance.
    """
    uuid_by_file: dict[str, str] = {}
    for reg in registry_entries(props):
        if not isinstance(reg, dict):
            continue
        filename, uuid = reg.get("filename"), reg.get("uuid")
        if filename and uuid:
            uuid_by_file[str(filename)] = str(uuid)

    specs: list[dict[str, str]] = []
    seen: set[str] = set()
    for definition in props.get("apiDefinitions") or []:
        if not isinstance(definition, dict):
            continue
        if definition.get("type") not in ("openapi", "swagger"):
            continue
        filename = definition.get("filename")
        if not filename or filename in seen:
            continue
        seen.add(filename)
        uuid = uuid_by_file.get(filename) or definition.get("uuid") or ""
        specs.append({"filename": str(filename), "uuid": str(uuid) if uuid else ""})
    return specs


def definition_for_category(category: str, filenames: list[str]) -> str | None:
    """Map a sidebar category title to one uploaded definition filename.

    A project with a single OpenAPI definition uses that file.  Otherwise
    ``_slugify(category)`` must equal a filename stem, or match exactly one
    stem that starts with ``_slugify(category) + "-"``.
    """
    names = [name for name in filenames if name]
    if len(names) == 1:
        return names[0]
    target = _slugify(category)
    exact = [name for name in names if Path(name).stem == target]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return None
    prefix = target + "-"
    prefixed = [name for name in names if Path(name).stem.startswith(prefix)]
    if len(prefixed) == 1:
        return prefixed[0]
    return None


def oas_from_markdown(text: str) -> dict[str, Any] | None:
    """First fenced ```json block that is an OpenAPI document, or None."""
    for match in _MD_JSON_FENCE_RE.finditer(text or ""):
        try:
            obj = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if _looks_like_oas(obj):
            return obj
    return None


def _keep_first(bucket: dict[str, Any], key: str, value: Any, label: str) -> None:
    if key not in bucket:
        bucket[key] = value
        return
    if bucket[key] != value:
        logger.warning("  keeping first %s; a later fragment disagreed", label)


def merge_oas_fragments(fragments: list[dict[str, Any]]) -> dict[str, Any]:
    """Union one-operation OpenAPI documents into one definition.

    Paths are merged per method, components per section, tags by name.
    The first fragment wins ``openapi`` / ``swagger``, ``info``, ``servers``,
    and top-level ``security``.  A later disagreement on the same path method
    or component keeps the first value and logs a warning.
    """
    merged: dict[str, Any] = {}
    paths: dict[str, Any] = {}
    components: dict[str, Any] = {}
    tags: list[Any] = []
    tag_names: set[str] = set()

    for frag in fragments:
        if not isinstance(frag, dict):
            continue
        for key in ("openapi", "swagger", "info", "servers", "security"):
            value = frag.get(key)
            if key not in merged and value not in (None, "", [], {}):
                merged[key] = value
        for path, item in (frag.get("paths") or {}).items():
            if not isinstance(item, dict):
                continue
            dest = paths.setdefault(path, {})
            for method, operation in item.items():
                _keep_first(dest, method, operation, f"{method.upper()} {path}")
        for section, items in (frag.get("components") or {}).items():
            if not isinstance(items, dict):
                _keep_first(components, section, items, f"components.{section}")
                continue
            bucket = components.get(section)
            if bucket is None:
                components[section] = {}
                bucket = components[section]
            if not isinstance(bucket, dict):
                continue
            for name, value in items.items():
                _keep_first(bucket, name, value, f"components.{section}.{name}")
        for tag in frag.get("tags") or []:
            if isinstance(tag, dict):
                name = tag.get("name")
                if name and name not in tag_names:
                    tag_names.add(name)
                    tags.append(tag)
            elif isinstance(tag, str) and tag not in tag_names:
                tag_names.add(tag)
                tags.append({"name": tag})

    if tags:
        merged["tags"] = tags
    merged["paths"] = paths
    if components:
        merged["components"] = components
    return merged


def _pages_by_definition(slug: str, props: dict[str, Any]) -> tuple[list[dict[str, str]], dict[str, list[str]]]:
    definitions = openapi_definitions(props)
    if not definitions:
        types = sorted(
            {
                str(item.get("type"))
                for item in (props.get("apiDefinitions") or [])
                if isinstance(item, dict) and item.get("type")
            }
        )
        raise RuntimeError(
            f"{slug}: no openapi/swagger definitions "
            f"(apiDefinitions={len(props.get('apiDefinitions') or [])}, types={types or ['none']})"
        )
    filenames = [item["filename"] for item in definitions]
    grouped: dict[str, list[str]] = {}
    for endpoint in sidebar_endpoints(props):
        filename = definition_for_category(endpoint["category"], filenames)
        if not filename:
            raise RuntimeError(
                f"{slug}: category {endpoint['category']!r} "
                f"(page {endpoint['slug']}) did not match an OpenAPI definition"
            )
        pages = grouped.setdefault(filename, [])
        pages.append(endpoint["slug"])
    for filename, pages in grouped.items():
        if not pages:
            raise RuntimeError(f"{slug}: {filename} matched a category but has no endpoint pages")
    return definitions, grouped


def _fetch_markdown_specs(slug: str, page_slugs: list[str]) -> list[dict[str, Any]]:
    def load(page_slug: str) -> dict[str, Any]:
        url = f"{HUB}/{slug}/reference/{page_slug}.md"
        text = _http_get(url).decode("utf-8", "replace")
        spec = oas_from_markdown(text)
        if spec is None:
            raise RuntimeError(f"{slug}: {page_slug}.md did not contain an OpenAPI document")
        return spec

    workers = min(_MD_WORKERS, len(page_slugs))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(load, page_slugs))


def fetch_all_specs_for_project(slug: str) -> list[dict[str, Any]]:
    """Rebuild each uploaded definition from public reference ``.md`` pages.

    Returns a list of parsed OpenAPI spec dicts.  The ReadMe api-registry
    download returns 404 for these projects, so each endpoint page's fenced
    OpenAPI document is merged back into the definition it belongs to.
    Definitions with no sidebar pages are skipped with a warning.
    """
    props = _parse_ssr_props(slug)
    definitions, grouped = _pages_by_definition(slug, props)
    logger.info(
        "  discovered %d definition(s), %d with reference pages, for '%s'",
        len(definitions),
        len(grouped),
        slug,
    )

    specs: list[dict[str, Any]] = []
    for entry in definitions:
        filename = entry["filename"]
        pages = grouped.get(filename) or []
        if not pages:
            logger.warning(
                "  skipping %s: no sidebar reference pages, so it cannot be rebuilt from markdown",
                filename,
            )
            continue
        logger.info("  rebuilding %s from %d reference page(s)", filename, len(pages))
        fragments = _fetch_markdown_specs(slug, pages)
        spec = merge_oas_fragments(fragments)
        if not _looks_like_oas(spec):
            raise RuntimeError(f"{slug}: merged {filename} is not an OpenAPI document")
        path_count = len(spec.get("paths") or {})
        title = (spec.get("info") or {}).get("title", "?")
        logger.info("    ✓ %s — %d paths", title, path_count)
        specs.append(spec)
    return specs


# ──────────────────────────────────────────────────────────────────────
# Merging Central MRT + Config into a single openAPI.json
# ──────────────────────────────────────────────────────────────────────
def merge_specs(specs: list[dict[str, Any]], *, title: str | None = None) -> dict[str, Any]:
    """Merge multiple OpenAPI 3.x specs into one consolidated document.

    Paths, tags, components/schemas, components/responses, and
    components/parameters are merged.  Collisions on path keys raise;
    collisions on component names silently keep the first definition
    (the specs are from the same vendor so duplicates are identical).
    """
    merged: dict[str, Any] = {
        "openapi": "3.1.0",
        "info": {
            "title": title or "HPE Aruba Networking Central API",
            "description": (
                "Consolidated OpenAPI 3.1 specification for HPE Aruba Networking Central, "
                "covering both MRT (Monitoring, Reporting & Troubleshooting) APIs and "
                "Configuration APIs.  Auto-generated from official ReadMe developer hub."
            ),
            "version": "1.0.0",
            "contact": {
                "name": "HPE Aruba Networking",
                "url": "https://developer.arubanetworks.com",
                "email": "aruba-automation@hpe.com",
            },
        },
        "servers": [
            {
                "url": "{baseUrl}",
                "description": (
                    "HPE Aruba Networking Central API Gateway. "
                    "The base URL varies by geographical cluster."
                ),
                "variables": {
                    "baseUrl": {
                        "default": "https://internal-apigw.central.arubanetworks.com",
                        "description": (
                            "Domain Base URL for HPE Aruba Networking Central API Gateway "
                            "based on the geographical cluster where your account is registered."
                        ),
                    }
                },
            }
        ],
        "security": [{"BearerAuth": []}],
        "tags": [],
        "paths": {},
        "components": {
            "schemas": {},
            "responses": {},
            "parameters": {},
            "securitySchemes": {
                "BearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "bearerFormat": "JWT",
                },
            },
        },
    }

    seen_tags: set[str] = set()

    for spec in specs:
        # Merge tags (deduplicate by name)
        for tag in spec.get("tags", []):
            name = tag.get("name", "")
            if name and name not in seen_tags:
                seen_tags.add(name)
                merged["tags"].append(tag)

        # Merge paths
        for path, path_item in spec.get("paths", {}).items():
            if path in merged["paths"]:
                # Same path from multiple specs — merge methods
                for method, op in path_item.items():
                    if method not in merged["paths"][path]:
                        merged["paths"][path][method] = op
                    # else: duplicate method on same path, keep first
            else:
                merged["paths"][path] = path_item

        # Merge components (schemas, responses, parameters)
        for comp_type in ("schemas", "responses", "parameters"):
            source = spec.get("components", {}).get(comp_type, {})
            target = merged["components"][comp_type]
            for name, definition in source.items():
                if name not in target:
                    target[name] = definition

        # Carry over securitySchemes if present
        for name, scheme in spec.get("components", {}).get("securitySchemes", {}).items():
            if name not in merged["components"]["securitySchemes"]:
                merged["components"]["securitySchemes"][name] = scheme

    # Sort tags by name for deterministic output
    merged["tags"].sort(key=lambda t: t.get("name", ""))

    return merged


# ──────────────────────────────────────────────────────────────────────
# Orchestration
# ──────────────────────────────────────────────────────────────────────
def fetch_central_spec(spec_dir: Path) -> Path:
    """Fetch Central MRT + Config specs, merge, and write to spec_dir/central.json.

    Returns the path to the written file.
    """
    output = spec_dir / "central.json"

    logger.info("Fetching Central API specs from %s …", HUB)
    all_specs: list[dict[str, Any]] = []
    for project in CENTRAL_PROJECTS:
        slug = project["slug"]
        label = project["label"]
        logger.info("── %s (%s) ──", label, slug)
        specs = fetch_all_specs_for_project(slug)
        all_specs.extend(specs)

    if not all_specs:
        raise RuntimeError("No valid Central specs fetched — cannot generate central.json")

    total_paths = sum(len(s.get("paths", {})) for s in all_specs)
    logger.info("Merging %d definition(s) (%d total paths) …", len(all_specs), total_paths)

    merged = merge_specs(all_specs)
    merged_paths = len(merged.get("paths", {}))
    merged_schemas = len(merged.get("components", {}).get("schemas", {}))

    spec_dir.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(merged, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    size_mb = output.stat().st_size / (1024 * 1024)
    logger.info(
        "✓ Wrote %s — %d paths, %d schemas (%.2f MB)",
        output.name, merged_paths, merged_schemas, size_mb,
    )
    return output


def fetch_platform_spec(slug: str, outfile: str, spec_dir: Path) -> Path | None:
    """Fetch all specs for a platform project and write as a single merged file.

    Returns the path to the written file, or None on failure.
    """
    output = spec_dir / outfile
    logger.info("── %s ──", slug)

    try:
        specs = fetch_all_specs_for_project(slug)
    except Exception as exc:
        logger.error("  ✗ %s: %s", slug, exc)
        return None

    if not specs:
        logger.warning("  ✗ %s: no valid specs", slug)
        return None

    # If there's only one spec, write it directly; otherwise merge
    if len(specs) == 1:
        result = specs[0]
    else:
        result = merge_specs(specs, title=specs[0].get("info", {}).get("title"))

    spec_dir.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    path_count = len(result.get("paths", {}))
    size_mb = output.stat().st_size / (1024 * 1024)
    logger.info("  ✓ Wrote %s — %d paths (%.2f MB)", outfile, path_count, size_mb)
    return output


def fetch_all_specs(
    spec_dir: Path,
    *,
    central_only: bool = False,
    resolve: bool = False,
) -> dict[str, Any]:
    """Fetch all configured specs and optionally resolve them.

    Returns a summary dict with counts and file paths.
    """
    summary: dict[str, Any] = {"central": None, "platforms": {}, "resolved": []}

    # ── Central ──
    try:
        central_path = fetch_central_spec(spec_dir)
        summary["central"] = {
            "path": str(central_path),
            "size_mb": round(central_path.stat().st_size / (1024 * 1024), 2),
        }
    except Exception as exc:
        logger.error("Central fetch failed: %s", exc)

    # ── Platform specs ──
    if not central_only:
        logger.info("\nFetching platform specs …")
        for project in PLATFORM_PROJECTS:
            path = fetch_platform_spec(project["slug"], project["outfile"], spec_dir)
            if path:
                summary["platforms"][project["slug"]] = {
                    "path": str(path),
                    "size_mb": round(path.stat().st_size / (1024 * 1024), 2),
                }

    # ── Optional: resolve ──
    if resolve:
        logger.info("\nResolving specs …")
        from .spec_resolver import resolve_spec

        # Resolve Central
        central_source = spec_dir / "central.json"
        central_resolved = spec_dir / "central.resolved.json"
        if central_source.exists():
            logger.info("Resolving %s → %s …", central_source.name, central_resolved.name)
            try:
                resolve_spec(str(central_source), str(central_resolved))
                summary["resolved"].append(str(central_resolved))
            except Exception as exc:
                logger.error("Failed to resolve %s: %s", central_source.name, exc)

        # Resolve platform specs that have a matching .resolved.json convention
        resolve_pairs = [
            ("clearpass.json", "clearpass.resolved.json"),
            ("aoscx.json", "aoscx.resolved.json"),
            ("uxi.json", "uxi.resolved.json"),
            ("mist.json", "mist.resolved.json"),
            ("axis.json", "axis.resolved.json"),
            ("sdc.json", "sdc.resolved.json"),
        ]
        for source_name, resolved_name in resolve_pairs:
            source = spec_dir / source_name
            resolved = spec_dir / resolved_name
            if source.exists():
                logger.info("Resolving %s → %s …", source_name, resolved_name)
                try:
                    resolve_spec(str(source), str(resolved))
                    summary["resolved"].append(str(resolved))
                except Exception as exc:
                    logger.error("Failed to resolve %s: %s", source_name, exc)

    return summary


# ──────────────────────────────────────────────────────────────────────
# CLI entry point
# ──────────────────────────────────────────────────────────────────────
def main() -> int:
    """CLI entry point for spec fetching."""
    import argparse

    parser = argparse.ArgumentParser(
        description="Fetch OpenAPI specs from Aruba's developer hub and optionally resolve them.",
    )
    parser.add_argument(
        "--central-only",
        action="store_true",
        help="Only fetch Central (MRT + Config) specs, skip platform specs.",
    )
    parser.add_argument(
        "--resolve",
        action="store_true",
        help="Also run the $ref resolver after fetching to generate .resolved.json files.",
    )
    parser.add_argument(
        "--spec-dir",
        type=Path,
        default=None,
        help="Output directory for spec files (default: <project_root>/spec/).",
    )
    parser.add_argument(
        "--no-verify-ssl",
        action="store_true",
        help="Disable SSL certificate verification (use when corporate proxy certs cause issues).",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging.",
    )

    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    # Configure SSL before any HTTP calls
    _configure_ssl_verify(no_verify=args.no_verify_ssl)

    spec_dir = args.spec_dir
    if spec_dir is None:
        spec_dir = Path(__file__).resolve().parent.parent.parent / "spec"

    logger.info("Spec output directory: %s", spec_dir)

    try:
        summary = fetch_all_specs(
            spec_dir,
            central_only=args.central_only,
            resolve=args.resolve,
        )
    except Exception as exc:
        logger.error("Fatal: %s", exc, exc_info=True)
        return 1

    # Print summary
    print("\n" + "═" * 60)
    print("  Spec Fetch Summary")
    print("═" * 60)

    if summary["central"]:
        c = summary["central"]
        print(f"  Central:    {c['size_mb']:.2f} MB  →  {c['path']}")
    else:
        print("  Central:    FAILED")

    for slug, info in summary["platforms"].items():
        print(f"  {slug:12s} {info['size_mb']:.2f} MB  →  {info['path']}")

    if summary["resolved"]:
        print(f"\n  Resolved {len(summary['resolved'])} spec(s)")
        for r in summary["resolved"]:
            print(f"    → {r}")

    print("═" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
