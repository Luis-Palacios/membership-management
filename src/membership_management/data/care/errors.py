"""Errors shared by the care log's services (kept apart so the conversation service and the entry service
can use them without importing each other)."""


class CareLogInvalidError(Exception):
    """A field is wrong: `code` is the name staff-app tells apart, `message` the 422 `detail`."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class EntryGoneError(Exception):
    """The entry was deleted while the caller was working on it: a 404."""
