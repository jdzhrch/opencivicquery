"""San Francisco's public records request portal: requests others filed and what was released.

Many San Francisco departments take public records requests on one NextRequest portal and
publish the requests, their progress, and the documents released. A reporter who finds that
someone already obtained a record can read it now instead of filing and waiting.

The source reads the JSON interface behind the portal's own pages on the one host
sanfrancisco.nextrequest.com. The interface has no published documentation, so each field's
meaning below comes from live answers read on 2026-11-28. It returns links to the portal's
request and document pages and never requests them.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from datetime import date, datetime
from typing import Any
from urllib.parse import urlencode

import httpx

from opencivicquery.models import Completeness, SourceQueryResult
from opencivicquery.sources.base import Lookup, PreparedLookup, SourceError, SourceQueryError
from opencivicquery.sources.http import FixedHostClient
from opencivicquery.sources.sfgov import clean_text, html_to_text

NEXTREQUEST_HOST = "sanfrancisco.nextrequest.com"
_BASE = f"https://{NEXTREQUEST_HOST}"
REQUESTS_URL = f"{_BASE}/client/requests"
REQUEST_DOCUMENTS_URL = f"{_BASE}/client/request_documents"
DEPARTMENTS_URL = f"{_BASE}/client/departments/"
PORTAL_PAGE = f"{_BASE}/requests"
SOURCE_NAME = "San Francisco public records request portal"

PAGE_SIZE = 100
# checked 2026-11-28: every list answer held at most 100 requests; "Tenderloin" matched 52,
# all on page 1, and page 2 was empty.
DEFAULT_LIMIT = 25
MAX_LIMIT = 100
MIN_TEXT_LENGTH = 2
MAX_TEXT_LENGTH = 200
MAX_DEPARTMENT_LENGTH = 80
MAX_RAW_INPUT_LENGTH = 1_000
MAX_LIST_TEXT = 500
MAX_REQUEST_TEXT = 20_000
MAX_EVENT_TEXT = 4_000
EVENT_TEXT_BUDGET = 30_000
"""Characters of history event text in one answer. Short events keep all their text and long
ones share the rest, each at most MAX_EVENT_TEXT.

Set to match MuckRock's message budget; no portal request was checked for it. On MuckRock,
request 180466 (checked 2026-11-29) made a 102,519-character answer that Claude saved to a file
instead of reading, so the snapshot went unread.
"""
MAX_DOCUMENTS = 50
"""Documents listed in one answer. The portal's own count says how many more exist."""
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
# Our own bounds. checked 2026-11-28: one request's text ran to 30,153 characters, and a
# page of 100 police requests came to about 0.4 MB.
DEPARTMENT_CACHE_SECONDS = 6 * 60 * 60
MAX_DEPARTMENT_PAGES = 20
# checked 2026-11-28: the department list comes in pages; page 1 held 26 entries ending at
# "Public Health: Tobacco and Smoking", page 2 the last 6 (among them Public Works, the
# busiest), and page 3 was empty. Our cap of 20 pages is far above that.
EARLIEST_DATE = date(2000, 1, 1)
LATEST_DATE = date(2100, 12, 31)
STATUSES = ("any", "open", "closed")
# checked 2026-11-28: for "police", open=true matched 24 requests (Open, Overdue, Due soon,
# Waiting for requester), closed=true 527, and no flag 551.

_REQUEST_ID = re.compile(r"[0-9]{2}-[0-9]{1,6}")
# checked 2026-11-28: request numbers are the two-digit year, a hyphen, and a serial, such as
# 22-5613 and 26-11844.
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_US_DATE = re.compile(r"([0-9]{2})/([0-9]{2})/([0-9]{4})")
_UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_PHONE = re.compile(
    r"(?<![0-9])(?:\+?1[\s.-]?)?\(?[0-9]{3}\)?[\s.-]?[0-9]{3}[\s.-][0-9]{4}(?![0-9])"
)
# checked 2026-11-28: 24 of the newest 100 request texts held email addresses and 15 held
# phone numbers, often in the requester's signature. A phone needs a separator before its
# last four digits, so request numbers, dates, and long ids do not match.
EMAIL_MARK = "[email removed]"
PHONE_MARK = "[phone removed]"

SEARCH_FIELDS = ("request_id", "requested", "status", "departments", "request_text", "request_url")
REQUEST_FIELDS = (
    "request_id",
    "requested",
    "status",
    "departments",
    "request_text",
    "request_url",
    "document_count",
    "documents",
    "events",
)

