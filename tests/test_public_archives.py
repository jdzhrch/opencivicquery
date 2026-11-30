from __future__ import annotations

import asyncio
import re
from html import unescape
from pathlib import Path

import httpx
import pytest

from opencivicquery.models import Completeness
from opencivicquery.sources.base import SourceError, SourceQueryError
from opencivicquery.sources.http import LookupPacing
from opencivicquery.sources.sfbos_archive import REPORTS_URL, SfBosArchive, parse_reports
from opencivicquery.sources.sfgovtv import (
    BASE_URL,
    CAPTION_BUDGET,
    MAX_RESPONSE_BYTES,
    VIEWS,
    SfGovTv,
    parse_captions,
    parse_videos,
)

FIXTURES = Path(__file__).parent / "fixtures"
VIDEOS = (FIXTURES / "sfgovtv/viewpublisher_10.html").read_text()
CAPTIONS = (FIXTURES / "sfgovtv/captions_53605.vtt").read_text()
REPORTS = (FIXTURES / "sfbos_archive/reports.html").read_text()
ARCHIVE_URL = f"{BASE_URL}/ViewPublisher.php?view_id=10"
CAPTION_URL = f"{BASE_URL}/videos/53605/captions.vtt"


class Clock:
    now = 0.0

    def read(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


def fake_pacing() -> LookupPacing:
    clock = Clock()
    return LookupPacing("Test archive", clock=clock.read, sleep=clock.sleep)


def test_views_match_saved_navigation() -> None:
    nav = VIDEOS.split('<ul id="nav2">', 1)[1].split("</div>", 1)[0]
    views = {id_: unescape(name) for id_, name in re.findall(r'view_id=([0-9]+)">([^<]+)', nav)}
    assert views == VIEWS
    assert len(views) == 82
    assert views["20"] == "Planning Commission"


def test_video_parser_uses_pacific_date_and_visible_link_types() -> None:
    rows, skipped = parse_videos(VIDEOS.replace("11/17/26", "11/18/26"), "10")
    assert skipped == 0
    assert rows[0] == {
        "clip_id": "53605",
        "meeting_name": "Board of Supervisors - Regular Meeting",
        "meeting_date": "2026-11-17",
        "duration": "02h 54m",
        "video_url": f"{BASE_URL}/MediaPlayer.php?view_id=10&clip_id=53605",
        "agenda_url": f"{BASE_URL}/AgendaViewer.php?view_id=10&clip_id=53605",
        "minutes_url": None,
        "caption_url": CAPTION_URL,
    }
    assert rows[-1]["clip_id"] == "6046"
    assert rows[-1]["minutes_url"] is None
    visible = re.sub(r"<!-- (.*?MinutesViewer\.php.*?)-->", r"\1", VIDEOS)
    assert parse_videos(visible, "10")[0][-1]["minutes_url"] == (
        f"{BASE_URL}/MinutesViewer.php?view_id=10&clip_id=6046"
    )
    mismatched = visible.replace(
        "MinutesViewer.php?view_id=10&clip_id=6046", "MinutesViewer.php?view_id=10&clip_id=6047"
    )
    assert parse_videos(mismatched, "10")[0][-1]["minutes_url"] is None
    malformed = VIDEOS.replace(
        "MediaPlayer.php?view_id=10&clip_id=53605", "MediaPlayer.php?view_id=10&clip_id=053605"
    )
    parsed, skipped = parse_videos(malformed, "10")
    assert skipped == 1
    assert parsed == rows[1:]
    with pytest.raises(SourceError, match="no usable video table"):
        parse_videos('<table id="archive"><tr><td>Unexpected format</td></tr></table>', "10")


@pytest.mark.asyncio
async def test_video_filters_order_and_cap() -> None:
    requests = []
    pattern = r'<tr class="(?:even|odd)".*?</tr>'
    reversed_rows = iter(reversed(re.findall(pattern, VIDEOS, re.S)))
    page = re.sub(pattern, lambda _: next(reversed_rows), VIDEOS, flags=re.S)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, str(request.url)))
        return httpx.Response(200, text=page)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfGovTv(client=client, pacing=fake_pacing())
        found = await source.find_videos(
            body="board of SUPERVISORS",
            text="meeting regular",
            start_date="2026-11-03",
            end_date="2026-11-17",
            limit=2,
        ).run()
        assert [row["clip_id"] for row in found.result.rows] == ["53605", "53540"]
        assert found.result.completeness is Completeness.TRUNCATED
        assert "3 readable video listings match" in " ".join(found.warnings)
        bounds = await source.find_videos(
            body="board of supervisors",
            start_date="2026-11-03",
            end_date="2026-11-03",
        ).run()
        assert [row["meeting_date"] for row in bounds.result.rows] == ["2026-11-03"]
        assert bounds.result.completeness is Completeness.COMPLETE
        special = await source.find_videos(body="board of supervisors", text="special").run()
        assert [row["clip_id"] for row in special.result.rows] == ["51109"]
        empty = await source.find_videos(body="board of supervisors", text="regular special").run()
        assert empty.result.rows == []
        assert empty.result.completeness is Completeness.COMPLETE
    assert requests == [("GET", ARCHIVE_URL)] * 4


