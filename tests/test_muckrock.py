from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from opencivicquery.models import Completeness
from opencivicquery.sources.base import SourceError, SourceQueryError
from opencivicquery.sources.muckrock import (
    CONTACTS_WARNING,
    FILES_WARNING,
    MAX_FILE_LISTS,
    MAX_FILE_ROWS,
    MAX_MESSAGE_TEXT,
    MESSAGE_TEXT_BUDGET,
    MUCKROCK_HOST,
    NO_FILES_RULE,
    NO_FILES_WARNING,
    ORDER_WARNING,
    SEARCH_MATCH_WARNING,
    MuckRock,
)

PASSWORD = "test-password-0123"
TOKEN = "test-access-token-4567"

# Shapes follow the API schema at /api_v2/schema/ and live answers read on 2026-11-29.
JURISDICTIONS = {
    "next": None,
    "results": [
        {"id": 141, "name": "San Francisco", "slug": "san-francisco", "level": "l"},
        {
            "id": 3061,
            "name": "San Francisco City and County",
            "slug": "san-francisco-city-and-county",
            "level": "l",
        },
        {"id": 3459, "name": "South San Francisco", "slug": "south-san-francisco", "level": "l"},
    ],
}
REQUESTS = {
    141: {
        "next": "https://www.muckrock.com/api_v2/requests/?cursor=cD0yMDE2&jurisdiction=141",
        "results": [
            {
                "id": 1486,
                "title": "San Francisco, CA Police Department Drone Documents",
                "slug": "san-francisco-ca-police-department-drone-documents",
                "status": "done",
                "agency": 5,
                "datetime_submitted": "2013-01-10T10:00:00Z",
                "datetime_done": "2013-03-01T10:00:00Z",
                "requested_docs": "Drone records. Reach me at jane@example.com or 415-555-1234.",
            }
        ],
    },
    3061: {
        "next": None,
        "results": [
            {
                "id": 21982,
                "title": "San Francisco Airbnb Emails",
                "slug": "san-francisco-airbnb-emails",
                "status": "partial",
                "agency": 9,
                "datetime_submitted": "2015-06-01T10:00:00Z",
                "datetime_done": None,
                "requested_docs": "Emails about Airbnb.",
            }
        ],
    },
}
DETAIL = {
    "id": 1486,
    "title": "San Francisco, CA Police Department Drone Documents",
    "slug": "san-francisco-ca-police-department-drone-documents",
    "status": "done",
    "agency": 5,
    "datetime_submitted": "2013-01-10T10:00:00Z",
    "datetime_done": "2013-03-01T10:00:00Z",
    "requested_docs": "All drone records.",
    "tracking_id": "PRR-123",
    "communications": [11, 12],
    "user": 77,
}
AGENCY = {"id": 5, "name": "San Francisco Police Department", "jurisdiction": 141}
JURISDICTION = {"id": 141, "name": "San Francisco", "slug": "san-francisco", "level": "l"}
COMMUNICATIONS = {
    "next": None,
    "results": [
        {
            "id": 12,
            "datetime": "2013-03-01T10:00:00Z",
            "response": True,
            "subject": "Records",
            "communication": "<p>Attached are the records.</p>",
            "status": "done",
            "files": [501],
            "from_user": 3,
        },
        {
            "id": 11,
            "datetime": "2013-01-10T10:00:00Z",
            "response": False,
            "subject": "Request",
            "communication": "Please send drone records.",
            "status": "submitted",
            "files": [],
        },
    ],
}
FILES = {
    "next": None,
    "results": [
        {
            "id": 501,
            "ffile": "https://cdn.muckrock.com/foia_files/drones.pdf",
            "title": "drones",
            "datetime": "2013-03-01T10:00:00Z",
            "source": "San Francisco Police Department",
            "description": "",
            "doc_id": "1234-drones",
            "pages": 12,
        }
    ],
}


