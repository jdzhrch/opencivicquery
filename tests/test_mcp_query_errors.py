from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import Client
from starlette.testclient import TestClient

from opencivicquery import mcp_server
from opencivicquery.audit import AuditLogger
from opencivicquery.config import RuntimeSettings
from opencivicquery.limits import UsageLimiter
from opencivicquery.models import QueryResponse
from opencivicquery.snapshots import FileSnapshotStore, SnapshotError
from opencivicquery.sources.census_geocoder import CensusGeocoder
from opencivicquery.sources.legistar import Legistar
from opencivicquery.sources.muckrock import MuckRock
from opencivicquery.sources.nextrequest import RecordsRequests
from opencivicquery.sources.openstates import OpenStates
from opencivicquery.sources.sec_edgar import SecEdgar
from opencivicquery.sources.sfgov import SfGov
from opencivicquery.sources.socrata import SocrataError, SocrataNetwork

CATALOG_HOST = "api.us.socrata.com"
COMMON_ARGUMENTS = {
    "domain": "data.sf.gov",
    "reporter_question": "OpenCivicQuery error reproduction test",
    "max_rows": 1,
}
GEOMETRY_SELECT = "geoid20, aland20, simplify_preserve_topology(the_geom, 0.00005) as geom"
SOURCE_COLUMN_ERROR = (
    "Query coordinator error: query.soql.no-such-column; No such column: the_geom; "
    'position: Map(row -> 1, column -> 57, line -> "SELECT geoid20, aland20, '
    'simplify_preserve_topology(the_geom, 0.00005) as geom LIMIT 2")'
)
FAILURE_CASES = [
    pytest.param(
        COMMON_ARGUMENTS
        | {
            "dataset_id": "e2st-aufe",
            "select": "count(*) as n",
            "group_by": "tractce20;",
        },
        {
            "code": "INVALID_QUERY_ARGUMENT",
            "message": "group_by contains a forbidden token: ';'",
            "argument": "group_by",
            "http_status": None,
        },
        id="forbidden-grouping-token",
    ),
    pytest.param(
        COMMON_ARGUMENTS
        | {
            "dataset_id": "e2st-aufe",
            "select": "count(*) as n",
            "where": "tractce20 &lt; '030000'",
        },
        {
            "code": "INVALID_QUERY_ARGUMENT",
            "message": "where contains an HTML-escaped operator: &lt;",
            "argument": "where",
            "http_status": None,
        },
        id="escaped-comparison",
    ),
    pytest.param(
        COMMON_ARGUMENTS | {"dataset_id": "p2fw-hsrv", "select": GEOMETRY_SELECT},
        {
            "code": "UNKNOWN_COLUMN",
            "message": "No such column: the_geom.",
            "argument": None,
            "http_status": 400,
        },
        id="missing-geometry-column",
    ),
]


def portal_requests(requests: list[httpx.Request]) -> list[httpx.Request]:
    """Requests that reached a data portal, as opposed to Socrata's shared catalog."""
    return [request for request in requests if request.url.host != CATALOG_HOST]


def build_test_server(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    resource_response: Callable[[], httpx.Response] | None = None,
    settings_overrides: dict[str, Any] | None = None,
    **deployment: Any,
) -> tuple[Any, httpx.AsyncClient, list[httpx.Request], str]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == CATALOG_HOST:
            return httpx.Response(200, json={"results": [{"metadata": {"domain": "data.sf.gov"}}]})
        if request.url.path.startswith("/api/views/"):
            return httpx.Response(
                200,
                json={
                    "id": request.url.path.rsplit("/", 1)[-1],
                    "name": "Census Tracts",
                    "domainCName": "data.sf.gov",
                    "rowsUpdatedAt": 1_700_000_000,
                    "columns": [
                        {"name": field, "fieldName": field, "dataTypeName": kind}
                        for field, kind in (
                            ("tractce20", "text"),
                            ("geoid20", "text"),
                            ("aland20", "number"),
                            ("multipolygon", "multipolygon"),
                        )
                    ],
                },
            )
        if resource_response is not None:
            return resource_response()
        if "the_geom" in request.url.params["$query"]:
            return httpx.Response(400, json={"message": SOURCE_COLUMN_ERROR})
        return httpx.Response(200, json=[{"n": "42"}])

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setenv("TEST_SOCRATA_TOKEN", "test-token")
    deployment.setdefault("socrata", {"portals": "any", "app_token_env": "TEST_SOCRATA_TOKEN"})
    config_path = write_deployment(**deployment)
    monkeypatch.setattr(
        mcp_server,
        "SocrataNetwork",
        lambda **kwargs: SocrataNetwork(**kwargs, client=http_client, max_attempts=1),
    )
    logger_name = f"test-mcp-query-{tmp_path.name}"
    monkeypatch.setattr(
        mcp_server,
        "AuditLogger",
        lambda stream=None: AuditLogger(logging.getLogger(logger_name)),
    )
    settings = RuntimeSettings(
        config_path=config_path,
        snapshot_backend="local",
        snapshot_path=tmp_path / "snapshots",
        **(settings_overrides or {}),
    )
    return mcp_server.create_server(settings), http_client, requests, logger_name


def audit_events(caplog: pytest.LogCaptureFixture, logger_name: str) -> list[dict[str, Any]]:
    return [
        json.loads(record.getMessage()) for record in caplog.records if record.name == logger_name
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("arguments", "expected_error"), FAILURE_CASES)
async def test_exact_reproduction_calls_return_reasons_over_mcp(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    arguments: dict[str, Any],
    expected_error: dict[str, Any],
) -> None:
    server, http_client, requests, logger_name = build_test_server(
        monkeypatch, write_deployment, tmp_path
    )
    caplog.set_level(logging.INFO, logger=logger_name)
    try:
        # Legacy mode serializes the request and response through JSON-RPC, like an MCP client.
        async with Client(server, mode="legacy") as client:
            result = await client.call_tool("query_dataset", arguments)
    finally:
        await http_client.aclose()

    assert result.is_error is True
    assert result.structured_content == {"error": expected_error}
    assert len(result.content) == 1
    assert json.loads(result.content[0].text) == result.structured_content
    assert set(expected_error) == {"code", "message", "argument", "http_status"}
    assert not list((tmp_path / "snapshots").rglob("*.json"))
    if expected_error["http_status"] is None:
        # Unsafe SoQL is refused before any request, including the catalog lookup.
        assert requests == []
        return
    assert [request.url.host for request in requests] == [
        CATALOG_HOST,
        "data.sf.gov",
        "data.sf.gov",
    ]
    assert [request.url.path for request in portal_requests(requests)] == [
        "/api/views/p2fw-hsrv",
        "/resource/p2fw-hsrv.json",
    ]
    assert portal_requests(requests)[1].url.params["$query"] == f"SELECT {GEOMETRY_SELECT} LIMIT 2"
    events = audit_events(caplog, logger_name)
    assert len(events) == 1
    event = events[0]
    assert event["action"] == "query_dataset"
    assert event["status"] == "error"
    assert event["actor_id"] == "anonymous"
    assert event["deployment_id"] == "test-deployment"
    assert event["connection_id"] is None
    assert event["reporter_question"] == arguments["reporter_question"]
    assert event["domain"] == arguments["domain"]
    assert event["dataset_id"] == arguments["dataset_id"]
    for field in ("select", "where", "group_by", "order_by", "max_rows"):
        assert event[f"requested_{field}"] == arguments.get(field)


@pytest.mark.asyncio
async def test_successful_mcp_query_keeps_payload_and_citable_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    server, http_client, requests, logger_name = build_test_server(
        monkeypatch, write_deployment, tmp_path
    )
    caplog.set_level(logging.INFO, logger=logger_name)
    arguments = COMMON_ARGUMENTS | {
        "domain": "Data.SFgov.org",
        "dataset_id": "e2st-aufe",
        "select": "count(*) as n",
        "where": "tractce20 < '030000'",
    }
    try:
        async with Client(server, mode="legacy") as client:
            tool = next(
                tool for tool in (await client.list_tools()).tools if tool.name == "query_dataset"
            )
            result = await client.call_tool("query_dataset", arguments)
    finally:
        await http_client.aclose()

    assert tool.output_schema["type"] == "object"
    assert result.is_error is False
    assert json.loads(result.content[0].text) == result.structured_content
    payload = result.structured_content
    assert set(payload) == set(QueryResponse.model_fields)
    assert payload["domain"] == "data.sf.gov"
    assert payload["rows"] == [{"n": "42"}]
    assert payload["completeness"] == "complete"
    assert payload["returned_row_count"] == 1
    assert payload["presentation_rules"]
    assert payload["query"] == "SELECT count(*) as n WHERE tractce20 < '030000' LIMIT 2"
    assert httpx.URL(payload["query_url"]).params["$query"] == payload["query"]
    snapshot_path = Path(payload["snapshot"]["uri"].removeprefix("file://"))
    frozen = json.loads(snapshot_path.read_text())
    assert frozen["rows"] == payload["rows"]
    assert frozen["query"] == payload["query"]
    assert frozen["deployment_id"] == "test-deployment"
    assert frozen["actor_id"] == "anonymous"
    # One catalog lookup for the alias, then metadata and rows from the canonical portal.
    assert [request.url.host for request in requests] == [
        CATALOG_HOST,
        "data.sf.gov",
        "data.sf.gov",
    ]
    assert all(request.headers["X-App-Token"] == "test-token" for request in requests)
    assert len(list((tmp_path / "snapshots").rglob("*.json"))) == 1
    assert [event["status"] for event in audit_events(caplog, logger_name)] == ["success"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected_code"),
    [
        (401, "SOURCE_ACCESS_DENIED"),
        (403, "SOURCE_ACCESS_DENIED"),
        (404, "DATASET_NOT_FOUND"),
        (503, "SOURCE_UNAVAILABLE"),
    ],
)
async def test_source_http_failures_return_safe_status_reason(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    status: int,
    expected_code: str,
) -> None:
    server, http_client, requests, _ = build_test_server(
        monkeypatch,
        write_deployment,
        tmp_path,
        resource_response=lambda: httpx.Response(
            status,
            json={"message": "private source detail: test-token access_token=private-oauth-value"},
        ),
    )
    try:
        async with Client(server, mode="legacy") as client:
            result = await client.call_tool(
                "query_dataset",
                COMMON_ARGUMENTS | {"dataset_id": "e2st-aufe", "select": "count(*) as n"},
            )
    finally:
        await http_client.aclose()

    assert result.is_error is True
    error = result.structured_content["error"]
    assert error["code"] == expected_code
    assert error["http_status"] == status
    assert f"HTTP {status}" in error["message"]
    public = json.dumps(result.model_dump(mode="json"))
    for private in ("private source detail", "test-token", "private-oauth-value"):
        assert private not in public
    assert len(portal_requests(requests)) == 2
    assert not list((tmp_path / "snapshots").rglob("*.json"))