@pytest.mark.asyncio
async def test_video_rejects_bad_archive_filters_and_ids_without_requests(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Unexpected request: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfGovTv(client=client, pacing=fake_pacing())
        with pytest.raises(SourceQueryError, match="Arts Commission, Arts Commission Committee"):
            source.find_videos(body="Arts Com")
        with pytest.raises(SourceQueryError, match="No archive matches") as error:
            source.find_videos(body="Unknown")
        assert "Police Commission" in error.value.public_message
        assert error.value.code == "QUERY_REJECTED"
        with pytest.raises(SourceQueryError, match="calendar date"):
            source.find_videos(body="Board of Supervisors", end_date="2026-02-30")
        with pytest.raises(SourceQueryError, match="on or after"):
            source.find_videos(
                body="Board of Supervisors", start_date="2026-12-01", end_date="2026-01-01"
            )
        with pytest.raises(SourceQueryError, match="1 to 100"):
            source.find_videos(body="Board of Supervisors", limit=101)
        for id_ in ("0", "053605", "12345678", "53605\n", "53605/..", "1?x=y", "１", " 53605"):
            with pytest.raises(SourceQueryError, match="clip_id"):
                source.get_transcript(clip_id=id_)
            monkeypatch.setitem(VIEWS, id_, "Test View")
            with pytest.raises(SourceQueryError, match="view_id"):
                source.find_videos(body="Test View")
            monkeypatch.delitem(VIEWS, id_)


@pytest.mark.asyncio
async def test_caption_phrase_crosses_cues_and_uses_two_cues_of_context() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, str(request.url)) == ("GET", CAPTION_URL)
        return httpx.Response(200, text=CAPTIONS)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfGovTv(client=client, pacing=fake_pacing())
        found = await source.get_transcript(clip_id="53605", text="call  the\nROLL?").run()
        full = await source.get_transcript(clip_id="53605").run()

    assert any("unverified live captions" in warning for warning in found.warnings)
    assert found.result.completeness is Completeness.COMPLETE
    assert found.result.rows[0]["start_time"] == "00:00:17"
    # This second phrase crosses a cue boundary and appears once in the fixture.
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfGovTv(client=client, pacing=fake_pacing())
        crossing = await source.get_transcript(
            clip_id="53605", text="not present supervisor chen chen present"
        ).run()
    assert crossing.result.rows[0]["start_time"] == "00:00:21"
    assert crossing.result.rows[0]["text"].startswith("FRANCISCO BOARD OF SUPERVISORS")
    assert crossing.result.rows[0]["text"].endswith("SUPERVISOR MENDELSOHN PRESENT")
    assert len(crossing.result.rows) == 1
    assert len(full.result.rows) > 1
    assert full.result.rows[0]["start_time"] == "00:00:15"
    assert "GOOD AFTERNOON" in full.result.rows[0]["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("phrase", [None, "CAPTION WORD"])
async def test_caption_character_budget(phrase: str | None) -> None:
    text = "CAPTION WORD " * 70
    page = "WEBVTT\n\n" + "\n\n".join(
        f"00:{minute:02d}:00.000 --> 00:{minute:02d}:01.000\n{text}" for minute in range(45)
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=page))
    ) as client:
        source = SfGovTv(client=client, pacing=fake_pacing())
        found = await source.get_transcript(clip_id="53605", text=phrase).run()

    assert found.result.completeness is Completeness.TRUNCATED
    assert 0 < sum(len(row["text"]) for row in found.result.rows) <= CAPTION_BUDGET
    assert "30,000-character limit" in " ".join(found.warnings)
    if phrase:
        assert all(phrase in row["text"] for row in found.result.rows)


