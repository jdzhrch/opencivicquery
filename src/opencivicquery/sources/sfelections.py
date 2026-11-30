"""Read San Francisco election release listings and XML summaries."""

import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from urllib.parse import urljoin

import httpx

from opencivicquery.models import Completeness, SourceQueryResult
from opencivicquery.sources.base import Lookup, PreparedLookup, SourceQueryError
from opencivicquery.sources.http import FixedHostClient, LookupPacing
from opencivicquery.sources.public_archive import (
    ArchiveStructureError,
    archive_date,
    archive_text,
    describe_match,
    matches_words,
    normalized_words,
    read_archive,
    schema_hash,
    search_words,
)

SFELECTIONS_HOST = "sfelections.org"
PAGE_BASE = f"https://{SFELECTIONS_HOST}/results"
FILE_BASES = (PAGE_BASE, f"https://www.{SFELECTIONS_HOST}/results")
SOURCE_NAME = "San Francisco election results archive"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
ROW_BUDGET = 30_000
_PACING = LookupPacing(SOURCE_NAME)
_FORMATS = {
    "pdf": "PDF",
    "xls": "Excel",
    "xlsx": "Excel",
    "xml": "XML",
    "csv": "CSV",
    "txt": "Text",
    "zip": "ZIP",
}
_RELEASE_ID = r"[0-9]{8}(?:_[0-9]{1,2})?"
_FINAL_LABEL = re.compile(
    r"(?:final|certified|official)(?: (?:final|certified|official))*(?: report| results?)?"
)
_ZERO_LABEL = re.compile(r"preliminary report 0|report 0(?: zero reports?)?|zero reports?")
_RCV_OFFICES = {
    "mayor",
    "sheriff",
    "district attorney",
    "city attorney",
    "treasurer",
    "assessor recorder",
    "public defender",
}
_SUPERVISOR = re.compile(r"(?:member (?:of the )?)?board of supervisors (?:district |d ?)([0-9]+)")
_VOTE_FOR_LABEL = re.compile(r"\bvote for (?:up to )?([0-9]+)\b", re.IGNORECASE)
_FILE_FIELDS = (
    "release_id",
    "release_date",
    "release_name",
    "is_final",
    "report_name",
    "format",
    "url",
)
_SUMMARY_FIELDS = (
    "row_type",
    "elector_group",
    "registered_voters",
    "ballots_cast",
    "turnout_percent",
    "counting_groups",
    "contest_name",
    "precincts_reported",
    "precincts_total",
    "total_votes",
    "undervotes",
    "overvotes",
    "vote_for",
    "choices",
    "write_in_breakdown",
)


@dataclass(frozen=True)
class ReportFile:
    name: str
    format: str
    url: str


@dataclass(frozen=True)
class Release:
    day: date
    name: str
    release_id: str
    files: list[ReportFile]

    @property
    def is_final(self) -> bool:
        return bool(_FINAL_LABEL.fullmatch(normalized_words(self.name)))

    @property
    def is_zero(self) -> bool:
        return bool(_ZERO_LABEL.fullmatch(normalized_words(self.name)))

    @property
    def sequence(self) -> int:
        return int(self.release_id.partition("_")[2] or 0)


