import asyncio
import json
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from opencivicquery.models import Completeness
from opencivicquery.sources.base import SourceError, SourceQueryError
from opencivicquery.sources.boarddocs import (
    AGENDA_URL,
    COMMITTEE_ID,
    MEETINGS_URL,
    PUBLIC_URL,
    BoardDocs,
    parse_agenda,
    parse_meetings,
)
from opencivicquery.sources.http import LookupPacing
from opencivicquery.sources.sfelections import (
    MAX_RESPONSE_BYTES,
    SfElections,
    parse_releases,
    parse_summary,
)

FIXTURES = Path(__file__).parent / "fixtures"
NOVEMBER = date(2024, 11, 5)
MARCH = date(2024, 3, 5)
GENERAL_2026 = date(2026, 11, 3)
NOVEMBER_DETAIL = (FIXTURES / "sfelections/detail_20241105.html").read_text()
NOVEMBER_XML = (FIXTURES / "sfelections/summary_20241105.xml").read_text()
MARCH_DETAIL = (FIXTURES / "sfelections/detail_20240305.html").read_text()
MARCH_XML = (FIXTURES / "sfelections/summary_20240305.xml").read_text()
GENERAL_2026_DETAIL = (FIXTURES / "sfelections/detail_20261103.html").read_text()
GENERAL_2026_XML_URL = "https://sfelections.org/results/20261103/data/20261123/summary.xml"
NOVEMBER_XML_URL = "https://www.sfelections.org/results/20241105/data/20241203/summary.xml"
MARCH_XML_URL = "https://www.sfelections.org/results/20240305/data/20240322/summary.xml"
MAYOR_RCV = "https://www.sfelections.org/results/20241105/data/20241203/mayor/mayor_short.pdf"
MEETING_ID = "DZJPWK669DE3"
MEETINGS = (FIXTURES / "boarddocs/meetings.json").read_bytes()
AGENDA = (FIXTURES / f"boarddocs/agenda_{MEETING_ID}.html").read_text()
REQUEST_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class Clock:
    time = 0.0

    def read(self):
        return self.time

    async def sleep(self, seconds):
        self.time += seconds

    def pacing(self):
        return LookupPacing("Test archive", clock=self.read, sleep=self.sleep)


def test_release_tables_and_summary_fields():
    releases, update, unknown = parse_releases(NOVEMBER_DETAIL, NOVEMBER)
    assert unknown == []
    assert [(r.day.isoformat(), r.is_final, r.sequence) for r in releases] == [
        ("2024-12-03", True, 0),
        ("2024-11-21", False, 0),
        ("2024-11-05", False, 4),
        ("2024-11-05", False, 3),
    ]
    assert update == "Final Update: December 3, 2024 3:05 PM"
    assert {item.format for item in releases[0].files} >= {"PDF", "Excel", "XML", "CSV", "ZIP"}
    assert any(
        item.name == "Ranked-Choice Voting: Mayor Short Report" for item in releases[0].files
    )
    turnout, contests = parse_summary(NOVEMBER_XML, NOVEMBER)
    assert turnout[0]["registered_voters"] == 522265
    assert turnout[0]["ballots_cast"] == 412231
    assert turnout[0]["turnout_percent"] == pytest.approx(78.93138541)
    assert turnout[0]["counting_groups"][0]["ballots_cast"] == 58688
    mayor = contests[0]
    assert mayor["total_votes"] == 389086
    assert (mayor["contest_name"], mayor["precincts_reported"], mayor["precincts_total"]) == (
        "MAYOR",
        514,
        514,
    )
    assert mayor["choices"][0] == {"name": "DANIEL LURIE", "votes": 102547, "percent": 26.35586991}
    assert [(row["name"], row["votes"]) for row in mayor["write_in_breakdown"]] == [
        ("MARC ROTH", 3),
        ("MICHAEL LIN", 1),
    ]
    assert sum(choice["votes"] for choice in mayor["choices"]) == 389086

    turnout, contests = parse_summary(MARCH_XML, MARCH)
    assert turnout[0]["ballots_cast"] == 233465
    assert turnout[1]["elector_group"] == "Democratic"
    assert turnout[1]["counting_groups"][1]["ballots_cast"] == 147994
    assert contests[0]["choices"][0]["percent"] is None
    assert contests[1]["choices"][0]["votes"] == 160677


