"""One HTTP helper for connectors that call a fixed public host."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from opencivicquery import DEFAULT_USER_AGENT
from opencivicquery.sources.base import (
    Lookup,
    PreparedLookup,
    SourceAnswerNotJson,
    SourceError,
    SourceQueryError,
    SourceUnreachable,
)

DEFAULT_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class FixedHostClient:
    """Send requests to URLs the connector builds itself, never to a caller's URL.

    Redirects are never followed, whatever the client it is given allows, so a source
    cannot steer a request to another host. Responses are read in chunks and refused past a
    size cap.
    """

    def __init__(
        self,
        *,
        source_name: str,
        client: httpx.AsyncClient | None = None,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        user_agent: str | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        self.source_name = source_name
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds), follow_redirects=False
        )
        self._owns_client = client is None
        self._max_response_bytes = max_response_bytes
        self._headers = {
            "Accept": "application/json",
            "User-Agent": user_agent or DEFAULT_USER_AGENT,
        }

    async def send(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        json_body: Any = None,
        form_body: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        skip_body_statuses: frozenset[int] = frozenset(),
    ) -> tuple[int, bytes]:
        """Return the status code and body. Network failures raise SourceError."""
        status, _, content = await self.send_with_headers(
            method,
            url,
            params=params,
            json_body=json_body,
            form_body=form_body,
            headers=headers,
            skip_body_statuses=skip_body_statuses,
        )
        return status, content

    async def send_with_headers(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        json_body: Any = None,
        form_body: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        trace: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        skip_body_statuses: frozenset[int] = frozenset(),
    ) -> tuple[int, httpx.Headers, bytes]:
        """Return the status code, response headers, and body.

        headers override the defaults for this request only. form_body is sent as an HTML
        form post. A request carries only the cookies its caller names: the client keeps
        whatever cookies sources set, and one caller's answer must never shape another
        caller's request. trace, when given, receives the name of each network event of
        this request, such as http11.send_request_body.started.
        For a status in skip_body_statuses, the content is empty.
        """
        request = self._client.build_request(
            method,
            url,
            params=params,
            json=json_body,
            data=form_body,
            headers={**self._headers, **(headers or {})},
            extensions={"trace": trace} if trace is not None else None,
        )
        if not any(name.lower() == "cookie" for name in headers or {}):
            request.headers.pop("cookie", None)
        try:
            response = await self._client.send(request, stream=True, follow_redirects=False)
            try:
                if response.status_code in skip_body_statuses:
                    return response.status_code, response.headers, b""
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content) > self._max_response_bytes:
                        raise SourceError(
                            f"The {self.source_name} response exceeded the size limit"
                        )
                return response.status_code, response.headers, bytes(content)
            finally:
                await response.aclose()
        except httpx.TimeoutException as exc:
            raise SourceQueryError(
                f"The {self.source_name} did not answer in time.",
                code="SOURCE_TIMEOUT",
                public_message=f"The {self.source_name} did not answer in time. Try again.",
            ) from exc
        except (httpx.NetworkError, httpx.RemoteProtocolError, httpx.ProxyError) as exc:
            # The connection failed or broke off: the source could not be reached.
            raise SourceUnreachable(f"The {self.source_name} request failed") from exc
        except httpx.RequestError as exc:
            raise SourceError(f"The {self.source_name} request failed") from exc

    async def json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        json_body: Any = None,
    ) -> Any:
        """Return the parsed JSON body of a 200 answer, or raise a typed error.

        HTTP 400 and 422 mean the source rejected the request, so they carry the
        source's own reason. Any other status means the source could not answer.
        """
        status, content = await self.send(method, url, params=params, json_body=json_body)
        try:
            payload = json.loads(content)
        except (ValueError, RecursionError):
            # RecursionError: a body nested deeper than the parser's limit.
            payload = None
        if status == 200:
            if payload is None:
                raise SourceAnswerNotJson(
                    f"The {self.source_name} returned a body that is not JSON"
                )
            return payload
        detail = source_reason(payload)
        raise SourceQueryError(
            f"{self.source_name} HTTP {status}: {detail}",
            code="QUERY_REJECTED" if status in {400, 422} else "SOURCE_UNAVAILABLE",
            http_status=status,
            public_message=(
                detail
                if detail and status in {400, 422}
                else f"The {self.source_name} could not complete the request (HTTP {status})."
            ),
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()


class LookupPacing:
    """Run one lookup at a time for a source and pause after HTTP 429."""

    QUEUE_WAIT_SECONDS = 20

    def __init__(
        self,
        source_name: str,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._source_name = source_name
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._next_start = 0.0
        self._paused_until = 0.0

    def _refuse_while_paused(self) -> None:
        left = self._paused_until - self._clock()
        if left > 0:
            raise SourceQueryError(
                f"{self._source_name} lookups are paused. Try again in about "
                f"{max(1, round(left))} seconds.",
                code="SOURCE_RATE_LIMITED",
            )

    async def wait_between_requests(self) -> None:
        """Wait before the next request inside a prepared lookup."""
        await self._sleep(1)

    def prepare(
        self, host: str, arguments: dict[str, Any], run: Callable[[], Awaitable[Lookup]]
    ) -> PreparedLookup:
        self._refuse_while_paused()

        async def queued() -> Lookup:
            acquired = False
            try:
                try:
                    async with asyncio.timeout(self.QUEUE_WAIT_SECONDS):
                        await self._lock.acquire()
                        acquired = True
                        self._refuse_while_paused()
                        wait = self._next_start - self._clock()
                        if wait > 0:
                            await self._sleep(wait)
                except TimeoutError as exc:
                    raise SourceQueryError(
                        f"{self._source_name} lookups are busy. "
                        f"Nothing was sent after {self.QUEUE_WAIT_SECONDS:g} seconds in the queue. "
                        "Try again shortly.",
                        code="SOURCE_BUSY",
                    ) from exc
                try:
                    return await run()
                except SourceQueryError as exc:
                    if exc.http_status != 429:
                        raise
                    self._paused_until = self._clock() + 60
                    raise SourceQueryError(
                        f"{self._source_name} asked this server to slow down. "
                        "Try again in a minute.",
                        code="SOURCE_RATE_LIMITED",
                        http_status=429,
                    ) from exc
                finally:
                    self._next_start = self._clock() + 1
            finally:
                if acquired:
                    self._lock.release()

        return PreparedLookup(host=host, arguments=arguments, run=queued)


def source_reason(payload: Any) -> str:
    """The short reason a source gave for refusing a request, capped at 300 characters."""
    if not isinstance(payload, dict):
        return ""
    for key in ("errors", "error", "detail", "message", "messages", "Message"):
        value = payload.get(key)
        if isinstance(value, str):
            return value[:300]
        if isinstance(value, list):
            return " ".join(item for item in value if isinstance(item, str))[:300]
    return ""