@pytest.mark.asyncio
async def test_captions_404_is_an_empty_answer_but_video_archive_404_is_an_error() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(404))
    ) as client:
        source = SfGovTv(client=client, pacing=fake_pacing())
        found = await source.get_transcript(clip_id="53605").run()
        with pytest.raises(SourceQueryError) as error:
            await source.find_videos(body="Board of Supervisors").run()

    assert found.result.rows == []
    assert found.result.completeness is Completeness.UNKNOWN
    assert (
        "No caption file exists for clip 53605 (HTTP 404). The number may be wrong, "
        "or the meeting was not captioned."
    ) in found.warnings
    assert error.value.http_status == 404


def test_reports_parse_full_prefix_full_suffix_month_and_undated_entries() -> None:
    reports, skipped = parse_reports(REPORTS)
    assert skipped == 0
    assert len(reports) == 12
    rows = {report.title: report.row() for report in reports}
    assert reports[0].date == "2026-04-13"
    assert rows["Economic Costs and Fiscal Impacts of Traffic Collisions in San Francisco"][
        "date"
    ] == ("2025-04-23")
    assert rows["Performance Audit of San Francisco's Early Care and Education Programs"][
        "date"
    ] == ("2010-11-17")
    assert rows["General Funds Revenues Report"]["date"] == "2010-06"
    assert rows["Aging In Place Report Updated"]["date"] == "2011-02"
    assert (
        rows["Housing Assistance and Other Services for Seniors in San Francisco"]["date"] is None
    )
    assert rows["Review of Construction Noticing"]["date"] == "2015-11-09"
    assert "November 2024" in next(r.title for r in reports if "Proposition E" in r.title)
    assert all(r.pdf_url.startswith("https://sfbos.archive.sf.gov/") for r in reports)
    assert all("roster" not in r.pdf_url and "speaker_card" not in r.pdf_url for r in reports)
    assert [r.date for r in reports if r.year == 2010] == [
        "2010-11-17",
        "2010-06",
        "2010-05-11",
        None,
    ]


def test_reports_keep_published_pdf_host_when_it_differs() -> None:
    page = REPORTS.replace(
        'href="/sites/default/files/BLA.SFPD',
        'href="http://sfbos.org/sites/default/files/BLA.SFPD',
    )
    report = parse_reports(page)[0][0]
    assert report.pdf_url.startswith("https://sfbos.org/sites/default/files/")


@pytest.mark.asyncio
async def test_report_filters_and_limits() -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, str(request.url)))
        return httpx.Response(200, text=REPORTS)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfBosArchive(client=client, pacing=fake_pacing())
        found = await source.search_reports(
            text="San Francisco", start_year=2025, end_year=2026, limit=1
        ).run()
        assert found.result.rows[0]["date"] == "2026-04-13"
        assert found.result.completeness is Completeness.TRUNCATED
        assert "5 readable report listings match" in " ".join(found.warnings)
        dated = await source.search_reports(text="revenues", start_year=2010, end_year=2010).run()
        assert [row["date"] for row in dated.result.rows] == ["2010-06"]
        assert dated.result.completeness is Completeness.COMPLETE
        assert "Skipped" not in " ".join(dated.warnings)
        assert (
            "2026-04-13" in dated.warnings[0]
            and "Newer reports may be on SF.gov" in dated.warnings[0]
        )
        with pytest.raises(SourceQueryError, match="1 to 200"):
            source.search_reports(limit=201)
        with pytest.raises(SourceQueryError, match="on or after"):
            source.search_reports(start_year=2026, end_year=2025)
    assert requests == [("GET", REPORTS_URL)] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("video", [True, False], ids=["video", "reports"])