SEARCH_GRAIN = (
    "One public records request published on San Francisco's request portal, newest request "
    "date first. request_text is cut to its first 500 characters; get_records_request gives "
    "the whole text."
)
REQUEST_GRAIN = (
    "One public records request published on San Francisco's request portal, with the "
    "documents the portal lists as released for it and its public history, newest event "
    "first."
)

UNDOCUMENTED_WARNING = (
    "The portal's interface has no published documentation. Field meanings here come from "
    "reading its live answers, so check the request page before you rely on a field."
)
SCOPE_WARNING = (
    "The portal lists only requests that a department filed on it and published. The Police "
    "Department and the Sheriff's Office take requests on their own portals, and some "
    "departments take requests by email, so their requests do not appear here. Requests and "
    "documents carry retention dates on the portal, so older ones may have been removed. "
    "Finding no request does not show that nobody asked for a record."
)
SEARCH_MATCH_WARNING = (
    "The words match the text of each request, which is the requester's description of what "
    "they asked for. It says nothing about what was released. Every word must appear; quotes, "
    "a minus sign, and OR are not operators, so they do not widen or exclude anything. Open a "
    "request with get_records_request to see its documents and how it was closed."
)
# checked 2026-11-28: "body camera" matched 69 requests and "camera" 178; "camera -body"
# returned the same 69 as "body camera", and "camera OR footage" 106.
STATUS_WARNING = (
    "status is the portal's label. Closed does not mean records were released: a department "
    "also closes a request it denies, sends elsewhere, or has no records for. The closing "
    "event in get_records_request says why."
)
NO_MATCH_WARNING = (
    "No published request matched. Before you report that nobody has asked, try other words "
    "for the record, drop the department or dates, or check the department's own portal."
)
DOCUMENTS_WARNING = (
    "documents lists what the portal shows as released. expires is the date the portal gives "
    "for removing a document under the city's retention rules; one marked kept_past_expiry "
    "stays after that date. A listed document can still disappear, so save a copy of any "
    "document you rely on. The tool does not open the documents: read each one at its "
    "document_url before you quote it."
)
NO_DOCUMENTS_WARNING = (
    "The portal lists no released document for this request. The department may have denied "
    "it, found no records, answered by email, sent the records only to the requester (an event "
    "named Document(s) Released to Requester), or not finished. Read the events for its reason."
)
# checked 2026-11-28: request 22-5613 has "Document(s) Released to Requester" events whose
# files reach only the requester and staff.
NO_DOCUMENTS_RULE = (
    "NO DOCUMENTS LISTED. Say that the portal lists no released document for this request. "
    "Do not say that the department released nothing or that no records exist."
)
REQUEST_TEXT_RULE = (
    "request_text is what a member of the public asked for, in their words. Do not report it "
    "as a fact the department confirmed. Do not name or describe the requester, and do not "
    "repeat a name, street address, or contact detail that appears in the request or its "
    "history."
)
CONTACTS_WARNING = (
    "Email addresses and phone numbers in the request text and history were replaced with "
    f"{EMAIL_MARK} and {PHONE_MARK}. Names and street addresses that requesters wrote stay as "
    "the portal publishes them."
)
SOURCE_LINK_WARNING = (
    "source_url opens the portal's request list with the search words only. query_url "
    "carries every filter of this result."
)
LINK_RULE = (
    "Link each request you mention by its request_url, and each document by its "
    "document_url, so an editor can open the portal's own page."
)


def _invalid(argument: str | None, message: str) -> SourceQueryError:
    return SourceQueryError(
        f"Invalid {argument or 'request'}",
        code="INVALID_QUERY_ARGUMENT",
        argument=argument,
        public_message=message,
    )


def _plain(value: Any) -> str | None:
    """The input as one line of composed characters, or None when it cannot be used."""
    if not isinstance(value, str) or len(value) > MAX_RAW_INPUT_LENGTH:
        return None
    text = " ".join(unicodedata.normalize("NFC", value).split())
    if any(unicodedata.category(character) in _UNSAFE_CATEGORIES for character in text):
        return None
    return text


