"""Errors of the prayer request services; `api/routers/prayer_requests.py` maps each to HTTP."""


class PrayerNotFoundError(Exception):
    """No such request, or one outside the caller's audience (rule 19: the same 404)."""


class PrayerGroupNotFoundError(Exception):
    """The small group doesn't exist, or the caller can't add requests for it."""


class PrayerUpdateNotFoundError(Exception):
    """No such update, or one on a request the caller can't open."""


class PrayerInvalidError(Exception):
    """A field is wrong: `code` is the name staff-app tells apart, `message` the 422 `detail`."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class PrayerConflictError(Exception):
    """The request's state doesn't allow this (409)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class PrayerForbiddenError(Exception):
    """The caller sees the request but may not do this (403)."""

    def __init__(self, message: str = "You can't change this prayer request.") -> None:
        super().__init__(message)
        self.message = message
