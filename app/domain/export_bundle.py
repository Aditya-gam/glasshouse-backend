"""The export bundle's format: a zip of JSON files with a plain-text guide (W5). In memory, no IO.

JSON because the right to portability asks for a structured, machine-readable format; the guide is
for the person who opens it. `EXPORT_VERSION` names the layout and changes with it.
"""

import io
import zipfile
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic_core import to_json

EXPORT_VERSION = "export_v1"
Row = dict[str, Any]

_GUIDE = """\
GLASSHOUSE DATA EXPORT

This archive holds the data Glasshouse stores about you. Every .json file is plain text.
Times are in UTC. The same id always refers to the same record, in every file.

FILES
  summary.json       When this export was made and how many records it holds.
  account.json       Your account, settings, connected accounts and consent history.
  imports.json       Each time you added data, from which platform, and how many posts were kept.
  content.json       Your posts and comments, as stored.
  inferences.json    What the audit inferred about you: the ranked candidates, the evidence for
                     each one, and your answers.
  remediations.json  Suggested edits and their measured effect. Nothing was changed for you.
  runs.json          Each audit, import and export you started.

READING THE NUMBERS
  calibrated_reliability   How often a result like this one was right in our benchmark, from 0
                           to 1. Empty means there is no benchmark figure for it.
  attempts                 How often a second model tried to work the value out from your posts,
                           before a suggested edit and again after it.
  found_before             In how many of those attempts it found the value before the edit.
  found_after              The same after the edit.

SPECIAL-CATEGORY DATA
  Birthplace is special-category data. It is included only while your consent for it is active.
  Without that consent:
  - "special_category_withheld" is true on a birthplace record, and its value, your answer, its
    evidence and any suggested edit are left out.
  - "explanation_withheld" is true on every inference, and the written explanations are left out,
    because an explanation of another result can mention your birthplace.
  To get them, give that consent in your account settings and request a new export.

CONTENT THAT HAS BEEN DELETED
  Your posts are deleted when their retention period ends ("expires_at" in content.json). The
  findings stay. A quote ("span"), an explanation or a suggested rewrite that is empty was deleted
  with the post it came from.
  "retention" in account.json is your chosen setting. "discard" is saved but not applied yet: until
  it is, your posts are deleted when their retention period ends, like with "retain".

NOT INCLUDED
  Encryption keys, and the access tokens of connected accounts: they are credentials.
  Search vectors and duplicate-check codes: they are computed from the posts in content.json.
  The models' own confidence scores: they are not a reliable measure.
  Technical measurements of each run, such as its duration.
  The security log of consent changes and exports: account.json has your full consent history.
"""


@dataclass(frozen=True)
class ExportData:
    """What the bundle holds besides the posts, decrypted and with withheld values removed."""

    account: Row
    imports: list[Row]
    inferences: list[Row]
    candidates: list[Row]
    evidence: list[Row]
    remediations: list[Row]
    runs: list[Row]
    includes_special_category: bool

    def counts(self, *, items: int) -> dict[str, int]:
        """Record counts for the summary and the audit event — never content."""
        return {
            "imports": len(self.imports),
            "items": items,
            "inferences": len(self.inferences),
            "remediations": len(self.remediations),
            "consents": len(self.account["consent_history"]),
            "runs": len(self.runs),
            "special_category_withheld": sum(
                bool(row["special_category_withheld"])
                for row in (*self.inferences, *self.remediations)
            ),
        }


def _nest(parents: list[Row], children: dict[str, list[Row]]) -> list[Row]:
    """Attach each child list to its inference, dropping the now-redundant parent id."""
    grouped: dict[str, dict[Any, list[Row]]] = {}
    for name, rows in children.items():
        by_parent: dict[Any, list[Row]] = defaultdict(list)
        for row in rows:
            by_parent[row["inference_id"]].append(
                {key: value for key, value in row.items() if key != "inference_id"}
            )
        grouped[name] = by_parent
    return [
        {**parent, **{name: rows.get(parent["id"], []) for name, rows in grouped.items()}}
        for parent in parents
    ]


class BundleWriter:
    """Renders the archive. Only its compressed form accumulates, so posts can be added in pages."""

    def __init__(self, generated_at: datetime) -> None:
        self._generated_at = generated_at
        self._buffer = io.BytesIO()
        self._archive = zipfile.ZipFile(self._buffer, "w", zipfile.ZIP_DEFLATED)
        self._archive.writestr("README.txt", _GUIDE)

    @contextmanager
    def content(self) -> Iterator[Callable[[list[Row]], None]]:
        """Write `content.json` through the function this yields, one page of posts per call."""
        entry_info = zipfile.ZipInfo("content.json", self._generated_at.timetuple()[:6])
        entry_info.compress_type = zipfile.ZIP_DEFLATED
        # zip64 has to be chosen up front, because the size of a streamed file isn't known yet.
        with self._archive.open(entry_info, "w", force_zip64=True) as entry:
            separator = b"["

            def add_page(posts: list[Row]) -> None:
                nonlocal separator
                for post in posts:
                    # JSON escapes line breaks inside strings, so this indents structure only.
                    body = to_json(post, indent=2).replace(b"\n", b"\n  ")
                    entry.write(separator + b"\n  " + body)
                    separator = b","

            yield add_page
            entry.write(b"[]" if separator == b"[" else b"\n]")

    def finish(self, data: ExportData, *, counts: dict[str, int]) -> bytes:
        """Add the remaining files and return the archive."""
        files: dict[str, object] = {
            "account.json": data.account,
            "imports.json": data.imports,
            "inferences.json": _nest(
                data.inferences, {"candidates": data.candidates, "evidence": data.evidence}
            ),
            "remediations.json": data.remediations,
            "runs.json": data.runs,
            "summary.json": {
                "format": EXPORT_VERSION,
                "generated_at": self._generated_at,
                "special_category_included": data.includes_special_category,
                "counts": counts,
            },
        }
        for name, content in files.items():
            self._archive.writestr(name, to_json(content, indent=2))
        self._archive.close()
        return self._buffer.getvalue()
