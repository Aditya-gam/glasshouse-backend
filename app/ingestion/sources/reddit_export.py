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
from app.ingestion.bundle import read_members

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
            text = content.decode("utf-8-sig")  # a spreadsheet re-save adds a byte-order mark
            for row in csv.DictReader(io.StringIO(text, newline="")):
                body = " ".join(part for field in _TEXT_FIELDS[name] if (part := row.get(field)))
                if not body.strip():
                    continue
                own_text = _QUOTED_LINE.sub("", body).strip()
                yield ParsedTextRecord(
                    text=own_text or body,
                    posted_at=_parse_date(row.get("date") or ""),
                    is_subject_authored=bool(own_text),
                )
