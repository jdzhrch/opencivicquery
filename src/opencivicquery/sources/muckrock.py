"""MuckRock: public records requests that others filed, and the files agencies released.

MuckRock files public records requests for its users and publishes each request, the
messages exchanged with the agency, and the files the agency sent. A reporter who finds
that someone already obtained a record can read it now instead of filing and waiting.

Reading the MuckRock API needs a MuckRock account. Each newsroom uses its own: the tools run
on the reporter's computer through the Claude Desktop extension, with the newsroom's
username and password from the extension's settings, and the hosted server never offers
them. The source signs in at accounts.muckrock.com, reads the API on www.muckrock.com, and
returns links to request pages and files without requesting them.

API documentation: https://www.muckrock.com/api/ and its schema at /api_v2/schema/.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from datetime import date
from typing import Any
from urllib.parse import urlencode

import httpx

from opencivicquery.models import Completeness, SourceQueryResult
from opencivicquery.sources.base import Lookup, PreparedLookup, SourceError, SourceQueryError
from opencivicquery.sources.http import FixedHostClient
from opencivicquery.sources.nextrequest import (
    EMAIL_MARK,
    PHONE_MARK,
    _capped,
    _text_limits,
    _without_contacts,
)
from opencivicquery.sources.sfgov import clean_text, html_to_text

MUCKROCK_HOST = "www.muckrock.com"
ACCOUNTS_HOST = "accounts.muckrock.com"
_API = f"https://{MUCKROCK_HOST}/api_v2"
TOKEN_URL = f"https://{ACCOUNTS_HOST}/api/token/"
SOURCE_NAME = "MuckRock API"

TOKEN_SECONDS = 4 * 60
# official: the API page says access tokens last five minutes; we renew a minute early.
PAUSE_SECONDS = 60.0
CACHE_SECONDS = 6 * 60 * 60
DEFAULT_LIMIT = 25
MAX_LIMIT = 100
MAX_JURISDICTIONS = 5
MAX_JURISDICTION_PAGES = 5
MAX_AGENCY_LOOKUPS = 10
MAX_FILE_LISTS = 8
MAX_LIST_TEXT = 500
MAX_REQUEST_TEXT = 20_000
MAX_MESSAGE_TEXT = 4_000
MESSAGE_TEXT_BUDGET = 30_000
"""Characters of message text in one answer. Short messages keep all their text and long ones
share the rest, each at most MAX_MESSAGE_TEXT.