async def test_archives_serialize_lookups_and_pause_after_429(video: bool) -> None:
    clock = Clock()
    pacing = LookupPacing("Test archive", clock=clock.read, sleep=clock.sleep)
    starts = []
    in_flight = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight
        starts.append(clock.now)
        in_flight += 1
        await asyncio.sleep(0)
        assert in_flight == 1
        in_flight -= 1
        if len(starts) == 2:
            return httpx.Response(429, content=b"x" * (MAX_RESPONSE_BYTES + 1))
        return httpx.Response(200, text=VIDEOS if video else REPORTS)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        if video:
            source_a = SfGovTv(client=client, pacing=pacing)
            source_b = SfGovTv(client=client, pacing=pacing)
            first = source_a.find_videos(body="Board of Supervisors")
            second = source_b.find_videos(body="Board of Supervisors")

            def prepare():
                return source_a.find_videos(body="Board of Supervisors")
        else:
            source_a = SfBosArchive(client=client, pacing=pacing)
            source_b = SfBosArchive(client=client, pacing=pacing)
            first, second = source_a.search_reports(), source_b.search_reports()
            prepare = source_a.search_reports

        first_result, limited, unsent = await asyncio.gather(
            first.run(), second.run(), prepare().run(), return_exceptions=True
        )
        assert first_result.result.rows
        assert limited.code == unsent.code == "SOURCE_RATE_LIMITED"
        assert limited.http_status == 429 and unsent.http_status is None
        assert starts == [0, 1]
        clock.now = 60.999
        with pytest.raises(SourceQueryError, match="paused"):
            prepare()
        clock.now = 61
        assert (await prepare().run()).result.rows
        assert starts == [0, 1, 61]


@pytest.mark.asyncio
async def test_video_size_cap_and_no_redirects() -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if len(requests) == 1:
            return httpx.Response(200, content=b"x" * (MAX_RESPONSE_BYTES + 1))
        return httpx.Response(302, headers={"Location": "https://example.org/elsewhere"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        source = SfGovTv(client=client, pacing=fake_pacing())
        with pytest.raises(SourceError, match="size limit"):
            await source.find_videos(body="Board of Supervisors").run()
        with pytest.raises(SourceQueryError) as error:
            await source.get_transcript(clip_id="53605").run()
    assert error.value.http_status == 302
    assert requests == [ARCHIVE_URL, CAPTION_URL]


@pytest.mark.asyncio
async def test_phrase_passage_over_budget_has_no_false_match_or_no_match_warning() -> None:
    page = (
        "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n"
        + "x" * CAPTION_BUDGET
        + "\n\n00:00:01.000 --> 00:00:02.000\nneedle"
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=page))
    ) as client:
        source = SfGovTv(client=client, pacing=fake_pacing())
        found = await source.get_transcript(clip_id="53605", text="needle").run()
        missing = await source.get_transcript(clip_id="53605", text="missing").run()
    assert found.result.rows == []
    assert found.result.completeness is Completeness.TRUNCATED
    assert "1 exact phrase occurrences" in " ".join(found.warnings)
    assert all("no exact match" not in warning for warning in found.warnings)
    assert missing.result.rows == []
    assert missing.result.completeness is Completeness.COMPLETE
    assert any("no exact match for this spelling" in warning for warning in missing.warnings)
    assert any("a different spelling or a related word" in warning for warning in missing.warnings)