@pytest.mark.parametrize(
    ("arguments", "argument"),
    [
        ({"election_date": "20241105"}, "election_date"),
        ({"election_date": "2023-02-29"}, "election_date"),
        ({"election_date": "2024-11-05", "release_date": "2024-12-99"}, "release_date"),
        ({"election_date": "2024-11-05", "contest": "?"}, "contest"),
        ({"election_date": "2024-11-05", "release_id": "20241105_123"}, "release_id"),
        ({"election_date": "2024-11-05", "release_id": "20241105_2/."}, "release_id"),
        ({"election_date": "2024-11-05", "release_id": "20241199_2"}, "release_id"),
        (
            {"election_date": "2024-11-05", "release_date": "2024-12-03", "release_id": "20241203"},
            "release_id",
        ),
    ],
)
@pytest.mark.asyncio
async def test_election_validates_query(arguments, argument):
    def handler(_):
        pytest.fail("Unexpected request")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SourceQueryError) as error:
            SfElections(client=client, pacing=Clock().pacing()).get_summary(**arguments)
        assert error.value.argument == argument


@pytest.mark.parametrize("declaration", ["<!DOCTYPE Report>", "<!ENTITY fake 'bad'>"])
def test_summary_refuses_document_and_entity_declarations(declaration):
    with pytest.raises(SourceError, match="forbidden"):
        parse_summary(declaration + NOVEMBER_XML, NOVEMBER)


def test_invalid_archive_structures_raise_source_errors():
    with pytest.raises(SourceError, match="release tables"):
        parse_releases("<html></html>", NOVEMBER)
    with pytest.raises(SourceError, match="expected turnout or contest structure"):
        parse_summary(NOVEMBER_XML, MARCH)
    with pytest.raises(SourceError, match="expected turnout or contest structure"):
        parse_summary(NOVEMBER_XML.replace("vot8=", "changed_field="), NOVEMBER)
    with pytest.raises(SourceError, match="not a JSON list"):
        parse_meetings(b'{"meetings":[]}')
    with pytest.raises(SourceError, match="may be wrong"):
        parse_agenda("<html></html>")
    with pytest.raises(SourceError, match="agenda markup"):
        parse_agenda(AGENDA.rsplit("</li>", 1)[0])


def release_table(label, release_id):
    return f"""
    <table><tr><th class="lv1">{label}</th></tr>
    <tr><th scope="row">Summary</th><td>
      <a href="https://www.sfelections.org/results/20241105/data/{release_id}/summary.xml">XML</a>
    </td></tr></table>
    """


def test_only_unknown_release_labels_give_a_specific_error():
    with pytest.raises(SourceError, match="only unrecognized release labels"):
        parse_releases(release_table("Unrecognized Election Release", "20241204"), NOVEMBER)


