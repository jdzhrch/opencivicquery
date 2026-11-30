"""Shared request and filter helpers for fixed public archive pages."""

import hashlib
import json
import re
import unicodedata
from datetime import date

from opencivicquery.sources.base import SourceError, SourceQueryError
from opencivicquery.sources.http import FixedHostClient

MAX_TEXT_LENGTH = 200
_WORD = re.compile(r"[^\W_]+")
_STATUS_ONLY = frozenset({404, 429, 500})


class ArchiveStructureError(SourceQueryError):
    """A public archive response lacks the structure needed for a complete answer."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="SOURCE_ERROR")


def archive_date(argument: str, value: str) -> date:
    try:
        if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return date.fromisoformat(value)
    except ValueError:
        pass
    raise SourceQueryError(f"Give {argument} as a calendar date in YYYY-MM-DD.", argument=argument)


def archive_text(argument: str, value: str) -> str:
    normalized = " ".join(value.split()) if isinstance(value, str) else ""
    if (
        not 1 <= len(normalized) <= MAX_TEXT_LENGTH
        or len(value) > MAX_TEXT_LENGTH
        or any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in normalized)
    ):
        raise SourceQueryError(
            f"Give {argument} as 1 to {MAX_TEXT_LENGTH} plain text characters.", argument=argument
        )
    return normalized


def search_words(text: str | None, *, argument: str = "text") -> set[str]:
    if text is None:
        return set()
    words = set(normalized_words(text).split())
    if not words:
        raise SourceQueryError(f"Give at least one search word in {argument}.", argument=argument)
    return words


def matches_words(title: str, words: set[str]) -> bool:
    return not words or words.issubset(_WORD.findall(title.casefold()))


def normalized_words(text: str) -> str:
    return " ".join(_WORD.findall(text.casefold()))


def describe_range(start: str | int | None, end: str | int | None) -> str:
    if start is not None and end is not None:
        return f"{start} to {end}"
    if start is not None:
        return f"from {start}"
    if end is not None:
        return f"through {end}"
    return ""


def describe_match(text: str | None) -> str:
    return f"matching {json.dumps(text, ensure_ascii=False)}" if text is not None else ""


def validate_limit(limit: int, maximum: int) -> None:
    if type(limit) is not int or not 1 <= limit <= maximum:
        raise SourceQueryError(f"Give a limit from 1 to {maximum}.", argument="limit")


async def read_archive(
    http: FixedHostClient, url: str, accept: str, *, allow_missing: bool = False
) -> str | None:
    status, content = await http.send(
        "GET", url, headers={"Accept": accept}, skip_body_statuses=_STATUS_ONLY
    )
    if status == 404 and allow_missing:
        return None
    if status != 200:
        raise SourceQueryError(
            f"The {http.source_name} could not complete the request (HTTP {status}).",
            code="SOURCE_UNAVAILABLE",
            http_status=status,
        )
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SourceError(f"The {http.source_name} returned text that is not UTF-8") from exc


def schema_hash(kind: str, fields: tuple[str, ...]) -> str:
    return hashlib.sha256(
        json.dumps({"kind": kind, "fields": list(fields)}, separators=(",", ":")).encode()
    ).hexdigest()
