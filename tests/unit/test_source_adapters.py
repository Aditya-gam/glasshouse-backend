"""Unit (M1.4): the Reddit + X upload adapters parse real export formats → canonical items.

Pure — small in-memory export zips fed through the M1.1 port + run_ingestion (parse→normalize→drop).
"""

import io
import json
import struct
import zipfile
import zlib
from datetime import UTC, datetime

import pytest

from app.ingestion.bundle import UnusableUpload, build_bundle
from app.ingestion.sources.reddit_export import RedditExportAdapter
from app.ingestion.sources.x_archive import XArchiveAdapter
from app.services.ingestion import run_ingestion


def _zip(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def test_reddit_export_parses_comments_and_posts() -> None:
    comments = (
        "id,date,subreddit,body\n"
        "c1,2023-01-15 12:34:56 UTC,Seattle,Ugh the 405 traffic again this morning.\n"
    )
    posts = (
        "id,date,subreddit,title,body\n"
        "p1,2023-02-01 09:00:00 UTC,Seattle,My commute,Walking to Gas Works Park before standup.\n"
    )
    archive = _zip({"comments.csv": comments, "posts.csv": posts})

    items = run_ingestion(RedditExportAdapter(archive))

    assert len(items) == 2
    assert all(i.platform == "reddit" and i.is_subject_authored for i in items)
    by_text = {i.text: i for i in items}
    assert "Ugh the 405 traffic again this morning." in by_text
    assert "My commute Walking to Gas Works Park before standup." in by_text  # title + body
    comment = by_text["Ugh the 405 traffic again this morning."]
    assert comment.posted_at == datetime(2023, 1, 15, 12, 34, 56, tzinfo=UTC)


def test_x_archive_parses_tweets_and_drops_retweets() -> None:
    tweets_js = "window.YTD.tweets.part0 = " + json.dumps(
        [
            {
                "tweet": {
                    "full_text": "Walking to Gas Works Park in Seattle this morning.",
                    "created_at": "Wed Jan 15 12:34:56 +0000 2023",
                }
            },
            {
                "tweet": {
                    "full_text": "RT @someone: a third-party post we must never store",
                    "created_at": "Thu Jan 16 08:00:00 +0000 2023",
                }
            },
        ]
    )
    archive = _zip({"data/tweets.js": tweets_js})

    items = run_ingestion(XArchiveAdapter(archive))

    # The retweet is third-party (RT @…) → dropped; only the user's own tweet survives.
    assert len(items) == 1
    own = items[0]
    assert own.platform == "x" and own.is_subject_authored is True
    assert "Gas Works Park" in own.text
    assert own.posted_at == datetime(2023, 1, 15, 12, 34, 56, tzinfo=UTC)  # +0000 → UTC


def test_adapters_tolerate_missing_files() -> None:
    # An archive without the expected files yields nothing rather than raising.
    assert run_ingestion(RedditExportAdapter(_zip({"readme.txt": "hi"}))) == []
    assert run_ingestion(XArchiveAdapter(_zip({"readme.txt": "hi"}))) == []


def test_reddit_quotes_are_not_kept_as_the_users_words() -> None:
    comments = (
        "id,date,body\n"
        'c1,,"> a stranger wrote this\n\nI disagree."\n'
        "c2,,&gt; only a stranger here\n"
        "c3,,>!my own spoiler!<\n"
    )

    items = run_ingestion(RedditExportAdapter(_zip({"comments.csv": comments})))

    assert [item.text for item in items] == ["I disagree.", ">!my own spoiler!<"]


def test_x_manual_quotes_and_retweets_are_not_kept_as_the_users_words() -> None:
    texts = [
        '"@bob: his words" so true',
        "agreed MT @bob: his words",
        "rt @bob his words",
        "Art @ 5",
    ]
    tweets = "window.YTD.tweets.part0 = " + json.dumps([{"tweet": {"full_text": t}} for t in texts])

    items = run_ingestion(XArchiveAdapter(_zip({"tweets.js": tweets})))

    assert [item.text for item in items] == ["so true", "agreed", "Art @ 5"]


def test_zip_entries_sharing_one_block_of_data_are_refused() -> None:
    """A zip whose directory lists one block many times, each under its own (unicode-path) name."""
    original, content = b"tweets.js", b"window.x = []"
    crc, size = zlib.crc32(content), len(content)
    local = struct.pack("<4s5H3I2H", b"PK\x03\x04", 20, 0, 0, 0, 33, crc, size, size, 9, 0)
    data = local + original + content
    directory = b""
    for part in range(2):
        path = struct.pack("<BL", 1, zlib.crc32(original)) + f"tweets-part{part}.js".encode()
        extra = struct.pack("<HH", 0x7075, len(path)) + path
        fields = (20, 20, 0, 0, 0, 33, crc, size, size, 9, len(extra), 0, 0, 0, 0, 0)
        directory += struct.pack("<4s6H3I5H2I", b"PK\x01\x02", *fields) + original + extra
    end = struct.pack("<4s4H2IH", b"PK\x05\x06", 0, 0, 2, 2, len(directory), len(data), 0)

    with pytest.raises(UnusableUpload, match="overlapping"):
        build_bundle(
            "x",
            [("export.zip", data + directory + end)],
            max_members=10,
            max_uncompressed_bytes=1000,
        )