@pytest.mark.parametrize(
    ("name", "view_id"),
    [
        ("Arts Commission", "230"),
        ("SFUSD Board of Education", "47"),
        ("Treasure Island Development Authority", "181"),
        ("City Events", "90"),
        ("Election Programming", "42"),
        ("Press Conference", "38"),
    ],
)
@pytest.mark.asyncio
async def test_exact_video_archive_name_takes_priority(name: str, view_id: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["view_id"] == view_id
        return httpx.Response(200, text=VIDEOS.replace("view_id=10&", f"view_id={view_id}&"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfGovTv(client=client, pacing=fake_pacing())
        found = await source.find_videos(body=name.swapcase()).run()

    assert found.result.dataset_id == f"view/{view_id}"
    assert found.result.query == f"{name} videos"
    assert found.result.rows


@pytest.mark.asyncio
async def test_video_wrong_view_link_is_skipped_and_answer_is_partial() -> None:
    page = VIDEOS.replace("MediaPlayer.php?view_id=10&", "MediaPlayer.php?view_id=11&", 1)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=page))
    ) as client:
        source = SfGovTv(client=client, pacing=fake_pacing())
        found = await source.find_videos(body="Board of Supervisors").run()

    assert found.result.returned_row_count == 4
    assert all(row["clip_id"] != "53605" for row in found.result.rows)
    assert found.result.completeness is Completeness.TRUNCATED
    assert "Skipped 1 archive rows without a usable video link for this view" in " ".join(
        found.warnings
    )


def test_caption_parser_accepts_reversed_out_of_order_and_zero_length_cues() -> None:
    page = (FIXTURES / "sfgovtv/captions_53551.vtt").read_text()
    cues = parse_captions(page + "\n\n00:26:28.000 --> 00:26:28.000\nZERO LENGTH")
    assert [(cue.start, cue.end) for cue in cues] == [
        (1575955, 1576889),
        (1576889, 1580920),
        (1580920, 1580559),
        (1580559, 1584162),
        (1584162, 1587499),
        (1588000, 1588000),
    ]


@pytest.mark.parametrize("identifier", ["", "first\n"])
def test_caption_parser_accepts_no_blank_line_after_header(identifier: str) -> None:
    assert parse_captions(f"WEBVTT\n{identifier}00:00.000 --> 00:01.000\nFirst")[0].text == "First"


@pytest.mark.asyncio
async def test_caption_search_counts_whole_word_occurrences_and_merges_adjacent_ranges() -> None:
    texts = [
        "rent RENT DORSI .",
        ">>",
        "PRESENT",
        "CURRENT PARENTS APPRENTICE",
        "more context",
        "Rent.",
        "more context",
        "more context",
        "these words are outside both passages",
    ]
    page = "WEBVTT\n\n" + "\n\n".join(
        f"00:00:{i:02}.000 --> 00:00:{i + 1:02}.000\n{text}" for i, text in enumerate(texts)
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=page))
    ) as client:
        source = SfGovTv(client=client, pacing=fake_pacing())
        rent = await source.get_transcript(clip_id="53605", text="rent").run()
        dorsi = await source.get_transcript(clip_id="53605", text="Dorsi present").run()

    assert rent.result.query == 'captions of clip 53605 matching "rent"'
    assert "3 exact phrase occurrences in the caption file form 1 passages" in " ".join(
        rent.warnings
    )
    assert "1 exact phrase occurrences in the caption file form 1 passages" in " ".join(
        dorsi.warnings
    )
    assert len(rent.result.rows) == len(dorsi.result.rows) == 1
    assert rent.result.rows[0]["end_time"] == "00:00:08"


@pytest.mark.asyncio
async def test_caption_read_resumes_at_first_unread_cue(monkeypatch) -> None:
    monkeypatch.setattr("opencivicquery.sources.sfgovtv.CAPTION_BUDGET", 10)
    page = (
        "WEBVTT\n\n00:00:02.000 --> 00:00:04.000\nOne\n\n"
        "00:00:06.300 --> 00:00:09.000\nTwo long\n\n"
        "00:00:09.000 --> 00:00:10.000\nX"
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=page))
    ) as client:
        source = SfGovTv(client=client, pacing=fake_pacing())
        for bad in ("0:00:00", "00:60:00", "00:00:60", "00:00:00\n", " 00:00:00", "００:00:00"):
            with pytest.raises(SourceQueryError, match="HH:MM:SS"):
                source.get_transcript(clip_id="53605", start_time=bad)
        first = await source.get_transcript(clip_id="53605", start_time="00:00:01").run()
        second = await source.get_transcript(clip_id="53605", start_time="00:00:06").run()
        empty = await source.get_transcript(clip_id="53605", start_time="00:00:10").run()

    assert first.result.rows == [{"start_time": "00:00:02", "end_time": "00:00:04", "text": "One"}]
    assert first.result.completeness is Completeness.TRUNCATED
    assert "Reading stopped at 00:00:04. Continue with start_time 00:00:06." in " ".join(
        first.warnings
    )
    assert second.result.rows[0]["text"] == "Two long X"
    assert second.result.query == "captions of clip 53605 from 00:00:06"
    assert second.result.completeness is Completeness.COMPLETE
    assert empty.result.rows == []
    assert "no caption text at or after 00:00:10" in " ".join(empty.warnings)


