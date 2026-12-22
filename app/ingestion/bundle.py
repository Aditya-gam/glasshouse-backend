"""Upload bundle — untrusted export files in, one small zip of just the needed members out (D3).

An upload is either the loose files the browser extracted or the platform's own zip. Both become the
same thing: a zip holding only the members an adapter reads, under their fixed names. Everything
else in the export (direct messages, other people's content, the original filenames) is left behind
before anything is stored.

Every byte is hostile until proven otherwise: nothing is written to disk, members are matched by
exact basename and never used as paths, and the number of members and the bytes they inflate to are
both limited while reading. Error messages are fixed strings — never a filename, never content.
"""

import io
import re
import zipfile
from collections.abc import Iterator, Sequence
from contextlib import closing
from typing import IO, Literal

UploadPlatform = Literal["reddit", "x"]

# Exact basenames. A suffix match would also accept `saved_posts.csv` or `deleted-tweets.js`.
_MEMBER_NAMES: dict[UploadPlatform, re.Pattern[str]] = {
    "reddit": re.compile(r"(?:comments|posts)\.csv"),
    "x": re.compile(r"tweets(?:-part(?P<part>[0-9]{1,4}))?\.js"),
}
_ZIP_MAGIC = b"PK\x03\x04"
_CENTRAL_ENTRY_MAGIC = b"PK\x01\x02"
# zipfile inflates these in bounded steps; for bzip2 and LZMA it would inflate a chunk whole.
_SAFE_COMPRESSION = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})
_CHUNK_BYTES = 64 * 1024
# Parsed values cost up to ~100x their bytes in memory. Real exports hold under 6M per 100 MB.
_MAX_VALUES = 10_000_000
# Every value follows one of these, so counting them bounds the parser before it runs.
_SEPARATORS: dict[UploadPlatform, tuple[bytes, ...]] = {
    "reddit": (b",", b"\n"),
    "x": (b",", b"{", b"["),
}


class UnusableUpload(ValueError):
    """The upload is not an export we can read; mapped to 422. The message is safe to show."""


class UploadTooLarge(ValueError):
    """The upload exceeds a size or member limit; mapped to 413. The message is safe to show."""


def _member_name(platform: UploadPlatform, path: str) -> str | None:
    """The allow-listed name this file or zip entry stands for, or None if it is not needed."""
    basename = path.replace("\\", "/").rpartition("/")[2]
    return basename if _MEMBER_NAMES[platform].fullmatch(basename) else None


def _part_order(platform: UploadPlatform, name: str) -> tuple[int, str]:
    """Sort key: `tweets.js`, then its parts by number (part2 before part10)."""
    match = _MEMBER_NAMES[platform].fullmatch(name)
    part = match.groupdict().get("part") if match else None
    return int(part) if part else 0, name


def _zip_members(
    platform: UploadPlatform, data: bytes, *, max_members: int
) -> Iterator[tuple[str, IO[bytes]]]:
    # Counted before zipfile parses the directory: it builds an object per entry, and every entry
    # starts with this marker, so the count can only overestimate.
    if data.count(_CENTRAL_ENTRY_MAGIC) > max_members:
        raise UploadTooLarge("The archive holds too many files.")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        # Thousands of entries can share one block of data, to be unpacked once per entry. zipfile
        # refuses other overlaps but only warns about this one, printing the entry's filename.
        if len({info.header_offset for info in entries}) < len(entries):
            raise UnusableUpload("The archive contains overlapping files.")
        for info in entries:
            name = _member_name(platform, info.filename)
            if name is None:
                continue
            if info.compress_type not in _SAFE_COMPRESSION:
                raise UnusableUpload("The archive uses an unsupported compression method.")
            yield name, archive.open(info)


def _members(
    platform: UploadPlatform, filename: str, data: bytes, *, max_members: int
) -> Iterator[tuple[str, IO[bytes]]]:
    name = _member_name(platform, filename)
    if name is not None:
        yield name, io.BytesIO(data)
    elif data.startswith(_ZIP_MAGIC):
        yield from _zip_members(platform, data, max_members=max_members)
    else:
        raise UnusableUpload("The upload contains a file that is not part of this export.")


def build_bundle(
    platform: UploadPlatform,
    uploads: Sequence[tuple[str, bytes]],
    *,
    max_members: int,
    max_uncompressed_bytes: int,
) -> bytes:
    """Reduce the uploaded files (`(filename, content)`) to one zip of the needed members.

    CPU-bound; call it off the event loop. Raises `UploadTooLarge` past a limit and `UnusableUpload`
    for anything that is not a readable export of `platform`.
    """
    output = io.BytesIO()
    seen: set[str] = set()
    remaining = max_uncompressed_bytes
    try:
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as bundle:
            for filename, data in uploads:
                for name, source in _members(platform, filename, data, max_members=max_members):
                    if name in seen:
                        raise UnusableUpload("The upload contains the same file twice.")
                    seen.add(name)
                    with closing(source), bundle.open(name, "w") as target:
                        while chunk := source.read(_CHUNK_BYTES):
                            remaining -= len(chunk)
                            if remaining < 0:
                                raise UploadTooLarge("The export is too large once unpacked.")
                            target.write(chunk)
    except (UnusableUpload, UploadTooLarge):
        raise
    except Exception as exc:  # zipfile raises a dozen unrelated types on a damaged or hostile file
        raise UnusableUpload("The archive is damaged, encrypted or not a zip file.") from exc
    if not seen:
        raise UnusableUpload("No file from this platform's export was found in the upload.")
    return output.getvalue()


def read_members(platform: UploadPlatform, archive: bytes) -> Iterator[tuple[str, bytes]]:
    """The needed members of `archive` as `(name, content)`, in reading order.

    Raises `UploadTooLarge` before handing out a member that would take the whole export past
    `_MAX_VALUES`, so the parsers' memory is bounded however the values are spread over members.
    """
    values = 0
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        paths = {
            name: path
            for path in bundle.namelist()
            if (name := _member_name(platform, path)) is not None
        }
        for name in sorted(paths, key=lambda member: _part_order(platform, member)):
            content = bundle.read(paths[name])
            values += sum(content.count(separator) for separator in _SEPARATORS[platform])
            if values > _MAX_VALUES:
                raise UploadTooLarge("The export holds too many values.")
            yield name, content