@pytest.mark.parametrize("reverse_tables", [False, True])
def test_2026_relative_links_and_duplicate_release(reverse_tables):
    page = GENERAL_2026_DETAIL
    if reverse_tables:
        first, second, rest = page.split("</table>", 2)
        update, first = first.split("<table>", 1)
        page = update + second + "</table><table>" + first + "</table>" + rest
    releases, update, unknown = parse_releases(page, GENERAL_2026)

    assert [release.release_id for release in releases] == ["20261123", "20261103_3", "20261002"]
    latest, _, zero = releases
    assert latest.name == "Preliminary Report 13"
    assert not latest.is_final
    assert zero.is_zero
    assert {report.url for report in latest.files} == {
        GENERAL_2026_XML_URL,
        GENERAL_2026_XML_URL.replace("summary.xml", "summary.pdf"),
        GENERAL_2026_XML_URL.replace("summary.xml", "summary.xlsx"),
        GENERAL_2026_XML_URL.replace("summary.xml", "CVR_Export_20261123134823.zip"),
    }
    assert len(latest.files) == 4
    assert update == "Last Update: November 23, 2026 4:00 PM"
    assert unknown == []


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ("20261123/summary.pdf", "20261123/revised.pdf"),
        ("20261123/summary.pdf", "20261124/summary.pdf"),
        ('20261123/CVR_Export_20261123134823"', '20261123/CVR_Export_20261123134824"'),
    ],
)
def test_repeated_election_label_with_different_files_fails(original, replacement):
    first, rest = GENERAL_2026_DETAIL.split("</table>", 1)
    page = first + "</table>" + rest.replace(original, replacement, 1)
    with pytest.raises(SourceError, match="Preliminary Report 13.*different files"):
        parse_releases(page, GENERAL_2026)


@pytest.mark.asyncio
async def test_2026_default_summary_requests_the_listed_relative_xml():
    detail_url = "https://sfelections.org/results/20261103w/detail.html"
    calls = []

    def handler(request):
        url = str(request.url)
        calls.append(url)
        if url == detail_url:
            return httpx.Response(200, text=GENERAL_2026_DETAIL)
        assert url == GENERAL_2026_XML_URL
        return httpx.Response(200, text=NOVEMBER_XML.replace("2024-11-05", "2026-11-03"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfElections(client=client, pacing=Clock().pacing())
        files = await source.find_results(election_date=GENERAL_2026.isoformat()).run()
        summary = await source.get_summary(election_date=GENERAL_2026.isoformat()).run()

    assert calls == [detail_url, detail_url, GENERAL_2026_XML_URL]
    assert {row["release_id"] for row in files.result.rows} == {"20261123"}
    assert all(
        row["url"].startswith("https://sfelections.org/results/20261103/data/20261123/")
        for row in files.result.rows
    )
    assert summary.result.query_url == GENERAL_2026_XML_URL
    assert "unofficial and continuing" in " ".join(summary.warnings)
    assert "Last Update: November 23, 2026 4:00 PM" in summary.warnings


@pytest.mark.asyncio
async def test_election_night_selects_an_exact_release_id():
    page = release_table("Preliminary Report 4", "20241105_4") + release_table(
        "Preliminary Report 2", "20241105_2"
    )
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if request.url.path.endswith("detail.html"):
            return httpx.Response(200, text=page)
        return httpx.Response(200, text=NOVEMBER_XML)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfElections(client=client, pacing=Clock().pacing())
        default = await source.find_results(election_date="2024-11-05").run()
        args = {"election_date": "2024-11-05", "release_id": "20241105_2"}
        selected = await source.find_results(**args).run()
        summary = await source.get_summary(**args).run()
    assert default.result.rows[0]["release_id"] == "20241105_4"
    assert "20241105_2 (Preliminary Report 2)" in " ".join(default.warnings)
    assert selected.result.rows[0]["release_id"] == "20241105_2"
    assert summary.result.rows[1]["contest_name"] == "MAYOR"
    assert summary.result.query_url == calls[-1]
    assert calls[-1] == "https://www.sfelections.org/results/20241105/data/20241105_2/summary.xml"
    assert len(calls) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("zero_label", ["Preliminary Report 0", "Report 0 - Zero Reports"])
async def test_election_requires_explicit_selection_of_zero_reports(zero_label):
    page = release_table(zero_label, "20241007")

    def handler(_):
        return httpx.Response(200, text=page)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfElections(client=client, pacing=Clock().pacing())
        for tool in (source.find_results, source.get_summary):
            with pytest.raises(SourceQueryError, match="no readable vote count release yet"):
                await tool(election_date="2024-11-05").run()
        zero = await source.find_results(election_date="2024-11-05", release_id="20241007").run()

    warnings = " ".join(zero.warnings)
    assert "pre-election zero report. No votes were counted." in warnings
    assert "unofficial" not in warnings
    assert zero.result.rows[0]["release_id"] == "20241007"


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["Certified Final Report", "Final Results", "Official Results"])
async def test_final_labels_and_unrecognized_release_tables(label):
    known = NOVEMBER_DETAIL.replace("Final Report", label)
    unknown = release_table("Unrecognized Election Release", "20241204")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=known))
    ) as client:
        result = (
            await SfElections(client=client, pacing=Clock().pacing())
            .find_results(election_date="2024-11-05")
            .run()
        )
    assert result.result.rows[0]["release_name"] == label
    assert result.result.rows[0]["is_final"]
    assert result.result.completeness == Completeness.COMPLETE

    def handler(request):
        if request.url.path.endswith("detail.html"):
            return httpx.Response(200, text=unknown + known)
        return httpx.Response(200, text=NOVEMBER_XML)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfElections(client=client, pacing=Clock().pacing())
        for tool in (source.find_results, source.get_summary):
            result = await tool(election_date="2024-11-05").run()
            assert result.result.completeness == Completeness.TRUNCATED
            assert "unrecognized release labels: Unrecognized Election Release" in " ".join(
                result.warnings
            )


