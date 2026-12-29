"""Schema of one job ledger row, checked when the ledger is read.

Decision record: docs/adr/node_disk_retention_adr.md, amendment 0.11.4. The policy reads `id`, `event`, `pid`, the path
fields and `who`/`what`/`ts` to decide which jobs still run and which dirs a job named. A row whose JSON parses but
whose field has the wrong type (an integer `id`, a string `pid`) used to be skipped by those readers, so a live job could
leave its dir unprotected. Such a row now stops the run like unparseable JSON does. Other fields are free-form: agents
add metrics to their rows. A missing `pid` stays valid (an unknown pid keeps the job running), and a relative `where`
stays valid (agents use it as a label, not a path).
"""

from __future__ import annotations

import json
import re

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from node_retention.domain.errors import LedgerRowInvalidError
from node_retention.domain.rules import FINISHED_EVENTS

_RAW_EVENT = re.compile(r'"event"\s*:\s*"([^"\\]*)"')
_RAW_ID = re.compile(r'"id"\s*:\s*"([^"\\]+)"')


class JobLedgerRow(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    id: str | None = Field(default=None, min_length=1)
    event: str | None = None
    pid: int | None = Field(default=None, ge=0)
    ts: str | None = None
    who: str | None = None
    what: str | None = None
    repo: str | None = None  # `owner/name` of the job's repository; ties the PR numbers of the row to it
    where: str | None = None
    where_fs: str | None = None
    workdir: str | None = None
    tmpdir: str | None = None

    @model_validator(mode="after")
    def _job_rows_say_what_happened(self) -> JobLedgerRow:
        if self.id is not None and self.event is None:
            raise ValueError("a row with an id needs an event")
        return self


_CHECKED = frozenset(JobLedgerRow.model_fields)


def check_row(row: dict[str, object], where: str) -> None:
    """Raise `LedgerRowInvalidError` naming `where` and the first bad field; never the field's value.

    An explicit null counts as the wrong type: no writer emits one, and a reader would skip the field.
    """
    for name in sorted(_CHECKED & row.keys()):
        if row[name] is None:
            raise LedgerRowInvalidError(where, name, "is null")
    try:
        JobLedgerRow.model_validate(row)
    except ValidationError as exc:
        first = exc.errors(include_input=False, include_url=False)[0]
        field = ".".join(str(part) for part in first["loc"]) or "id"
        # The cause is dropped on purpose: a pydantic error carries the row's content.
        raise LedgerRowInvalidError(where, field, first["msg"].lower()) from None


def parsed_object(line: str) -> dict[str, object] | None:
    """The JSON object of a ledger line, or None when the line is not one."""
    try:
        row = json.loads(line)
    except json.JSONDecodeError:
        return None
    return row if isinstance(row, dict) else None


def malformed_row_hides_no_job(line: str, ended_later: set[str]) -> bool:
    """True when dropping this malformed row cannot remove the protection of a job that may still run.

    Two proofs, as decided in docs/adr/node_disk_retention_adr.md, amendment 0.17.0:

    - the row itself is an `end` or `refused` row: without it the job only looks as if it still ran;
    - a later valid `end` or `refused` row names every job id of the row (`ended_later`).

    A line that is not JSON may hold more than one torn row, so each row in it needs its own proof. A row can be torn
    before any of its keys, so rows are counted by `{`; a brace inside a value only asks for more proof. Everything else
    (a start row without an end, an id or event that cannot be read) is not proven.
    """
    row = parsed_object(line)
    if row is not None:
        job_id = row.get("id")
        return row.get("event") in tuple(FINISHED_EVENTS) or (isinstance(job_id, str) and job_id in ended_later)
    records = max(line.count("{"), line.count('"ts"'), 1)
    events, ids = _RAW_EVENT.findall(line), _RAW_ID.findall(line)
    if len(events) >= records and all(event in FINISHED_EVENTS for event in events):
        return True
    return len(ids) >= records and all(job_id in ended_later for job_id in ids)
