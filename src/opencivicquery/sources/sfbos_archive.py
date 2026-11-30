"""Search the San Francisco Budget and Legislative Analyst report archive."""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import date
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from opencivicquery.models import Completeness, SourceQueryResult
from opencivicquery.sources.base import Lookup, PreparedLookup, SourceError, SourceQueryError
from opencivicquery.sources.http import FixedHostClient, LookupPacing
from opencivicquery.sources.public_archive import (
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

SFBOS_ARCHIVE_HOST = "sfbos.archive.sf.gov"
REPORTS_URL = f"https://{SFBOS_ARCHIVE_HOST}/budget-legislative-analyst-reports"
SOURCE_NAME = "Budget and Legislative Analyst archive"
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
_PACING = LookupPacing(SOURCE_NAME)
_FIELDS = ("title", "date", "year", "pdf_url")

_MONTHS = {
    month.lower(): index
    for names in (calendar.month_name, calendar.month_abbr)
    for index, month in enumerate(names)
    if month
}
_MONTHS["sept"] = 9
_MONTH = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DATE = rf"(?P<month>{_MONTH})\.?(?:\s+(?P<day>[0-9]{{1,2}})\s*,?)?\s+(?P<year>[0-9]{{4}})"
_PREFIX = re.compile(rf"^{_DATE}(?:\s*[-–—:]\s*|\s+)(?P<title>.+)$", re.IGNORECASE)
_SUFFIX = re.compile(rf"^(?P<title>.+?)(?:\s+issued\s+|\s+[-–—:]\s*|\s+){_DATE}$", re.IGNORECASE)
_FULL_REPORT = re.compile(r"Full Report(?: \(pdf\))?", re.IGNORECASE)
_INTERACTIVE_DASHBOARD = re.compile(
    r"interactive (?:map and )?(?:data )?dashboard|(?:data )?dashboard interactive"
)
_SECTION_YEAR = re.compile(r"(?<![0-9])[1-9][0-9]{3}(?![0-9])")
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}


def _report_date(title: str) -> tuple[str, str | None, tuple[int, int, int] | None]:
    match = _PREFIX.fullmatch(title) or _SUFFIX.fullmatch(title)
    if not match:
        return title, None, None
    year = int(match["year"])
    month = _MONTHS[match["month"].lower()]
    day = int(match["day"]) if match["day"] is not None else None
    try:
        label = date(year, month, day).isoformat() if day is not None else f"{year:04}-{month:02}"
        if year == 0:
            raise ValueError
    except ValueError:
        return title, None, None
    return match["title"].strip(), label, (year, month, day or 0)


def _pdf_url(href: str) -> str | None:
    if not href or re.search(r"[\x00-\x20\x7f\\]", href):
        return None
    try:
        url = urlsplit(urljoin(REPORTS_URL, href))
    except ValueError:
        return None
    if (
        url.scheme not in {"http", "https"}
        or url.netloc.lower() not in {SFBOS_ARCHIVE_HOST, "sfbos.org"}
        or not url.path.startswith("/sites/default/files/")
        or not url.path.lower().endswith(".pdf")
    ):
        return None
    return urlunsplit(url._replace(scheme="https"))


@dataclass
class _ListItem:
    text: list[str] = field(default_factory=list)
    links: list[tuple[str, str]] = field(default_factory=list)
    report_count_at_start: int = 0


@dataclass(frozen=True)
class _Report:
    year: int | None
    title: str
    date: str | None
    sort_date: tuple[int, int, int]
    pdf_url: str

    def row(self) -> dict[str, str | int | None]:
        return {"title": self.title, "date": self.date, "year": self.year, "pdf_url": self.pdf_url}


