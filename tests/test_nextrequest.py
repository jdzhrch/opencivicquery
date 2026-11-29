from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from opencivicquery.models import Completeness
from opencivicquery.sources.base import SourceError, SourceQueryError
from opencivicquery.sources.nextrequest import (
    CONTACTS_WARNING,
    DOCUMENTS_WARNING,
    EVENT_TEXT_BUDGET,
    LINK_RULE,
    MAX_DOCUMENTS,
    MAX_LIST_TEXT,
    NEXTREQUEST_HOST,
    NO_DOCUMENTS_RULE,
    NO_DOCUMENTS_WARNING,
    NO_MATCH_WARNING,
    REQUEST_TEXT_RULE,
    SCOPE_WARNING,
    RecordsRequests,
)

# Trimmed from live answers on 2026-11-28. The list comes in pages, and Public Works is on
# page 2.
DEPARTMENT_PAGES = [
    [
        {"id": 0, "name": "None assigned", "poc_id": None},
        {"id": 12073, "name": "OCA - Office of Contract Administration", "poc_id": 3},
        {"id": 2907, "name": "Public Health: Food Safety and Facilities", "poc_id": 2},
        {"id": 79, "name": "Public Health: Other", "poc_id": 1},
    ],
    [
        {"id": 4823, "name": "PUC", "poc_id": 4},
        {"id": 74, "name": "Public Works", "poc_id": 27},
    ],
    [],
]


def departments_page(request: httpx.Request) -> httpx.Response:
    page = int(request.url.params.get("page_number", "1"))
    return httpx.Response(200, json=DEPARTMENT_PAGES[page - 1] if page <= 3 else [])


LIST_ROW = {
    "request_date": "11/28/2026",
    "staff_cost": "0.0",
    "visibility": "Published",
    "id": "26-11844",
    "request_state": "Open",
    "department_names": "Public Works",
    "due_date": "12/09/2026",
    "poc_name": "A Staff Member ",
    "request_path": "/requests/26-11844",
    "request_text": "IMMEDIATE DISCLOSURE REQUEST " + "street sweeping signs " * 60,
}
HTML_ROW = {
    **LIST_ROW,
    "id": "26-4254",
    "request_state": "Closed",
    "request_date": "05/15/2026",
    "request_text": "<p>Records about the <b>Eviction Defense</b> program.</p>",
}
DETAIL = {
    "pretty_id": "22-5613",
    "request_text": "<p>All emails about the sidewalk inspection.</p>",
    "request_state": "Closed",
    "visibility": "published",
    "request_date": "September 29, 2022",
    "department_names": "Public Health: Other",
    "departments": [{"id": 79, "name": "Public Health: Other", "poc_id": 1}],
    "poc": {"id": 1, "email_or_name": "A Staff Member ", "has_tasks": False},
    "requester": {"id": 2837504, "name": None, "email": None, "phone": None},
}
TIMELINE = {
    "total_count": 2,
    "pinned": [],
    "timeline": [
        {
            "timeline_id": 28318394,
            "timeline_name": "Request Closed",
            "timeline_display_text": "<p>We located responsive records.</p>",
            "timeline_state": "Anyone with access to this request",
            "timeline_byline": "February  3, 2023,  4:57pm by Jane Requester",
        },
        {
            "timeline_id": 24588345,
            "timeline_name": "Request Opened",
            "timeline_display_text": "Request received via email",
            "timeline_byline": "September 29, 2022,  4:11pm by Staff",
        },
    ],
}
DOCUMENTS = {
    "total_documents_count": 1,
    "documents": [
        {
            "request_id": 1299959,
            "id": 15937696,
            "title": "Responsive Records #22-5613 Batch1.pdf",
            "document_scan": {"upload_date": "2022-10-25T16:37:02.461-07:00"},
            "asset_url": "//nextrequestdev.s3.amazonaws.com/sanfrancisco/22-5613/6113E97B.pdf",
            "upload_date": "Uploaded: 10/25/2022",
            "expiration_date": "02/03/2026",
            "exempt_from_retention": True,
        }
    ],
}


