"""Read the SFUSD Board of Education meeting list and agendas."""

import json
import re
import unicodedata
from datetime import date
from html.parser import HTMLParser
from typing import Any

import httpx

from opencivicquery.models import Completeness, SourceQueryResult
from opencivicquery.sources.base import Lookup, PreparedLookup, SourceQueryError
from opencivicquery.sources.http import FixedHostClient, LookupPacing
from opencivicquery.sources.public_archive import (
    ArchiveStructureError,
    archive_date,
    archive_text,
    describe_match,
    describe_range,
    matches_words,
    schema_hash,
    search_words,
    validate_limit,
)

BOARDDOCS_HOST = "go.boarddocs.com"
BASE_URL = f"https://{BOARDDOCS_HOST}/ca/sfusd/Board.nsf/"
PUBLIC_URL = BASE_URL + "Public"
MEETINGS_URL = BASE_URL + "BD-GetMeetingsList?open"
AGENDA_URL = BASE_URL + "BD-GetAgenda?open"
COMMITTEE_ID = "A4EP6J588C05"
MEETING_ID_PATTERN = r"^[A-Z0-9]{12}$"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
SOURCE_NAME = "SFUSD BoardDocs archive"
_PACING = LookupPacing(SOURCE_NAME)
_ID = re.compile(MEETING_ID_PATTERN)
_FORM_HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": PUBLIC_URL,
}
_MEETING_FIELDS = ("meeting_id", "meeting_name", "meeting_date", "meeting_url")
_AGENDA_FIELDS = (
    "meeting_id",
    "meeting_url",
    "category_letter",
    "category_title",
    "item_number",
    "item_title",
    "action_type",
    "has_attachment",
    "item_id",
)


def _meeting_url(meeting_id: str) -> str:
    return f"{BASE_URL}goto?open&id={meeting_id}"


def parse_meetings(body: bytes) -> list[dict[str, str]]:
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise ArchiveStructureError("BoardDocs returned an unreadable meeting list") from exc
    if not isinstance(payload, list):
        raise ArchiveStructureError("BoardDocs returned a meeting list that is not a JSON list")

    meetings = []
    seen = set()
    for record in payload:
        if record == {}:
            continue
        try:
            meeting_id = record["unique"]
            name = " ".join(record["name"].split())
            day = record["numberdate"]
            if (
                not _ID.fullmatch(meeting_id)
                or meeting_id in seen
                or not name
                or not re.fullmatch(r"[0-9]{8}", day)
            ):
                raise ValueError
            day = date.fromisoformat(day).isoformat()
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ArchiveStructureError("BoardDocs returned a malformed meeting record") from exc
        seen.add(meeting_id)
        meetings.append(
            {
                "meeting_id": meeting_id,
                "meeting_name": name,
                "meeting_date": day,
                "meeting_url": _meeting_url(meeting_id),
            }
        )
    if not meetings:
        raise ArchiveStructureError("BoardDocs returned no usable meeting records")
    return sorted(meetings, key=lambda row: row["meeting_date"], reverse=True)


def _agenda_title(text: str) -> str:
    text = "".join(
        char
        for char in text
        if char.isspace() or unicodedata.category(char) not in {"Cc", "Cf", "Cs"}
    )
    text = re.sub(r"[\u034f\ufe00-\ufe0f\U000e0100-\U000e01ef]", "", text)
    return " ".join(text.split())


