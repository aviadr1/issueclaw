"""Errors about one record, carrying a fixed code that is always safe to publish."""


class RecordError(ValueError):
    """`reason` is a constant chosen in code; the message may never leave the process."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