@pytest.mark.asyncio
async def test_election_date_with_both_detail_paths_missing_gives_date_guidance():
    paths = []

    def handler(request):
        paths.append(request.url.path)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfElections(client=client, pacing=Clock().pacing())
        with pytest.raises(SourceQueryError, match="no results page for 2024-11-06") as error:
            await source.find_results(election_date="2024-11-06").run()
    assert error.value.code == "QUERY_REJECTED"
    assert error.value.argument == "election_date"
    assert "usually on Tuesdays" in error.value.public_message
    assert "https://sfelections.org/results/" in error.value.public_message
    assert paths == ["/results/20241106w/detail.html", "/results/20241106w/detail.php"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("old_title", "new_title", "contest", "report_path"),
    [
        (
            "Ranked-Choice Voting: Board of Supervisors, D5 Short Report",
            "Board of Supervisors, District 5 Short Report",
            "supervisors",
            "/d5/d5_short.pdf",
        ),
        (
            "Ranked-Choice Voting: Mayor Short Report",
            "Ranked Choice Voting: Mayor",
            "mayor",
            "/mayor/mayor_short.pdf",
        ),
        (
            "Ranked-Choice Voting: Mayor Short Report",
            "RCV: Mayor",
            "mayor",
            "/mayor/mayor_short.pdf",
        ),
        ("Ranked-Choice Voting: Mayor Short Report", "Mayor Summary", "mayor", None),
        (
            "Ranked-Choice Voting: Mayor Short Report",
            "RCV: Auditor",
            "auditor",
            "/mayor/mayor_short.pdf",
        ),
    ],
)
async def test_ranked_choice_fails_safe_and_matches_report_titles(
    old_title, new_title, contest, report_path
):
    def handler(request):
        if request.url.path.endswith("detail.html"):
            return httpx.Response(200, text=NOVEMBER_DETAIL.replace(old_title, new_title))
        xml = (
            NOVEMBER_XML.replace('contestId="MAYOR', 'contestId="AUDITOR')
            if contest == "auditor"
            else NOVEMBER_XML
        )
        return httpx.Response(200, text=xml)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = (
            await SfElections(client=client, pacing=Clock().pacing())
            .get_summary(election_date="2024-11-05", contest=contest)
            .run()
        )
    warnings = " ".join(result.warnings)
    assert "first-choice votes" in warnings
    if report_path:
        assert (
            f"Same-release report: https://www.sfelections.org/results/20241105/data/20241203{report_path}"
            in warnings
        )
    else:
        assert "Check the results page for the RCV report" in warnings


