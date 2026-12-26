"""What the chat server raises."""

from __future__ import annotations


class ChatError(Exception):
    """A request the server refused. `error` is the code a client gets, `status` the HTTP status."""

    def __init__(self, error: str, status: int) -> None:
        super().__init__(error)
        self.error = error
        self.status = status


class SeqConflictError(Exception):
    """Someone else appended first. The caller reads what they wrote and decides again."""


class DuplicateRecordError(Exception):
    """An approval or question id that some thread already uses."""

    def __init__(self, record_id: str) -> None:
        super().__init__(record_id)
        self.record_id = record_id
