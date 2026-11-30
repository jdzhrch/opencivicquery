"""Read the SFGovTV video archive and live caption files."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date, datetime
from html import unescape
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx

from opencivicquery.models import Completeness, SourceQueryResult
from opencivicquery.sources.base import Lookup, PreparedLookup, SourceError, SourceQueryError
from opencivicquery.sources.http import FixedHostClient, LookupPacing
from opencivicquery.sources.public_archive import (
    archive_date,
    archive_text,
    describe_match,
    describe_range,
    matches_words,
    normalized_words,
    read_archive,
    schema_hash,
    search_words,
    validate_limit,
)

SFGOVTV_HOST = "sanfrancisco.granicus.com"
BASE_URL = f"https://{SFGOVTV_HOST}"
SOURCE_NAME = "SFGovTV archive"
DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
CAPTION_BUDGET = 30_000
ID_PATTERN = r"^[1-9][0-9]{0,6}$"
START_TIME_PATTERN = r"^[0-9]{2}:[0-5][0-9]:[0-5][0-9]$"
_ID = re.compile(ID_PATTERN)
_PACIFIC = ZoneInfo("America/Los_Angeles")
_PACING = LookupPacing(SOURCE_NAME)

# The archive navigation listed these views on 2026-11-29.
VIEWS = {
    "10": "Board of Supervisors",
    "207": "Budget and Appropriations Committee",
    "7": "Budget and Finance Committee",
    "11": "Government Audit and Oversight Committee",
    "177": "Land Use and Transportation Committee",
    "178": "Public Safety and Neighborhood Services Committee",
    "13": "Rules Committee",
    "190": "Budget and Finance Federal Select Committee",
    "189": "Budget and Finance Sub-Committee",
    "8": "City Operations and Neighborhood Services Committee",
    "9": "City and School Districts Select Committee",
    "225": "Homelessness and Behavioral Health Select Committee",
    "203": "Joint City, School District and City College Select Committee",
    "12": "Land Use and Economic Development Committee",
    "164": "Neighborhood Services and Safety Committee",
    "44": "Public Safety Committee",
    "211": "Youth, Young Adult, and Families Committee",
    "20": "Planning Commission",
    "174": "Aging and Adult Services",
    "230": "Arts Commission",
    "233": "Arts Commission Committee",
    "6": "Board of Appeals",
    "14": "Building Inspection Commission/Abatement Appeals Board",
    "169": "Community Investment and Infrastructure, Commission",
    "191": "Citizens' General Obligation Bond Oversight Committee",
    "206": "Disability and Aging Services Commission",
    "15": "Disaster Council",
    "99": "Entertainment Commission",
    "165": "Environment, Commission on the",
    "142": "Ethics Commission",
    "247": "Fire Code Technical Advisory Council",
    "180": "Fire Commission",
    "171": "Health Commission, Department of Public Health",
    "168": "Health Service Board",
    "166": "Historic Preservation Commission",
    "227": "Homelessness Oversight Commission",
    "229": "Housing Authority Board of Directors",
    "156": "Human Rights Commission",
    "16": "Local Agency Formation Commission",
    "17": "Mayor's Disability Council",
    "55": "Municipal Transportation Agency (SFMTA)",
    "209": "Our City, Our Home Oversight Committee",
    "21": "Police Commission",
    "92": "Port Commission",
    "22": "Public Utilities Commission",
    "218": "Public Works Commission",
    "91": "Recreation and Park Commission",
    "155": "Redistricting Task Force",
    "226": "Refuse Rate Board",
    "175": "Retirement Board, San Francisco Employees'",
    "219": "Sanitation & Streets Commission",
    "47": "SFUSD Board of Education",
    "246": "SFUSD Board of Education Committees",
    "223": "Sheriff's Department Oversight Board",
    "45": "Small Business Commission",
    "28": "Taxicab Commission",
    "29": "Transbay Joint Powers Authority Board of Directors",
    "24": "Transportation Authority Full Board",
    "23": "Transportation Authority Finance Committee",
    "27": "Transportation Authority Personnel Committee",
    "25": "Transportation Authority Plans & Programs Committee",
    "172": "Transportation Authority Vision Zero Committee",
    "181": "Treasure Island Development Authority",
    "193": "Treasure Island Development Authority Committee",
    "179": "Treasure Island Mobility Management Agency",
    "30": "Various Commissions",
    "18": "Mayor's Press Conference",
    "235": "Mayor Breed Archive",
    "198": "Mayor Farrell Archive",
    "197": "Mayor Lee Archive",
    "106": "Mayor Newsom Archive",
    "3": "Building SF",
    "143": "Commonwealth Club",
    "57": "Main Stage",
    "107": "Meet Your District Supervisor",
    "74": "City Events, Info & Summits",
    "90": "City Events",
    "89": "City Information",
    "88": "City Summits",
    "42": "Election Programming",
    "200": "Election Programming Archive",
    "38": "Press Conference",
}

_VIDEO_FIELDS = (
    "clip_id",
    "meeting_name",
    "meeting_date",
    "duration",
    "video_url",
    "agenda_url",
    "minutes_url",
    "caption_url",
)
_CAPTION_FIELDS = ("start_time", "end_time", "text")
_LINK_FIELDS = {
    "/MediaPlayer.php": "video_url",
    "/AgendaViewer.php": "agenda_url",
    "/MinutesViewer.php": "minutes_url",
}
_LIVE_CAPTIONS_WARNING = (
    "These are unverified live captions. Names and numbers can be misheard, and speakers "
    "are rarely named. Check any quote against the video."
)


def _archive_url(view_id: str) -> str:
    return f"{BASE_URL}/ViewPublisher.php?view_id={_checked_id(view_id, 'view_id')}"


def _caption_url(clip_id: str) -> str:
    return f"{BASE_URL}/videos/{_checked_id(clip_id, 'clip_id')}/captions.vtt"


def _checked_id(value: str, argument: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise SourceQueryError(
            f"Give {argument} as 1 to 7 digits with no leading zero.", argument=argument
        )
    return value


def _view(body: str) -> tuple[str, str]:
    folded = body.casefold()
    names = []
    for view_id, name in VIEWS.items():
        if folded == name.casefold():
            return view_id, name
        if folded in name.casefold():
            names.append((view_id, name))
    if len(names) == 1:
        return names[0]
    options = ", ".join(sorted((name for _, name in names) if names else VIEWS.values()))
    message = "Several archives match." if names else "No archive matches."
    raise SourceQueryError(f"{message} Choose a name from: {options}.", argument="body")


def _video_link(href: str, view_id: str) -> tuple[str, str, str] | None:
    try:
        url = urlsplit(urljoin(BASE_URL, href))
    except ValueError:
        return None
    field = _LINK_FIELDS.get(url.path)
    if field is None or url.scheme not in {"http", "https"} or url.netloc.lower() != SFGOVTV_HOST:
        return None
    query = parse_qs(url.query, keep_blank_values=True)
    if query.get("view_id") != [view_id]:
        return None
    clips = query.get("clip_id", [])
    if len(clips) != 1 or not _ID.fullmatch(clips[0]):
        return None
    link = f"{BASE_URL}{url.path}?{urlencode({'view_id': view_id, 'clip_id': clips[0]})}"
    return field, clips[0], link


class _VideoTable(HTMLParser):
    def __init__(self, view_id: str) -> None:
        super().__init__()
        self.view_id = view_id
        self.closed_table = False
        self.in_table = False
        self.headers: set[str] = set()
        self.in_timestamp = False
        self.row: dict[str, str] | None = None
        self.has_cells = False
        self.cell = ""
        self.links: dict[str, tuple[str, str]] = {}
        self.rows: list[dict[str, str | None]] = []
        self.skipped = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "table" and attributes.get("id") == "archive":
            self.in_table = True
            self.closed_table = False
        elif not self.in_table:
            return
        elif tag == "tr":
            self.row, self.links = {}, {}
            self.has_cells = False
        elif tag == "th":
            self.headers.add(attributes.get("id") or "")
        elif tag == "td" and self.row is not None:
            self.has_cells = True
            self.cell, _, name = (attributes.get("headers") or "").partition(" ")
            if self.cell == "Date":
                readable = " - ".join(
                    re.sub(r"[-\s]+", " ", part).strip() for part in name.split("---")
                ).strip()
                self.row["meeting_name"] = re.sub(
                    r"^BOS (?=Board |Full Board |Joint )", "", readable, flags=re.IGNORECASE
                )
        elif tag == "span" and self.cell == "Date":
            self.in_timestamp = True
        elif tag == "a" and self.row is not None:
            link = _video_link(attributes.get("href") or "", self.view_id)
            if link:
                field, clip_id, url = link
                self.links[field] = (clip_id, url)

    def handle_data(self, data: str) -> None:
        if self.row is None:
            return
        field = "timestamp" if self.in_timestamp else "duration" if self.cell == "Duration" else ""
        if field:
            self.row[field] = self.row.get(field, "") + data

    def handle_endtag(self, tag: str) -> None:
        if not self.in_table:
            return
        if tag == "table":
            self.in_table = False
            self.closed_table = True
        elif tag == "span":
            self.in_timestamp = False
        elif tag == "td":
            self.cell = ""
        elif tag == "tr" and self.row is not None:
            if self.has_cells:
                if "video_url" in self.links:
                    self.rows.append(self._video_row(self.row))
                else:
                    self.skipped += 1
            self.row = None

    def _video_row(self, row: dict[str, str]) -> dict[str, str | None]:
        try:
            stamp = int(row["timestamp"])
            meeting_date = datetime.fromtimestamp(stamp, _PACIFIC).date().isoformat()
            clip_id, video_url = self.links["video_url"]
            name = row["meeting_name"]
            duration = " ".join(row["duration"].split())
            if not name or not duration:
                raise ValueError
        except (KeyError, ValueError, OverflowError, OSError) as exc:
            raise SourceError("The SFGovTV archive returned a malformed meeting row") from exc
        agenda = self.links.get("agenda_url")
        minutes = self.links.get("minutes_url")
        return {
            "clip_id": clip_id,
            "meeting_name": name,
            "meeting_date": meeting_date,
            "duration": duration,
            "video_url": video_url,
            "agenda_url": agenda[1] if agenda and agenda[0] == clip_id else None,
            "minutes_url": minutes[1] if minutes and minutes[0] == clip_id else None,
            "caption_url": _caption_url(clip_id),
        }


def parse_videos(page: str, view_id: str) -> tuple[list[dict[str, str | None]], int]:
    parser = _VideoTable(view_id)
    parser.feed(page)
    parser.close()
    if not parser.closed_table or (
        not parser.rows and not {"Date", "Duration"}.issubset(parser.headers)
    ):
        raise SourceError("The SFGovTV archive returned no usable video table")
    return parser.rows, parser.skipped


_TIMESTAMP = r"(?:(?:[0-9]{2,}):)?[0-5][0-9]:[0-5][0-9]\.[0-9]{3}"
_TIMING = re.compile(rf"({_TIMESTAMP})[ \t]+-->[ \t]+({_TIMESTAMP})(?:[ \t]+.*)?")


@dataclass(frozen=True)
class _Cue:
    start: int
    end: int
    text: str


def _milliseconds(stamp: str) -> int:
    clock, milliseconds = stamp.split(".")
    total = 0
    for part in clock.split(":"):
        total = total * 60 + int(part)
    return total * 1000 + int(milliseconds)


def _timecode(milliseconds: int) -> str:
    hours, remainder = divmod(milliseconds // 1000, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


def parse_captions(page: str) -> list[_Cue]:
    blocks = re.split(r"\n[ \t]*\n", page.replace("\r\n", "\n").replace("\r", "\n"))
    header, _, first_block = blocks[0].partition("\n")
    if not re.fullmatch(r"WEBVTT(?:[ \t]+[^\n]*)?", header):
        raise SourceError("The SFGovTV archive returned a file that is not WebVTT")
    blocks[0] = first_block if "-->" in first_block else ""
    cues = []
    for block in blocks:
        lines = block.strip("\n").split("\n")
        if not lines[0].strip() or re.match(r"NOTE(?:[ \t]|$)", lines[0]):
            continue
        if lines[0] in {"STYLE", "REGION"}:
            continue
        timing_line = 0 if "-->" in lines[0] else 1
        match = _TIMING.fullmatch(lines[timing_line].strip()) if len(lines) > timing_line else None
        if not match:
            raise SourceError("The SFGovTV archive returned an unreadable caption cue")
        text = " ".join(
            unescape(re.sub(r"<[^>]*>", "", " ".join(lines[timing_line + 1 :]))).split()
        )
        try:
            start, end = map(_milliseconds, match.groups())
        except ValueError as exc:
            raise SourceError("The SFGovTV archive returned an unreadable cue time") from exc
        if text:
            cues.append(_Cue(start, end, text))
    return cues


def _minute_ranges(cues: list[_Cue]) -> Iterator[tuple[int, int]]:
    first = 0
    for index, cue in enumerate(cues):
        if cue.start >= cues[first].start + 60_000:
            yield first, index
            first = index
    if cues:
        yield first, len(cues)


def _match_ranges(cues: list[_Cue], phrase: str) -> tuple[int, list[tuple[int, int]]]:
    starts = []
    cue_indices = []
    folded = []
    position = 0
    for index, cue in enumerate(cues):
        value = normalized_words(cue.text)
        if not value:
            continue
        starts.append(position)
        cue_indices.append(index)
        folded.append(value)
        position += len(value) + 1
    stream = " ".join(folded)
    ranges: list[tuple[int, int]] = []
    count = 0
    pattern = re.compile(rf"(?<!\S)(?={re.escape(phrase)}(?!\S))")
    for match in pattern.finditer(stream):
        count += 1
        first = cue_indices[bisect_right(starts, match.start()) - 1]
        last = cue_indices[bisect_right(starts, match.start() + len(phrase) - 1) - 1]
        first, stop = max(0, first - 2), min(len(cues), last + 3)
        if ranges and first <= ranges[-1][1]:
            ranges[-1] = (ranges[-1][0], stop)
        else:
            ranges.append((first, stop))
    return count, ranges


def _passages(
    cues: list[_Cue], ranges: Iterable[tuple[int, int]], phrase: str | None
) -> tuple[list[dict[str, str]], int | None]:
    rows = []
    remaining = CAPTION_BUDGET
    for first, stop in ranges:
        parts = []
        last = first - 1
        for index in range(first, stop):
            cue = cues[index]
            space = int(bool(parts))
            if len(cue.text) + space > remaining:
                if not rows and not parts and phrase is None:
                    # Make progress if one cue alone exceeds the full response budget.
                    parts.append(cue.text[:remaining])
                    last = index
                break
            remaining -= space + len(cue.text)
            parts.append(cue.text)
            last = index
        passage = " ".join(parts)
        cut = last + 1 < stop or (parts and len(parts[-1]) < len(cues[last].text))
        if passage and (
            not cut or phrase is None or f" {phrase} " in f" {normalized_words(passage)} "
        ):
            rows.append(
                {
                    "start_time": _timecode(cues[first].start),
                    "end_time": _timecode(cues[last].end),
                    "text": passage,
                }
            )
        if cut:
            return rows, last + 1
    return rows, None


class SfGovTv:
    """Find archived videos and read their live captions."""

    def __init__(
        self, *, client: httpx.AsyncClient | None = None, pacing: LookupPacing = _PACING
    ) -> None:
        self._http = FixedHostClient(
            source_name=SOURCE_NAME, client=client, max_response_bytes=MAX_RESPONSE_BYTES
        )
        self._pacing = pacing

    def find_videos(
        self,
        *,
        body: str,
        start_date: str | None = None,
        end_date: str | None = None,
        text: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> PreparedLookup:
        body = archive_text("body", body)
        view_id, name = _view(body)
        url = _archive_url(view_id)
        first, last = (
            archive_date("start_date", start_date) if start_date is not None else None,
            archive_date("end_date", end_date) if end_date is not None else None,
        )
        if first and last and last < first:
            raise SourceQueryError("end_date must be on or after start_date.", argument="end_date")
        text = archive_text("text", text) if text is not None else None
        words = search_words(text)
        validate_limit(limit, MAX_LIMIT)
        arguments = {
            "body": body,
            "start_date": start_date,
            "end_date": end_date,
            "text": text,
            "limit": limit,
        }
        query = " ".join(
            part
            for part in (
                f"{name} videos",
                describe_range(start_date, end_date),
                describe_match(text),
            )
            if part
        )

        async def run() -> Lookup:
            videos, skipped = parse_videos(
                await read_archive(self._http, url, "text/html") or "", view_id
            )
            matching = []
            for row in videos:
                day = date.fromisoformat(row["meeting_date"] or "")
                if (first and day < first) or (last and day > last):
                    continue
                if matches_words(row["meeting_name"] or "", words):
                    matching.append(row)
            matching.sort(key=lambda row: row["meeting_date"] or "", reverse=True)
            rows = matching[:limit]
            cut = len(matching) > limit
            warnings = [
                f"{len(matching)} readable video listings match the filters. "
                f"This result returns {len(rows)} of those listings.",
                "The caption links follow the archive’s clip numbers. Availability varies.",
            ]
            if skipped:
                warnings.append(
                    f"Skipped {skipped} archive rows without a usable video link for this view. "
                    "This result is partial."
                )
            return Lookup(
                result=SourceQueryResult(
                    dataset_id=f"view/{view_id}",
                    dataset_name=f"SFGovTV: {name}",
                    domain=SFGOVTV_HOST,
                    source_url=url,
                    query=query,
                    query_url=url,
                    rows=rows,
                    returned_row_count=len(rows),
                    completeness=Completeness.TRUNCATED
                    if cut or skipped
                    else Completeness.COMPLETE,
                    schema_sha256=schema_hash("video", _VIDEO_FIELDS),
                ),
                row_grain="One video listing in the SFGovTV archive.",
                warnings=warnings,
                rules=[
                    "Link each meeting video to its video_url. "
                    "State the filters beside the archive link."
                ],
            )

        return self._pacing.prepare(SFGOVTV_HOST, arguments, run)

    def get_transcript(
        self, *, clip_id: str, text: str | None = None, start_time: str | None = None
    ) -> PreparedLookup:
        url = _caption_url(clip_id)
        text = archive_text("text", text) if text is not None else None
        phrase = normalized_words(text) if text is not None else None
        if phrase == "":
            raise SourceQueryError("Give at least one search word in text.", argument="text")
        start = None
        if start_time is not None:
            if not isinstance(start_time, str) or not re.fullmatch(START_TIME_PATTERN, start_time):
                raise SourceQueryError("Give start_time as HH:MM:SS.", argument="start_time")
            start = _milliseconds(f"{start_time}.000")
        arguments = {"clip_id": clip_id, "text": text, "start_time": start_time}
        query = " ".join(
            part
            for part in (
                f"captions of clip {clip_id}",
                describe_range(start_time, None),
                describe_match(text),
            )
            if part
        )

        async def run() -> Lookup:
            try:
                page = await read_archive(self._http, url, "text/vtt", allow_missing=True)
            except SourceQueryError as exc:
                if exc.http_status != 500:
                    raise
                raise SourceQueryError(
                    f"The clip number {clip_id} may be wrong, or the archive failed (HTTP 500). "
                    "Use find_sfgovtv_videos to list valid clip numbers.",
                    code="SOURCE_UNAVAILABLE",
                    http_status=500,
                ) from exc
            warnings = [_LIVE_CAPTIONS_WARNING]
            rows = []
            completeness = Completeness.COMPLETE
            if page is None:
                completeness = Completeness.UNKNOWN
                warnings.append(
                    f"No caption file exists for clip {clip_id} (HTTP 404). "
                    "The number may be wrong, or the meeting was not captioned."
                )
            else:
                cues = parse_captions(page)
                if start is not None:
                    first = next((i for i, cue in enumerate(cues) if cue.start >= start), len(cues))
                    cues = cues[first:]
                if phrase is None:
                    rows, resume = _passages(cues, _minute_ranges(cues), None)
                    if not cues:
                        scope = f" at or after {start_time}" if start_time else ""
                        warnings.append(f"The caption file contains no caption text{scope}.")
                else:
                    count, ranges = _match_ranges(cues, phrase)
                    rows, resume = _passages(cues, ranges, phrase)
                    scope = f"from {start_time} onward" if start_time else "in the caption file"
                    warnings.append(
                        f"{count} exact phrase occurrences {scope} form {len(ranges)} passages. "
                        f"This result returns {len(rows)} passages."
                    )
                    if count == 0:
                        warnings.append(
                            "The live captions have no exact match for this spelling in the "
                            "requested span. Live captions can misspell words. Try a different "
                            "spelling or a related word."
                        )
                if resume is not None:
                    completeness = Completeness.TRUNCATED
                    notice = "The 30,000-character limit cut the caption passages."
                    if phrase is None and resume < len(cues):
                        stop_time = rows[-1]["end_time"]
                        next_time = _timecode(cues[resume].start)
                        notice += (
                            f" Reading stopped at {stop_time}. "
                            f"Continue with start_time {next_time}."
                        )
                    elif phrase is None:
                        notice += (
                            f" Reading stopped within the final cue at {rows[-1]['start_time']}."
                        )
                    warnings.append(notice)
            return Lookup(
                result=SourceQueryResult(
                    dataset_id=f"captions/{clip_id}",
                    dataset_name=f"SFGovTV live captions for clip {clip_id}",
                    domain=SFGOVTV_HOST,
                    source_url=url,
                    query=query,
                    query_url=url,
                    rows=rows,
                    returned_row_count=len(rows),
                    completeness=completeness,
                    schema_sha256=schema_hash("caption_passage", _CAPTION_FIELDS),
                ),
                row_grain="One live caption passage, which can contain multiple matches.",
                warnings=warnings,
                rules=[
                    "Cite the caption file and the passage start time. "
                    "Use the video link from find_sfgovtv_videos to check every quote."
                ],
            )

        return self._pacing.prepare(SFGOVTV_HOST, arguments, run)

    async def close(self) -> None:
        await self._http.close()