@pytest.mark.asyncio
async def test_contest_statistics_and_vote_for_warning():
    xml = NOVEMBER_XML.replace('contestId="MAYOR', 'voteFor="4" contestId="MAYOR', 1)
    start = xml.index("<Tablix2>", xml.index("<ContestStatistics>"))
    xml = (
        xml[:start]
        + '<Tablix1><Textbox9 undervotes3="29"/><Textbox9 overvotes2="7"/></Tablix1>'
        + xml[start:]
    )

    def handler(request):
        return httpx.Response(
            200, text=NOVEMBER_DETAIL if request.url.path.endswith(".html") else xml
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = (
            await SfElections(client=client, pacing=Clock().pacing())
            .get_summary(election_date="2024-11-05", contest="mayor")
            .run()
        )
    row = result.result.rows[1]
    assert (row["vote_for"], row["total_votes"], row["undervotes"], row["overvotes"]) == (
        4,
        389086,
        29,
        7,
    )
    assert "shares of all votes cast in that contest" in " ".join(result.warnings)


@pytest.mark.asyncio
async def test_election_result_selection_and_unofficial_status():
    requests = []

    def handler(request):
        requests.append(request.url.path)
        return httpx.Response(200, text=NOVEMBER_DETAIL)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfElections(client=client, pacing=Clock().pacing())
        final = await source.find_results(election_date="2024-11-05").run()
        preliminary = await source.find_results(
            election_date="2024-11-05", release_date="2024-11-05"
        ).run()
        with pytest.raises(SourceQueryError, match="Available release IDs"):
            await source.find_results(election_date="2024-11-05", release_date="2024-11-28").run()

    assert requests == ["/results/20241105w/detail.html"] * 3
    assert final.result.rows[0]["is_final"]
    assert final.result.rows[0]["release_id"] == "20241203"
    assert not any("unofficial" in warning for warning in final.warnings)
    assert "20241105_3 (Preliminary Report 3)" in " ".join(final.warnings)
    assert "Final Update:" in " ".join(final.warnings)
    assert "ballot images and additional documentation PDFs" in " ".join(final.warnings)
    assert final.result.completeness == Completeness.COMPLETE
    assert preliminary.result.rows[0]["release_name"] == "Preliminary Report 4"
    assert "unofficial and continuing" in " ".join(preliminary.warnings)
    assert "Several releases share this date" in " ".join(preliminary.warnings)
    assert "Final Update:" not in " ".join(preliminary.warnings)


@pytest.mark.asyncio
async def test_summary_filters_whole_words_and_uses_same_release_ranked_choice_link():
    calls = []
    clock = Clock()

    def handler(request):
        calls.append((str(request.url), clock.time))
        assert request.method == "GET"
        assert request.headers["User-Agent"] == REQUEST_AGENT
        if request.url.path.endswith("detail.html"):
            return httpx.Response(200, text=NOVEMBER_DETAIL)
        assert str(request.url) == NOVEMBER_XML_URL
        return httpx.Response(200, text=NOVEMBER_XML)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfElections(client=client, pacing=clock.pacing())
        council = await source.get_summary(
            election_date="2024-11-05", contest="district supervisors 5"
        ).run()
        mayor = await source.get_summary(election_date="2024-11-05", contest="mAYOR").run()
        no_match = await source.get_summary(election_date="2024-11-05", contest="may").run()

    assert [when for _, when in calls] == [0, 1, 2, 3, 4, 5]
    assert council.result.rows[1]["contest_name"] == "MEMBER, BOARD OF SUPERVISORS, DISTRICT 5"
    assert len(council.result.rows) == 2
    assert "d5/d5_short.pdf" in " ".join(council.warnings)
    assert mayor.result.query_url == NOVEMBER_XML_URL
    assert "first-choice votes" in " ".join(mayor.warnings)
    assert MAYOR_RCV in " ".join(mayor.warnings)
    assert all(row["row_type"] == "registration_and_turnout" for row in no_match.result.rows)
    assert "No contest names match" in " ".join(no_match.warnings)


@pytest.mark.asyncio
async def test_detail_php_fallback_and_summary_respect_request_pacing():
    calls = []
    clock = Clock()

    def handler(request):
        calls.append((str(request.url), clock.time))
        if request.url.path.endswith("detail.html"):
            return httpx.Response(404)
        if request.url.path.endswith("detail.php"):
            return httpx.Response(200, text=MARCH_DETAIL)
        assert str(request.url) == MARCH_XML_URL
        return httpx.Response(200, text=MARCH_XML)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = (
            await SfElections(client=client, pacing=clock.pacing())
            .get_summary(election_date="2024-03-05")
            .run()
        )

    assert calls == [
        ("https://sfelections.org/results/20240305w/detail.html", 0),
        ("https://sfelections.org/results/20240305w/detail.php", 1),
        (MARCH_XML_URL, 2),
    ]
    assert result.result.rows[0]["registered_voters"] == 500856


@pytest.mark.parametrize(
    "replacement",
    [
        NOVEMBER_XML_URL.replace("/20241105/", "/20240305/"),
        NOVEMBER_XML_URL.replace("/20241203/", "/20241203_3/"),
        NOVEMBER_XML_URL.replace("/20241203/", "/20241203_123/"),
        NOVEMBER_XML_URL.replace("www.sfelections.org", "files.example"),
        NOVEMBER_XML_URL + "?new",
        "",
    ],
)
@pytest.mark.asyncio
async def test_summary_reads_only_an_exact_link_from_the_selected_release(replacement):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, text=NOVEMBER_DETAIL.replace(NOVEMBER_XML_URL, replacement))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfElections(client=client, pacing=Clock().pacing())
        with pytest.raises(SourceError, match="release folder|eligible summary.xml"):
            await source.get_summary(election_date="2024-11-05").run()
    assert calls == ["/results/20241105w/detail.html"]