@pytest.mark.asyncio
async def test_report_search_keeps_uncategorized_items_and_counts_skips() -> None:
    page = """
    <div class="field-name-body">
      <h2>2009 and earlier</h2>
      <ul>
        <li><a href="/sites/default/files/earlier.pdf">June 2009 - Earlier report</a></li>
        <li><a href="/sites/default/files/a space.pdf">Skip space</a></li>
        <li><a href="https://example.org/sites/default/files/elsewhere.pdf">Skip host</a></li>
        <li><a href="/sites/default/files/page.html">Skip non-PDF</a></li>
        <li><a href="/policy-analysis-vehicle-telematics-update">Interactive Dashboard</a></li>
      </ul>
      <h3>Other reports</h3>
      <ul><li><a href="/sites/default/files/other.pdf">Undated report</a></li></ul>
    </div>
    """
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=page))
    ) as client:
        source = SfBosArchive(client=client, pacing=fake_pacing())
        all_reports = await source.search_reports().run()
        dated = await source.search_reports(text="report", start_year=2008, end_year=2009).run()

    assert [(row["year"], row["date"]) for row in all_reports.result.rows] == [
        (2009, "2009-06"),
        (None, None),
    ]
    assert all_reports.result.completeness is Completeness.TRUNCATED
    assert "Skipped 3 archive list items" in " ".join(all_reports.warnings)
    assert (
        dated.result.query
        == 'Budget and Legislative Analyst reports matching "report", 2008 to 2009'
    )
    assert [row["title"] for row in dated.result.rows] == ["Earlier report"]


@pytest.mark.asyncio
async def test_archive_queue_times_out_unsent_and_recovers(monkeypatch) -> None:
    clock = Clock()
    pacing = LookupPacing("Test archive", clock=clock.read, sleep=clock.sleep)
    assert pacing.QUEUE_WAIT_SECONDS == 20
    monkeypatch.setattr(pacing, "QUEUE_WAIT_SECONDS", 0.01)
    first_sent = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        first_sent.set()
        await release.wait()
        return httpx.Response(200, text=CAPTIONS)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = SfGovTv(client=client, pacing=pacing)
        first = asyncio.create_task(source.get_transcript(clip_id="53605").run())
        try:
            await first_sent.wait()
            with pytest.raises(
                SourceQueryError, match="busy.*Nothing was sent.*Try again"
            ) as error:
                await source.get_transcript(clip_id="53606").run()
            assert error.value.code == "SOURCE_BUSY"
            assert calls == [CAPTION_URL]
        finally:
            release.set()
            await first
        await source.get_transcript(clip_id="53607").run()
    assert calls == [CAPTION_URL, f"{BASE_URL}/videos/53607/captions.vtt"]


@pytest.mark.asyncio
async def test_caption_500_explains_how_to_check_the_clip_number():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(500))
    ) as client:
        source = SfGovTv(client=client, pacing=fake_pacing())
        with pytest.raises(SourceQueryError) as error:
            await source.get_transcript(clip_id="53606").run()

    assert error.value.http_status == 500
    assert error.value.code == "SOURCE_UNAVAILABLE"
    assert "clip number 53606 may be wrong, or the archive failed" in error.value.public_message
    assert "find_sfgovtv_videos to list valid clip numbers" in error.value.public_message