def default_route(request: httpx.Request) -> httpx.Response:
    path, params = request.url.path, request.url.params
    if request.url.host == "accounts.muckrock.com":
        return httpx.Response(200, json={"access": TOKEN, "refresh": "r"})
    if path == "/api_v2/jurisdictions/":
        return httpx.Response(200, json=JURISDICTIONS)
    if path == "/api_v2/requests/":
        return httpx.Response(200, json=REQUESTS[int(params["jurisdiction"])])
    if path == "/api_v2/agencies/9/":
        return httpx.Response(
            200, json={"id": 9, "name": "Office of the Mayor", "jurisdiction": 3061}
        )
    if path == "/api_v2/requests/1486/":
        return httpx.Response(200, json=DETAIL)
    if path == "/api_v2/agencies/5/":
        return httpx.Response(200, json=AGENCY)
    if path == "/api_v2/jurisdictions/141/":
        return httpx.Response(200, json=JURISDICTION)
    if path == "/api_v2/communications/":
        return httpx.Response(200, json=COMMUNICATIONS)
    if path == "/api_v2/files/":
        return httpx.Response(200, json=FILES)
    return httpx.Response(404, json={"detail": "Not found."})


def muckrock_answering(
    route: Callable[[httpx.Request], httpx.Response] = default_route, **kwargs: Any
) -> tuple[MuckRock, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return route(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    options = {"username": "newsroom", "password": PASSWORD, **kwargs}
    return MuckRock(client=client, **options), requests


@pytest.mark.asyncio
async def test_search_covers_each_matching_jurisdiction_in_muckrock_order() -> None:
    source, requests = muckrock_answering()

    found = await source.search_requests(
        place=" San  Francisco ",
        state="ca",
        text="drones",
        status="completed",
        submitted_from="2010-01-01",
        submitted_to="2020-12-31",
        limit=1,
    ).run()

    sign_in = requests[0]
    assert sign_in.method == "POST" and sign_in.url.host == "accounts.muckrock.com"
    assert json.loads(sign_in.content) == {"username": "newsroom", "password": PASSWORD}
    api = requests[1:]
    assert all(request.url.host == MUCKROCK_HOST for request in api)
    assert all(request.headers["Authorization"] == f"Bearer {TOKEN}" for request in api)
    assert all(PASSWORD not in str(request.url) for request in requests)
    jurisdictions = api[0]
    assert dict(jurisdictions.url.params) == {
        "name": "San Francisco",
        "level": "l",
        "parent_abbrev": "CA",
        "page_size": "100",
    }
    searches = [request for request in api if request.url.path == "/api_v2/requests/"]
    assert [request.url.params["jurisdiction"] for request in searches] == ["141", "3061"]
    assert dict(searches[0].url.params) == {
        "page_size": "1",
        "search": "drones",
        "status": "done",
        "datetime_submitted__gte": "2010-01-01",
        "datetime_submitted__lte": "2020-12-31T23:59:59",
        "jurisdiction": "141",
    }
    result = found.result
    assert result.completeness == Completeness.TRUNCATED
    # MuckRock lists the lowest request numbers first; the answer keeps that order.
    (row,) = result.rows
    assert row["request_id"] == 1486
    assert row["agency"] == "San Francisco Police Department"
    assert row["status"] == "Completed"
    assert row["request_url"] == (
        "https://www.muckrock.com/foi/san-francisco-141/"
        "san-francisco-ca-police-department-drone-documents-1486/"
    )
    assert ORDER_WARNING in found.warnings
    assert SEARCH_MATCH_WARNING in found.warnings
    assert "titles matching 'drones'" in result.dataset_name
    assert "South San Francisco" not in result.dataset_name
    assert any("matched 2 MuckRock jurisdictions" in warning for warning in found.warnings)
    assert TOKEN not in repr(result.model_dump())


@pytest.mark.asyncio
async def test_search_rows_replace_contact_details() -> None:
    source, _ = muckrock_answering()

    found = await source.search_requests(place="San Francisco", state="CA").run()

    texts = {row["request_id"]: row["request_text"] for row in found.result.rows}
    assert texts[1486] == "Drone records. Reach me at [email removed] or [phone removed]."
    assert CONTACTS_WARNING in found.warnings
    # Lowest request number first across both jurisdictions, as MuckRock orders them.
    assert [row["request_id"] for row in found.result.rows] == [1486, 21982]
    assert found.result.rows[1]["agency"] == "Office of the Mayor"
    assert found.result.rows[1]["status"] == "Partially Completed"


def test_no_account_is_refused_before_any_request() -> None:
    source, requests = muckrock_answering(username=None, password=None)

    with pytest.raises(SourceQueryError) as caught:
        source.search_requests(place="San Francisco", state="CA")

    assert caught.value.code == "SOURCE_NOT_CONFIGURED"
    assert "Settings, Extensions" in caught.value.public_message
    assert requests == []


@pytest.mark.asyncio
async def test_a_refused_sign_in_says_to_check_the_account() -> None:
    source, requests = muckrock_answering(
        lambda _: httpx.Response(401, json={"detail": "No active account"})
    )

    with pytest.raises(SourceQueryError) as caught:
        await source.get_request(request_id=1486).run()

    assert caught.value.code == "SOURCE_NOT_CONFIGURED"
    assert "did not accept" in caught.value.public_message
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_an_expired_token_signs_in_again_once() -> None:
    calls = {"detail": 0}

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api_v2/requests/1486/":
            calls["detail"] += 1
            if calls["detail"] == 1:
                return httpx.Response(401, json={"detail": "Token expired"})
        return default_route(request)

    source, requests = muckrock_answering(route)

    found = await source.get_request(request_id=1486).run()

    sign_ins = [request for request in requests if request.url.host == "accounts.muckrock.com"]
    assert len(sign_ins) == 2
    assert found.result.rows[0]["request_id"] == 1486


@pytest.mark.asyncio
async def test_a_slow_down_answer_pauses_further_lookups() -> None:
    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api_v2/requests/1486/":
            return httpx.Response(429, json={"detail": "Request was throttled."})
        return default_route(request)

    source, requests = muckrock_answering(route)

    with pytest.raises(SourceQueryError) as first:
        await source.get_request(request_id=1486).run()
    sent = len(requests)
    with pytest.raises(SourceQueryError) as second:
        await source.get_request(request_id=1486).run()

    assert first.value.code == "SOURCE_RATE_LIMITED" and first.value.http_status == 429
    assert second.value.code == "SOURCE_RATE_LIMITED"
    assert "Try again in" in second.value.public_message
    assert len(requests) == sent


@pytest.mark.asyncio
async def test_get_request_lists_messages_oldest_first_and_files_as_links() -> None:
    source, requests = muckrock_answering()

    found = await source.get_request(request_id=1486).run()

    paths = [request.url.path for request in requests[1:]]
    assert paths == [
        "/api_v2/requests/1486/",
        "/api_v2/agencies/5/",
        "/api_v2/jurisdictions/141/",
        "/api_v2/communications/",
        "/api_v2/files/",
    ]
    assert requests[-1].url.params["communication"] == "12"
    result = found.result
    assert result.completeness == Completeness.COMPLETE
    (row,) = result.rows
    assert row["agency"] == "San Francisco Police Department"
    assert row["request_url"] == (
        "https://www.muckrock.com/foi/san-francisco-141/"
        "san-francisco-ca-police-department-drone-documents-1486/"
    )
    assert [message["date"] for message in row["messages"]] == ["2013-01-10", "2013-03-01"]
    assert row["messages"][1] == {
        "date": "2013-03-01",
        "from_agency": True,
        "subject": "Records",
        "status": "Completed",
        "text": "Attached are the records.",
        "file_count": 1,
    }
    assert row["files"] == [
        {
            "title": "drones",
            "pages": 12,
            "date": "2013-03-01",
            "file_url": "https://cdn.muckrock.com/foia_files/drones.pdf",
            "documentcloud_url": "https://www.documentcloud.org/documents/1234-drones/",
        }
    ]
    assert "from_user" not in repr(row) and "77" not in repr(row["messages"])
    assert FILES_WARNING in found.warnings
    assert found.escalations == []


@pytest.mark.asyncio
async def test_a_request_without_files_carries_the_rule() -> None:
    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api_v2/communications/":
            only_request = {**COMMUNICATIONS, "results": [COMMUNICATIONS["results"][1]]}
            return httpx.Response(200, json=only_request)
        return default_route(request)

    source, _ = muckrock_answering(route)

    found = await source.get_request(request_id=1486).run()

    assert NO_FILES_WARNING in found.warnings
    assert found.rules[0] == NO_FILES_RULE
    assert found.escalations == ["NO_FILES_LISTED"]


@pytest.mark.asyncio
async def test_file_lists_beyond_the_cap_make_the_answer_partial() -> None:
    many = [
        {
            "id": 100 + index,
            "datetime": f"2014-01-{index + 1:02d}T10:00:00Z",
            "response": True,
            "communication": "Part of the records.",
            "files": [900 + index],
        }
        for index in range(MAX_FILE_LISTS + 2)
    ]

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api_v2/communications/":
            return httpx.Response(200, json={"next": None, "results": many})
        return default_route(request)

    source, requests = muckrock_answering(route)

    found = await source.get_request(request_id=1486).run()

    file_lists = [request for request in requests if request.url.path == "/api_v2/files/"]
    assert len(file_lists) == MAX_FILE_LISTS
    assert found.result.completeness == Completeness.TRUNCATED
    assert any("files of 2 messages were not all listed" in warning for warning in found.warnings)
    assert found.escalations == []


@pytest.mark.asyncio
async def test_a_missing_request_is_not_found() -> None:
    source, _ = muckrock_answering()

    with pytest.raises(SourceQueryError) as caught:
        await source.get_request(request_id=999).run()

    assert caught.value.code == "NOT_FOUND"


@pytest.mark.asyncio
async def test_another_request_in_the_answer_is_refused() -> None:
    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api_v2/requests/1486/":
            return httpx.Response(200, json={**DETAIL, "id": 1487})
        return default_route(request)

    source, _ = muckrock_answering(route)

    with pytest.raises(SourceError):
        await source.get_request(request_id=1486).run()


@pytest.mark.asyncio
async def test_an_unknown_place_is_not_found() -> None:
    source, _ = muckrock_answering()

    with pytest.raises(SourceQueryError) as caught:
        await source.search_requests(place="Oakland", state="CA").run()

    assert caught.value.code == "NOT_FOUND"
    assert caught.value.argument == "place"


@pytest.mark.parametrize(
    ("arguments", "argument"),
    [
        ({"place": "x", "state": "CA"}, "place"),
        ({"place": "San‮Francisco", "state": "CA"}, "place"),
        ({"place": "San Francisco", "state": "California"}, "state"),
        ({"place": "San Francisco", "state": "CA", "status": "open"}, "status"),
        ({"place": "San Francisco", "state": "CA", "submitted_from": "1/1/2020"}, "submitted_from"),
        (
            {
                "place": "San Francisco",
                "state": "CA",
                "submitted_from": "2020-02-01",
                "submitted_to": "2020-01-01",
            },
            "submitted_to",
        ),
        ({"place": "San Francisco", "state": "CA", "limit": 0}, "limit"),
        ({"place": "San Francisco", "state": "CA", "limit": True}, "limit"),
    ],
)
def test_search_refuses_bad_arguments_before_any_request(
    arguments: dict[str, Any], argument: str
) -> None:
    source, requests = muckrock_answering()

    with pytest.raises(SourceQueryError) as caught:
        source.search_requests(**arguments)

    assert caught.value.argument == argument
    assert requests == []


@pytest.mark.parametrize("value", [0, -1, True, "1486", 10**9])
def test_get_request_refuses_a_bad_number(value: Any) -> None:
    source, requests = muckrock_answering()

    with pytest.raises(SourceQueryError) as caught:
        source.get_request(request_id=value)

    assert caught.value.argument == "request_id"
    assert requests == []


@pytest.mark.asyncio
async def test_a_pause_holds_for_a_lookup_that_was_waiting() -> None:
    import asyncio

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api_v2/requests/1486/":
            return httpx.Response(429, json={"detail": "Request was throttled."})
        return default_route(request)

    source, requests = muckrock_answering(route)
    first = source.get_request(request_id=1486)
    second = source.get_request(request_id=1486)

    results = await asyncio.gather(first.run(), second.run(), return_exceptions=True)

    assert all(isinstance(result, SourceQueryError) for result in results)
    assert all(result.code == "SOURCE_RATE_LIMITED" for result in results)
    # One sign-in and one throttled read; the waiting lookup sent nothing.
    assert [request.url.path for request in requests] == ["/api/token/", "/api_v2/requests/1486/"]


@pytest.mark.asyncio
async def test_a_hidden_agency_keeps_the_request_with_a_short_link() -> None:
    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api_v2/agencies/5/":
            return httpx.Response(404, json={"detail": "Not found."})
        return default_route(request)

    source, _ = muckrock_answering(route)

    found = await source.get_request(request_id=1486).run()

    row = found.result.rows[0]
    assert row["agency"] is None
    assert row["request_url"] == "https://www.muckrock.com/foi/request/1486/"
    assert any("did not show this request's agency" in warning for warning in found.warnings)


@pytest.mark.asyncio
async def test_a_slug_that_cannot_be_used_falls_back_to_the_short_link() -> None:
    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api_v2/requests/1486/":
            return httpx.Response(200, json={**DETAIL, "slug": "Bad Slug/../x"})
        return default_route(request)

    source, _ = muckrock_answering(route)

    found = await source.get_request(request_id=1486).run()

    assert found.result.rows[0]["request_url"] == "https://www.muckrock.com/foi/request/1486/"


@pytest.mark.asyncio
async def test_unread_messages_never_claim_that_no_files_exist() -> None:
    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api_v2/communications/":
            only_request = {
                "next": "https://www.muckrock.com/api_v2/communications/?cursor=abc&foia=1486",
                "results": [COMMUNICATIONS["results"][1]],
            }
            return httpx.Response(200, json=only_request)
        return default_route(request)

    source, _ = muckrock_answering(route)

    found = await source.get_request(request_id=1486).run()

    assert found.result.completeness == Completeness.TRUNCATED
    assert NO_FILES_RULE not in found.rules
    assert found.escalations == []


@pytest.mark.asyncio
async def test_jurisdiction_pages_are_followed_by_cursor_only() -> None:
    pages = {
        None: {
            "next": "https://www.muckrock.com/api_v2/jurisdictions/?cursor=cD0xNDE%3D&name=x",
            "results": [JURISDICTIONS["results"][2]],
        },
        "cD0xNDE%3D": {"next": None, "results": JURISDICTIONS["results"][:2]},
    }

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api_v2/jurisdictions/":
            return httpx.Response(200, json=pages[request.url.params.get("cursor")])
        return default_route(request)

    source, requests = muckrock_answering(route)

    found = await source.search_requests(place="San Francisco", state="CA").run()

    listing = [request for request in requests if request.url.path == "/api_v2/jurisdictions/"]
    assert len(listing) == 2
    assert listing[1].url.params["name"] == "San Francisco"
    assert "3061" in found.result.dataset_name


@pytest.mark.asyncio
async def test_a_scrubbed_title_also_raises_the_contacts_warning() -> None:
    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api_v2/requests/1486/":
            return httpx.Response(
                200,
                json={**DETAIL, "title": "Records for jane@example.com", "requested_docs": "x"},
            )
        return default_route(request)

    source, _ = muckrock_answering(route)

    found = await source.get_request(request_id=1486).run()

    assert found.result.rows[0]["title"] == "Records for [email removed]"
    assert CONTACTS_WARNING in found.warnings


def notices(count: int, length: int) -> dict[str, Any]:
    return {
        "next": None,
        "results": [
            {
                "id": 900 + day,
                "datetime": f"2026-01-{day:02d}T10:00:00Z",
                "response": True,
                "subject": "Extension",
                "communication": f"Notice {day}. " + "x" * length,
                "status": "processed",
                "files": [],
                "from_user": 3,
            }
            for day in range(1, count + 1)
        ],
    }


def answering_notices(payload: dict[str, Any]) -> tuple[MuckRock, list[httpx.Request]]:
    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api_v2/communications/":
            return httpx.Response(200, json=payload)
        return default_route(request)

    return muckrock_answering(route)


@pytest.mark.asyncio
async def test_many_long_messages_share_one_text_budget() -> None:
    # checked 2026-11-29: request 180466 had 23 notices near 4,000 characters each.
    source, _ = answering_notices(notices(23, 5_000))

    found = await source.get_request(request_id=1486).run()

    texts = [message["text"] for message in found.result.rows[0]["messages"]]
    assert len(texts) == 23
    assert all(text.startswith("Notice ") and text.endswith(" ...") for text in texts)
    assert sum(len(text) for text in texts) <= MESSAGE_TEXT_BUDGET + 23 * 4
    assert found.result.completeness == Completeness.TRUNCATED
    assert any(f"share {MESSAGE_TEXT_BUDGET:,} characters" in warning for warning in found.warnings)


@pytest.mark.asyncio
async def test_few_long_messages_keep_the_per_message_limit() -> None:
    source, _ = answering_notices(notices(2, 5_000))

    found = await source.get_request(request_id=1486).run()

    texts = [message["text"] for message in found.result.rows[0]["messages"]]
    assert all(len(text) == MAX_MESSAGE_TEXT + 4 for text in texts)
    assert any(f"at most {MAX_MESSAGE_TEXT:,} each" in warning for warning in found.warnings)


@pytest.mark.asyncio
async def test_short_messages_leave_room_for_one_long_reply() -> None:
    payload = notices(12, 290)
    reply = "Final answer. " + "y" * 3_486
    payload["results"][-1]["communication"] = reply

    source, _ = answering_notices(payload)

    found = await source.get_request(request_id=1486).run()

    texts = [message["text"] for message in found.result.rows[0]["messages"]]
    assert texts[-1] == reply
    assert not any(text.endswith(" ...") for text in texts)
    assert found.result.completeness == Completeness.COMPLETE


@pytest.mark.asyncio
async def test_a_cut_never_splits_a_contact_marker() -> None:
    payload = notices(1, 0)
    payload["results"][0]["communication"] = "x" * (MAX_MESSAGE_TEXT - 5) + " a@b.org later"

    source, _ = answering_notices(payload)

    found = await source.get_request(request_id=1486).run()

    text = found.result.rows[0]["messages"][0]["text"]
    assert text.endswith(" ...") and "[email" not in text


@pytest.mark.asyncio
async def test_files_beyond_the_row_cap_are_counted_as_not_listed() -> None:
    payload = notices(1, 10)
    payload["results"][0]["files"] = [1]

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api_v2/communications/":
            return httpx.Response(200, json=payload)
        if request.url.path == "/api_v2/files/":
            many = [
                {
                    "id": n,
                    "title": f"File {n}",
                    "pages": 1,
                    "ffile": f"https://cdn.muckrock.com/{n}.pdf",
                }
                for n in range(MAX_FILE_ROWS + 10)
            ]
            return httpx.Response(200, json={"next": None, "results": many})
        return default_route(request)

    source, _ = muckrock_answering(route)

    found = await source.get_request(request_id=1486).run()

    assert len(found.result.rows[0]["files"]) == MAX_FILE_ROWS
    assert found.result.completeness == Completeness.TRUNCATED
    assert any("files of 1 messages were not all listed" in warning for warning in found.warnings)