@pytest.mark.asyncio
async def test_summary_marks_whole_omitted_contests(monkeypatch):
    monkeypatch.setattr("opencivicquery.sources.sfelections.ROW_BUDGET", 1900)

    def handler(request):
        if request.url.path.endswith("detail.html"):
            return httpx.Response(200, text=NOVEMBER_DETAIL)
        return httpx.Response(200, text=NOVEMBER_XML)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfElections(client=client, pacing=Clock().pacing())
        result = await source.get_summary(election_date="2024-11-05").run()
    assert result.result.completeness == Completeness.TRUNCATED
    assert result.result.rows[1]["contest_name"] == "MAYOR"
    assert len(result.result.rows[1]["choices"]) == 14
    assert "MEMBER, BOARD OF SUPERVISORS, DISTRICT 5, PROPOSITION 2" in " ".join(result.warnings)


def test_boarddocs_parses_items_and_skips_blank_meetings():
    meetings = parse_meetings(MEETINGS)
    assert len(meetings) == 3
    assert meetings[0]["meeting_id"] == MEETING_ID
    assert meetings[0]["meeting_date"] == "2026-12-01"
    agenda = parse_agenda(AGENDA)
    assert [(r["category_letter"], r["item_number"]) for r in agenda] == [
        ("A", 1),
        ("A", 2),
        ("B", 2),
    ]
    assert agenda[0]["has_attachment"] is False
    assert agenda[0]["action_type"] is None
    assert agenda[1]["has_attachment"] is True
    assert agenda[1]["action_type"] == "Information"
    assert agenda[1]["item_id"] == "DZJPWN669DF2"
    assert agenda[2]["category_title"] == "Closed Session"
    assert agenda[2]["action_type"] == "Action"


def test_boarddocs_removes_invisible_characters_from_agenda_titles():
    page = AGENDA.replace("General Information", "Gen\u200beral\u00a0Information\u2060")
    page = page.replace("Call to Order", "\ufeffCall\u200d to Ord&#x034f;er\u200e\u0000")
    assert parse_agenda(page) == parse_agenda(AGENDA)