def validate_text(value: Any) -> str | None:
    if value is None:
        return None
    text = _plain(value)
    if text is None or not MIN_TEXT_LENGTH <= len(text) <= MAX_TEXT_LENGTH:
        raise _invalid(
            "text",
            f"Give text as {MIN_TEXT_LENGTH} to {MAX_TEXT_LENGTH} characters of plain words "
            "about the record, such as body camera footage.",
        )
    return text


def validate_department(value: Any) -> str | None:
    if value is None:
        return None
    text = _plain(value)
    if text is None or not MIN_TEXT_LENGTH <= len(text) <= MAX_DEPARTMENT_LENGTH:
        raise _invalid(
            "department",
            f"Give department as {MIN_TEXT_LENGTH} to {MAX_DEPARTMENT_LENGTH} characters of the "
            "department's name, such as Public Works.",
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
        raise _invalid(
            argument,
            f"Give {argument} between {EARLIEST_DATE.isoformat()} and {LATEST_DATE.isoformat()}.",
        )
    return day


def validate_status(value: Any) -> str:
    status = value.strip().lower() if isinstance(value, str) else None
    if status not in STATUSES:
        raise _invalid("status", "Give status as any, open, or closed.")
    return status


def validate_limit(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_LIMIT:
        raise _invalid("limit", f"Give limit as a whole number from 1 to {MAX_LIMIT}.")
    return value


def validate_request_id(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else None
    if text is None or not _REQUEST_ID.fullmatch(text):
        raise _invalid(
            "request_id",
            "Give request_id as the portal's request number, such as 22-5613. "
            "search_records_requests lists them.",
        )
    return text


def _schema_hash(kind: str, fields: tuple[str, ...]) -> str:
    return hashlib.sha256(
        json.dumps({"kind": kind, "fields": list(fields)}, separators=(",", ":")).encode()
    ).hexdigest()


def _words(text: str) -> list[str]:
    return [word for word in re.split(r"[^0-9a-z]+", text.casefold()) if word]


def _request_url(request_id: str) -> str:
    return f"{_BASE}/requests/{request_id}"


def _list_date(value: Any) -> str | None:
    """An MM/DD/YYYY date from a list answer as YYYY-MM-DD, or None."""
    match = _US_DATE.fullmatch(value.strip()) if isinstance(value, str) else None
    if match is None:
        return None
    month, day, year = (int(part) for part in match.groups())
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _long_date(value: Any) -> str | None:
    """A date such as "May 15, 2026" or "February  3, 2023,  4:57pm" as YYYY-MM-DD."""
    if not isinstance(value, str):
        return None
    match = re.match(r"\s*([A-Za-z]+)\s+([0-9]{1,2}),\s*([0-9]{4})", value)
    if match is None:
        return None
    try:
        return datetime.strptime(" ".join(match.groups()), "%B %d %Y").date().isoformat()
    except ValueError:
        return None


def _capped(text: str | None, limit: int) -> tuple[str | None, bool]:
    """Cut text to `limit` characters, never inside a contact marker."""
    if text is None or len(text) <= limit:
        return text, False
    head = text[:limit]
    opening = head.rfind("[")
    if opening > head.rfind("]") and text.startswith((EMAIL_MARK, PHONE_MARK), opening):
        head = head[:opening]
    return head.rstrip() + " ...", True


def _text_limits(lengths: list[int], budget: int, ceiling: int) -> list[int]:
    """Share `budget` characters among texts: short ones keep everything, long ones split the rest.

    Each limit is at most `ceiling`. The shortest texts are served first, so a text is cut only
    when it is longer than an even share of what the shorter texts left.
    """
    limits = [0] * len(lengths)
    left = budget
    order = sorted(range(len(lengths)), key=lengths.__getitem__)
    for done, index in enumerate(order):
        limits[index] = min(ceiling, left // (len(order) - done))
        left -= min(lengths[index], limits[index])
    return limits


def _without_contacts(text: str | None) -> str | None:
    """The text with email addresses and phone numbers replaced by markers."""
    if text is None:
        return None
    return _PHONE.sub(PHONE_MARK, _EMAIL.sub(EMAIL_MARK, text))


def _has_marks(text: str | None) -> bool:
    return text is not None and (EMAIL_MARK in text or PHONE_MARK in text)


def _request_text(value: Any) -> str | None:
    """The request text as plain text without contact details. checked 2026-11-28: the
    detail answer wraps it in HTML paragraphs, and 1 of 24 list rows for "police" held HTML
    too."""
    if not isinstance(value, str):
        return None
    return _without_contacts(html_to_text(value) if "<" in value else clean_text(value))


def _json(content: bytes, what: str) -> Any:
    try:
        return json.loads(content)
    except (ValueError, RecursionError) as exc:
        raise SourceError(f"The {SOURCE_NAME} returned {what} that is not JSON") from exc


def _unavailable(status: int) -> SourceQueryError:
    return SourceQueryError(
        f"{SOURCE_NAME} HTTP {status}",
        code="SOURCE_UNAVAILABLE",
        http_status=status,
        public_message=f"The {SOURCE_NAME} could not complete the request (HTTP {status}).",
    )


def _search_row(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise SourceError(f"The {SOURCE_NAME} returned a malformed request")
    request_id = item.get("id")
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        raise SourceError(f"The {SOURCE_NAME} returned a request without a usable number")
    text, _ = _capped(_request_text(item.get("request_text")), MAX_LIST_TEXT)
    departments = item.get("department_names")
    return {
        "request_id": request_id,
        "requested": _list_date(item.get("request_date")),
        "status": item.get("request_state") if isinstance(item.get("request_state"), str) else None,
        "departments": departments if isinstance(departments, str) and departments else None,
        "request_text": text,
        "request_url": _request_url(request_id),
    }


def _document_row(document: Any) -> dict[str, Any]:
    if not isinstance(document, dict):
        raise SourceError(f"The {SOURCE_NAME} returned a malformed document")
    document_id = document.get("id")
    if isinstance(document_id, bool) or not isinstance(document_id, int) or document_id <= 0:
        raise SourceError(f"The {SOURCE_NAME} returned a document without a usable id")
    scan = document.get("document_scan") if isinstance(document.get("document_scan"), dict) else {}
    uploaded = scan.get("upload_date")
    uploaded_day = (
        uploaded[:10] if isinstance(uploaded, str) and _DATE.fullmatch(uploaded[:10]) else None
    )
    if uploaded_day is None:
        # checked 2026-11-28: upload_date reads "Uploaded: 10/25/2022" beside the scan's
        # ISO timestamp, which is not always filled.
        label = document.get("upload_date")
        if isinstance(label, str):
            uploaded_day = _list_date(label.removeprefix("Uploaded:"))
    title = clean_text(document.get("title")) if isinstance(document.get("title"), str) else None
    kept = document.get("exempt_from_retention")
    return {
        "title": title,
        "uploaded": uploaded_day,
        "expires": _list_date(document.get("expiration_date")),
        "kept_past_expiry": kept if isinstance(kept, bool) else None,
        "document_url": f"{_BASE}/documents/{document_id}",
    }


def _event_text(event: Any) -> str | None:
    """One history event's text with contacts replaced, before any cut."""
    if not isinstance(event, dict):
        raise SourceError(f"The {SOURCE_NAME} returned a malformed history event")
    return _without_contacts(html_to_text(event.get("timeline_display_text")))


def _event_row(event: Any, limit: int = MAX_EVENT_TEXT) -> tuple[dict[str, Any], bool]:
    """One history event and whether its text was cut to `limit` characters."""
    text, cut = _capped(_event_text(event), limit)
    name = event.get("timeline_name")
    # checked 2026-11-28: the byline reads "February  3, 2023,  4:57pm by Staff". Only the
    # date is kept, so no name in a byline reaches the answer.
    row = {
        "event": clean_text(name) if isinstance(name, str) else None,
        "date": _long_date(event.get("timeline_byline")),
        "text": text,
    }
    return row, cut


def _merged_events(history: dict[str, Any]) -> list[Any]:
    """The history events with any pinned event the list lacks, newest first as given.

    checked 2026-11-28: the history answer carries a separate pinned list, empty on every
    request read; a pinned event missing from the main list is put first rather than lost.
    """
    events = history.get("timeline")
    pinned = history.get("pinned", [])
    if not isinstance(events, list) or not isinstance(pinned, list):
        raise SourceError(f"The {SOURCE_NAME} returned no usable request history")
    seen = {event.get("timeline_id") for event in events if isinstance(event, dict)}
    extra = [
        event
        for event in pinned
        if not isinstance(event, dict) or event.get("timeline_id") not in seen
    ]
    return extra + events


class RecordsRequests:
    """Search the published requests on San Francisco's portal and read one request."""

    host = NEXTREQUEST_HOST

    def __init__(self, *, client: httpx.AsyncClient | None = None) -> None:
        self._http = FixedHostClient(
            source_name=SOURCE_NAME, client=client, max_response_bytes=MAX_RESPONSE_BYTES
        )
        self._departments: list[tuple[int, str]] | None = None
        self._departments_at = 0.0

    async def _get(self, url: str, params: dict[str, Any] | None = None) -> tuple[int, bytes]:
        return await self._http.send("GET", url, params=params)

    async def _department_list(self, *, fresh: bool = False) -> list[tuple[int, str]]:
        now = time.monotonic()
        if (
            not fresh
            and self._departments is not None
            and now - self._departments_at < DEPARTMENT_CACHE_SECONDS
        ):
            return self._departments
        departments: list[tuple[int, str]] = []
        for page in range(1, MAX_DEPARTMENT_PAGES + 1):
            status, content = await self._get(DEPARTMENTS_URL, {"page_number": str(page)})
            if status != 200:
                raise _unavailable(status)
            payload = _json(content, "a department list")
            if not isinstance(payload, list):
                raise SourceError(f"The {SOURCE_NAME} returned no department list")
            if not payload:
                break
            for item in payload:
                if not isinstance(item, dict):
                    raise SourceError(f"The {SOURCE_NAME} returned a malformed department")
                number, name = item.get("id"), item.get("name")
                # checked 2026-11-28: id 0 is "None assigned", which is not a department.
                usable = isinstance(number, int) and not isinstance(number, bool) and number > 0
                if usable and isinstance(name, str) and name.strip():
                    departments.append((number, " ".join(name.split())))
        else:
            raise SourceError(
                f"The {SOURCE_NAME} department list ran past {MAX_DEPARTMENT_PAGES} pages"
            )
        if not departments:
            raise SourceError(f"The {SOURCE_NAME} returned an empty department list")
        unique = list(dict.fromkeys(departments))
        self._departments, self._departments_at = unique, now
        return unique

    async def _resolve_department(self, words: str) -> list[tuple[int, str]]:
        """Every department whose name holds all the words, ignoring case and punctuation."""
        wanted = _words(words)

        def matching(departments: list[tuple[int, str]]) -> list[tuple[int, str]]:
            return [
                (number, name)
                for number, name in departments
                if wanted and all(word in _words(name) for word in wanted)
            ]

        departments = await self._department_list()
        matched = matching(departments)
        if not matched:
            # The list is kept for hours, so read it once more before refusing a name.
            departments = await self._department_list(fresh=True)
            matched = matching(departments)
        if not matched:
            names = "; ".join(name for _, name in departments)
            raise SourceQueryError(
                f"No portal department matches {words!r}",
                code="INVALID_QUERY_ARGUMENT",
                argument="department",
                public_message=(
                    f"No department on the portal matches {words!r}. The portal lists: {names}."
                ),
            )
        return matched

    def search_requests(
        self,
        *,
        text: str | None = None,
        department: str | None = None,
        requested_from: str | None = None,
        requested_to: str | None = None,
        status: str = "any",
        limit: int = DEFAULT_LIMIT,
    ) -> PreparedLookup:
        """Validate one search without touching the network and return it ready to run."""
        words = validate_text(text)
        department_words = validate_department(department)
        first = _date("requested_from", requested_from)
        last = _date("requested_to", requested_to)
        if first and last and last < first:
            raise _invalid("requested_to", "requested_to must be on or after requested_from.")
        chosen = validate_status(status)
        count = validate_limit(limit)

        async def run() -> Lookup:
            matched = await self._resolve_department(department_words) if department_words else []
            params: dict[str, Any] = {}
            if words:
                params["search_term"] = words
            if matched:
                params["department_ids[]"] = [str(number) for number, _ in matched]
            if first:
                params["request_date_start_date"] = first.isoformat()
            if last:
                params["request_date_end_date"] = last.isoformat()
            if chosen != "any":
                params[chosen] = "true"
            # checked 2026-11-28: without a sort the order follows the search's relevance;
            # this sort gives newest request date first, with or without words.
            params.update({"sort_field": "request_date", "sort_order": "desc", "page_number": "1"})
            status_code, content = await self._get(REQUESTS_URL, params)
            if status_code != 200:
                raise _unavailable(status_code)
            payload = _json(content, "a request list")
            total = payload.get("total_count") if isinstance(payload, dict) else None
            items = payload.get("requests") if isinstance(payload, dict) else None
            if isinstance(total, bool) or not isinstance(total, int) or not isinstance(items, list):
                raise SourceError(f"The {SOURCE_NAME} returned no usable request list")
            rows = [_search_row(item) for item in items[:count]]
            query = urlencode(params, doseq=True)
            filters = []
            if words:
                filters.append(f"words {words!r}")
            if matched:
                filters.append(
                    f"department {matched[0][1]}"
                    if len(matched) == 1
                    else f"{len(matched)} departments matching {department_words!r}"
                )
            if first or last:
                filters.append(
                    f"requested {first.isoformat() if first else 'any time'} to "
                    f"{last.isoformat() if last else 'today'}"
                )
            if chosen != "any":
                filters.append(f"status {chosen}")
            result = SourceQueryResult(
                dataset_id="requests",
                dataset_name=(
                    f"San Francisco public records requests: {total:,} published requests match"
                    f"{' (' + '; '.join(filters) + ')' if filters else ''}"
                ),
                domain=NEXTREQUEST_HOST,
                source_url=(
                    f"{PORTAL_PAGE}?{urlencode({'search_term': words})}" if words else PORTAL_PAGE
                ),
                query=query,
                query_url=f"{REQUESTS_URL}?{query}",
                rows=rows,
                returned_row_count=len(rows),
                completeness=(
                    Completeness.TRUNCATED if total > len(rows) else Completeness.COMPLETE
                ),
                schema_sha256=_schema_hash("requests", SEARCH_FIELDS),
            )
            warnings = [] if rows else [NO_MATCH_WARNING]
            if len(matched) > 1:
                warnings.append(
                    f"department {department_words!r} matched {len(matched)} portal departments, "
                    "and the search covers all of them: "
                    + "; ".join(name for _, name in matched)
                    + "."
                )
            if total > len(rows):
                warnings.append(
                    f"{total:,} published requests match; this result shows the newest "
                    f"{len(rows)}. Add words, a department, or dates to narrow the search."
                )
            if any(_has_marks(row["request_text"]) for row in rows):
                warnings.append(CONTACTS_WARNING)
            if matched or first or last or chosen != "any":
                warnings.append(SOURCE_LINK_WARNING)
            warnings += [SEARCH_MATCH_WARNING, STATUS_WARNING, SCOPE_WARNING, UNDOCUMENTED_WARNING]
            return Lookup(
                result=result,
                row_grain=SEARCH_GRAIN,
                warnings=warnings,
                rules=[REQUEST_TEXT_RULE, LINK_RULE],
            )

        return PreparedLookup(
            host=NEXTREQUEST_HOST,
            arguments={
                "text": words,
                "department": department_words,
                "requested_from": first.isoformat() if first else None,
                "requested_to": last.isoformat() if last else None,
                "status": chosen,
                "limit": count,
            },
            run=run,
        )

    def get_request(self, *, request_id: str) -> PreparedLookup:
        """Validate one request number without touching the network and return the lookup."""
        number = validate_request_id(request_id)
        detail_url = f"{REQUESTS_URL}/{number}"

        async def run() -> Lookup:
            status_code, content = await self._get(detail_url)
            if status_code in {403, 404}:
                # checked 2026-11-28: a number the portal does not publish, such as 26-999999,
                # answers HTTP 403 "access denied", the same as a request kept private.
                raise SourceQueryError(
                    f"No published request {number}",
                    code="NOT_FOUND",
                    argument="request_id",
                    http_status=status_code,
                    public_message=(
                        f"The portal shows no published request {number}. It may not exist, may "
                        "not be public, or may have been removed."
                    ),
                )
            if status_code != 200:
                raise _unavailable(status_code)
            detail = _json(content, "a request")
            if not isinstance(detail, dict) or detail.get("pretty_id") != number:
                raise SourceError(f"The {SOURCE_NAME} returned another request or no request")

            status_code, content = await self._get(f"{detail_url}/timeline")
            if status_code != 200:
                raise _unavailable(status_code)
            history = _json(content, "a request history")
            if not isinstance(history, dict):
                raise SourceError(f"The {SOURCE_NAME} returned no usable request history")
            events = _merged_events(history)
            event_total = history.get("total_count")
            if isinstance(event_total, bool) or not isinstance(event_total, int):
                raise SourceError(f"The {SOURCE_NAME} returned no usable request history")

            status_code, content = await self._get(REQUEST_DOCUMENTS_URL, {"request_id": number})
            if status_code != 200:
                raise _unavailable(status_code)
            listing = _json(content, "a document list")
            documents = listing.get("documents") if isinstance(listing, dict) else None
            document_total = (
                listing.get("total_documents_count") if isinstance(listing, dict) else None
            )
            if not isinstance(documents, list) or not isinstance(document_total, int):
                raise SourceError(f"The {SOURCE_NAME} returned no usable document list")

            text, cut = _capped(_request_text(detail.get("request_text")), MAX_REQUEST_TEXT)
            departments = detail.get("department_names")
            document_rows = [_document_row(document) for document in documents[:MAX_DOCUMENTS]]
            lengths = [len(_event_text(event) or "") for event in events]
            limits = _text_limits(lengths, EVENT_TEXT_BUDGET, MAX_EVENT_TEXT)
            read_events = [
                _event_row(event, limit) for event, limit in zip(events, limits, strict=True)
            ]
            event_rows = [row for row, _ in read_events]
            events_cut = sum(cut for _, cut in read_events)
            row = {
                "request_id": number,
                "requested": _long_date(detail.get("request_date")),
                "status": detail.get("request_state")
                if isinstance(detail.get("request_state"), str)
                else None,
                "departments": (
                    departments if isinstance(departments, str) and departments else None
                ),
                "request_text": text,
                "request_url": _request_url(number),
                "document_count": document_total,
                "documents": document_rows,
                "events": event_rows,
            }
            missing_documents = document_total > len(document_rows)
            missing_events = event_total > len(event_rows)
            result = SourceQueryResult(
                dataset_id=f"requests/{number}",
                dataset_name=(
                    f"San Francisco public records request {number}: "
                    f"{row['departments'] or 'department not given'}, "
                    f"{document_total:,} released documents listed"
                ),
                domain=NEXTREQUEST_HOST,
                source_url=_request_url(number),
                query=f"request {number}",
                query_url=detail_url,
                rows=[row],
                returned_row_count=1,
                completeness=(
                    Completeness.TRUNCATED
                    if cut or missing_documents or missing_events or events_cut
                    else Completeness.COMPLETE
                ),
                schema_sha256=_schema_hash("request", REQUEST_FIELDS),
            )
            warnings = []
            if missing_documents:
                warnings.append(
                    f"The portal counts {document_total:,} documents for this request but listed "
                    f"{len(document_rows):,}. Open the request page for the rest."
                )
            if missing_events:
                warnings.append(
                    f"The portal counts {event_total:,} history events but listed "
                    f"{len(event_rows):,}. Open the request page for the rest."
                )
            if cut:
                warnings.append(
                    f"request_text is cut to its first {MAX_REQUEST_TEXT:,} characters. Read the "
                    "rest on the request page."
                )
            if events_cut:
                warnings.append(
                    f"{events_cut} history event text was cut so that the events share "
                    f"{EVENT_TEXT_BUDGET:,} characters, at most {MAX_EVENT_TEXT:,} each. Read the "
                    "whole event on the request page before you quote it."
                    if events_cut == 1
                    else f"{events_cut} history event texts were cut so that the events share "
                    f"{EVENT_TEXT_BUDGET:,} characters, at most {MAX_EVENT_TEXT:,} each. Read "
                    "the whole events on the request page before you quote them."
                )
            if _has_marks(text) or any(_has_marks(event["text"]) for event in event_rows):
                warnings.append(CONTACTS_WARNING)
            if not document_rows and not missing_documents:
                warnings.append(NO_DOCUMENTS_WARNING)
            else:
                warnings.append(DOCUMENTS_WARNING)
            warnings += [STATUS_WARNING, UNDOCUMENTED_WARNING]
            no_documents = document_total == 0
            return Lookup(
                result=result,
                row_grain=REQUEST_GRAIN,
                warnings=warnings,
                rules=([NO_DOCUMENTS_RULE] if no_documents else [])
                + [REQUEST_TEXT_RULE, LINK_RULE],
                escalations=["NO_DOCUMENTS_LISTED"] if no_documents else [],
            )

        return PreparedLookup(host=NEXTREQUEST_HOST, arguments={"request_id": number}, run=run)

    async def close(self) -> None:
        await self._http.close()
