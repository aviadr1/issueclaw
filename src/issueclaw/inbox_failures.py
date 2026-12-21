"""Remember records that keep failing, so an old failure cannot drown out a new one.

History lives beside the receipts in the committed replay checkpoint. A failure is
loud until its third attempt with the same reason. It is then parked: still pending,
never marked as synced, retried daily or as soon as the record changes again.
"""

from datetime import datetime, timedelta
from typing import Self

import httpx
from pydantic import BaseModel, Field

from issueclaw.record_errors import RecordError

PARK_AFTER = 3
# Quick edits retry a record several times in one run. Those count as one attempt, or
# it could be parked before any run had reported it.
SEPARATE_ATTEMPT_AFTER = timedelta(minutes=30)
# An hour short of a day, so a daily retry does not drift past its hourly slot.
RETRY_PARKED_AFTER = timedelta(hours=23)
# More parked records than this means the mirror is broken, not the records.
MAX_PARKED = 20


class Failure(BaseModel):
    generation: int = Field(gt=0)
    reason: str
    attempts: int = Field(gt=0)
    first_failed_at: datetime
    last_failed_at: datetime

    @classmethod
    def after(
        cls, previous: Self | None, generation: int, reason: str, now: datetime
    ) -> Self:
        """A different reason is a new failure and must be loud again."""
        same = previous if previous and previous.reason == reason else None
        if same and now - same.last_failed_at < SEPARATE_ATTEMPT_AFTER:
            return same.model_copy(update={"generation": generation})
        return cls(
            generation=generation,
            reason=reason,
            attempts=same.attempts + 1 if same else 1,
            first_failed_at=same.first_failed_at if same else now,
            last_failed_at=now,
        )

    @property
    def parked(self) -> bool:
        return self.attempts >= PARK_AFTER

    def rests(self, generation: int, now: datetime) -> bool:
        """Whether this attempt should be skipped without asking Linear."""
        return (
            self.parked
            and generation <= self.generation
            and now - self.last_failed_at < RETRY_PARKED_AFTER
        )


def is_source_outage(error: Exception) -> bool:
    """Linear or its credentials failed, not the record. Never park these."""
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        return status in (401, 403, 429) or status >= 500
    return isinstance(error, (TimeoutError, httpx.TransportError))


def reason_code(error: Exception) -> str:
    """A fixed code. Error messages can hold source content and are never used."""
    if isinstance(error, RecordError):
        return error.reason
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, httpx.HTTPStatusError):
        return f"linear_http_{error.response.status_code}"
    if isinstance(error, httpx.TransportError):
        return "linear_unreachable"
    return f"unexpected_{type(error).__name__}"