class _ReleaseTables(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tables: list[tuple[str, list[tuple[str, str]]]] = []
        self.update = ""
        self.in_paragraph = False
        self.paragraph: list[str] = []
        self.in_table = False
        self.in_cell = False
        self.ignore_header_text = False
        self.capture = ""
        self.label = ""
        self.report = ""
        self.files: list[tuple[str, str]] = []
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "p":
            self.in_paragraph = True
            self.paragraph = []
        if tag == "table":
            self.in_table = True
            self.label, self.report, self.files = "", "", []
        elif self.in_table:
            if tag == "tr":
                self.report = ""
            elif tag == "th":
                if "lv1" in (attributes.get("class") or "").split():
                    self.capture = "label"
                elif attributes.get("scope") == "row":
                    self.capture = "report"
                self.parts = []
                self.ignore_header_text = False
            elif tag == "td":
                self.in_cell = True
            elif self.capture == "report" and tag in {"a", "br"}:
                self.ignore_header_text = True
            elif tag == "a" and self.in_cell and self.report:
                self.files.append((self.report, attributes.get("href") or ""))

    def handle_data(self, data: str) -> None:
        if self.in_paragraph:
            self.paragraph.append(data)
        if self.capture and not self.ignore_header_text:
            self.parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "p" and self.in_paragraph:
            self.in_paragraph = False
            paragraph = " ".join("".join(self.paragraph).split())
            if re.match(r"(?:Final|Last) Update\s*:", paragraph, re.IGNORECASE):
                self.update = paragraph
        if tag == "th" and self.capture:
            label = " ".join("".join(self.parts).split())
            if self.capture == "label":
                self.label = label
            else:
                self.report = label
            self.capture = ""
        elif tag == "td":
            self.in_cell = False
        elif tag == "table":
            self.in_table = False
            if self.label:
                self.tables.append((self.label, self.files))


def parse_releases(
    page: str, election_date: date, *, page_url: str | None = None
) -> tuple[list[Release], str, list[str]]:
    parser = _ReleaseTables()
    parser.feed(page)
    parser.close()
    election = election_date.isoformat().replace("-", "")
    page_url = page_url or f"{PAGE_BASE}/{election}w/detail.html"
    bases = "|".join(map(re.escape, FILE_BASES))
    release_path = rf"(?:{bases})/{election}/data/({_RELEASE_ID})"
    file_pattern = re.compile(
        rf"{release_path}/"
        r"(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+\.([A-Za-z0-9]+)"
    )
    extensionless_cvr = re.compile(rf"{release_path}/CVR_Export_[0-9]+")

    releases: dict[str, Release] = {}
    unrecognized = []
    files_by_label: dict[str, set[tuple[str, str]]] = {}
    for label, links in parser.tables:
        normalized = normalized_words(label)
        if not (
            _FINAL_LABEL.fullmatch(normalized)
            or _ZERO_LABEL.fullmatch(normalized)
            or re.fullmatch(r"preliminary report(?: [0-9]+)?", normalized)
        ):
            unrecognized.append(label)
            continue
        files = []
        folders = set()
        file_keys = set()
        for name, href in links:
            if not href or re.search(r"[\x00-\x20\x7f\\]", href):
                continue
            try:
                url = urljoin(page_url, href)
            except ValueError:
                continue
            # The 2026 page repeats a CVR archive link with and without its .zip extension.
            # Compare the file identity here and keep only the URL the page lists as a ZIP.
            if name == "Cast Vote Record (Raw data) - JSON" and extensionless_cvr.fullmatch(url):
                file_keys.add((name, url + ".zip"))
            else:
                file_keys.add((name, url))
            match = file_pattern.fullmatch(url)
            if match and (file_format := _FORMATS.get(match[2].lower())):
                folders.add(match[1])
                files.append(ReportFile(name, file_format, url))
        previous_files = files_by_label.get(normalized)
        if previous_files is not None and previous_files != file_keys:
            raise ArchiveStructureError(
                f"The election detail page repeats {label!r} with different files"
            )
        if len(folders) != 1:
            raise ArchiveStructureError(
                "The election detail page has a missing or inconsistent release folder"
            )
        release_id = folders.pop()
        if (previous := releases.get(release_id)) is not None:
            if normalized_words(previous.name) != normalized:
                raise ArchiveStructureError("The election detail page repeats a release id")
            previous.files.extend(report for report in files if report not in previous.files)
            continue
        files_by_label[normalized] = file_keys
        try:
            releases[release_id] = Release(
                date.fromisoformat(release_id[:8]), label, release_id, files
            )
        except ValueError as exc:
            raise ArchiveStructureError(
                "The election detail page has an invalid release date"
            ) from exc
    if parser.in_table:
        raise ArchiveStructureError("The election detail page returned no usable release tables")
    if not releases:
        if unrecognized:
            labels = ", ".join(unrecognized)
            raise ArchiveStructureError(
                f"The election detail page has only unrecognized release labels: {labels}."
            )
        raise ArchiveStructureError("The election detail page returned no usable release tables")
    return (
        sorted(
            releases.values(),
            key=lambda release: (release.day, release.is_final, release.sequence),
            reverse=True,
        ),
        parser.update,
        unrecognized,
    )


def _node(element: ET.Element, path: str) -> ET.Element:
    child = element.find(path)
    if child is None:
        raise ValueError("Missing report element")
    return child


def _name(value: str) -> str:
    name = " ".join(value.split())
    if not name:
        raise ValueError("Missing report label")
    return name


def _count(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,16}", value):
        raise ValueError("Invalid report count")
    return int(value)


def _percent(value: str) -> float | None:
    if value == "N/A":
        return None
    fraction = float(value)
    if not 0 <= fraction <= 1:
        raise ValueError("Invalid report fraction")
    return round(fraction * 100, 8)


def _turnout(root: ET.Element) -> list[dict]:
    rows = []
    groups = root.findall(
        "./{*}RegistrationAndTurnout/{*}Report/{*}Tablix10/"
        "{*}electorGroupId2_Collection/{*}electorGroupId2"
    )
    for group in groups:
        values = group.attrib
        rows.append(
            {
                "row_type": "registration_and_turnout",
                "elector_group": _name(values["electorGroupId2"]),
                "registered_voters": _count(values["Textbox32"]),
                "ballots_cast": _count(values["ballots3"]),
                "turnout_percent": _percent(values["Textbox6"]),
                "counting_groups": [
                    {
                        "counting_group": _name(detail.attrib["countingGroup1"]),
                        "ballots_cast": _count(detail.attrib["Textbox171"]),
                        "turnout_percent": _percent(detail.attrib["Textbox173"]),
                    }
                    for detail in group.findall("./{*}Details1_Collection/{*}Details1")
                ],
            }
        )
    if sum(row["elector_group"] == "Total" for row in rows) != 1:
        raise ValueError("Missing or repeated turnout total")
    rows.sort(key=lambda row: row["elector_group"] != "Total")
    return rows


def _contest_row(contest: ET.Element) -> dict:
    statistics = _node(contest, "./{*}ContestStatistics/{*}Report")
    precincts = _node(statistics, "./{*}Tablix2/{*}Details_Collection/{*}Details").attrib[
        "Textbox2"
    ]
    match = re.fullmatch(r"Precincts Reported:\s*([0-9]+) of ([0-9]+)(?:\s+.*)?", precincts)
    if not match or _count(match[1]) > _count(match[2]):
        raise ValueError("Invalid precinct counts")
    candidates = _node(contest, "./{*}CandidateResults/{*}Report")
    choices = []
    for group in candidates.findall("./{*}Tablix1/{*}chGroup_Collection/{*}chGroup"):
        choice = _node(group, "./{*}candidateNameTextBox4")
        totals = _node(choice, "./{*}Textbox13").attrib
        choices.append(
            {
                "name": _name(choice.attrib["candidateNameTextBox4"]),
                "votes": _count(totals["vot8"]),
                "percent": _percent(totals["Textbox17"]),
            }
        )
    if not choices:
        raise ValueError("Missing candidate results")
    write_ins = []
    for write_in in candidates.findall("./{*}Tablix2/{*}writeinGroup2_Collection/{*}writeinGroup2"):
        totals = _node(write_in, "./{*}Textbox3/{*}Textbox1").attrib
        write_ins.append(
            {
                "name": _name(write_in.attrib["name"]),
                "votes": _count(totals["votes2"]),
                "percent": _percent(totals["Textbox11"]),
            }
        )
    total = candidates.find("./{*}Tablix1/{*}Textbox5/{*}Textbox13")
    row = {
        "row_type": "contest",
        "contest_name": _name(contest.attrib["contestId"]),
        "precincts_reported": _count(match[1]),
        "precincts_total": _count(match[2]),
        "total_votes": _count(total.attrib["votes3"])
        if total is not None and "votes3" in total.attrib
        else sum(choice["votes"] for choice in choices),
        "choices": choices,
    }
    for stat in statistics.findall("./{*}Tablix1//{*}Textbox9"):
        for attribute, field in (("undervotes3", "undervotes"), ("overvotes2", "overvotes")):
            if attribute in stat.attrib:
                row[field] = _count(stat.attrib[attribute])
    vote_for = contest.get("voteFor")
    if vote_for is None:
        seat_label = _VOTE_FOR_LABEL.search(row["contest_name"])
        vote_for = seat_label[1] if seat_label else None
    if vote_for is not None:
        row["vote_for"] = _count(vote_for)
    if write_ins:
        row["write_in_breakdown"] = write_ins
    return row


def parse_summary(body: str, election_date: date) -> tuple[list[dict], list[dict]]:
    if "<!DOCTYPE" in body.upper() or "<!ENTITY" in body.upper():
        raise ArchiveStructureError(
            "Election summary XML contains a forbidden document or entity declaration"
        )
    try:
        root = ET.fromstring(body)
    except (ET.ParseError, ValueError) as exc:
        raise ArchiveStructureError("The election summary returned unreadable XML") from exc
    try:
        if (
            root.get("Name") != "ElectionSummaryReportRPT"
            or _node(root, "./{*}Title/{*}Report").attrib["Textbox9"].split("T", 1)[0]
            != election_date.isoformat()
        ):
            raise ValueError("Wrong report or election")
        turnout = _turnout(root)
        contests = [
            _contest_row(contest)
            for contest in root.findall(
                "./{*}tabBatchIdList/{*}TabBatchGroup_Collection/{*}TabBatchGroup/"
                "{*}ElectionSummarySubReport/{*}Report/{*}contestList/"
                "{*}ContestIdGroup_Collection/{*}ContestIdGroup"
            )
        ]
        if not contests:
            raise ValueError("Missing contests")
    except (KeyError, ValueError) as exc:
        raise ArchiveStructureError(
            "Election summary XML lacks the expected turnout or contest structure"
        ) from exc
    return turnout, contests


def _office_key(name: str) -> str:
    name = normalized_words(_VOTE_FOR_LABEL.sub("", name))
    supervisor = _SUPERVISOR.fullmatch(name)
    return f"board of supervisors district {supervisor[1]}" if supervisor else name


def _is_rcv_office(name: str) -> bool:
    return name in _RCV_OFFICES or bool(_SUPERVISOR.fullmatch(name))


def _rcv_reports(release: Release) -> dict[str, str]:
    reports: dict[str, tuple[tuple[bool, bool], str]] = {}
    for report in release.files:
        prefix = re.match(r"(?:Ranked[- ]Choice Voting|RCV)\s*:\s*", report.name, re.IGNORECASE)
        title = report.name[prefix.end() :] if prefix else report.name
        suffix = re.search(r" (Short|Detailed) Report$", title, re.IGNORECASE)
        if not (prefix or suffix):
            continue
        name = _office_key(title[: suffix.start()] if suffix else title)
        if not prefix and not _is_rcv_office(name):
            continue
        priority = (
            bool(suffix and suffix[1].casefold() == "short"),
            report.format == "PDF",
        )
        if name not in reports or priority > reports[name][0]:
            reports[name] = (priority, report.url)
    return {name: report[1] for name, report in reports.items()}


def _limit_summary(turnout: list[dict], contests: list[dict]) -> tuple[list[dict], list[dict]]:
    rows = list(turnout)
    length = len(json.dumps(rows))
    if length > ROW_BUDGET:
        raise ArchiveStructureError(
            "Election registration and turnout alone exceed the summary row limit"
        )
    for index, row in enumerate(contests):
        length += 2 + len(json.dumps(row))
        if length > ROW_BUDGET:
            return rows, contests[index:]
        rows.append(row)
    return rows, []


class SfElections:
    """Find release files and read election summary results."""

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

    async def _releases(self, election: date) -> tuple[str, list[Release], str, list[str]]:
        folder = election.isoformat().replace("-", "") + "w"
        url = f"{PAGE_BASE}/{folder}/detail.html"
        page = await read_archive(self._http, url, "text/html", allow_missing=True)
        if page is None:
            await self._pacing.wait_between_requests()
            url = f"{PAGE_BASE}/{folder}/detail.php"
            page = await read_archive(self._http, url, "text/html", allow_missing=True)
        if page is None:
            raise SourceQueryError(
                f"The results site has no results page for {election}. "
                "Check the election date. San Francisco elections are usually on Tuesdays. "
                f"The results home at {PAGE_BASE}/ links to the newest election.",
                argument="election_date",
            )
        releases, update, unrecognized = parse_releases(page, election, page_url=url)
        return url, releases, update, unrecognized

    def find_results(
        self,
        *,
        election_date: str,
        release_date: str | None = None,
        release_id: str | None = None,
    ) -> PreparedLookup:
        return self._prepare(election_date, release_date, release_id)

    def get_summary(
        self,
        *,
        election_date: str,
        contest: str | None = None,
        release_date: str | None = None,
        release_id: str | None = None,
    ) -> PreparedLookup:
        return self._prepare(election_date, release_date, release_id, summary=True, contest=contest)

    def _prepare(
        self,
        election_date: str,
        release_date: str | None,
        release_id: str | None,
        *,
        summary: bool = False,
        contest: str | None = None,
    ) -> PreparedLookup:
        election = archive_date("election_date", election_date)
        wanted = archive_date("release_date", release_date) if release_date is not None else None
        if release_id is not None:
            if not isinstance(release_id, str) or not re.fullmatch(_RELEASE_ID, release_id):
                raise SourceQueryError(
                    "Give release_id as YYYYMMDD or YYYYMMDD_N with one or two sequence digits.",
                    argument="release_id",
                )
            try:
                date.fromisoformat(release_id[:8])
            except ValueError as exc:
                raise SourceQueryError(
                    "The date part of release_id must be a valid calendar date.",
                    argument="release_id",
                ) from exc
            if wanted is not None:
                raise SourceQueryError(
                    "Give either release_id or release_date.", argument="release_id"
                )
        contest = archive_text("contest", contest) if contest is not None else None
        words = search_words(contest, argument="contest")
        arguments = {"election_date": election_date, "release_date": release_date}
        if release_id is not None:
            arguments["release_id"] = release_id
        if summary:
            arguments["contest"] = contest

        async def run() -> Lookup:
            detail_url, releases, update, unrecognized = await self._releases(election)
            available = ", ".join(f"{item.release_id} ({item.name})" for item in releases)
            if release_id is not None:
                candidates = (item for item in releases if item.release_id == release_id)
            elif wanted is not None:
                candidates = (item for item in releases if item.day == wanted)
            else:
                candidates = (item for item in releases if not item.is_zero)
            release = next(candidates, None)
            if release is None:
                if release_id is None and wanted is None:
                    raise SourceQueryError(
                        "This election has no readable vote count release yet. "
                        f"Choose a release_id to view a pre-election zero report: {available}."
                    )
                raise SourceQueryError(
                    f"That election has no release for {release_id or release_date}. "
                    f"Available release IDs: {available}.",
                    argument="release_id" if release_id is not None else "release_date",
                )
            warnings = [
                f"Selected {release.name} from {release.day} (release ID {release.release_id})."
            ]
            if release.is_zero:
                warnings.insert(0, "This is a pre-election zero report. No votes were counted.")
            elif not release.is_final:
                warnings.insert(0, "At this release, the count was unofficial and continuing.")
            if update and release == releases[0] and not unrecognized:
                warnings.append(update)
            warnings.append(f"Available release IDs, newest first: {available}.")
            if wanted is not None and sum(item.day == release.day for item in releases) > 1:
                warnings.append(
                    "Several releases share this date. This result uses the latest of them. "
                    "Use release_id to choose one."
                )
            if unrecognized:
                labels = ", ".join(unrecognized)
                warnings.append(
                    f"The results page has unrecognized release labels: {labels}. "
                    "This result is partial."
                )
            query = (
                f"San Francisco election {election_date}, {release.name} "
                f"from {release.day} (release ID {release.release_id})"
            )
            query_url = detail_url
            completeness = Completeness.COMPLETE
            if summary:
                query += " summary"
                if contest is not None:
                    query += f" for contests {describe_match(contest)}"
                rows, extra_warnings, completeness, query_url = await self._summary_rows(
                    election, release, releases, words
                )
                warnings.extend(extra_warnings)
                grain = "One elector group’s turnout or one contest’s candidate and choice totals."
                rules = [
                    "Cite the selected summary and release date. "
                    "Use the ranked-choice rounds to report the winner of a ranked-choice contest.",
                    "Named write-ins break down the aggregate write-in choice. "
                    "Count those votes once.",
                ]
                fields = _SUMMARY_FIELDS
            else:
                query += " report files"
                rows = [
                    {
                        "release_id": release.release_id,
                        "release_date": release.day.isoformat(),
                        "release_name": release.name,
                        "is_final": release.is_final,
                        "report_name": report.name,
                        "format": report.format,
                        "url": report.url,
                    }
                    for report in release.files
                ]
                warnings.append(
                    "This list covers files in the selected release folder. "
                    "Check the results page for ballot images and additional documentation PDFs."
                )
                grain = "One report file link in the selected election release."
                rules = ["Link to the report file and state its release date and final status."]
                fields = _FILE_FIELDS

            kind = "summary" if summary else "reports"
            return Lookup(
                result=SourceQueryResult(
                    dataset_id=f"election/{election}/{release.release_id}/{kind}",
                    dataset_name=f"San Francisco election {election_date} {kind}",
                    domain=SFELECTIONS_HOST,
                    source_url=query_url,
                    query=query,
                    query_url=query_url,
                    source_updated_at=release.day.isoformat(),
                    rows=rows,
                    returned_row_count=len(rows),
                    completeness=Completeness.TRUNCATED if unrecognized else completeness,
                    schema_sha256=schema_hash(f"sf_election_{kind}", fields),
                ),
                row_grain=grain,
                warnings=warnings,
                rules=rules,
            )

        return self._pacing.prepare(SFELECTIONS_HOST, arguments, run)

    async def _summary_rows(
        self, election: date, release: Release, releases: list[Release], words: set[str]
    ) -> tuple[list[dict], list[str], Completeness, str]:
        election_folder = election.isoformat().replace("-", "")
        eligible_urls = {
            f"{base}/{election_folder}/data/{release.release_id}/summary.xml" for base in FILE_BASES
        }
        url = next((report.url for report in release.files if report.url in eligible_urls), None)
        if url is None:
            raise SourceQueryError(
                "The selected release does not list an eligible summary.xml file. "
                "Use find_sf_election_results to see its report files.",
                code="SOURCE_UNAVAILABLE",
            )
        await self._pacing.wait_between_requests()
        body = await read_archive(self._http, url, "application/xml")
        turnout, contests = parse_summary(body or "", election)
        matches = [row for row in contests if matches_words(row["contest_name"], words)]
        rows, omitted = _limit_summary(turnout, matches)
        warnings = []
        if words and not matches:
            warnings.append("No contest names match every search word. The result shows turnout.")
        if omitted:
            names = ", ".join(row["contest_name"] for row in omitted)
            warnings.append(f"The 30,000-character row limit cut these contests: {names}.")
        if matches:
            warnings.append(
                "In a vote-for-N contest, the percentages show shares of all votes cast "
                "in that contest."
            )
        rcv = _rcv_reports(release)
        known_rcv = {name for item in releases for name in _rcv_reports(item)}
        for row in rows[len(turnout) :]:
            name = _office_key(row["contest_name"])
            if name not in known_rcv and not _is_rcv_office(name):
                continue
            report = rcv.get(name)
            link = (
                f" Same-release report: {report}"
                if report
                else f" Check the results page for the RCV report: {PAGE_BASE}/{election_folder}w/."
            )
            warnings.append(
                f"{row['contest_name']}: these are first-choice votes. "
                f"Use the ranked-choice rounds to establish the winner.{link}"
            )
        return rows, warnings, Completeness.TRUNCATED if omitted else Completeness.COMPLETE, url

    async def close(self) -> None:
        await self._http.close()
