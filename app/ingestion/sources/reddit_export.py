"""Reddit 'request my data' export adapter (upload-reddit-export.md).

Parses ``comments.csv`` + ``posts.csv`` from an upload bundle into `ParsedTextRecord`s. The export
is the subject's own, except the passages they quoted: a line starting with ``>`` is Reddit's markup
for someone else's words, so it is removed, and a comment that is nothing but a quote is third-party
(`is_subject_authored=False`, dropped by the M1.2 gate). Conforms to the `SourceAdapter` port;
method=upload, platform=reddit.
"""

import csv
import io
import re
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime

from app.ingestion.base import Method, ParsedTextRecord, Platform
from app.ingestion.bundle import limit_values, read_members

# Per member, the columns that hold what the user wrote.
_TEXT_FIELDS: dict[str, tuple[str, ...]] = {
    "comments.csv": ("body",),
    "posts.csv": ("title", "body"),
}
# A quoted line, raw or HTML-escaped. `>!` is not one: it opens a spoiler, the user's own text.
_QUOTED_LINE = re.compile(r"^[ \t]*(?:>|&gt;)(?!!).*$", re.MULTILINE)


def _parse_date(raw: str) -> datetime | None:
    """Reddit stamps are ``2023-01-15 12:34:56 UTC`` (or ISO); best-effort → tz-aware UTC."""
    cleaned = raw.strip().removesuffix(" UTC").strip()
    if not cleaned:
        return None
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _cell(row: list[str], column: int | None) -> str:
    """The row's value in `column`; empty if the column is absent or the row is cut short."""
    return row[column] if column is not None and column < len(row) else ""


class RedditExportAdapter:
    """Reads a Reddit export; yields one record per comment and post."""

    platform: Platform = "reddit"
    method: Method = "upload"

    def __init__(self, archive: bytes) -> None:
        self._archive = archive

    def parse(self) -> Iterable[ParsedTextRecord]:
        return self._records()

    def _records(self) -> Iterator[ParsedTextRecord]:
        for name, content in read_members("reddit", self._archive):
            limit_values(content, (b",", b"\n"))
            text = content.decode("utf-8-sig")  # a spreadsheet re-save adds a byte-order mark
            # Not DictReader: it builds every column for every row, so a header with a million
            # columns would make each two-byte row cost a million steps.
            rows = csv.reader(io.StringIO(text, newline=""))
            header = next(rows, [])
            text_columns = [header.index(field) for field in _TEXT_FIELDS[name] if field in header]
            date_column = header.index("date") if "date" in header else None
            for row in rows:
                body = " ".join(part for column in text_columns if (part := _cell(row, column)))
                if not body.strip():
                    continue
                own_text = _QUOTED_LINE.sub("", body).strip()
                yield ParsedTextRecord(
                    text=own_text or body,
                    posted_at=_parse_date(_cell(row, date_column)),
                    is_subject_authored=bool(own_text),
                )