@pytest.mark.asyncio
async def test_source_query_reason_redacts_credentials_and_limits_size(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    server, http_client, _, logger_name = build_test_server(
        monkeypatch,
        write_deployment,
        tmp_path,
        resource_response=lambda: httpx.Response(
            400,
            json={
                "message": "Invalid comparison. test-token access_token=private-oauth-value "
                + "x" * 1000
            },
        ),
    )
    caplog.set_level(logging.INFO, logger=logger_name)
    try:
        async with Client(server, mode="legacy") as client:
            result = await client.call_tool(
                "query_dataset",
                COMMON_ARGUMENTS | {"dataset_id": "e2st-aufe", "select": "count(*) as n"},
            )
    finally:
        await http_client.aclose()

    assert result.is_error is True
    error = result.structured_content["error"]
    assert error["code"] == "QUERY_REJECTED"
    assert error["message"].startswith("Invalid comparison.")
    assert len(error["message"]) == 500
    public_and_audit = json.dumps(result.model_dump(mode="json")) + caplog.text
    assert "test-token" not in public_and_audit
    assert "private-oauth-value" not in public_and_audit
    assert "[REDACTED]" in error["message"]
    assert len(audit_events(caplog, logger_name)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("source_message", ["", "   "])
async def test_blank_source_reason_retains_a_nonempty_status_reason(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    source_message: str,
) -> None:
    server, http_client, _, _ = build_test_server(
        monkeypatch,
        write_deployment,
        tmp_path,
        resource_response=lambda: httpx.Response(400, json={"message": source_message}),
    )
    try:
        async with Client(server, mode="legacy") as client:
            result = await client.call_tool(
                "query_dataset",
                COMMON_ARGUMENTS | {"dataset_id": "e2st-aufe", "select": "count(*) as n"},
            )
    finally:
        await http_client.aclose()

    assert result.is_error is True
    assert result.structured_content["error"]["code"] == "QUERY_REJECTED"
    assert result.structured_content["error"]["http_status"] == 400
    assert result.structured_content["error"]["message"] == (
        "Socrata rejected the request (HTTP 400)."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("exception_type", [SocrataError, RuntimeError])
async def test_other_source_failures_do_not_disclose_internal_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    exception_type: type[Exception],
) -> None:
    server, http_client, requests, _ = build_test_server(monkeypatch, write_deployment, tmp_path)

    async def fail_query(self: SocrataNetwork, request: Any) -> Any:
        raise exception_type("private storage /private/deployment.json token=private-value")

    monkeypatch.setattr(SocrataNetwork, "query", fail_query)
    try:
        async with Client(server, mode="legacy") as client:
            result = await client.call_tool(
                "query_dataset",
                COMMON_ARGUMENTS | {"dataset_id": "e2st-aufe", "select": "count(*) as n"},
            )
    finally:
        await http_client.aclose()

    assert result.is_error is True
    assert result.structured_content["error"]["code"] == (
        "SOURCE_ERROR" if exception_type is SocrataError else "INTERNAL_ERROR"
    )
    public = json.dumps(result.model_dump(mode="json"))
    assert "private storage" not in public
    assert "private-value" not in public
    assert portal_requests(requests) == []
    assert not list((tmp_path / "snapshots").rglob("*.json"))


@pytest.mark.asyncio
async def test_snapshot_failure_returns_reason_without_data_or_private_path(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
) -> None:
    server, http_client, _, _ = build_test_server(monkeypatch, write_deployment, tmp_path)

    async def fail_snapshot(self: FileSnapshotStore, snapshot: Any) -> Any:
        raise SnapshotError("private path /private/deployment-secret.json")

    monkeypatch.setattr(FileSnapshotStore, "put", fail_snapshot)
    try:
        async with Client(server, mode="legacy") as client:
            result = await client.call_tool(
                "query_dataset",
                COMMON_ARGUMENTS | {"dataset_id": "e2st-aufe", "select": "count(*) as n"},
            )
    finally:
        await http_client.aclose()

    assert result.is_error is True
    assert result.structured_content["error"]["code"] == "SNAPSHOT_ERROR"
    assert set(result.structured_content) == {"error"}
    assert "deployment-secret" not in json.dumps(result.model_dump(mode="json"))
    assert not list((tmp_path / "snapshots").rglob("*.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limits", "calls", "expected_code", "expected_requests"),
    [
        ({"daily_requests": 1, "per_portal_per_minute": 10}, 2, "DAILY_LIMIT_REACHED", 3),
        # The first call confirms the portal through the catalog bucket, the second uses
        # the portal's own bucket, and the third finds that bucket full.
        ({"daily_requests": 10, "per_portal_per_minute": 1}, 3, "PORTAL_RATE_LIMITED", 5),
    ],
)
async def test_usage_limit_becomes_a_tool_error_with_its_code(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    limits: dict[str, int],
    calls: int,
    expected_code: str,
    expected_requests: int,
) -> None:
    server, http_client, requests, logger_name = build_test_server(
        monkeypatch, write_deployment, tmp_path, limits=limits
    )
    caplog.set_level(logging.INFO, logger=logger_name)
    arguments = COMMON_ARGUMENTS | {"dataset_id": "e2st-aufe", "select": "count(*) as n"}
    try:
        async with Client(server, mode="legacy") as client:
            results = [await client.call_tool("query_dataset", arguments) for _ in range(calls)]
    finally:
        await http_client.aclose()

    *admitted, refused = results
    assert all(result.is_error is False for result in admitted)
    assert refused.is_error is True
    error = refused.structured_content["error"]
    assert error["code"] == expected_code
    assert error["argument"] is None
    assert error["http_status"] is None
    assert error["message"]
    assert json.loads(refused.content[0].text) == refused.structured_content
    # The refused call sent nothing upstream and left no snapshot.
    assert len(requests) == expected_requests
    assert len(list((tmp_path / "snapshots").rglob("*.json"))) == calls - 1
    events = audit_events(caplog, logger_name)
    assert [event["status"] for event in events] == ["success"] * (calls - 1) + ["refused"]
    assert events[-1]["error_type"] == expected_code


@pytest.mark.asyncio
async def test_usage_limit_on_search_and_describe_becomes_a_tool_error(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
) -> None:
    server, http_client, requests, _ = build_test_server(monkeypatch, write_deployment, tmp_path)
    monkeypatch.setattr(
        mcp_server,
        "UsageLimiter",
        lambda limits: UsageLimiter(limits.model_copy(update={"daily_requests": 1})),
    )
    question = {"reporter_question": "Which datasets cover evictions?"}
    try:
        async with Client(server, mode="legacy") as client:
            await client.call_tool("search_datasets", {"search_term": "eviction"} | question)
            search = await client.call_tool("search_datasets", {"search_term": "x"} | question)
            describe = await client.call_tool(
                "describe_dataset",
                {"domain": "data.sf.gov", "dataset_id": "e2st-aufe"} | question,
            )
    finally:
        await http_client.aclose()

    for result in (search, describe):
        assert result.is_error is True
        assert result.structured_content["error"]["code"] == "DAILY_LIMIT_REACHED"
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "domain",
    ["127.0.0.1", "localhost", "data.sf.gov:8443", "https://data.sf.gov", "[::1]"],
)
async def test_query_validation_error_becomes_an_invalid_argument_tool_error(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    domain: str,
) -> None:
    server, http_client, requests, logger_name = build_test_server(
        monkeypatch, write_deployment, tmp_path
    )
    caplog.set_level(logging.INFO, logger=logger_name)
    try:
        async with Client(server, mode="legacy") as client:
            result = await client.call_tool(
                "query_dataset",
                COMMON_ARGUMENTS
                | {"domain": domain, "dataset_id": "e2st-aufe", "select": "count(*) as n"},
            )
    finally:
        await http_client.aclose()

    assert result.is_error is True
    error = result.structured_content["error"]
    assert error["code"] == "INVALID_QUERY_ARGUMENT"
    assert error["argument"] == "domain"
    assert error["http_status"] is None
    assert "bare public hostname" in error["message"]
    assert requests == []
    assert not list((tmp_path / "snapshots").rglob("*.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["describe_dataset", "search_datasets"])
async def test_invalid_domain_on_describe_and_search_never_leaves_the_server(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    tool: str,
) -> None:
    server, http_client, requests, _ = build_test_server(monkeypatch, write_deployment, tmp_path)
    arguments: dict[str, Any] = {
        "domain": "169.254.169.254",
        "reporter_question": "Probe",
    }
    if tool == "describe_dataset":
        arguments["dataset_id"] = "e2st-aufe"
    else:
        arguments["search_term"] = "anything"
    try:
        async with Client(server, mode="legacy") as client:
            result = await client.call_tool(tool, arguments)
    finally:
        await http_client.aclose()

    assert result.is_error is True
    assert result.structured_content["error"]["code"] == "INVALID_QUERY_ARGUMENT"
    assert result.structured_content["error"]["argument"] == "domain"
    assert requests == []


@pytest.mark.asyncio
async def test_unknown_and_disallowed_portals_return_their_codes(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
) -> None:
    server, http_client, requests, _ = build_test_server(
        monkeypatch,
        write_deployment,
        tmp_path,
        socrata={"portals": ["data.cityofnewyork.us"], "app_token_env": "TEST_SOCRATA_TOKEN"},
        packs=[],
    )
    try:
        async with Client(server, mode="legacy") as client:
            disallowed = await client.call_tool(
                "query_dataset",
                COMMON_ARGUMENTS | {"dataset_id": "e2st-aufe", "select": "count(*) as n"},
            )
            demo = await client.call_tool(
                "describe_dataset",
                {
                    "domain": "sample.demo.socrata.com",
                    "dataset_id": "e2st-aufe",
                    "reporter_question": "Demo",
                },
            )
    finally:
        await http_client.aclose()

    assert disallowed.structured_content["error"]["code"] == "PORTAL_NOT_ALLOWED"
    assert disallowed.structured_content["error"]["argument"] == "domain"
    assert demo.structured_content["error"]["code"] == "UNKNOWN_PORTAL"
    # The catalog answered once. Neither portal saw a request.
    assert [request.url.host for request in requests] == [CATALOG_HOST]


@pytest.mark.asyncio
async def test_http_transport_serializes_explicit_query_error(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
) -> None:
    server, http_client, requests, _ = build_test_server(monkeypatch, write_deployment, tmp_path)
    app = server.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True
    )
    arguments = COMMON_ARGUMENTS | {
        "dataset_id": "e2st-aufe",
        "select": "count(*) as n",
        "group_by": "tractce20;",
    }
    try:
        with TestClient(app, base_url="http://127.0.0.1:8000") as client:
            response = client.post(
                "/mcp",
                headers={
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2025-06-18",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "query_dataset", "arguments": arguments},
                },
            )
    finally:
        await http_client.aclose()

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["error"]["message"] == (
        "group_by contains a forbidden token: ';'"
    )
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    assert requests == []


@pytest.mark.asyncio
async def test_chained_query_bypass_is_refused_over_mcp_without_any_request(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
) -> None:
    server, http_client, requests, _ = build_test_server(monkeypatch, write_deployment, tmp_path)
    arguments = COMMON_ARGUMENTS | {
        "domain": "data.cityofnewyork.us",
        "dataset_id": "43nn-pn8j",
        "select": "camis",
        "where": (
            "boro = \"a'\" OR camis IS NOT NULL LIMIT 3 |> SELECT count(*) AS n WHERE '1'='1'"
        ),
    }
    try:
        async with Client(server, mode="legacy") as client:
            result = await client.call_tool("query_dataset", arguments)
    finally:
        await http_client.aclose()

    assert result.is_error is True
    assert result.structured_content["error"]["code"] == "INVALID_QUERY_ARGUMENT"
    assert result.structured_content["error"]["argument"] == "where"
    assert requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["search_datasets", "describe_dataset", "query_dataset"])
async def test_a_hanging_source_returns_a_timeout_tool_error(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    tool: str,
) -> None:
    import asyncio

    from opencivicquery import service as service_module

    server, http_client, _, _ = build_test_server(monkeypatch, write_deployment, tmp_path)

    async def hang(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(3600)

    monkeypatch.setattr(SocrataNetwork, "resolve_portal", hang)
    monkeypatch.setattr(SocrataNetwork, "search", hang)
    monkeypatch.setattr(service_module, "UPSTREAM_DEADLINE_SECONDS", 0.05)
    arguments: dict[str, Any] = {"reporter_question": "Timeout reproduction"}
    if tool == "search_datasets":
        arguments["search_term"] = "eviction"
    elif tool == "describe_dataset":
        arguments |= {"domain": "data.sf.gov", "dataset_id": "e2st-aufe"}
    else:
        arguments |= COMMON_ARGUMENTS | {"dataset_id": "e2st-aufe", "select": "count(*) as n"}
    try:
        async with Client(server, mode="legacy") as client:
            result = await asyncio.wait_for(client.call_tool(tool, arguments), timeout=10)
    finally:
        await http_client.aclose()

    assert result.is_error is True
    error = result.structured_content["error"]
    assert error["code"] == "SOURCE_TIMEOUT"
    assert "did not answer in time" in error["message"]
    assert not list((tmp_path / "snapshots").rglob("*.json"))


async def first_snapshot_uri(client: Client) -> str:
    result = await client.call_tool(
        "query_dataset",
        COMMON_ARGUMENTS | {"dataset_id": "e2st-aufe", "select": "count(*) as n"},
    )
    assert result.is_error is False
    return result.structured_content["snapshot"]["uri"]


@pytest.mark.asyncio
async def test_snapshot_tools_return_structured_results(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
) -> None:
    server, http_client, _, _ = build_test_server(monkeypatch, write_deployment, tmp_path)
    try:
        async with Client(server, mode="legacy") as client:
            uri = await first_snapshot_uri(client)
            fetched = await client.call_tool("get_snapshot", {"snapshot_uri": uri})
            pinned = await client.call_tool("pin_snapshot", {"snapshot_uri": uri})
    finally:
        await http_client.aclose()

    assert fetched.is_error is False
    assert fetched.structured_content["deployment_id"] == "test-deployment"
    assert fetched.structured_content["rows"] == [{"n": "42"}]
    assert json.loads(fetched.content[0].text) == fetched.structured_content
    assert pinned.is_error is False
    assert pinned.structured_content["retention"] == "pinned"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["get_snapshot", "pin_snapshot"])
async def test_snapshot_errors_become_tool_errors_without_private_paths(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    tool: str,
) -> None:
    server, http_client, _, _ = build_test_server(monkeypatch, write_deployment, tmp_path)
    foreign = (tmp_path / "private-area" / "temporary" / "other" / "x.json").as_uri()
    try:
        async with Client(server, mode="legacy") as client:
            results = [
                await client.call_tool(tool, {"snapshot_uri": uri})
                for uri in (foreign, "gs://bucket/temporary/test-deployment/x.json")
            ]
    finally:
        await http_client.aclose()

    for result in results:
        assert result.is_error is True
        assert result.structured_content["error"]["code"] == "SNAPSHOT_ERROR"
        assert "private-area" not in json.dumps(result.model_dump(mode="json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["get_snapshot", "pin_snapshot"])
async def test_snapshot_uri_longer_than_512_characters_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    tool: str,
) -> None:
    server, http_client, _, _ = build_test_server(monkeypatch, write_deployment, tmp_path)
    try:
        async with Client(server, mode="legacy") as client:
            result = await client.call_tool(tool, {"snapshot_uri": "file:///" + "a" * 520})
    finally:
        await http_client.aclose()

    # The SDK refuses the argument before the tool runs, so no store lookup happens.
    assert result.is_error is True
    assert result.structured_content is None
    assert "at most 512 characters" in result.content[0].text


@pytest.mark.asyncio
async def test_snapshot_rate_limit_becomes_a_tool_error(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    server, http_client, _, logger_name = build_test_server(
        monkeypatch,
        write_deployment,
        tmp_path,
        limits={"daily_requests": 100, "per_portal_per_minute": 1},
    )
    caplog.set_level(logging.INFO, logger=logger_name)
    try:
        async with Client(server, mode="legacy") as client:
            uri = await first_snapshot_uri(client)
            await client.call_tool("get_snapshot", {"snapshot_uri": uri})
            refused = await client.call_tool("pin_snapshot", {"snapshot_uri": uri})
    finally:
        await http_client.aclose()

    assert refused.is_error is True
    assert refused.structured_content["error"]["code"] == "PORTAL_RATE_LIMITED"
    last = audit_events(caplog, logger_name)[-1]
    assert (last["action"], last["status"], last["portal"]) == (
        "pin_snapshot",
        "refused",
        "snapshots",
    )


def _post_query(client: TestClient, arguments: dict[str, Any], forwarded_for: str) -> dict:
    response = client.post(
        "/mcp",
        headers={
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-06-18",
            "X-Forwarded-For": forwarded_for,
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "query_dataset", "arguments": arguments},
        },
    )
    assert response.status_code == 200
    return response.json()["result"]


@pytest.mark.asyncio
async def test_per_client_cap_uses_the_last_forwarded_address_and_resists_spoofing(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    server, http_client, _, logger_name = build_test_server(
        monkeypatch,
        write_deployment,
        tmp_path,
        limits={
            "daily_requests": 100,
            "per_portal_per_minute": 100,
            "per_client_daily": 2,
            "client_address": "x-forwarded-for-last",
        },
    )
    caplog.set_level(logging.INFO, logger=logger_name)
    app = server.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True
    )
    arguments = COMMON_ARGUMENTS | {"dataset_id": "e2st-aufe", "select": "count(*) as n"}
    try:
        with TestClient(app, base_url="http://127.0.0.1:8000") as client:
            # The proxy appends the real address last; whatever the caller sends in
            # front of it must not create a fresh allowance.
            first = _post_query(client, arguments, "8.8.8.8")
            second = _post_query(client, arguments, "1.1.1.1, 8.8.8.8")
            third = _post_query(client, arguments, "9.9.9.9,8.8.8.8")
            other_client = _post_query(client, arguments, "8.8.4.4")
    finally:
        await http_client.aclose()

    assert first["isError"] is False
    assert second["isError"] is False
    assert third["isError"] is True
    assert third["structuredContent"]["error"]["code"] == "CLIENT_DAILY_LIMIT_REACHED"
    assert other_client["isError"] is False
    events = audit_events(caplog, logger_name)
    hashes = [event["client_hash"] for event in events]
    assert hashes[0] == hashes[1] == hashes[2] != hashes[3]
    assert all("8.8.8.8" not in json.dumps(event) for event in events)
    assert all(event["client_capped"] is True for event in events)


@pytest.mark.asyncio
async def test_ipv6_slash_64_is_one_client_and_shared_egress_is_not_capped(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
) -> None:
    server, http_client, _, _ = build_test_server(
        monkeypatch,
        write_deployment,
        tmp_path,
        limits={
            "daily_requests": 100,
            "per_portal_per_minute": 100,
            "per_client_daily": 1,
            "client_address": "x-forwarded-for-last",
            "shared_networks": ["20.98.18.80/28"],
        },
    )
    app = server.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True
    )
    arguments = COMMON_ARGUMENTS | {"dataset_id": "e2st-aufe", "select": "count(*) as n"}
    try:
        with TestClient(app, base_url="http://127.0.0.1:8000") as client:
            first = _post_query(client, arguments, "2606:4700:4700::1111")
            rotated = _post_query(client, arguments, "2606:4700:4700:0:ffff::9")
            connector_calls = [_post_query(client, arguments, "20.98.18.85") for _ in range(3)]
            proxyless = [_post_query(client, arguments, "0.0.0.0") for _ in range(3)]
    finally:
        await http_client.aclose()

    assert first["isError"] is False
    assert rotated["structuredContent"]["error"]["code"] == "CLIENT_DAILY_LIMIT_REACHED"
    # Many users share a hosted connector's egress, so it meets only the global caps.
    assert all(result["isError"] is False for result in connector_calls)
    assert all(result["isError"] is False for result in proxyless)


GEOCODER_ANSWER = {
    "result": {
        "input": {
            "address": {"address": "1 Dr Carlton B Goodlett Pl, San Francisco, CA 94102"},
            "vintage": {"vintageName": "Current_Current", "vintageDescription": "Current"},
            "benchmark": {"benchmarkName": "Public_AR_Current", "benchmarkDescription": "AR"},
        },
        "addressMatches": [
            {
                "matchedAddress": "1 DR CARLTON P GOODLETT PL, SAN FRANCISCO, CA, 94102",
                "coordinates": {"x": -122.418, "y": 37.778},
                "tigerLine": {"tigerLineId": "635441232", "side": "L"},
                "geographies": {
                    "Census Tracts": [{"GEOID": "06075012405", "NAME": "Census Tract 124.05"}]
                },
            }
        ],
    }
}


def patch_geocoder(
    monkeypatch: pytest.MonkeyPatch, response: httpx.Response
) -> tuple[httpx.AsyncClient, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return response

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(mcp_server, "CensusGeocoder", lambda: CensusGeocoder(client=client))
    return client, requests


@pytest.mark.asyncio
async def test_geocode_address_returns_evidence_over_mcp(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    geocoder_client, geocoder_requests = patch_geocoder(
        monkeypatch, httpx.Response(200, json=GEOCODER_ANSWER)
    )
    server, http_client, socrata_requests, logger_name = build_test_server(
        monkeypatch, write_deployment, tmp_path
    )
    caplog.set_level(logging.INFO, logger=logger_name)
    try:
        async with Client(server, mode="legacy") as client:
            result = await client.call_tool(
                "geocode_address",
                {
                    "address": "1 Dr Carlton B Goodlett Pl, San Francisco, CA 94102",
                    "reporter_question": "Which census tract is City Hall in?",
                },
            )
    finally:
        await http_client.aclose()
        await geocoder_client.aclose()

    assert result.is_error is False
    payload = result.structured_content
    QueryResponse.model_validate(payload)
    assert payload["rows"][0]["geographies"]["Census Tracts"][0]["GEOID"] == "06075012405"
    assert payload["domain"] == "geocoding.geo.census.gov"
    assert payload["snapshot"]["uri"].startswith("file://")
    assert [request.url.host for request in geocoder_requests] == ["geocoding.geo.census.gov"]
    assert socrata_requests == []
    (event,) = audit_events(caplog, logger_name)
    assert event["action"] == "geocode_address"
    assert event["status"] == "success"


@pytest.mark.asyncio
async def test_geocode_address_failure_is_a_tool_error_over_mcp(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
) -> None:
    geocoder_client, _ = patch_geocoder(
        monkeypatch,
        httpx.Response(400, json={"errors": ["Invalid benchmark in request"], "status": "400"}),
    )
    server, http_client, _, _ = build_test_server(monkeypatch, write_deployment, tmp_path)
    try:
        async with Client(server, mode="legacy") as client:
            result = await client.call_tool(
                "geocode_address",
                {"address": "1 Main St, Springfield", "reporter_question": "Where is it?"},
            )
    finally:
        await http_client.aclose()
        await geocoder_client.aclose()

    assert result.is_error is True
    assert result.structured_content == {
        "error": {
            "code": "QUERY_REJECTED",
            "message": "Invalid benchmark in request",
            "argument": None,
            "http_status": 400,
        }
    }
    assert not list((tmp_path / "snapshots").rglob("*.json"))


def patch_legistar(
    monkeypatch: pytest.MonkeyPatch,
    response: httpx.Response | Callable[[httpx.Request], httpx.Response],
) -> tuple[httpx.AsyncClient, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return response(request) if callable(response) else response

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(mcp_server, "Legistar", lambda **kwargs: Legistar(client=client, **kwargs))
    return client, requests


LEGISTAR_MEETING = {
    "EventId": 9617,
    "EventBodyName": "City Council",
    "EventDate": "2026-11-19T00:00:00",
    "EventMinutesStatusName": "DRAFT",
    "EventInSiteURL": "https://oakland.legistar.com/MeetingDetail.aspx?LEGID=9617",
}


@pytest.mark.asyncio
async def test_find_meetings_returns_evidence_over_mcp(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    legistar_client, legistar_requests = patch_legistar(
        monkeypatch, httpx.Response(200, json=[LEGISTAR_MEETING])
    )
    server, http_client, socrata_requests, logger_name = build_test_server(
        monkeypatch, write_deployment, tmp_path
    )
    caplog.set_level(logging.INFO, logger=logger_name)
    try:
        async with Client(server, mode="legacy") as client:
            result = await client.call_tool(
                "find_meetings",
                {
                    "client": "oakland",
                    "start_date": "2026-11-01",
                    "end_date": "2026-11-20",
                    "body": "council",
                    "reporter_question": "When did the council last meet?",
                },
            )
    finally:
        await http_client.aclose()
        await legistar_client.aclose()

    assert result.is_error is False
    payload = result.structured_content
    QueryResponse.model_validate(payload)
    assert payload["rows"][0]["EventId"] == 9617
    assert payload["domain"] == "webapi.legistar.com"
    assert payload["methodology"]["row_grain"].startswith("One meeting")
    assert payload["presentation_rules"][0].startswith("Cite each meeting")
    assert payload["snapshot"]["uri"].startswith("file://")
    assert [request.url.host for request in legistar_requests] == ["webapi.legistar.com"]
    assert socrata_requests == []
    (event,) = audit_events(caplog, logger_name)
    assert event["action"] == "find_meetings"
    assert event["status"] == "success"
    assert event["arguments"]["client"] == "oakland"
    # Arguments sit under one key, so none can replace the audit record's own fields.
    assert event["event_id"] != 9617
    assert event["reporter_question"] == "When did the council last meet?"


@pytest.mark.asyncio
async def test_an_invalid_legistar_client_is_refused_and_audited_without_a_request(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    legistar_client, legistar_requests = patch_legistar(monkeypatch, httpx.Response(200, json=[]))
    server, http_client, _, logger_name = build_test_server(
        monkeypatch,
        write_deployment,
        tmp_path,
        limits={"daily_requests": 1, "per_portal_per_minute": 1},
    )
    caplog.set_level(logging.INFO, logger=logger_name)
    arguments = {
        "client": "evil.example.com",
        "start_date": "2026-11-01",
        "end_date": "2026-11-20",
        "reporter_question": "When did they meet?",
    }
    try:
        async with Client(server, mode="legacy") as client:
            refused = await client.call_tool("find_meetings", arguments)
            # The refusal cost no allowance, so the one daily request is still there.
            allowed = await client.call_tool("find_meetings", arguments | {"client": "oakland"})
    finally:
        await http_client.aclose()
        await legistar_client.aclose()

    assert refused.is_error is True
    assert refused.structured_content["error"]["code"] == "INVALID_QUERY_ARGUMENT"
    assert refused.structured_content["error"]["argument"] == "client"
    assert allowed.is_error is False
    assert [request.url.path for request in legistar_requests] == ["/v1/oakland/events"]
    first, second = audit_events(caplog, logger_name)
    assert first["status"] == "error"
    assert first["arguments"]["client"] == "evil.example.com"
    assert first["domain"] == "webapi.legistar.com"
    assert second["status"] == "success"


@pytest.mark.asyncio
async def test_meeting_items_from_a_legistar_page_return_evidence_over_mcp(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Recorded from sfgov.legistar.com on 2026-11-26; see tests/fixtures/legistar/README.md.
    meeting_page = (
        Path(__file__).parent / "fixtures" / "legistar" / "meeting_detail.html"
    ).read_text(encoding="utf-8")
    guid = "9A52EBCA-0730-4056-9FDE-A7AF7B764B17"

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "webapi.legistar.com":
            return httpx.Response(
                400,
                text="'Agenda Draft Status' is not setup in settings.",
                headers={"Content-Type": "text/plain"},
            )
        return httpx.Response(200, text=meeting_page)

    legistar_client, legistar_requests = patch_legistar(monkeypatch, route)
    server, http_client, _, logger_name = build_test_server(monkeypatch, write_deployment, tmp_path)
    caplog.set_level(logging.INFO, logger=logger_name)
    arguments = {
        "client": "sfgov",
        "event_id": 1439610,
        "reporter_question": "What did the Rules Committee take up?",
    }
    try:
        async with Client(server, mode="legacy") as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            without_guid = await client.call_tool("get_meeting_items", arguments)
            malformed = await client.call_tool(
                "get_meeting_items", arguments | {"event_guid": "x" * 36}
            )
            result = await client.call_tool("get_meeting_items", arguments | {"event_guid": guid})
    finally:
        await http_client.aclose()
        await legistar_client.aclose()

    for name in ("get_meeting_items", "get_item_votes"):
        schema = tools[name].input_schema
        assert "event_guid" in schema["properties"]
        assert "event_guid" not in schema["required"]
    assert without_guid.structured_content["error"]["code"] == "EVENT_GUID_REQUIRED"
    assert malformed.structured_content["error"]["code"] == "INVALID_QUERY_ARGUMENT"
    assert result.is_error is False
    payload = result.structured_content
    QueryResponse.model_validate(payload)
    assert payload["domain"] == "sfgov.legistar.com"
    assert payload["returned_row_count"] == 7
    assert payload["completeness"] == "complete"
    assert payload["rows"][-1]["EventItemMatterFile"] == "260875"
    assert (
        payload["query_url"]
        == payload["source_url"]
        == (f"https://sfgov.legistar.com/MeetingDetail.aspx?ID=1439610&GUID={guid}")
    )
    assert payload["warnings"][0].startswith("The Legistar API copy for sfgov cannot answer")
    assert payload["presentation_rules"][0].startswith("WEBSITE PAGES.")
    # A row is one recorded action; the 7 rows of this meeting hold 5 files.
    assert payload["methodology"]["row_grain"].startswith("One action the clerk recorded")
    assert len({row["EventItemMatterFile"] for row in payload["rows"]}) == 5
    assert payload["snapshot"]["uri"].startswith("file://")
    assert [request.url.host for request in legistar_requests] == [
        "webapi.legistar.com",
        "webapi.legistar.com",
        "sfgov.legistar.com",
    ]
    events = audit_events(caplog, logger_name)
    assert [event["status"] for event in events] == ["error", "error", "success"]
    assert events[-1]["arguments"]["event_guid"] == guid
    assert events[-1]["domain"] == "sfgov.legistar.com"
    assert "LEGISTAR_WEB_PAGES" in events[-1]["presentation_escalations"]


@pytest.mark.asyncio
async def test_sec_filings_without_a_contact_refuse_without_a_request(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    requests: list[httpx.Request] = []
    sec_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: requests.append(request) or httpx.Response(200)
        )
    )
    monkeypatch.setattr(
        mcp_server, "SecEdgar", lambda contact: SecEdgar(contact=contact, client=sec_client)
    )
    server, http_client, _, logger_name = build_test_server(monkeypatch, write_deployment, tmp_path)
    caplog.set_level(logging.INFO, logger=logger_name)
    try:
        async with Client(server, mode="legacy") as client:
            result = await client.call_tool(
                "find_sec_filings",
                {"company": "AAPL", "reporter_question": "What did Apple file this year?"},
            )
    finally:
        await http_client.aclose()
        await sec_client.aclose()

    assert result.is_error is True
    assert result.structured_content["error"]["code"] == "SOURCE_NOT_CONFIGURED"
    assert requests == []
    (event,) = audit_events(caplog, logger_name)
    assert event["action"] == "find_sec_filings"
    assert event["status"] == "error"
    assert event["domain"] == "data.sec.gov"


SFGOV_FIXTURES = Path(__file__).parent / "fixtures" / "sfgov"


def sfgov_fixture(name: str) -> dict[str, Any]:
    """A response recorded from api.sf.gov on 2026-11-26, long text trimmed."""
    return json.loads((SFGOV_FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def patch_sfgov(
    monkeypatch: pytest.MonkeyPatch,
    route: Callable[[httpx.Request], httpx.Response] | None = None,
) -> tuple[httpx.AsyncClient, list[httpx.Request]]:
    """Answer SF.gov requests from the recorded fixtures, or from route when given."""
    requests: list[httpx.Request] = []

    def recorded(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if request.url.path == "/api/v2/documents/":
            name = "search_documents"
        elif params.get("type") == "sf.Agency":
            words = params["search"].casefold()
            name = (
                "agency_search_police_commission"
                if "police" in words
                else ("agency_search_mayor_office")
            )
        elif params.get("type") == "sf.News":
            name = "news_mayor"
        elif params.get("type") == "sf.Meeting":
            name = "meetings_police_commission"
        else:
            name = "search_pages"
        return httpx.Response(200, json=sfgov_fixture(name))

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return (route or recorded)(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(
        mcp_server,
        "SfGov",
        lambda **kwargs: SfGov(client=client, min_request_interval=0, **kwargs),
    )
    return client, requests


@pytest.mark.asyncio
async def test_sfgov_tools_return_evidence_over_mcp(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sfgov_client, sfgov_requests = patch_sfgov(monkeypatch)
    server, http_client, socrata_requests, logger_name = build_test_server(
        monkeypatch, write_deployment, tmp_path
    )
    caplog.set_level(logging.INFO, logger=logger_name)
    try:
        async with Client(server, mode="legacy") as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            news = await client.call_tool(
                "find_sfgov_news",
                {
                    "agency": " office of the mayor ",
                    "start_date": "2026-11-24",
                    "end_date": "2026-11-30",
                    "reporter_question": "What did the Mayor announce this week?",
                },
            )
            meetings = await client.call_tool(
                "find_sfgov_meetings",
                {
                    "agency": "Police Commission",
                    "start_date": "2025-01-01",
                    "end_date": "2025-12-31",
                    "reporter_question": "When did the Police Commission meet in 2025?",
                },
            )
            pages = await client.call_tool(
                "search_sfgov",
                {"text": "Point-in-Time count", "reporter_question": "Find the PIT count report"},
            )
            documents = await client.call_tool(
                "search_sfgov",
                {
                    "text": "point in time count",
                    "kind": "documents",
                    "reporter_question": "Find the PIT count report file",
                },
            )
            stored = await client.call_tool(
                "get_snapshot", {"snapshot_uri": meetings.structured_content["snapshot"]["uri"]}
            )
    finally:
        await http_client.aclose()
        await sfgov_client.aclose()

    news_schema = tools["find_sfgov_news"].input_schema
    assert "agency" not in news_schema["required"]
    assert {"start_date", "end_date", "reporter_question"} <= set(news_schema["required"])
    assert "agency" in tools["find_sfgov_meetings"].input_schema["required"]
    assert tools["search_sfgov"].input_schema["properties"]["kind"]["enum"] == [
        "pages",
        "documents",
    ]
    for result in (news, meetings, pages, documents):
        assert result.is_error is False
        payload = result.structured_content
        QueryResponse.model_validate(payload)
        assert payload["domain"] == "api.sf.gov"
        assert payload["snapshot"]["uri"].startswith("file://")
        assert payload["query_url"].startswith("https://api.sf.gov/api/v2/")
        assert payload["source_updated_at"] is None
        assert payload["presentation_rules"]
    assert {request.url.host for request in sfgov_requests} == {"api.sf.gov"}
    assert all(
        request.headers["User-Agent"].startswith("OpenCivicQuery/") for request in sfgov_requests
    )
    assert socrata_requests == []

    payload = news.structured_content
    assert payload["dataset_name"] == "SF.gov news: Office of the Mayor, 2026-11-24 to 2026-11-30"
    assert payload["completeness"] == "complete"
    assert [row["page_id"] for row in payload["rows"]] == [110692]
    assert payload["methodology"]["row_grain"].startswith("One English news page")
    assert any("primary agency" in warning for warning in payload["warnings"])
    assert any(rule.startswith("Link each row") for rule in payload["presentation_rules"])

    payload = meetings.structured_content
    assert payload["completeness"] == "complete"
    assert [row["meeting_date"] for row in payload["rows"]] == [
        "2025-10-22",
        "2025-09-03",
        "2025-08-27",
        "2025-08-13",
        None,
    ]
    assert payload["rows"][0]["end_date"] == "2025-10-29"
    assert payload["rows"][1]["documents"][0]["url"].startswith("https://media.api.sf.gov/")
    assert payload["warnings"][0].startswith("1 meeting page(s) of this body carry no date")
    # The snapshot keeps the nested document and video lists as the answer gave them.
    assert stored.is_error is False
    assert stored.structured_content["rows"] == payload["rows"]
    assert stored.structured_content["warnings"] == payload["warnings"]

    payload = pages.structured_content
    assert payload["completeness"] == "truncated"
    assert payload["returned_row_count"] == 8
    assert payload["rows"][0]["page_url"].startswith("https://www.sf.gov/")
    assert payload["warnings"][0].startswith("PARTIAL: 9 pages match")
    assert any(
        rule.startswith("PARTIAL") or "partial" in rule.lower()
        for rule in (payload["presentation_rules"])
    )
    assert documents.structured_content["rows"][0]["file_url"].startswith(
        "https://media.api.sf.gov/documents/"
    )

    events = [event for event in audit_events(caplog, logger_name) if "sfgov" in event["action"]]
    assert [event["action"] for event in events] == [
        "find_sfgov_news",
        "find_sfgov_meetings",
        "search_sfgov",
        "search_sfgov",
    ]
    assert all(event["status"] == "success" and event["domain"] == "api.sf.gov" for event in events)
    assert events[0]["arguments"] == {
        "agency": "office of the mayor",
        "start_date": "2026-11-24",
        "end_date": "2026-11-30",
    }
    assert events[2]["arguments"] == {"text": "Point in Time count", "kind": "pages"}
    assert events[0]["reporter_question"] == "What did the Mayor announce this week?"


@pytest.mark.asyncio
async def test_sfgov_refusals_and_failures_are_tool_errors_without_snapshots(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sfgov_client, sfgov_requests = patch_sfgov(monkeypatch)
    server, http_client, _, logger_name = build_test_server(monkeypatch, write_deployment, tmp_path)
    caplog.set_level(logging.INFO, logger=logger_name)
    question = {"reporter_question": "SF.gov refusal test"}
    dates = {"start_date": "2026-10-01", "end_date": "2026-10-31"}
    try:
        async with Client(server, mode="legacy") as client:
            bad_date = await client.call_tool(
                "find_sfgov_news", question | {"start_date": "2026-10-32", "end_date": "2026-10-31"}
            )
            bad_text = await client.call_tool("search_sfgov", question | {"text": "?!"})
            bad_kind = await client.call_tool(
                "search_sfgov", question | {"text": "budget", "kind": "images"}
            )
            no_agency = await client.call_tool("find_sfgov_meetings", question | dates)
            blank_agency = await client.call_tool(
                "find_sfgov_meetings", question | dates | {"agency": ""}
            )
            sent_before_lookup = len(sfgov_requests)
            inexact = await client.call_tool(
                "find_sfgov_news", question | dates | {"agency": "Mayor\u2019s office"}
            )
            empty_agency = await client.call_tool(
                "find_sfgov_news", question | dates | {"agency": ""}
            )
    finally:
        await http_client.aclose()
        await sfgov_client.aclose()

    assert sent_before_lookup == 0
    # A required agency sent empty gets the source's own typed refusal, like any bad name.
    for refused, argument in (
        (bad_date, "start_date"),
        (bad_text, "text"),
        (blank_agency, "agency"),
    ):
        assert refused.is_error is True
        error = refused.structured_content["error"]
        assert error["code"] == "INVALID_QUERY_ARGUMENT" and error["argument"] == argument
    assert bad_kind.is_error is True
    assert no_agency.is_error is True
    assert inexact.is_error is True
    error = inexact.structured_content["error"]
    assert error["code"] == "NOT_FOUND" and error["argument"] == "agency"
    assert "Office of the Mayor; Mayor's Office of Innovation" in error["message"]
    # An empty agency means every agency: one request, no agency lookup.
    assert empty_agency.is_error is False
    assert empty_agency.structured_content["dataset_name"].startswith("SF.gov news: all agencies")
    assert [request.url.params["type"] for request in sfgov_requests] == ["sf.Agency", "sf.News"]
    assert len(list((tmp_path / "snapshots").rglob("*.json"))) == 1
    events = [event for event in audit_events(caplog, logger_name) if "sfgov" in event["action"]]
    assert [event["status"] for event in events] == ["error"] * 4 + ["success"]
    assert [event["error_type"] for event in events[:4]] == [
        "INVALID_QUERY_ARGUMENT",
        "INVALID_QUERY_ARGUMENT",
        "INVALID_QUERY_ARGUMENT",
        "NOT_FOUND",
    ]
    # Refusals are filed under the SF.gov host too, not under another source's.
    assert all(event["domain"] == "api.sf.gov" for event in events)


@pytest.mark.asyncio
async def test_sfgov_slow_down_pauses_lookups_without_spending_allowances(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
) -> None:
    sfgov_client, sfgov_requests = patch_sfgov(
        monkeypatch, lambda _: httpx.Response(429, text="Too many requests")
    )
    server, http_client, _, _ = build_test_server(
        monkeypatch,
        write_deployment,
        tmp_path,
        limits={"daily_requests": 2, "per_portal_per_minute": 100},
    )
    arguments = {"text": "budget", "reporter_question": "SF.gov slow-down test"}
    dates = {"start_date": "2026-10-01", "end_date": "2026-10-31"}
    try:
        async with Client(server, mode="legacy") as client:
            limited = await client.call_tool("search_sfgov", arguments)
            paused = [
                await client.call_tool("search_sfgov", arguments),
                await client.call_tool(
                    "find_sfgov_news", dates | {"reporter_question": "SF.gov slow-down test"}
                ),
                await client.call_tool(
                    "find_sfgov_meetings",
                    dates | {"agency": "Police Commission", "reporter_question": "slow-down"},
                ),
            ]
    finally:
        await http_client.aclose()
        await sfgov_client.aclose()

    error = limited.structured_content["error"]
    assert limited.is_error is True
    assert error["code"] == "SOURCE_RATE_LIMITED" and error["http_status"] == 429
    assert "was not retried" in error["message"] and "Try again in a minute" in error["message"]
    # The pause covers all three tools. With a daily allowance of two, a third call that
    # spent one would answer DAILY_LIMIT_REACHED; these never spend one and send nothing.
    for result in paused:
        assert result.is_error is True
        error = result.structured_content["error"]
        assert error["code"] == "SOURCE_RATE_LIMITED" and error["http_status"] is None
        assert "was not sent. Try again in about" in error["message"]
    assert len(sfgov_requests) == 1
    assert not list((tmp_path / "snapshots").rglob("*.json"))


@pytest.mark.asyncio
async def test_an_sfgov_outage_is_a_tool_error_after_one_request(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
) -> None:
    sfgov_client, sfgov_requests = patch_sfgov(
        monkeypatch, lambda _: httpx.Response(503, text="<html>Service unavailable</html>")
    )
    server, http_client, _, _ = build_test_server(monkeypatch, write_deployment, tmp_path)
    try:
        async with Client(server, mode="legacy") as client:
            down = await client.call_tool(
                "search_sfgov", {"text": "budget", "reporter_question": "SF.gov outage test"}
            )
    finally:
        await http_client.aclose()
        await sfgov_client.aclose()

    assert down.is_error is True
    assert down.structured_content["error"]["code"] == "SOURCE_UNAVAILABLE"
    assert "HTTP 503" in down.structured_content["error"]["message"]
    assert len(sfgov_requests) == 1
    assert not list((tmp_path / "snapshots").rglob("*.json"))


@pytest.mark.asyncio
async def test_an_unanswering_sfgov_answers_from_the_daily_copy_over_mcp(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from datetime import UTC, date, datetime

    from opencivicquery.sources.sfgov_copy import (
        CopyAgency,
        CopyNews,
        LocalCopyStore,
        SfGovCopy,
        encode_copy,
    )

    taken = datetime(2026, 11, 27, 11, 0, tzinfo=UTC)
    daily = SfGovCopy(
        copied_at=taken,
        agencies=[
            CopyAgency(
                page_id=559,
                title="Office of the Mayor",
                page_url="https://www.sf.gov/departments--office-mayor",
                copied_at=taken,
                news_total=1,
                meetings_total=0,
                news_complete=True,
                meetings_complete=True,
            )
        ],
        news=[
            CopyNews(
                page_id=110692,
                agency_id=559,
                date=date(2026, 11, 24),
                title="Mayor Lurie Signs Legislation Increasing Relocation Payments",
                news_type="news",
                abstract="Raises Required Ellis Act Payments by 25%",
                page_url="https://www.sf.gov/news-mayor-lurie-signs-legislation",
                text="SAN FRANCISCO - Mayor Daniel Lurie today signed legislation.",
                text_read_at=taken,
            )
        ],
        meetings=[],
        documents=[],
    )
    await LocalCopyStore(tmp_path / "snapshots").write(encode_copy(daily))
    sfgov_client, sfgov_requests = patch_sfgov(monkeypatch, lambda _: httpx.Response(202))
    server, http_client, _, logger_name = build_test_server(monkeypatch, write_deployment, tmp_path)
    caplog.set_level(logging.INFO, logger=logger_name)
    question = {"reporter_question": "What did the Mayor announce this week?"}
    try:
        async with Client(server, mode="legacy") as client:
            news = await client.call_tool(
                "find_sfgov_news",
                question
                | {
                    "agency": "Office of the Mayor",
                    "start_date": "2026-11-20",
                    "end_date": "2026-11-26",
                },
            )
            outside = await client.call_tool(
                "find_sfgov_meetings",
                question
                | {
                    "agency": "Police Commission",
                    "start_date": "2026-11-01",
                    "end_date": "2026-11-30",
                },
            )
            stored = await client.call_tool(
                "get_snapshot", {"snapshot_uri": news.structured_content["snapshot"]["uri"]}
            )
            page = await client.call_tool("get_sfgov_page", question | {"page_id": 110692})
    finally:
        await http_client.aclose()
        await sfgov_client.aclose()

    assert page.is_error is False
    page_payload = page.structured_content
    assert page_payload["rows"][0]["text"].startswith("SAN FRANCISCO")
    assert page_payload["warnings"][0].startswith("FROM THE DAILY COPY.")
    assert page_payload["snapshot"]["uri"].startswith("file://")
    assert news.is_error is False
    payload = news.structured_content
    QueryResponse.model_validate(payload)
    assert [row["page_id"] for row in payload["rows"]] == [110692]
    assert "text" not in payload["rows"][0]
    assert payload["completeness"] == "limited"
    assert payload["query_url"] is None
    assert payload["source_updated_at"] == taken.isoformat()
    assert payload["warnings"][0].startswith("FROM THE DAILY COPY.")
    assert payload["presentation_rules"][0].startswith("FROM A DAILY COPY, NOT LIVE.")
    assert any(
        rule.startswith("End your reply with this sentence")
        for rule in payload["presentation_rules"]
    )
    assert "COMPLETENESS IS LIMITED" in " ".join(payload["presentation_rules"])
    assert stored.structured_content["rows"] == payload["rows"]
    assert outside.is_error is True
    error = outside.structured_content["error"]
    assert error["code"] == "NOT_FOUND" and "covers only these agencies" in error["message"]
    # One request without data; every later call in the hour goes straight to the copy.
    assert len(sfgov_requests) == 1
    events = [event for event in audit_events(caplog, logger_name) if "sfgov" in event["action"]]
    assert events[0]["status"] == "success"
    assert "SFGOV_DAILY_COPY" in events[0]["presentation_escalations"]
    assert events[1]["status"] == "error" and events[1]["error_type"] == "NOT_FOUND"
    assert events[2]["action"] == "get_sfgov_page" and events[2]["arguments"] == {"page_id": 110692}


OPENSTATES_FIXTURES = Path(__file__).parent / "fixtures" / "openstates"
OPENSTATES_KEY = "test-openstates-key-0123"


@pytest.mark.asyncio
async def test_california_bill_tools_return_evidence_without_the_key_over_mcp(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    requests: list[httpx.Request] = []

    def recorded(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        name = (
            "jurisdiction_ca"
            if path.startswith("/jurisdictions/")
            else "search_sponsor_wiener"
            if path == "/bills"
            else "bill_sb79"
        )
        return httpx.Response(
            200, json=json.loads((OPENSTATES_FIXTURES / f"{name}.json").read_text())
        )

    states_client = httpx.AsyncClient(transport=httpx.MockTransport(recorded))
    monkeypatch.setattr(
        mcp_server,
        "OpenStates",
        lambda **kwargs: OpenStates(client=states_client, **kwargs),
    )
    server, http_client, _, logger_name = build_test_server(
        monkeypatch,
        write_deployment,
        tmp_path,
        settings_overrides={"openstates_api_key": OPENSTATES_KEY},
    )
    caplog.set_level(logging.INFO, logger=logger_name)
    try:
        async with Client(server, mode="legacy") as client:
            search = await client.call_tool(
                "search_california_bills",
                {
                    "sponsor": "Wiener",
                    "role": "author",
                    "reporter_question": "What has Wiener authored?",
                },
            )
            bill = await client.call_tool(
                "get_california_bill",
                {"bill": "sb 79", "reporter_question": "How did the Assembly vote on SB 79?"},
            )
            refused = await client.call_tool(
                "get_california_bill", {"bill": "Prop 50", "reporter_question": "Prop 50?"}
            )
    finally:
        await http_client.aclose()
        await states_client.aclose()

    for result in (search, bill):
        assert result.is_error is False
        payload = result.structured_content
        QueryResponse.model_validate(payload)
        assert payload["domain"] == "v3.openstates.org"
        assert payload["query_url"] is None
        assert payload["source_updated_at"] == "2026-11-27T14:51:36.214309+00:00"
        assert payload["presentation_rules"]
    assert refused.is_error is True
    assert bill.structured_content["rows"][0]["identifier"] == "SB 79"
    assert search.structured_content["completeness"] == "truncated"
    snapshots = list((tmp_path / "snapshots").rglob("*.json"))
    assert snapshots
    assert all(OPENSTATES_KEY not in path.read_text() for path in snapshots)
    assert OPENSTATES_KEY not in caplog.text
    assert all(OPENSTATES_KEY not in str(request.url) for request in requests)
    events = audit_events(caplog, logger_name)
    assert [event["action"] for event in events] == [
        "search_california_bills",
        "get_california_bill",
        "get_california_bill",
    ]
    assert events[1]["arguments"] == {"bill": "SB 79", "session": None}
    assert events[2]["status"] == "error"
    # One session list for both lookups, then the search and the bill.
    assert len(requests) == 3


@pytest.mark.asyncio
async def test_records_request_tools_return_evidence_over_mcp(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    portal_requests: list[httpx.Request] = []
    detail = {
        "pretty_id": "22-5613",
        "request_text": "<p>Sidewalk inspection emails.</p>",
        "request_state": "Closed",
        "request_date": "September 29, 2022",
        "department_names": "Public Health: Other",
    }

    def portal(request: httpx.Request) -> httpx.Response:
        portal_requests.append(request)
        path = request.url.path
        if path == "/client/requests":
            row = {
                "id": "22-5613",
                "request_date": "09/29/2022",
                "request_state": "Closed",
                "department_names": "Public Health: Other",
                "request_text": "Sidewalk inspection emails.",
            }
            return httpx.Response(200, json={"total_count": 1, "requests": [row]})
        if path == "/client/requests/22-5613":
            return httpx.Response(200, json=detail)
        if path == "/client/requests/22-5613/timeline":
            return httpx.Response(200, json={"total_count": 0, "timeline": []})
        if path == "/client/request_documents":
            return httpx.Response(200, json={"total_documents_count": 0, "documents": []})
        return httpx.Response(403, text="access denied")

    portal_client = httpx.AsyncClient(transport=httpx.MockTransport(portal))
    monkeypatch.setattr(
        mcp_server, "RecordsRequests", lambda **kwargs: RecordsRequests(client=portal_client)
    )
    server, http_client, _, logger_name = build_test_server(monkeypatch, write_deployment, tmp_path)
    caplog.set_level(logging.INFO, logger=logger_name)
    try:
        async with Client(server, mode="legacy") as client:
            found = await client.call_tool(
                "search_records_requests",
                {"text": "sidewalk", "reporter_question": "Did anyone ask for these emails?"},
            )
            opened = await client.call_tool(
                "get_records_request",
                {"request_id": "22-5613", "reporter_question": "What was released?"},
            )
            refused = await client.call_tool(
                "get_records_request",
                {"request_id": "../22-561", "reporter_question": "What was released?"},
            )
    finally:
        await http_client.aclose()
        await portal_client.aclose()

    for result in (found, opened):
        assert result.is_error is False
        payload = result.structured_content
        QueryResponse.model_validate(payload)
        assert payload["domain"] == "sanfrancisco.nextrequest.com"
        assert payload["presentation_rules"]
    assert found.structured_content["completeness"] == "complete"
    assert opened.structured_content["rows"][0]["document_count"] == 0
    assert any(
        rule.startswith("NO DOCUMENTS LISTED")
        for rule in opened.structured_content["presentation_rules"]
    )
    assert refused.is_error is True
    assert refused.structured_content["error"]["argument"] == "request_id"
    events = audit_events(caplog, logger_name)
    assert [event["action"] for event in events] == [
        "search_records_requests",
        "get_records_request",
        "get_records_request",
    ]
    assert events[2]["status"] == "error"
    # The refused number never reached the portal.
    assert len(portal_requests) == 4


@pytest.mark.asyncio
async def test_muckrock_tools_keep_the_account_out_of_answers_logs_and_snapshots(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    password = "test-muckrock-password-8901"
    token = "test-muckrock-token-2345"
    sent: list[httpx.Request] = []

    def muckrock_api(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        path = request.url.path
        if request.url.host == "accounts.muckrock.com":
            return httpx.Response(200, json={"access": token})
        if path == "/api_v2/requests/1486/":
            detail = {
                "id": 1486,
                "title": "Drone Documents",
                "slug": "drone-documents",
                "status": "no_docs",
                "agency": 5,
                "datetime_submitted": "2013-01-10T10:00:00Z",
                "requested_docs": "Drone records.",
            }
            return httpx.Response(200, json=detail)
        if path == "/api_v2/agencies/5/":
            return httpx.Response(200, json={"id": 5, "name": "Police", "jurisdiction": 141})
        if path == "/api_v2/jurisdictions/141/":
            return httpx.Response(200, json={"id": 141, "name": "San Francisco", "slug": "sf"})
        if path == "/api_v2/communications/":
            return httpx.Response(200, json={"next": None, "results": []})
        return httpx.Response(404, json={"detail": "Not found."})

    api_client = httpx.AsyncClient(transport=httpx.MockTransport(muckrock_api))
    monkeypatch.setattr(
        mcp_server, "MuckRock", lambda **kwargs: MuckRock(client=api_client, **kwargs)
    )
    server, http_client, _, logger_name = build_test_server(
        monkeypatch,
        write_deployment,
        tmp_path,
        settings_overrides={
            "tools": ("search_muckrock_requests", "get_muckrock_request"),
            "muckrock_username": "newsroom",
            "muckrock_password": password,
        },
    )
    caplog.set_level(logging.DEBUG)
    try:
        async with Client(server, mode="legacy") as client:
            opened = await client.call_tool(
                "get_muckrock_request",
                {"request_id": 1486, "reporter_question": "Did anyone get drone records?"},
            )
    finally:
        await http_client.aclose()
        await api_client.aclose()

    assert opened.is_error is False
    payload = opened.structured_content
    QueryResponse.model_validate(payload)
    assert payload["domain"] == "www.muckrock.com"
    assert (
        payload["rows"][0]["request_url"]
        == "https://www.muckrock.com/foi/sf-141/drone-documents-1486/"
    )
    assert any(rule.startswith("NO FILES LISTED") for rule in payload["presentation_rules"])
    text = json.dumps(payload) + caplog.text
    text += "".join(path.read_text() for path in (tmp_path / "snapshots").rglob("*.json"))
    assert password not in text and token not in text
    assert {request.url.host for request in sent} == {"accounts.muckrock.com", "www.muckrock.com"}
    assert all(password not in str(request.url) for request in sent)
    events = audit_events(caplog, logger_name)
    assert [event["action"] for event in events] == ["get_muckrock_request"]


@pytest.mark.asyncio
async def test_a_long_muckrock_request_fits_one_answer_with_its_snapshot_first(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
) -> None:
    # checked 2026-11-29: request 180466 had 23 monthly notices, each quoting the whole
    # request, and came to 102,519 characters before the text budget.
    request_text = "We ask for the department’s drone records. " * 80
    notices = [
        {
            "id": 900 + day,
            "datetime": f"2026-01-{day:02d}T10:00:00Z",
            "response": True,
            "subject": "Extension",
            "communication": f"Notice {day}. You requested “{request_text}”",
            "status": "processed",
            "files": [5000 + day] if day <= 8 else [],
            "from_user": 3,
        }
        for day in range(1, 24)
    ]

    def muckrock_api(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "accounts.muckrock.com":
            return httpx.Response(200, json={"access": "test-token"})
        if path == "/api_v2/requests/180466/":
            detail = {
                "id": 180466,
                "title": "Drones",
                "slug": "drones",
                "status": "processed",
                "agency": 5,
                "datetime_submitted": "2025-01-26T10:00:00Z",
                "requested_docs": request_text,
            }
            return httpx.Response(200, json=detail)
        if path == "/api_v2/agencies/5/":
            return httpx.Response(200, json={"id": 5, "name": "Police", "jurisdiction": 141})
        if path == "/api_v2/jurisdictions/141/":
            return httpx.Response(200, json={"id": 141, "name": "San Francisco", "slug": "sf"})
        if path == "/api_v2/communications/":
            return httpx.Response(200, json={"next": None, "results": notices})
        if path == "/api_v2/files/":
            files = [
                {
                    "id": n,
                    "title": f"Release part {n}",
                    "pages": 3,
                    "ffile": f"https://cdn.muckrock.com/foia_files/release-{n}.pdf",
                    "doc_id": 100000 + n,
                }
                for n in range(100)
            ]
            return httpx.Response(200, json={"next": None, "results": files})
        return httpx.Response(404, json={"detail": "Not found."})

    api_client = httpx.AsyncClient(transport=httpx.MockTransport(muckrock_api))
    monkeypatch.setattr(
        mcp_server, "MuckRock", lambda **kwargs: MuckRock(client=api_client, **kwargs)
    )
    server, http_client, _, _ = build_test_server(
        monkeypatch,
        write_deployment,
        tmp_path,
        settings_overrides={
            "tools": ("get_muckrock_request",),
            "muckrock_username": "newsroom",
            "muckrock_password": "test-password",
        },
    )
    try:
        async with Client(server, mode="legacy") as client:
            opened = await client.call_tool(
                "get_muckrock_request",
                {"request_id": 180466, "reporter_question": "Did SFPD answer?"},
            )
    finally:
        await http_client.aclose()
        await api_client.aclose()

    assert opened.is_error is False
    text = opened.content[0].text
    assert len(text) < 70_000
    assert "’" in text and "\\u2019" not in text
    assert text.index('"snapshot"') < text.index('"rows"')
    assert opened.structured_content["completeness"] == "truncated"


@pytest.mark.asyncio
async def test_public_archive_tools_return_citable_results_over_mcp(
    monkeypatch: pytest.MonkeyPatch,
    write_deployment: Callable[..., Path],
    tmp_path: Path,
) -> None:
    from opencivicquery.sources.boarddocs import BoardDocs
    from opencivicquery.sources.http import LookupPacing
    from opencivicquery.sources.sfbos_archive import SfBosArchive
    from opencivicquery.sources.sfelections import SfElections
    from opencivicquery.sources.sfgovtv import SfGovTv

    fixtures = Path(__file__).parent / "fixtures"
    calls = []
    pages = {
        "/ViewPublisher.php": fixtures / "sfgovtv/viewpublisher_10.html",
        "/videos/53605/captions.vtt": fixtures / "sfgovtv/captions_53605.vtt",
        "/budget-legislative-analyst-reports": fixtures / "sfbos_archive/reports.html",
        "/results/20241105w/detail.html": fixtures / "sfelections/detail_20241105.html",
        "/results/20241105/data/20241203/summary.xml": fixtures
        / "sfelections/summary_20241105.xml",
        "/ca/sfusd/Board.nsf/BD-GetMeetingsList": fixtures / "boarddocs/meetings.json",
        "/ca/sfusd/Board.nsf/BD-GetAgenda": fixtures / "boarddocs/agenda_DZJPWK669DE3.html",
    }

    async def sleep(_: float) -> None:
        return None

    def archive_response(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.host, request.url.path))
        page = pages.get(request.url.path)
        return httpx.Response(200, content=page.read_bytes()) if page else httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(archive_response)) as archive_client:
        monkeypatch.setattr(
            mcp_server,
            "SfGovTv",
            lambda: SfGovTv(client=archive_client, pacing=LookupPacing("Video", sleep=sleep)),
        )
        monkeypatch.setattr(
            mcp_server,
            "SfBosArchive",
            lambda: SfBosArchive(
                client=archive_client, pacing=LookupPacing("Reports", sleep=sleep)
            ),
        )
        monkeypatch.setattr(
            mcp_server,
            "SfElections",
            lambda: SfElections(
                client=archive_client, pacing=LookupPacing("Elections", sleep=sleep)
            ),
        )
        monkeypatch.setattr(
            mcp_server,
            "BoardDocs",
            lambda: BoardDocs(client=archive_client, pacing=LookupPacing("BoardDocs", sleep=sleep)),
        )
        server, http_client, _, _ = build_test_server(monkeypatch, write_deployment, tmp_path)
        question = {"reporter_question": "What can I cite about San Francisco?"}
        try:
            async with Client(server, mode="legacy") as client:
                videos = await client.call_tool(
                    "find_sfgovtv_videos",
                    question | {"body": "Board of Supervisors", "limit": 1},
                )
                captions = await client.call_tool(
                    "get_sfgovtv_transcript",
                    question | {"clip_id": "53605", "start_time": "00:00:20"},
                )
                reports = await client.call_tool("search_budget_analyst_reports", question)
                election = question | {"election_date": "2024-11-05"}
                election_files = await client.call_tool(
                    "find_sf_election_results", election | {"release_id": "20241203"}
                )
                election_summary = await client.call_tool(
                    "get_sf_election_summary",
                    election | {"contest": "mayor", "release_id": "20241203"},
                )
                board_meetings = await client.call_tool(
                    "find_sfusd_board_meetings", question | {"limit": 1}
                )
                board_agenda = await client.call_tool(
                    "get_sfusd_board_agenda", question | {"meeting_id": "DZJPWK669DE3"}
                )
                no_captions = await client.call_tool(
                    "get_sfgovtv_transcript", question | {"clip_id": "53606"}
                )
                refused = await client.call_tool(
                    "get_sfgovtv_transcript", question | {"clip_id": "../1"}
                )
        finally:
            await http_client.aclose()

    assert videos.structured_content["completeness"] == "truncated"
    assert captions.structured_content["rows"][0]["start_time"] == "00:00:21"
    assert reports.structured_content["rows"][0]["date"] == "2026-04-13"
    assert no_captions.structured_content["rows"] == []
    assert no_captions.structured_content["completeness"] == "unknown"
    assert election_files.structured_content["rows"][0]["is_final"] is True
    assert election_files.structured_content["rows"][0]["release_id"] == "20241203"
    assert election_summary.structured_content["rows"][1]["contest_name"] == "MAYOR"
    assert board_meetings.structured_content["completeness"] == "truncated"
    assert board_agenda.structured_content["rows"][1]["has_attachment"] is True
    for result in (
        videos,
        captions,
        reports,
        election_files,
        election_summary,
        board_meetings,
        board_agenda,
        no_captions,
    ):
        assert result.is_error is False
        payload = QueryResponse.model_validate(result.structured_content)
        assert payload.warnings and payload.presentation_rules and payload.query_url
        assert payload.snapshot.snapshot_id
        assert list(json.loads(result.content[0].text))[-1] == "rows"
    assert len(list((tmp_path / "snapshots").rglob("*.json"))) == 8
    assert refused.is_error is True
    assert refused.structured_content["error"]["code"] == "QUERY_REJECTED"
    assert calls == [
        ("sanfrancisco.granicus.com", "/ViewPublisher.php"),
        ("sanfrancisco.granicus.com", "/videos/53605/captions.vtt"),
        ("sfbos.archive.sf.gov", "/budget-legislative-analyst-reports"),
        ("sfelections.org", "/results/20241105w/detail.html"),
        ("sfelections.org", "/results/20241105w/detail.html"),
        ("www.sfelections.org", "/results/20241105/data/20241203/summary.xml"),
        ("go.boarddocs.com", "/ca/sfusd/Board.nsf/BD-GetMeetingsList"),
        ("go.boarddocs.com", "/ca/sfusd/Board.nsf/BD-GetAgenda"),
        ("sanfrancisco.granicus.com", "/videos/53606/captions.vtt"),
    ]
