"""Tests for spec_fetcher module."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from centralmind.spec_fetcher import (
    _looks_like_oas,
    _slugify,
    definition_for_category,
    fetch_all_specs_for_project,
    merge_oas_fragments,
    merge_specs,
    oas_from_markdown,
)


class TestSlugify:
    """Tests for _slugify helper."""

    def test_basic_title(self):
        assert _slugify("Monitoring APIs") == "monitoring-apis"

    def test_special_characters(self):
        assert _slugify("HPE Aruba Networking Central — MRT") == "hpe-aruba-networking-central-mrt"

    def test_empty_string(self):
        assert _slugify("") == "untitled"

    def test_whitespace_only(self):
        assert _slugify("   ") == "untitled"

    def test_already_slug(self):
        assert _slugify("already-a-slug") == "already-a-slug"


class TestLooksLikeOas:
    """Tests for _looks_like_oas validator."""

    def test_valid_openapi3(self):
        assert _looks_like_oas({
            "openapi": "3.1.0",
            "paths": {"/foo": {"get": {}}},
        })

    def test_valid_swagger2(self):
        assert _looks_like_oas({
            "swagger": "2.0",
            "paths": {"/foo": {"get": {}}},
        })

    def test_no_paths(self):
        assert not _looks_like_oas({
            "openapi": "3.1.0",
            "paths": {},
        })

    def test_not_a_dict(self):
        assert not _looks_like_oas("not a spec")
        assert not _looks_like_oas([])
        assert not _looks_like_oas(None)

    def test_missing_version(self):
        assert not _looks_like_oas({
            "paths": {"/foo": {}},
        })


class TestMergeSpecs:
    """Tests for merge_specs."""

    @pytest.fixture
    def mrt_spec(self):
        return {
            "openapi": "3.1.0",
            "info": {"title": "MRT APIs", "version": "1.0"},
            "tags": [
                {"name": "Monitoring > APs", "description": "AP APIs"},
                {"name": "Monitoring > Clients", "description": "Client APIs"},
            ],
            "paths": {
                "/monitoring/v2/aps": {
                    "get": {"operationId": "getAPs", "summary": "Get APs"}
                },
                "/monitoring/v2/clients": {
                    "get": {"operationId": "getClients", "summary": "Get clients"}
                },
            },
            "components": {
                "schemas": {
                    "AP": {"type": "object", "properties": {"serial": {"type": "string"}}},
                },
                "responses": {
                    "HTTP400": {"description": "Bad Request"},
                },
            },
        }

    @pytest.fixture
    def config_spec(self):
        return {
            "openapi": "3.1.0",
            "info": {"title": "Config APIs", "version": "1.0"},
            "tags": [
                {"name": "Wireless > Wlan", "description": "WLAN APIs"},
                # Duplicate tag from MRT — should be deduplicated
                {"name": "Monitoring > APs", "description": "AP APIs"},
            ],
            "paths": {
                "/network-config/v1/wlan": {
                    "get": {"operationId": "getWlans", "summary": "Get WLANs"}
                },
            },
            "components": {
                "schemas": {
                    "Wlan": {"type": "object", "properties": {"ssid": {"type": "string"}}},
                    # Duplicate from MRT — should keep first
                    "AP": {"type": "object", "properties": {"serial": {"type": "string"}}},
                },
                "responses": {
                    "HTTP400": {"description": "Bad Request"},
                    "HTTP401": {"description": "Unauthorized"},
                },
            },
        }

    def test_paths_merged(self, mrt_spec, config_spec):
        merged = merge_specs([mrt_spec, config_spec])
        assert "/monitoring/v2/aps" in merged["paths"]
        assert "/monitoring/v2/clients" in merged["paths"]
        assert "/network-config/v1/wlan" in merged["paths"]
        assert len(merged["paths"]) == 3

    def test_tags_deduplicated(self, mrt_spec, config_spec):
        merged = merge_specs([mrt_spec, config_spec])
        tag_names = [t["name"] for t in merged["tags"]]
        assert len(tag_names) == len(set(tag_names)), "Tags should be deduplicated"
        assert "Monitoring > APs" in tag_names
        assert "Monitoring > Clients" in tag_names
        assert "Wireless > Wlan" in tag_names

    def test_schemas_merged(self, mrt_spec, config_spec):
        merged = merge_specs([mrt_spec, config_spec])
        schemas = merged["components"]["schemas"]
        assert "AP" in schemas
        assert "Wlan" in schemas

    def test_responses_merged(self, mrt_spec, config_spec):
        merged = merge_specs([mrt_spec, config_spec])
        responses = merged["components"]["responses"]
        assert "HTTP400" in responses
        assert "HTTP401" in responses

    def test_custom_title(self, mrt_spec):
        merged = merge_specs([mrt_spec], title="Custom Title")
        assert merged["info"]["title"] == "Custom Title"

    def test_default_title(self, mrt_spec):
        merged = merge_specs([mrt_spec])
        assert merged["info"]["title"] == "HPE Aruba Networking Central API"

    def test_openapi_version(self, mrt_spec):
        merged = merge_specs([mrt_spec])
        assert merged["openapi"] == "3.1.0"

    def test_security_scheme_present(self, mrt_spec):
        merged = merge_specs([mrt_spec])
        assert "BearerAuth" in merged["components"]["securitySchemes"]

    def test_empty_specs_list(self):
        merged = merge_specs([])
        assert merged["paths"] == {}
        assert merged["components"]["schemas"] == {}

    def test_tags_sorted_by_name(self, mrt_spec, config_spec):
        merged = merge_specs([mrt_spec, config_spec])
        tag_names = [t["name"] for t in merged["tags"]]
        assert tag_names == sorted(tag_names)


class TestDefinitionForCategory:
    """Category title → uploaded definition filename."""

    def test_single_definition_takes_every_category(self):
        assert definition_for_category("Anything", ["only.json"]) == "only.json"

    def test_exact_stem(self):
        names = ["monitoring-v2.json", "network-config-v1.json"]
        assert definition_for_category("Monitoring V2", names) == "monitoring-v2.json"

    def test_unique_prefix(self):
        names = ["network-config-v1alpha1.json", "monitoring.json"]
        assert definition_for_category("Network Config", names) == "network-config-v1alpha1.json"

    def test_ambiguous_prefix_returns_none(self):
        names = ["network-config-v1.json", "network-config-v2.json"]
        assert definition_for_category("Network Config", names) is None


class TestOasFromMarkdown:
    def test_first_oas_fence(self):
        text = (
            "# Get APs\n\n"
            "```json\n"
            '{"not": "a spec"}\n'
            "```\n\n"
            "```json\n"
            '{"openapi": "3.1.0", "info": {"title": "Mon"}, "paths": {"/aps": {"get": {}}}}\n'
            "```\n"
        )
        spec = oas_from_markdown(text)
        assert spec is not None
        assert spec["info"]["title"] == "Mon"
        assert "/aps" in spec["paths"]

    def test_no_oas(self):
        assert oas_from_markdown("```json\n{\"foo\": 1}\n```") is None
        assert oas_from_markdown("no fences") is None


class TestMergeOasFragments:
    def test_unions_paths_and_components_first_wins(self):
        first = {
            "openapi": "3.1.0",
            "info": {"title": "Mon"},
            "paths": {"/aps": {"get": {"operationId": "getAPs"}}},
            "components": {"schemas": {"AP": {"type": "object", "description": "first"}}},
            "tags": [{"name": "APs"}],
        }
        second = {
            "openapi": "3.0.0",
            "info": {"title": "Other"},
            "paths": {
                "/aps": {"get": {"operationId": "other"}, "post": {"operationId": "create"}},
                "/clients": {"get": {"operationId": "getClients"}},
            },
            "components": {"schemas": {"AP": {"type": "object", "description": "second"}, "Client": {"type": "object"}}},
            "tags": [{"name": "APs"}, {"name": "Clients"}],
        }
        merged = merge_oas_fragments([first, second])
        assert merged["openapi"] == "3.1.0"
        assert merged["info"]["title"] == "Mon"
        assert merged["paths"]["/aps"]["get"]["operationId"] == "getAPs"
        assert merged["paths"]["/aps"]["post"]["operationId"] == "create"
        assert "/clients" in merged["paths"]
        assert merged["components"]["schemas"]["AP"]["description"] == "first"
        assert "Client" in merged["components"]["schemas"]
        assert [tag["name"] for tag in merged["tags"]] == ["APs", "Clients"]


class TestMarkdownRebuild:
    """Rebuild definitions from reference markdown (mocked HTTP, no network)."""

    def _page(self, props: dict) -> bytes:
        return f'<script id="ssr-props">{json.dumps(props)}</script>'.encode()

    def _md(self, path: str, operation_id: str) -> bytes:
        spec = {
            "openapi": "3.1.0",
            "info": {"title": "Monitoring", "version": "1"},
            "paths": {path: {"get": {"operationId": operation_id}}},
        }
        return f"# page\n\n```json\n{json.dumps(spec)}\n```\n".encode()

    @patch("centralmind.spec_fetcher._http_get")
    def test_rebuilds_and_skips_definition_without_pages(self, mock_get):
        props = {
            "apiDefinitions": [
                {"filename": "monitoring-v2.json", "type": "openapi"},
                {"filename": "orphan.json", "type": "openapi"},
                {"filename": "notes.json", "type": "guide"},
            ],
            "version": {
                "apiRegistries": [
                    {"filename": "monitoring-v2.json", "uuid": "uuid-mon"},
                ]
            },
            "sidebar": [
                {
                    "pages": [
                        {
                            "type": "endpoint",
                            "slug": "get-aps",
                            "category": "/categories/reference/Monitoring%20V2",
                        },
                        {
                            "type": "endpoint",
                            "slug": "get-clients",
                            "category": "/categories/reference/Monitoring%20V2",
                        },
                        {"type": "basic", "slug": "overview"},
                    ]
                }
            ],
        }

        def fake_get(url: str) -> bytes:
            if url.endswith("/new-central/reference"):
                return self._page(props)
            if url.endswith("/get-aps.md"):
                return self._md("/aps", "getAPs")
            if url.endswith("/get-clients.md"):
                return self._md("/clients", "getClients")
            raise AssertionError(url)

        mock_get.side_effect = fake_get
        specs = fetch_all_specs_for_project("new-central")
        assert len(specs) == 1
        assert set(specs[0]["paths"]) == {"/aps", "/clients"}
        assert specs[0]["paths"]["/aps"]["get"]["operationId"] == "getAPs"

    @patch("centralmind.spec_fetcher._http_get")
    def test_no_ssr_props_raises(self, mock_get):
        mock_get.return_value = b"<html><body>No props here</body></html>"
        with pytest.raises(RuntimeError, match="no ssr-props"):
            fetch_all_specs_for_project("new-central")

    @patch("centralmind.spec_fetcher._http_get")
    def test_no_definitions_raises(self, mock_get):
        props = {"apiDefinitions": [], "sidebar": []}
        mock_get.return_value = self._page(props)
        with pytest.raises(RuntimeError, match="no openapi/swagger definitions"):
            fetch_all_specs_for_project("new-central")
