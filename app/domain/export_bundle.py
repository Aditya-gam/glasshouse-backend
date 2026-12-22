"""The export bundle's format: a zip of JSON files with a plain-text guide (W5). Pure, no IO.

JSON because the right to portability asks for a structured, machine-readable format; the guide is
for the person who opens it. `EXPORT_VERSION` names the layout and changes with it.
"""

import io
import zipfile
from collections import defaultdict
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
  value_recovered_before   Whether a second model could still work the value out from your posts,
  value_recovered_after    before and after a suggested edit.
  significant              Whether the edit made a larger difference than chance would.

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
    """Everything the bundle holds, already decrypted and with withheld values removed."""

    account: Row
    imports: list[Row]
    items: list[Row]
    inferences: list[Row]
    candidates: list[Row]
    evidence: list[Row]
    remediations: list[Row]
    runs: list[Row]
    includes_special_category: bool

    def counts(self) -> dict[str, int]:
        """Record counts for the summary and the audit event — never content."""
        return {
            "imports": len(self.imports),
            "items": len(self.items),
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


def build_bundle(data: ExportData, *, generated_at: datetime) -> bytes:
    """Render the archive in memory."""
    files: dict[str, object] = {
        "summary.json": {
            "format": EXPORT_VERSION,
            "generated_at": generated_at,
            "special_category_included": data.includes_special_category,
            "counts": data.counts(),
        },
        "account.json": data.account,
        "imports.json": data.imports,
        "content.json": data.items,
        "inferences.json": _nest(
            data.inferences, {"candidates": data.candidates, "evidence": data.evidence}
        ),
        "remediations.json": data.remediations,
        "runs.json": data.runs,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("README.txt", _GUIDE)
        for name, content in files.items():
            archive.writestr(name, to_json(content, indent=2))
    return buffer.getvalue()