@pytest.mark.asyncio
@pytest.mark.parametrize("page", ["", "<p>Agenda unavailable</p>"])
async def test_boarddocs_missing_agenda_points_to_meeting_list(page):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=page))
    ) as client:
        source = BoardDocs(client=client, pacing=Clock().pacing())
        with pytest.raises(SourceQueryError, match="agenda may still be unpublished") as error:
            await source.get_agenda(meeting_id=MEETING_ID).run()
    assert error.value.argument == "meeting_id"
    assert error.value.code == "QUERY_REJECTED"
    assert "find_sfusd_board_meetings" in error.value.public_message


@pytest.mark.asyncio
async def test_boarddocs_validates_inputs_before_requests():
    def handler(_):
        pytest.fail("Unexpected request")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = BoardDocs(client=client, pacing=Clock().pacing())
        for meeting_id in ("../DZJPWK669", MEETING_ID.lower(), MEETING_ID + "\n"):
            with pytest.raises(SourceQueryError, match="12 uppercase"):
                source.get_agenda(meeting_id=meeting_id)
        with pytest.raises(SourceQueryError, match="calendar date"):
            source.find_meetings(start_date="2026-02-29")
        with pytest.raises(SourceQueryError, match="on or after"):
            source.find_meetings(start_date="2026-12-01", end_date="2026-11-01")
        with pytest.raises(SourceQueryError, match="1 to 100"):
            source.find_meetings(limit=101)