class _ReportBody(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.body_depth = 0
        self.closed_body = False
        self.year: int | None = None
        self.heading: list[str] | None = None
        self.items: list[_ListItem] = []
        self.anchor: list[str] = []
        self.pdf: str | None = None
        self.reports: list[_Report] = []
        self.skipped = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "div":
            classes = (dict(attrs).get("class") or "").split()
            if self.body_depth or "field-name-body" in classes:
                self.body_depth += 1
                self.closed_body = False
        if not self.body_depth:
            return
        if tag in _HEADINGS and not self.items:
            self.heading = []
        elif tag == "li":
            self.items.append(_ListItem(report_count_at_start=len(self.reports)))
        elif tag == "a" and self.items:
            self.pdf = _pdf_url(dict(attrs).get("href") or "")
            self.anchor = []
        elif tag == "br":
            self.handle_data(" ")

    def handle_data(self, data: str) -> None:
        if not self.body_depth:
            return
        if self.heading is not None:
            self.heading.append(data)
        if self.items:
            self.items[-1].text.append(data)
        if self.pdf is not None:
            self.anchor.append(data)

    def handle_endtag(self, tag: str) -> None:
        if not self.body_depth:
            return
        if tag == "div":
            self.body_depth -= 1
            self.closed_body = self.body_depth == 0
        elif tag in _HEADINGS and self.heading is not None:
            match = _SECTION_YEAR.search("".join(self.heading))
            self.year = int(match[0]) if match else None
            self.heading = None
        elif tag == "a" and self.pdf is not None and self.items:
            self.items[-1].links.append((" ".join("".join(self.anchor).split()), self.pdf))
            self.pdf = None
        elif tag == "li" and self.items:
            self._finish_item()

    def _finish_item(self) -> None:
        item = self.items.pop()
        for title, url in item.links:
            if self.items and _FULL_REPORT.fullmatch(title):
                title = " ".join("".join(self.items[-1].text).split())
            if not title:
                continue
            title, label, sort_date = _report_date(title)
            self.reports.append(
                _Report(self.year, title, label, sort_date or (self.year or 0, 0, 0), url)
            )
        title = normalized_words("".join(item.text))
        if len(self.reports) == item.report_count_at_start and not _INTERACTIVE_DASHBOARD.fullmatch(
            title
        ):
            self.skipped += 1


def parse_reports(page: str) -> tuple[list[_Report], int]:
    parser = _ReportBody()
    parser.feed(page)
    parser.close()
    if not parser.closed_body or not (parser.reports or parser.skipped):
        raise SourceError(f"The {SOURCE_NAME} returned no usable report list")
    reports = sorted(parser.reports, key=lambda report: report.sort_date, reverse=True)
    return reports, parser.skipped


def _check_year(argument: str, year: int | None) -> None:
    if year is not None and (type(year) is not int or not 1 <= year <= 9999):
        raise SourceQueryError(
            f"Give {argument} as a calendar year from 1 to 9999.", argument=argument
        )


class SfBosArchive:
    """Read the report index without opening the PDFs."""

    def __init__(
        self, *, client: httpx.AsyncClient | None = None, pacing: LookupPacing = _PACING
    ) -> None:
        self._http = FixedHostClient(source_name=SOURCE_NAME, client=client)
        self._pacing = pacing

    def search_reports(
        self,
        *,
        text: str | None = None,
        start_year: int | None = None,
        end_year: int | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> PreparedLookup:
        text = archive_text("text", text) if text is not None else None
        words = search_words(text)
        _check_year("start_year", start_year)
        _check_year("end_year", end_year)
        if start_year is not None and end_year is not None and end_year < start_year:
            raise SourceQueryError("end_year must be on or after start_year.", argument="end_year")
        validate_limit(limit, MAX_LIMIT)
        arguments = {"text": text, "start_year": start_year, "end_year": end_year, "limit": limit}
        query = " ".join(
            part
            for part in ("Budget and Legislative Analyst reports", describe_match(text))
            if part
        )
        year_range = describe_range(start_year, end_year)
        if year_range:
            query += f", {year_range}"

        async def run() -> Lookup:
            reports, skipped = parse_reports(
                await read_archive(self._http, REPORTS_URL, "text/html") or ""
            )
            latest = next((report.date for report in reports if report.date), None)
            matching = [
                report
                for report in reports
                if (start_year is None or (report.year is not None and report.year >= start_year))
                and (end_year is None or (report.year is not None and report.year <= end_year))
                and matches_words(report.title, words)
            ]
            rows = [report.row() for report in matching[:limit]]
            cut = len(matching) > limit
            newest = (
                f"The newest date among readable report listings is {latest}."
                if latest
                else ("The archive gives no readable report dates.")
            )
            warnings = [f"{newest} Newer reports may be on SF.gov."]
            warnings.append(
                f"{len(matching)} readable report listings match the filters. "
                f"This result returns {len(rows)} of those listings."
            )
            if skipped:
                warnings.append(
                    f"Skipped {skipped} archive list items that yielded no report listing. "
                    "This result is partial."
                )
            return Lookup(
                result=SourceQueryResult(
                    dataset_id="budget-legislative-analyst-reports",
                    dataset_name="San Francisco Budget and Legislative Analyst reports",
                    domain=SFBOS_ARCHIVE_HOST,
                    source_url=REPORTS_URL,
                    query=query,
                    query_url=REPORTS_URL,
                    rows=rows,
                    returned_row_count=len(rows),
                    completeness=Completeness.TRUNCATED
                    if cut or skipped
                    else Completeness.COMPLETE,
                    schema_sha256=schema_hash("budget_analyst_report", _FIELDS),
                ),
                row_grain="One report listing in the Budget and Legislative Analyst archive.",
                warnings=warnings,
                rules=[
                    "Link each report to its pdf_url. The search covers report titles.",
                    "Use year for the archive section and date for the date in the listing.",
                ],
            )

        return self._pacing.prepare(SFBOS_ARCHIVE_HOST, arguments, run)

    async def close(self) -> None:
        await self._http.close()