def portal_answering(
    route: Callable[[httpx.Request], httpx.Response],
) -> tuple[RecordsRequests, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return route(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return RecordsRequests(client=client), requests


def routes(answers: dict[str, Any]) -> Callable[[httpx.Request], httpx.Response]:
    def route(request: httpx.Request) -> httpx.Response:
        answer = answers.get(request.url.path, httpx.Response(404, json={"error": "Not Found"}))
        return answer(request) if callable(answer) else answer

    return route


def request_answers(**overrides: Any) -> dict[str, httpx.Response]:
    answers = {
        "/client/requests/22-5613": httpx.Response(200, json=DETAIL),
        "/client/requests/22-5613/timeline": httpx.Response(200, json=TIMELINE),
        "/client/request_documents": httpx.Response(200, json=DOCUMENTS),
    }
    answers.update(overrides)
    return answers


@pytest.mark.asyncio
async def test_search_sends_filters_and_reports_a_partial_page() -> None:
    portal, requests = portal_answering(
        routes(
            {
                "/client/departments/": departments_page,
                "/client/requests": httpx.Response(
                    200, json={"total_count": 30, "requests": [LIST_ROW, HTML_ROW]}
                ),
            }
        )
    )

    found = await portal.search_requests(
        text="  street   sweeping ",
        department="public works",
        requested_from="2026-11-01",
        requested_to="2026-11-28",
        status="open",
        limit=1,
    ).run()

    *departments, search = requests
    assert [request.url.params["page_number"] for request in departments] == ["1", "2", "3"]
    assert {request.url.path for request in departments} == {"/client/departments/"}
    assert search.url.host == NEXTREQUEST_HOST
    assert search.url.path == "/client/requests"
    assert search.headers["User-Agent"].startswith("OpenCivicQuery/")
    assert search.url.params.get_list("department_ids[]") == ["74"]
    assert dict(search.url.params) == {
        "search_term": "street sweeping",
        "department_ids[]": "74",
        "request_date_start_date": "2026-11-01",
        "request_date_end_date": "2026-11-28",
        "open": "true",
        "sort_field": "request_date",
        "sort_order": "desc",
        "page_number": "1",
    }
    result = found.result
    assert result.completeness == Completeness.TRUNCATED
    (row,) = result.rows
    assert row["request_id"] == "26-11844"
    assert row["requested"] == "2026-11-28"
    assert row["departments"] == "Public Works"
    assert row["request_url"] == f"https://{NEXTREQUEST_HOST}/requests/26-11844"
    assert row["request_text"].endswith(" ...")
    assert len(row["request_text"]) <= MAX_LIST_TEXT + 4
    assert "poc_name" not in row and "staff_cost" not in row
    assert "30 published requests match" in found.warnings[0]
    assert SCOPE_WARNING in found.warnings
    assert found.rules == [REQUEST_TEXT_RULE, LINK_RULE]
    assert result.query_url is not None
    assert result.query_url.startswith(f"https://{NEXTREQUEST_HOST}/client/requests?")
    assert "department Public Works" in result.dataset_name


@pytest.mark.asyncio
async def test_search_strips_html_and_needs_no_department_list_without_a_department() -> None:
    portal, requests = portal_answering(
        routes(
            {
                "/client/requests": httpx.Response(
                    200, json={"total_count": 1, "requests": [HTML_ROW]}
                )
            }
        )
    )

    found = await portal.search_requests(status="closed").run()

    (search,) = requests
    assert search.url.params["closed"] == "true"
    assert "search_term" not in search.url.params
    assert found.result.completeness == Completeness.COMPLETE
    assert found.result.rows[0]["request_text"] == "Records about the Eviction Defense program."
    assert found.result.source_url == f"https://{NEXTREQUEST_HOST}/requests"


@pytest.mark.asyncio
async def test_a_department_matching_several_names_covers_all_and_says_so() -> None:
    portal, requests = portal_answering(
        routes(
            {
                "/client/departments/": departments_page,
                "/client/requests": httpx.Response(200, json={"total_count": 0, "requests": []}),
            }
        )
    )

    found = await portal.search_requests(department="Public Health").run()
    again = await portal.search_requests(department="health").run()

    assert requests[3].url.params.get_list("department_ids[]") == ["2907", "79"]
    assert found.warnings[0] == NO_MATCH_WARNING
    assert "matched 2 portal departments" in found.warnings[1]
    assert "2 departments matching 'Public Health'" in found.result.dataset_name
    # The department list is read once, all three pages, and kept.
    assert [request.url.path for request in requests].count("/client/departments/") == 3
    assert again.result.rows == []


@pytest.mark.asyncio
async def test_an_unknown_department_lists_the_portal_departments() -> None:
    portal, requests = portal_answering(routes({"/client/departments/": departments_page}))

    with pytest.raises(SourceQueryError) as caught:
        await portal.search_requests(department="Police Department").run()

    assert caught.value.code == "INVALID_QUERY_ARGUMENT"
    assert caught.value.argument == "department"
    assert "Public Works" in caught.value.public_message
    assert "None assigned" not in caught.value.public_message
    # The kept list is read again once before the name is refused.
    assert len(requests) == 6


@pytest.mark.parametrize(
    ("arguments", "argument"),
    [
        ({"text": "x"}, "text"),
        ({"text": "body‮camera"}, "text"),
        ({"department": "y"}, "department"),
        ({"requested_from": "11/01/2026"}, "requested_from"),
        ({"requested_from": "2026-02-30"}, "requested_from"),
        ({"requested_from": "2026-11-02", "requested_to": "2026-11-01"}, "requested_to"),
        ({"status": "overdue"}, "status"),
        ({"limit": 0}, "limit"),
        ({"limit": True}, "limit"),
        ({"limit": 101}, "limit"),
    ],
)
def test_search_refuses_bad_arguments_before_any_request(
    arguments: dict[str, Any], argument: str
) -> None:
    portal, requests = portal_answering(lambda _: httpx.Response(500))

    with pytest.raises(SourceQueryError) as caught:
        portal.search_requests(**arguments)

    assert caught.value.argument == argument
    assert requests == []


@pytest.mark.parametrize(
    "value", ["22-5613/../x", "../22-5613", "2022-5613", "22_5613", "", 225613]
)
def test_get_request_refuses_a_malformed_number(value: Any) -> None:
    portal, requests = portal_answering(lambda _: httpx.Response(500))

    with pytest.raises(SourceQueryError) as caught:
        portal.get_request(request_id=value)

    assert caught.value.argument == "request_id"
    assert requests == []


@pytest.mark.asyncio
async def test_get_request_lists_documents_and_history_without_names_or_file_hosts() -> None:
    portal, requests = portal_answering(routes(request_answers()))

    found = await portal.get_request(request_id=" 22-5613 ").run()

    assert [request.url.path for request in requests] == [
        "/client/requests/22-5613",
        "/client/requests/22-5613/timeline",
        "/client/request_documents",
    ]
    assert requests[2].url.params["request_id"] == "22-5613"
    result = found.result
    assert result.completeness == Completeness.COMPLETE
    (row,) = result.rows
    assert row["requested"] == "2022-09-29"
    assert row["request_text"] == "All emails about the sidewalk inspection."
    assert row["document_count"] == 1
    assert row["documents"] == [
        {
            "title": "Responsive Records #22-5613 Batch1.pdf",
            "uploaded": "2022-10-25",
            "expires": "2026-02-03",
            "kept_past_expiry": True,
            "document_url": f"https://{NEXTREQUEST_HOST}/documents/15937696",
        }
    ]
    assert row["events"][0] == {
        "event": "Request Closed",
        "date": "2023-02-03",
        "text": "We located responsive records.",
    }
    text = repr(result.rows)
    assert "Jane Requester" not in text
    assert "s3.amazonaws.com" not in text
    assert "A Staff Member" not in text
    assert DOCUMENTS_WARNING in found.warnings
    assert found.rules == [REQUEST_TEXT_RULE, LINK_RULE]
    assert found.escalations == []


@pytest.mark.asyncio
async def test_a_request_with_no_documents_carries_the_rule() -> None:
    portal, _ = portal_answering(
        routes(
            request_answers(
                **{
                    "/client/request_documents": httpx.Response(
                        200, json={"total_documents_count": 0, "documents": []}
                    )
                }
            )
        )
    )

    found = await portal.get_request(request_id="22-5613").run()

    assert NO_DOCUMENTS_WARNING in found.warnings
    assert found.rules[0] == NO_DOCUMENTS_RULE
    assert found.escalations == ["NO_DOCUMENTS_LISTED"]


@pytest.mark.asyncio
async def test_a_short_document_list_is_partial() -> None:
    portal, _ = portal_answering(
        routes(
            request_answers(
                **{
                    "/client/request_documents": httpx.Response(
                        200, json={**DOCUMENTS, "total_documents_count": 60}
                    )
                }
            )
        )
    )

    found = await portal.get_request(request_id="22-5613").run()

    assert found.result.completeness == Completeness.TRUNCATED
    assert "counts 60 documents" in found.warnings[0]
    assert found.escalations == []


@pytest.mark.asyncio
async def test_an_unpublished_request_is_not_found() -> None:
    portal, requests = portal_answering(
        lambda _: httpx.Response(403, text="access denied: You are not authorized")
    )

    with pytest.raises(SourceQueryError) as caught:
        await portal.get_request(request_id="26-999999").run()

    assert caught.value.code == "NOT_FOUND"
    assert "no published request 26-999999" in caught.value.public_message
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_another_request_in_the_answer_is_refused() -> None:
    portal, _ = portal_answering(
        routes(
            request_answers(
                **{
                    "/client/requests/22-5613": httpx.Response(
                        200, json={**DETAIL, "pretty_id": "22-5614"}
                    )
                }
            )
        )
    )

    with pytest.raises(SourceError):
        await portal.get_request(request_id="22-5613").run()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "document",
    [
        {**DOCUMENTS["documents"][0], "id": "15937696"},
        {**DOCUMENTS["documents"][0], "id": True},
        {**DOCUMENTS["documents"][0], "id": -1},
    ],
)
async def test_a_document_without_a_usable_id_is_refused(document: dict[str, Any]) -> None:
    portal, _ = portal_answering(
        routes(
            request_answers(
                **{
                    "/client/request_documents": httpx.Response(
                        200, json={"total_documents_count": 1, "documents": [document]}
                    )
                }
            )
        )
    )

    with pytest.raises(SourceError):
        await portal.get_request(request_id="22-5613").run()


@pytest.mark.asyncio
async def test_a_list_row_without_a_usable_number_is_refused() -> None:
    portal, _ = portal_answering(
        routes(
            {
                "/client/requests": httpx.Response(
                    200, json={"total_count": 1, "requests": [{**LIST_ROW, "id": "../x"}]}
                )
            }
        )
    )

    with pytest.raises(SourceError):
        await portal.search_requests(text="sweeping").run()


@pytest.mark.asyncio
async def test_a_failed_search_reports_the_portal_status() -> None:
    portal, _ = portal_answering(lambda _: httpx.Response(503, text="busy"))

    with pytest.raises(SourceQueryError) as caught:
        await portal.search_requests(text="sweeping").run()

    assert caught.value.code == "SOURCE_UNAVAILABLE"
    assert caught.value.http_status == 503


@pytest.mark.asyncio
async def test_contact_details_are_replaced_in_rows() -> None:
    signed = {
        **LIST_ROW,
        "request_text": "Please send the logs. Jane Roe, jane.roe@gmail.com, (415) 555-1234.",
    }
    portal, _ = portal_answering(
        routes(
            {
                "/client/requests": httpx.Response(
                    200, json={"total_count": 1, "requests": [signed]}
                ),
                **request_answers(
                    **{
                        "/client/requests/22-5613/timeline": httpx.Response(
                            200,
                            json={
                                "total_count": 1,
                                "timeline": [
                                    {
                                        "timeline_id": 1,
                                        "timeline_name": "Requester message",
                                        "timeline_display_text": "Reach me at 415.555.9876",
                                        "timeline_byline": "May 1, 2026, 9:00am by Staff",
                                    }
                                ],
                            },
                        )
                    }
                ),
            }
        )
    )

    found = await portal.search_requests(text="logs").run()
    opened = await portal.get_request(request_id="22-5613").run()

    text = found.result.rows[0]["request_text"]
    assert text == "Please send the logs. Jane Roe, [email removed], [phone removed]."
    assert CONTACTS_WARNING in found.warnings
    assert opened.result.rows[0]["events"][0]["text"] == "Reach me at [phone removed]"
    assert CONTACTS_WARNING in opened.warnings


@pytest.mark.asyncio
async def test_a_cut_event_makes_the_answer_partial() -> None:
    long_event = {
        "timeline_id": 7,
        "timeline_name": "Request Closed",
        "timeline_display_text": "<p>" + "We searched. " * 400 + "</p>",
        "timeline_byline": "May 1, 2026, 9:00am by Staff",
    }
    portal, _ = portal_answering(
        routes(
            request_answers(
                **{
                    "/client/requests/22-5613/timeline": httpx.Response(
                        200, json={"total_count": 1, "timeline": [long_event]}
                    )
                }
            )
        )
    )

    found = await portal.get_request(request_id="22-5613").run()

    assert found.result.completeness == Completeness.TRUNCATED
    assert found.result.rows[0]["events"][0]["text"].endswith(" ...")
    assert any("history event text was cut" in warning for warning in found.warnings)


@pytest.mark.asyncio
async def test_a_pinned_event_missing_from_the_history_is_kept() -> None:
    pinned = {
        "timeline_id": 99,
        "timeline_name": "Note",
        "timeline_display_text": "Records are posted below.",
        "timeline_byline": "March 1, 2023, 1:00pm by Staff",
    }
    history = {**TIMELINE, "pinned": [pinned, TIMELINE["timeline"][0]]}
    portal, _ = portal_answering(
        routes(
            request_answers(
                **{"/client/requests/22-5613/timeline": httpx.Response(200, json=history)}
            )
        )
    )

    found = await portal.get_request(request_id="22-5613").run()

    events = found.result.rows[0]["events"]
    assert [event["event"] for event in events] == ["Note", "Request Closed", "Request Opened"]


def history(events: list[dict[str, Any]]) -> RecordsRequests:
    portal, _ = portal_answering(
        routes(
            request_answers(
                **{
                    "/client/requests/22-5613/timeline": httpx.Response(
                        200, json={"total_count": len(events), "timeline": events}
                    )
                }
            )
        )
    )
    return portal


def event(day: int, text: str) -> dict[str, Any]:
    return {
        "timeline_id": day,
        "timeline_name": "Extension",
        "timeline_display_text": f"<p>{text}</p>",
        "timeline_byline": f"May {day}, 2026, 9:00am by Staff",
    }


@pytest.mark.asyncio
async def test_many_long_events_share_one_text_budget() -> None:
    portal = history([event(day, f"Notice {day}. " + "x" * 5_000) for day in range(1, 24)])

    found = await portal.get_request(request_id="22-5613").run()

    texts = [row["text"] for row in found.result.rows[0]["events"]]
    assert len(texts) == 23
    assert all(text.startswith("Notice ") and text.endswith(" ...") for text in texts)
    assert sum(len(text) for text in texts) <= EVENT_TEXT_BUDGET + 23 * 4
    assert found.result.completeness == Completeness.TRUNCATED
    assert any(f"share {EVENT_TEXT_BUDGET:,} characters" in warning for warning in found.warnings)


@pytest.mark.asyncio
async def test_short_events_leave_room_for_the_closing_reason() -> None:
    closing = "Closed because no records exist. " + "z" * 2_967
    portal = history([event(1, closing)] + [event(day, "Extended.") for day in range(2, 40)])

    found = await portal.get_request(request_id="22-5613").run()

    assert found.result.rows[0]["events"][0]["text"] == closing
    assert found.result.completeness == Completeness.COMPLETE


@pytest.mark.asyncio
async def test_documents_beyond_the_cap_are_counted_as_not_listed() -> None:
    documents = {
        "total_documents_count": MAX_DOCUMENTS + 5,
        "documents": [
            {**DOCUMENTS["documents"][0], "id": n, "title": f"Doc {n}.pdf"}
            for n in range(1, MAX_DOCUMENTS + 6)
        ],
    }
    portal, _ = portal_answering(
        routes(
            request_answers(**{"/client/request_documents": httpx.Response(200, json=documents)})
        )
    )

    found = await portal.get_request(request_id="22-5613").run()

    assert len(found.result.rows[0]["documents"]) == MAX_DOCUMENTS
    assert found.result.completeness == Completeness.TRUNCATED
    assert any(f"listed {MAX_DOCUMENTS:,}" in warning for warning in found.warnings)