class _Agenda(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.rows: list[dict[str, Any]] = []
        self.category: dict[str, str] | None = None
        self.category_has_items = False
        self.record = ""
        self.fields: dict[str, str] = {}
        self.capture: tuple[str, str] | None = None
        self.item_ids: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = set((attributes.get("class") or "").split())
        if (tag == "dt" and "category" in classes) or (tag == "li" and "item" in classes):
            if self.record:
                raise ArchiveStructureError("BoardDocs returned incomplete agenda markup")
            self.record = tag
            self.fields = {"id": attributes.get("id") or ""}
        elif self.record and self.capture is None:
            for field in ("order", "category-name", "title", "actiontype", "sr-only"):
                if field in classes:
                    self.capture = (tag, field)
                    self.fields[field] = ""
                    break

    def handle_data(self, data: str) -> None:
        if self.capture:
            self.fields[self.capture[1]] += data

    def handle_endtag(self, tag: str) -> None:
        if self.capture and tag == self.capture[0]:
            self.capture = None
        if tag == self.record:
            if self.capture:
                raise ArchiveStructureError("BoardDocs returned incomplete agenda markup")
            self._finish_record(tag)
            self.record = ""

    def _finish_record(self, tag: str) -> None:
        order = self.fields.get("order", "").strip()
        if tag == "dt":
            title = _agenda_title(self.fields.get("category-name", ""))
            if not re.fullmatch(r"[A-Z]+\.", order) or not title:
                raise ArchiveStructureError("BoardDocs returned a malformed agenda category")
            self.finish_category()
            self.category = {"category_letter": order[:-1], "category_title": title}
            self.category_has_items = False
            return
        title = _agenda_title(self.fields.get("title", ""))
        item_id = self.fields["id"]
        if (
            self.category is None
            or not re.fullmatch(r"[0-9]{1,9}\.", order)
            or not title
            or "actiontype" not in self.fields
            or not _ID.fullmatch(item_id)
            or item_id in self.item_ids
        ):
            raise ArchiveStructureError("BoardDocs returned a malformed agenda item")
        self.item_ids.add(item_id)
        self.rows.append(
            {
                **self.category,
                "item_number": int(order[:-1]),
                "item_title": title,
                "action_type": " ".join(self.fields["actiontype"].split()).rstrip(", ") or None,
                "has_attachment": " ".join(self.fields.get("sr-only", "").split())
                == "This Agenda Item Contains an Attachment.",
                "item_id": item_id,
            }
        )
        self.category_has_items = True

    def finish_category(self) -> None:
        if self.category and not self.category_has_items:
            self.rows.append(
                {
                    **self.category,
                    "item_number": None,
                    "item_title": None,
                    "action_type": None,
                    "has_attachment": None,
                    "item_id": None,
                }
            )


def parse_agenda(page: str) -> list[dict[str, Any]]:
    parser = _Agenda()
    parser.feed(page)
    parser.close()
    if parser.record:
        raise ArchiveStructureError("BoardDocs returned incomplete agenda markup")
    if parser.category is None:
        raise SourceQueryError(
            "The meeting ID may be wrong, or its agenda may still be unpublished. "
            "Use find_sfusd_board_meetings to list valid meeting IDs.",
            argument="meeting_id",
        )
    parser.finish_category()
    return parser.rows


class BoardDocs:
    """Find SFUSD board meetings and read their agenda listings."""

    def __init__(
        self, *, client: httpx.AsyncClient | None = None, pacing: LookupPacing = _PACING
    ) -> None:
        self._http = FixedHostClient(
            source_name=SOURCE_NAME,
            client=client,
            user_agent=USER_AGENT,
            max_response_bytes=MAX_RESPONSE_BYTES,
        )
        self._pacing = pacing

    async def _post(self, url: str, fields: dict[str, str]) -> bytes:
        status, body = await self._http.send(
            "POST",
            url,
            form_body=fields | {"current_committee_id": COMMITTEE_ID},
            headers=_FORM_HEADERS,
            skip_body_statuses=frozenset({429}),
        )
        if status != 200:
            raise SourceQueryError(
                f"BoardDocs could not complete the request (HTTP {status}).",
                code="SOURCE_UNAVAILABLE",
                http_status=status,
            )
        return body

    def find_meetings(
        self,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        text: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> PreparedLookup:
        first = archive_date("start_date", start_date) if start_date is not None else None
        last = archive_date("end_date", end_date) if end_date is not None else None
        if first and last and first > last:
            raise SourceQueryError("Give end_date on or after start_date.", argument="end_date")
        text = archive_text("text", text) if text is not None else None
        words = search_words(text)
        validate_limit(limit, MAX_LIMIT)
        arguments = {"start_date": start_date, "end_date": end_date, "text": text, "limit": limit}
        query = " ".join(
            part
            for part in (
                "SFUSD Board of Education meetings",
                describe_range(start_date, end_date),
                describe_match(text),
            )
            if part
        )

        async def run() -> Lookup:
            meetings = parse_meetings(await self._post(MEETINGS_URL, {}))
            matches = [
                row
                for row in meetings
                if (start_date is None or row["meeting_date"] >= start_date)
                and (end_date is None or row["meeting_date"] <= end_date)
                and matches_words(row["meeting_name"], words)
            ]
            rows = matches[:limit]
            return Lookup(
                result=SourceQueryResult(
                    dataset_id=f"sfusd/{COMMITTEE_ID}",
                    dataset_name="SFUSD Board of Education meetings",
                    domain=BOARDDOCS_HOST,
                    source_url=PUBLIC_URL,
                    query=query,
                    query_url=MEETINGS_URL,
                    rows=rows,
                    returned_row_count=len(rows),
                    completeness=(
                        Completeness.TRUNCATED
                        if len(rows) < len(matches)
                        else Completeness.COMPLETE
                    ),
                    schema_sha256=schema_hash("boarddocs_meeting", _MEETING_FIELDS),
                ),
                row_grain="One meeting listing in the SFUSD Board of Education archive.",
                warnings=[
                    f"{len(matches)} SFUSD Board of Education meeting listings match the filters. "
                    f"This result returns {len(rows)} of those listings."
                ],
                rules=["Link to meeting_url and state the date and name filters."],
            )

        return self._pacing.prepare(BOARDDOCS_HOST, arguments, run)

    def get_agenda(self, *, meeting_id: str) -> PreparedLookup:
        if not isinstance(meeting_id, str) or not _ID.fullmatch(meeting_id):
            raise SourceQueryError(
                "Give meeting_id as 12 uppercase letters or digits.", argument="meeting_id"
            )
        meeting_url = _meeting_url(meeting_id)

        async def run() -> Lookup:
            body = await self._post(AGENDA_URL, {"id": meeting_id})
            try:
                page = body.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                raise ArchiveStructureError(
                    "BoardDocs returned an agenda that is not UTF-8"
                ) from exc
            rows = [
                {"meeting_id": meeting_id, "meeting_url": meeting_url, **row}
                for row in parse_agenda(page)
            ]
            return Lookup(
                result=SourceQueryResult(
                    dataset_id=f"sfusd/agenda/{meeting_id}",
                    dataset_name="SFUSD Board of Education agenda",
                    domain=BOARDDOCS_HOST,
                    source_url=meeting_url,
                    query=f"SFUSD Board of Education agenda for meeting {meeting_id}",
                    query_url=AGENDA_URL,
                    rows=rows,
                    returned_row_count=len(rows),
                    completeness=Completeness.COMPLETE,
                    schema_sha256=schema_hash("boarddocs_agenda", _AGENDA_FIELDS),
                ),
                row_grain="One agenda item, or one category with no listed items.",
                warnings=[
                    f"The agenda lists {sum(row['item_id'] is not None for row in rows)} items.",
                    "This lookup reads only the agenda list. "
                    "It does not read item details or attachments.",
                ],
                rules=[
                    "Link to the meeting and keep agenda categories and items in source order. "
                    "An action type describes the agenda listing, not an outcome or vote."
                ],
            )

        return self._pacing.prepare(BOARDDOCS_HOST, {"meeting_id": meeting_id}, run)

    async def close(self) -> None:
        await self._http.close()
