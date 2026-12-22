"""X (Twitter) archive adapter (upload-x-archive.md).

Parses ``tweets.js`` and, for large accounts, ``tweets-part1.js``, ``tweets-part2.js``, … (each a
JSON array behind a ``window.YTD.tweets.partN =`` assignment) into `ParsedTextRecord`s. The archive
is the subject's own, except what they passed on: the text after ``RT @``/``MT @`` and a manual
``"@handle: …"`` quote are someone else's. Those are removed; a tweet that is nothing else is
third-party → `is_subject_authored=False` (dropped by the M1.2 gate). method=upload, platform=x.
(Quote tweets carry only the user's own added text in ``full_text`` → authored.)
"""

import json
import re
from collections.abc import Iterable, Iterator
from datetime import datetime
from typing import Any

from app.ingestion.base import Method, ParsedTextRecord, Platform
from app.ingestion.bundle import limit_values, read_members

_RETWEET = re.compile(r"\b(?:RT|MT):?\s?@\w", re.IGNORECASE)
_QUOTED_TWEET = re.compile(r"""["“]@\w{1,15}:[^"”]*(?:["”]|$)""")
_X_DATE_FORMAT = "%a %b %d %H:%M:%S %z %Y"  # e.g. "Wed Jan 15 12:34:56 +0000 2023"


def _parse_date(raw: str) -> datetime | None:
    try:
        return datetime.strptime(raw, _X_DATE_FORMAT)
    except ValueError:
        return None


def _strip_js_wrapper(raw: str) -> list[dict[str, Any]]:
    """Drop the ``window.YTD.tweets.partN =`` prefix and parse the JSON array."""
    equals = raw.find("=")
    payload = raw[equals + 1 :] if equals != -1 else raw
    parsed: list[dict[str, Any]] = json.loads(payload)
    return parsed


class XArchiveAdapter:
    """Reads an X archive; yields one record per tweet (retweets marked third-party)."""

    platform: Platform = "x"
    method: Method = "upload"

    def __init__(self, archive: bytes) -> None:
        self._archive = archive

    def parse(self) -> Iterable[ParsedTextRecord]:
        return self._records()

    def _records(self) -> Iterator[ParsedTextRecord]:
        for _name, content in read_members("x", self._archive):
            limit_values(content, (b",", b"{", b"["))
            for entry in _strip_js_wrapper(content.decode("utf-8")):
                tweet = entry.get("tweet", entry)
                text: str = tweet.get("full_text") or tweet.get("text") or ""
                if not text.strip():
                    continue
                own_text = _RETWEET.split(_QUOTED_TWEET.sub(" ", text), maxsplit=1)[0].strip()
                yield ParsedTextRecord(
                    text=own_text or text,
                    posted_at=_parse_date(tweet.get("created_at", "")),
                    is_subject_authored=bool(own_text),
                )