@pytest.mark.asyncio
async def test_boarddocs_form_posts_filters_and_meeting_links():
    calls = []
    clock = Clock()

    def handler(request):
        assert request.method == "POST"
        assert request.headers["User-Agent"] == REQUEST_AGENT
        assert request.headers["content-type"] == "application/x-www-form-urlencoded; charset=UTF-8"
        assert request.headers["x-requested-with"] == "XMLHttpRequest"
        assert request.headers["referer"] == PUBLIC_URL
        url = str(request.url)
        values = parse_qs(request.content.decode())
        calls.append((url, values, clock.time))
        return (
            httpx.Response(200, content=MEETINGS)
            if url == MEETINGS_URL
            else httpx.Response(200, text=AGENDA)
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = BoardDocs(client=client, pacing=clock.pacing())
        latest = await source.find_meetings(
            start_date="2026-11-01", text="regular meeting", limit=1
        ).run()
        workshop = await source.find_meetings(
            end_date="2026-11-17", text="workshop monitoring"
        ).run()
        agenda = await source.get_agenda(meeting_id=MEETING_ID).run()

    form = {"current_committee_id": [COMMITTEE_ID]}
    assert calls == [
        (MEETINGS_URL, form, 0),
        (MEETINGS_URL, form, 1),
        (AGENDA_URL, form | {"id": [MEETING_ID]}, 2),
    ]
    assert latest.result.completeness == Completeness.TRUNCATED
    assert "2 SFUSD Board of Education meeting listings match" in latest.warnings[0]
    assert latest.result.rows[0]["meeting_url"] == PUBLIC_URL.replace(
        "Public", f"goto?open&id={MEETING_ID}"
    )
    assert workshop.result.rows[0]["meeting_id"] == "DYVLFU5666B9"
    assert agenda.result.source_url == latest.result.rows[0]["meeting_url"]
    assert "does not read item details or attachments" in " ".join(agenda.warnings)
    assert agenda.result.rows[1]["has_attachment"] is True


@pytest.mark.asyncio
async def test_boarddocs_public_links_use_literal_query_separator():
    meeting_url = f"https://go.boarddocs.com/ca/sfusd/Board.nsf/goto?open&id={MEETING_ID}"
    escaped_url = meeting_url.replace("&", "&amp;")
    meetings = json.loads(MEETINGS)
    for record in meetings:
        if record.get("unique") == MEETING_ID:
            record["url"] = escaped_url
    agenda_page = f'<link rel="canonical" href="{escaped_url}">' + AGENDA

    def handler(request):
        if str(request.url) == MEETINGS_URL:
            return httpx.Response(200, json=meetings)
        assert str(request.url) == AGENDA_URL
        return httpx.Response(200, text=agenda_page)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = BoardDocs(client=client, pacing=Clock().pacing())
        listing = await source.find_meetings(limit=1).run()
        agenda = await source.get_agenda(meeting_id=MEETING_ID).run()

    assert listing.result.rows[0]["meeting_url"] == meeting_url
    assert agenda.result.source_url == meeting_url
    assert {row["meeting_url"] for row in agenda.result.rows} == {meeting_url}


@pytest.mark.parametrize("source_name", ["election", "board"])
@pytest.mark.asyncio
async def test_archive_pause_after_rate_limit(source_name):
    calls = []
    clock = Clock()

    def handler(request):
        calls.append(clock.time)
        return (
            httpx.Response(429 if len(calls) == 1 else 200, text=NOVEMBER_DETAIL)
            if (source_name == "election")
            else httpx.Response(429 if len(calls) == 1 else 200, content=MEETINGS)
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        if source_name == "election":
            source = SfElections(client=client, pacing=clock.pacing())

            def prepare():
                return source.find_results(election_date=NOVEMBER.isoformat())
        else:
            prepare = BoardDocs(client=client, pacing=clock.pacing()).find_meetings
        with pytest.raises(SourceQueryError) as limited:
            await prepare().run()
        assert limited.value.http_status == 429
        clock.time = 59
        with pytest.raises(SourceQueryError, match="paused"):
            prepare()
        clock.time = 60
        await prepare().run()
    assert calls == [0, 60]


@pytest.mark.asyncio
async def test_election_redirect_does_not_trigger_fallback_or_follow_redirect():
    sent = []

    def handler(request):
        sent.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://elsewhere.example/"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        source = SfElections(client=client, pacing=Clock().pacing())
        with pytest.raises(SourceQueryError) as redirect:
            await source.find_results(election_date=NOVEMBER.isoformat()).run()
    assert redirect.value.http_status == 302
    assert sent == ["https://sfelections.org/results/20241105w/detail.html"]


@pytest.mark.asyncio
async def test_summary_refuses_a_body_over_eight_megabytes():
    def handler(request):
        if request.url.path.endswith("detail.html"):
            return httpx.Response(200, text=NOVEMBER_DETAIL)
        return httpx.Response(200, content=b" " * (MAX_RESPONSE_BYTES + 1))

    assert MAX_RESPONSE_BYTES == 8 * 1024 * 1024
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfElections(client=client, pacing=Clock().pacing())
        with pytest.raises(SourceError, match="exceeded the size limit"):
            await source.get_summary(election_date=NOVEMBER.isoformat()).run()


@pytest.mark.asyncio
async def test_election_lookup_holds_queue_through_the_summary_request(monkeypatch):
    pacing = Clock().pacing()
    assert pacing.QUEUE_WAIT_SECONDS == 20
    monkeypatch.setattr(pacing, "QUEUE_WAIT_SECONDS", 0.01)
    xml_started = asyncio.Event()
    finish_xml = asyncio.Event()
    sent = []

    async def handler(request):
        sent.append(request.url.path)
        if str(request.url) == NOVEMBER_XML_URL:
            xml_started.set()
            await finish_xml.wait()
            return httpx.Response(200, text=NOVEMBER_XML)
        return httpx.Response(200, text=NOVEMBER_DETAIL)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfElections(client=client, pacing=pacing)
        summary = asyncio.create_task(source.get_summary(election_date=NOVEMBER.isoformat()).run())
        try:
            await asyncio.wait_for(xml_started.wait(), timeout=1)
            with pytest.raises(SourceQueryError) as queued:
                await source.find_results(election_date=NOVEMBER.isoformat()).run()
            assert queued.value.code == "SOURCE_BUSY"
        finally:
            finish_xml.set()
            await summary
    assert sent == ["/results/20241105w/detail.html", "/results/20241105/data/20241203/summary.xml"]
