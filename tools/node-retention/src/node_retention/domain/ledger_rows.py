"""Schema of one job ledger row, checked when the ledger is read.

Decision record: docs/adr/node_disk_retention_adr.md, amendment 0.11.4. The policy reads `id`, `event`, `pid`, the path
fields and `who`/`what`/`ts` to decide which jobs still run and which dirs a job named. A row whose JSON parses but
whose field has the wrong type (an integer `id`, a string `pid`) used to be skipped by those readers, so a live job could
leave its dir unprotected. Such a row now stops the run like unparseable JSON does. Other fields are free-form: agents
add metrics to their rows. A missing `pid` stays valid (an unknown pid keeps the job running), and a relative `where`
stays valid (agents use it as a label, not a path).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from node_retention.domain.errors import LedgerRowInvalidError


class JobLedgerRow(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    id: str | None = Field(default=None, min_length=1)
    event: str | None = None
    pid: int | None = Field(default=None, ge=0)
    ts: str | None = None
    who: str | None = None
    what: str | None = None
    where: str | None = None
    where_fs: str | None = None
    workdir: str | None = None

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