checked 2026-11-29: request 180466 had 23 messages near 4,000 characters each, because each
monthly extension notice quotes the whole request. The answer came to 102,519 characters,
Claude saved it to a file instead of reading it, and the snapshot at its end went unread.
"""
MAX_FILE_ROWS = 50
"""Files listed in one answer. A release of 100 files would add about 30,000 characters."""
MIN_TEXT_LENGTH = 2
MAX_TEXT_LENGTH = 200
MAX_PLACE_LENGTH = 80
MAX_REQUEST_ID = 10**9
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
# Our own bounds. MuckRock allows 15 API requests a minute per account with bursts up to
# 100, so a search names at most 10 agencies it has not seen and a request lookup reads at
# most 8 message file lists.
EARLIEST_DATE = date(2000, 1, 1)
LATEST_DATE = date(2100, 12, 31)

STATUSES = {
    "any": None,
    "completed": "done",
    "partial": "partial",
    "no_documents": "no_docs",
    "rejected": "rejected",
}
STATUS_LABELS = {
    "submitted": "Processing",
    "ack": "Awaiting Acknowledgement",
    "processed": "Awaiting Response",
    "appealing": "Awaiting Appeal",
    "fix": "Fix Required",
    "payment": "Payment Required",
    "lawsuit": "In Litigation",
    "rejected": "Rejected",
    "no_docs": "No Responsive Documents",
    "done": "Completed",
    "partial": "Partially Completed",
    "abandoned": "Withdrawn",
    "consolidated": "Consolidated",
}
# official: schema, /api_v2/requests/ status parameter, which lists each value with this
# label.

STATE_CODES = frozenset(
    {
        *("AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID"),
        *("IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO"),
        *("MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA"),
        *("RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "PR"),
    }
)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_SLUG = re.compile(r"[a-z0-9_-]{1,255}")
_CURSOR = re.compile(r"[A-Za-z0-9%=_-]{1,500}")

SEARCH_FIELDS = (
    "request_id",
    "title",
    "status",
    "agency",
    "submitted",
    "completed",
    "request_text",
    "request_url",
)
REQUEST_FIELDS = (*SEARCH_FIELDS, "tracking_id", "messages", "files")

SEARCH_GRAIN = (
    "One public records request filed through MuckRock with an agency of the matched local "
    "jurisdictions, in MuckRock's own order: lowest request number first, which is roughly "
    "oldest first. request_text is cut to its first 500 characters; get_muckrock_request "
    "gives the whole text."
)
# official: muckrock/core/pagination.py, APIV2CursorPagination orders by pk, and the request
# view offers no other ordering (read on GitHub on 2026-11-29).
REQUEST_GRAIN = (
    "One public records request filed through MuckRock, with the messages exchanged with the "
    "agency, oldest first, and the files the agency sent."
)

SCOPE_WARNING = (
    "MuckRock holds only the requests its users filed through MuckRock and did not embargo. "
    "Requests filed directly with an agency, on a city portal, or by mail are not here, so "
    "finding none does not show that nobody asked for a record."
)
SEARCH_MATCH_WARNING = (
    "The words match request titles only, and every word must appear in the title. A request "
    "whose title uses other words does not match, even if its text asks for the record. A "
    "match shows what someone asked for, not what they got: open it with "
    "get_muckrock_request to see the agency's answer and its files."
)
# official: muckrock/foia/api_v2/viewsets.py, FOIARequestViewSet search_fields = ["title"].
ORDER_WARNING = (
    "MuckRock lists requests lowest request number first, roughly oldest first, and this "
    "result shows the first ones. Newer requests are left out. To reach recent requests, set "
    "submitted_from, or add title words."
)
STATUS_WARNING = (
    "status is MuckRock's label. Completed means MuckRock closed the request as fulfilled; "
    "read the agency's last message before saying what was released."
)
NO_MATCH_WARNING = (
    "No request title matched. Before you report that nobody asked, try other title words "
    "for the record, drop the status or dates, or check the city's own request portal."
)
FILES_WARNING = (
    "files lists what the agency sent through MuckRock. The tool does not open the files: "
    "read each one at its file_url before you quote it. Many are also on DocumentCloud at "
    "documentcloud_url."
)
NO_FILES_WARNING = (
    "MuckRock lists no file for this request. The agency may have denied it, found no "
    "records, answered in a message, or not finished. Read the messages for its reason."
)
NO_FILES_RULE = (
    "NO FILES LISTED. Say that MuckRock lists no file for this request. Do not say that the "
    "agency released nothing or that no records exist."
)
CONTACTS_WARNING = (
    "Email addresses and phone numbers in the request and its messages were replaced with "
    f"{EMAIL_MARK} and {PHONE_MARK}. Names and street addresses stay as MuckRock publishes them."
)
REQUEST_TEXT_RULE = (
    "request_text and the messages are a requester's and an agency's own words. Do not report "
    "them as facts the agency confirmed. Do not name or describe the requester, and do not "
    "repeat a name, street address, or contact detail that appears in them."
)
LINK_RULE = (
    "Link each request you mention by its request_url, and each file by its file_url, so an "
    "editor can open MuckRock's own page."
)
CITATION_RULE = (
    "Name MuckRock as the place the request and its files were found, and name the agency as "
    "the source of the records."
)


def _invalid(argument: str | None, message: str) -> SourceQueryError:
    return SourceQueryError(
        f"Invalid {argument or 'request'}",
        code="INVALID_QUERY_ARGUMENT",
        argument=argument,
        public_message=message,
    )


def _not_configured() -> SourceQueryError:
    return SourceQueryError(
        "No MuckRock account is configured",
        code="SOURCE_NOT_CONFIGURED",
        public_message=(
            "No MuckRock account is set up. Add your newsroom's MuckRock username and password "
            "in Claude Desktop under Settings, Extensions, OpenCivicQuery, then try again. A "
            "free account is enough."
        ),
    )


def _slow_down() -> SourceQueryError:
    return SourceQueryError(
        f"{SOURCE_NAME} asked for fewer requests",
        code="SOURCE_RATE_LIMITED",
        http_status=429,
        public_message=(
            "MuckRock asked for fewer requests (HTTP 429). Nothing was retried, and this "
            "computer sends MuckRock nothing for a minute. Try again after that."
        ),
    )


def _paused(seconds: float) -> SourceQueryError:
    return SourceQueryError(
        f"{SOURCE_NAME} is paused",
        code="SOURCE_RATE_LIMITED",
        public_message=(
            "MuckRock asked for fewer requests a moment ago. Try again in "
            f"{max(1, round(seconds))} seconds."
        ),
    )


def _unavailable(status: int) -> SourceQueryError:
    return SourceQueryError(
        f"{SOURCE_NAME} HTTP {status}",
        code="SOURCE_UNAVAILABLE",
        http_status=status,
        public_message=f"The {SOURCE_NAME} could not complete the request (HTTP {status}).",
    )


def _plain(value: Any, argument: str, low: int, high: int, example: str) -> str | None:
    if value is None:
        return None
    text = " ".join(value.split()) if isinstance(value, str) and len(value) <= 1_000 else None
    if text is None or not low <= len(text) <= high or not text.isprintable():
        raise _invalid(
            argument, f"Give {argument} as {low} to {high} characters of plain words, {example}."
        )
    return text


def _date(argument: str, value: Any) -> date | None:
    if value is None:
        return None
    text = value.strip() if isinstance(value, str) else ""
    if not _DATE.fullmatch(text):
        raise _invalid(argument, f"Give {argument} as YYYY-MM-DD.")
    try:
        day = date.fromisoformat(text)
    except ValueError as exc:
        raise _invalid(argument, f"{argument} is not a real calendar date.") from exc
    if not EARLIEST_DATE <= day <= LATEST_DATE:
        raise _invalid(argument, f"Give {argument} between 2000-01-01 and 2100-12-31.")
    return day


def validate_request_id(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < MAX_REQUEST_ID:
        raise _invalid(
            "request_id",
            "Give request_id as MuckRock's request number, a whole number such as 1486. "
            "search_muckrock_requests lists them.",
        )
    return value


def _schema_hash(kind: str, fields: tuple[str, ...]) -> str:
    return hashlib.sha256(
        json.dumps({"kind": kind, "fields": list(fields)}, separators=(",", ":")).encode()
    ).hexdigest()


def _day(value: Any) -> str | None:
    if isinstance(value, str) and _DATE.fullmatch(value[:10]):
        return value[:10]
    return None


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return _without_contacts(html_to_text(value) if "<" in value else clean_text(value))


def _has_marks(*texts: Any) -> bool:
    return any(
        isinstance(text, str) and (EMAIL_MARK in text or PHONE_MARK in text) for text in texts
    )


def _integer(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _cursor(next_url: Any) -> str | None:
    """The cursor value of a next-page link, or None. The link itself is never followed."""
    if not isinstance(next_url, str) or "cursor=" not in next_url:
        return None
    value = next_url.split("cursor=", 1)[1].split("&", 1)[0]
    return value if _CURSOR.fullmatch(value) else None


def _request_url(jurisdiction: dict[str, Any] | None, slug: Any, request_id: int) -> str:
    """The request page, built as MuckRock's own URL pattern does.

    official: muckrock/foia/urls.py, foia_url
    "(?P<jurisdiction>...)-(?P<jidx>\\d+)/(?P<slug>...)-(?P<idx>\\d+)", filled by
    FOIARequest.get_absolute_url from the jurisdiction's slug and id and the request's slug
    and id. Without both slugs the page is the same file's "^request/(?P<idx>\\d+)/$", which
    redirects to the request.
    """
    if (
        jurisdiction
        and isinstance(jurisdiction.get("slug"), str)
        and _SLUG.fullmatch(jurisdiction["slug"])
        and _integer(jurisdiction.get("id"))
        and isinstance(slug, str)
        and _SLUG.fullmatch(slug)
    ):
        return (
            f"https://{MUCKROCK_HOST}/foi/{jurisdiction['slug']}-{jurisdiction['id']}/"
            f"{slug}-{request_id}/"
        )
    return f"https://{MUCKROCK_HOST}/foi/request/{request_id}/"


class MuckRock:
    """Search MuckRock requests in a place and read one request with its messages and files."""

    host = MUCKROCK_HOST

    def __init__(
        self,
        *,
        username: str | None = None,
        password: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._username = username or None
        self._password = password or None
        self._http = FixedHostClient(
            source_name=SOURCE_NAME, client=client, max_response_bytes=MAX_RESPONSE_BYTES
        )
        self._lock = asyncio.Lock()
        self._token: str | None = None
        self._token_at = 0.0
        self._paused_until = 0.0
        self._places: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}
        self._agencies: dict[int, dict[str, Any] | None] = {}
        self._jurisdictions: dict[int, dict[str, Any] | None] = {}

    @property
    def configured(self) -> bool:
        return bool(self._username and self._password)

    def _check_pause(self) -> None:
        wait = self._paused_until - time.monotonic()
        if wait > 0:
            raise _paused(wait)

    async def _send(self, method: str, url: str, **kwargs: Any) -> tuple[int, bytes]:
        """Send one request unless MuckRock asked for a pause; start a pause on HTTP 429."""
        self._check_pause()
        status, content = await self._http.send(method, url, **kwargs)
        if status == 429:
            self._paused_until = time.monotonic() + PAUSE_SECONDS
            raise _slow_down()
        return status, content

    async def _sign_in(self) -> None:
        status, content = await self._send(
            "POST",
            TOKEN_URL,
            json_body={"username": self._username, "password": self._password},
        )
        if status in {400, 401}:
            raise SourceQueryError(
                "MuckRock refused the sign-in",
                code="SOURCE_NOT_CONFIGURED",
                http_status=status,
                public_message=(
                    "MuckRock did not accept the username and password in the extension's "
                    "settings. Check them in Claude Desktop under Settings, Extensions, "
                    "OpenCivicQuery."
                ),
            )
        if status != 200:
            raise _unavailable(status)
        try:
            token = json.loads(content).get("access")
        except (ValueError, AttributeError) as exc:
            raise SourceError("MuckRock's sign-in returned no usable answer") from exc
        if not isinstance(token, str) or not token:
            raise SourceError("MuckRock's sign-in returned no access token")
        self._token, self._token_at = token, time.monotonic()

    async def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        """GET one API path with a fresh token; one new sign-in when the token has expired."""
        status, content = 0, b""
        for attempt in (1, 2):
            if self._token is None or time.monotonic() - self._token_at > TOKEN_SECONDS:
                await self._sign_in()
            status, content = await self._send(
                "GET",
                f"{_API}{path}",
                params=params,
                headers={"Authorization": f"Bearer {self._token}"},
            )
            if status == 401 and attempt == 1:
                self._token = None
                continue
            break
        if status in {403, 404}:
            raise SourceQueryError(
                f"{SOURCE_NAME} HTTP {status} for {path}",
                code="NOT_FOUND",
                http_status=status,
                public_message="MuckRock shows no public record at that address.",
            )
        if status != 200:
            raise _unavailable(status)
        try:
            return json.loads(content)
        except (ValueError, RecursionError) as exc:
            raise SourceError(f"The {SOURCE_NAME} returned a body that is not JSON") from exc

    async def _jurisdictions_for(self, place: str, state: str) -> list[dict[str, Any]]:
        """Local jurisdictions in the state whose name starts with the place words.

        checked 2026-11-29: name=San Francisco matched 141 San Francisco, 3061 San Francisco
        City and County, 3459 South San Francisco, and 18276 San Francisco, all local, so the
        name filter matches anywhere in the name and the start is checked here.
        """
        key = (place.casefold(), state)
        kept = self._places.get(key)
        if kept and time.monotonic() - kept[0] < CACHE_SECONDS:
            return kept[1]
        matched: list[dict[str, Any]] = []
        params = {"name": place, "level": "l", "parent_abbrev": state, "page_size": "100"}
        for _ in range(MAX_JURISDICTION_PAGES):
            payload = await self._get("/jurisdictions/", params)
            results = payload.get("results") if isinstance(payload, dict) else None
            if not isinstance(results, list):
                raise SourceError(f"The {SOURCE_NAME} returned no jurisdiction list")
            for item in results:
                if not isinstance(item, dict):
                    continue
                number, name, slug = _integer(item.get("id")), item.get("name"), item.get("slug")
                if (
                    number
                    and isinstance(name, str)
                    and name.casefold().startswith(place.casefold())
                    and isinstance(slug, str)
                    and _SLUG.fullmatch(slug)
                    and item.get("level") == "l"
                ):
                    record = {"id": number, "name": " ".join(name.split()), "slug": slug}
                    matched.append(record)
                    self._jurisdictions[number] = record
            cursor = _cursor(payload.get("next"))
            if cursor is None:
                break
            params = {**params, "cursor": cursor}
        else:
            raise _invalid(
                "place",
                f"Too many MuckRock jurisdictions in {state} have {place!r} in their names. "
                "Give more of the name.",
            )
        self._places[key] = (time.monotonic(), matched)
        return matched

    async def _agency(self, agency_id: int) -> dict[str, Any] | None:
        """One agency, or None when MuckRock does not show it to accounts like ours.

        official: muckrock/agency/api_v2/viewsets.py shows non-staff accounts approved
        agencies only, so a request to a pending agency has an agency that answers 404.
        """
        if agency_id not in self._agencies:
            try:
                record = await self._get(f"/agencies/{agency_id}/")
            except SourceQueryError as exc:
                if exc.code != "NOT_FOUND":
                    raise
                record = None
            if record is not None and not isinstance(record, dict):
                raise SourceError(f"The {SOURCE_NAME} returned no agency")
            self._agencies[agency_id] = record
        return self._agencies[agency_id]

    async def _jurisdiction(self, jurisdiction_id: int) -> dict[str, Any] | None:
        if jurisdiction_id not in self._jurisdictions:
            try:
                record = await self._get(f"/jurisdictions/{jurisdiction_id}/")
            except SourceQueryError as exc:
                if exc.code != "NOT_FOUND":
                    raise
                record = None
            self._jurisdictions[jurisdiction_id] = record if isinstance(record, dict) else None
        return self._jurisdictions[jurisdiction_id]

    def search_requests(
        self,
        *,
        place: str,
        state: str,
        text: str | None = None,
        status: str = "any",
        submitted_from: str | None = None,
        submitted_to: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> PreparedLookup:
        """Validate one search without touching the network and return it ready to run."""
        where = _plain(place, "place", MIN_TEXT_LENGTH, MAX_PLACE_LENGTH, "such as San Francisco")
        code = state.strip().upper() if isinstance(state, str) else None
        if code not in STATE_CODES:
            raise _invalid("state", "Give state as a two-letter postal code, such as CA.")
        words = _plain(text, "text", MIN_TEXT_LENGTH, MAX_TEXT_LENGTH, "such as police drones")
        chosen = status.strip().lower() if isinstance(status, str) else None
        if chosen not in STATUSES:
            raise _invalid(
                "status", "Give status as any, completed, partial, no_documents, or rejected."
            )
        first = _date("submitted_from", submitted_from)
        last = _date("submitted_to", submitted_to)
        if first and last and last < first:
            raise _invalid("submitted_to", "submitted_to must be on or after submitted_from.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
            raise _invalid("limit", f"Give limit as a whole number from 1 to {MAX_LIMIT}.")
        if where is None:
            raise _invalid("place", "Give place, such as San Francisco.")
        if not self.configured:
            raise _not_configured()

        async def run() -> Lookup:
            async with self._lock:
                return await search()

        async def search() -> Lookup:
            self._check_pause()
            jurisdictions = await self._jurisdictions_for(where, code)
            if not jurisdictions:
                raise SourceQueryError(
                    f"No MuckRock jurisdiction named {where!r} in {code}",
                    code="NOT_FOUND",
                    argument="place",
                    public_message=(
                        f"MuckRock has no local jurisdiction in {code} whose name starts with "
                        f"{where!r}. Check the spelling, or use the city's own name."
                    ),
                )
            if len(jurisdictions) > MAX_JURISDICTIONS:
                raise _invalid(
                    "place",
                    f"{where!r} matches {len(jurisdictions)} MuckRock jurisdictions in {code}. "
                    "Give more of the name.",
                )
            params: dict[str, str] = {"page_size": str(limit)}
            if words:
                params["search"] = words
            if STATUSES[chosen]:
                params["status"] = STATUSES[chosen]
            if first:
                params["datetime_submitted__gte"] = first.isoformat()
            if last:
                params["datetime_submitted__lte"] = f"{last.isoformat()}T23:59:59"
            found: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
            more = False
            queries = []
            for jurisdiction in jurisdictions:
                query = {**params, "jurisdiction": str(jurisdiction["id"])}
                queries.append(urlencode(query))
                payload = await self._get("/requests/", query)
                results = payload.get("results") if isinstance(payload, dict) else None
                if not isinstance(results, list):
                    raise SourceError(f"The {SOURCE_NAME} returned no request list")
                more = more or bool(payload.get("next"))
                for item in results:
                    number = _integer(item.get("id")) if isinstance(item, dict) else None
                    if not number or number <= 0:
                        raise SourceError(f"The {SOURCE_NAME} returned a request without an id")
                    found.append((number, item, jurisdiction))
            found.sort(key=lambda entry: entry[0])
            if len(found) > limit:
                more = True
            chosen_rows = found[:limit]
            unnamed = 0
            lookups = 0
            for _, item, _ in chosen_rows:
                agency_id = _integer(item.get("agency"))
                if agency_id and agency_id not in self._agencies:
                    if lookups >= MAX_AGENCY_LOOKUPS:
                        continue
                    lookups += 1
                    await self._agency(agency_id)
            rows = []
            for number, item, jurisdiction in chosen_rows:
                agency_id = _integer(item.get("agency"))
                agency = self._agencies.get(agency_id) if agency_id else None
                name = agency.get("name") if isinstance(agency, dict) else None
                if not isinstance(name, str):
                    unnamed += 1
                text_value, _ = _capped(_text(item.get("requested_docs")), MAX_LIST_TEXT)
                rows.append(
                    {
                        "request_id": number,
                        "title": _text(item.get("title")),
                        "status": STATUS_LABELS.get(item.get("status"), item.get("status")),
                        "agency": " ".join(name.split()) if isinstance(name, str) else None,
                        "submitted": _day(item.get("datetime_submitted")),
                        "completed": _day(item.get("datetime_done")),
                        "request_text": text_value,
                        "request_url": _request_url(jurisdiction, item.get("slug"), number),
                    }
                )
            names = "; ".join(f"{j['name']} ({j['id']})" for j in jurisdictions)
            result = SourceQueryResult(
                dataset_id="requests",
                dataset_name=(
                    f"MuckRock requests to agencies of {names}"
                    + (f", titles matching {words!r}" if words else "")
                ),
                domain=MUCKROCK_HOST,
                source_url=f"https://{MUCKROCK_HOST}/foi/list/",
                query=" | ".join(queries),
                query_url=None,
                rows=rows,
                returned_row_count=len(rows),
                completeness=Completeness.TRUNCATED if more else Completeness.COMPLETE,
                schema_sha256=_schema_hash("requests", SEARCH_FIELDS),
            )
            warnings = [] if rows else [NO_MATCH_WARNING]
            if more:
                warnings.append(ORDER_WARNING)
            if len(jurisdictions) > 1:
                warnings.append(
                    f"{where!r} in {code} matched {len(jurisdictions)} MuckRock jurisdictions, "
                    f"and the search covers all of them: {names}."
                )
            if unnamed:
                warnings.append(
                    f"The agency of {unnamed} rows is not named: MuckRock did not show it, or "
                    "this search had already looked up as many agencies as it may. Open the "
                    "request to see it."
                )
            if any(_has_marks(row["request_text"], row["title"]) for row in rows):
                warnings.append(CONTACTS_WARNING)
            warnings += [SEARCH_MATCH_WARNING, STATUS_WARNING, SCOPE_WARNING]
            return Lookup(
                result=result,
                row_grain=SEARCH_GRAIN,
                warnings=warnings,
                rules=[REQUEST_TEXT_RULE, LINK_RULE, CITATION_RULE],
            )

        return PreparedLookup(
            host=MUCKROCK_HOST,
            arguments={
                "place": where,
                "state": code,
                "text": words,
                "status": chosen,
                "submitted_from": first.isoformat() if first else None,
                "submitted_to": last.isoformat() if last else None,
                "limit": limit,
            },
            run=run,
        )

    def get_request(self, *, request_id: int) -> PreparedLookup:
        """Validate one request number without touching the network and return the lookup."""
        number = validate_request_id(request_id)
        if not self.configured:
            raise _not_configured()

        async def run() -> Lookup:
            async with self._lock:
                return await read()

        async def read() -> Lookup:
            self._check_pause()
            detail = await self._get(f"/requests/{number}/")
            if not isinstance(detail, dict) or _integer(detail.get("id")) != number:
                raise SourceError(f"The {SOURCE_NAME} returned another request or no request")
            agency_id = _integer(detail.get("agency"))
            agency = await self._agency(agency_id) if agency_id else None
            jurisdiction_id = _integer(agency.get("jurisdiction")) if agency else None
            jurisdiction = await self._jurisdiction(jurisdiction_id) if jurisdiction_id else None

            payload = await self._get("/communications/", {"foia": str(number), "page_size": "100"})
            messages = payload.get("results") if isinstance(payload, dict) else None
            if not isinstance(messages, list):
                raise SourceError(f"The {SOURCE_NAME} returned no message list")
            more_messages = bool(payload.get("next"))
            messages = sorted(
                (item for item in messages if isinstance(item, dict)),
                key=lambda item: str(item.get("datetime") or ""),
            )
            message_rows = []
            cut_messages = 0
            files = []
            lists_read = 0
            unread_lists = 0
            texts = [_text(item.get("communication")) for item in messages]
            limits = _text_limits(
                [len(text or "") for text in texts], MESSAGE_TEXT_BUDGET, MAX_MESSAGE_TEXT
            )
            for item, full_text, limit in zip(messages, texts, limits, strict=True):
                text, cut = _capped(full_text, limit)
                cut_messages += cut
                file_ids = item.get("files") if isinstance(item.get("files"), list) else []
                message_rows.append(
                    {
                        "date": _day(item.get("datetime")),
                        "from_agency": item.get("response") is True,
                        "subject": _text(item.get("subject")),
                        "status": STATUS_LABELS.get(item.get("status")),
                        "text": text,
                        "file_count": len(file_ids),
                    }
                )
                communication_id = _integer(item.get("id"))
                if not file_ids or communication_id is None:
                    continue
                if lists_read >= MAX_FILE_LISTS or len(files) >= MAX_FILE_ROWS:
                    unread_lists += 1
                    continue
                lists_read += 1
                listing = await self._get(
                    "/files/", {"communication": str(communication_id), "page_size": "100"}
                )
                found = listing.get("results") if isinstance(listing, dict) else None
                if not isinstance(found, list):
                    raise SourceError(f"The {SOURCE_NAME} returned no file list")
                records = [record for record in found if isinstance(record, dict)]
                if listing.get("next") or len(files) + len(records) > MAX_FILE_ROWS:
                    unread_lists += 1
                files.extend(_file_row(record) for record in records[: MAX_FILE_ROWS - len(files)])

            request_text, cut = _capped(_text(detail.get("requested_docs")), MAX_REQUEST_TEXT)
            agency_name = agency.get("name") if isinstance(agency, dict) else None
            request_url = _request_url(jurisdiction, detail.get("slug"), number)
            row = {
                "request_id": number,
                "title": _text(detail.get("title")),
                "status": STATUS_LABELS.get(detail.get("status"), detail.get("status")),
                "agency": " ".join(agency_name.split()) if isinstance(agency_name, str) else None,
                "submitted": _day(detail.get("datetime_submitted")),
                "completed": _day(detail.get("datetime_done")),
                "request_text": request_text,
                "request_url": request_url,
                "tracking_id": (
                    detail.get("tracking_id")
                    if isinstance(detail.get("tracking_id"), str)
                    else None
                ),
                "messages": message_rows,
                "files": files,
            }
            partial = bool(cut or cut_messages or more_messages or unread_lists)
            result = SourceQueryResult(
                dataset_id=f"requests/{number}",
                dataset_name=(
                    f"MuckRock request {number}: {row['title'] or 'untitled'} "
                    f"({row['agency'] or 'agency not named'}), {len(files):,} files listed"
                ),
                domain=MUCKROCK_HOST,
                source_url=request_url,
                query=f"request {number}",
                query_url=None,
                rows=[row],
                returned_row_count=1,
                completeness=Completeness.TRUNCATED if partial else Completeness.COMPLETE,
                schema_sha256=_schema_hash("request", REQUEST_FIELDS),
            )
            warnings = []
            if more_messages:
                warnings.append(
                    "The request has more than 100 messages and this result lists the first "
                    "100. Open the request page for the rest and for their files."
                )
            if unread_lists:
                warnings.append(
                    f"The files of {unread_lists} messages were not all listed, to stay within "
                    f"MuckRock's request limit and {MAX_FILE_ROWS} files an answer. Open the "
                    "request page for every file."
                )
            if cut or cut_messages:
                warnings.append(
                    f"Some text was cut: the request at {MAX_REQUEST_TEXT:,} characters, and "
                    f"long messages so that all messages share {MESSAGE_TEXT_BUDGET:,} "
                    f"characters, at most {MAX_MESSAGE_TEXT:,} each. Read the whole text on the "
                    "request page before you quote it."
                )
            if row["agency"] is None:
                warnings.append(
                    "MuckRock did not show this request's agency to this account, so the agency "
                    "is not named and request_url is MuckRock's short link to the request."
                )
            texts = [request_text, row["title"]]
            texts += [m["text"] for m in message_rows] + [m["subject"] for m in message_rows]
            if _has_marks(*texts):
                warnings.append(CONTACTS_WARNING)
            no_files = not files and not unread_lists and not more_messages
            warnings.append(NO_FILES_WARNING if no_files else FILES_WARNING)
            warnings += [STATUS_WARNING, SCOPE_WARNING]
            return Lookup(
                result=result,
                row_grain=REQUEST_GRAIN,
                warnings=warnings,
                rules=([NO_FILES_RULE] if no_files else [])
                + [REQUEST_TEXT_RULE, LINK_RULE, CITATION_RULE],
                escalations=["NO_FILES_LISTED"] if no_files else [],
            )

        return PreparedLookup(host=MUCKROCK_HOST, arguments={"request_id": number}, run=run)

    async def close(self) -> None:
        await self._http.close()


def _file_row(record: dict[str, Any]) -> dict[str, Any]:
    url = record.get("ffile")
    doc_id = record.get("doc_id")
    return {
        "title": _text(record.get("title")),
        "pages": _integer(record.get("pages")),
        "date": _day(record.get("datetime")),
        "file_url": url if isinstance(url, str) and url.startswith("https://") else None,
        "documentcloud_url": (
            f"https://www.documentcloud.org/documents/{doc_id}/"
            if isinstance(doc_id, str) and re.fullmatch(r"[0-9]{1,12}(-[a-z0-9-]{1,200})?", doc_id)
            else None
        ),
    }
