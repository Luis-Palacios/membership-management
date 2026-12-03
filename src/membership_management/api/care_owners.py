"""Who may own a care (care spec rules 24 and 27): the users auth-server says hold `care: view`, cached for a
minute per process so the owner picker and the owner checks don't each ask. Never called inside a database
transaction (the routes release theirs first)."""

import logging
import threading
import time

from membership_management.notifications.auth_server import AuthServerUnavailable, users_with_permissions

logger = logging.getLogger(__name__)

CACHE_SECONDS = 60.0
CARE_VIEW = "care:view"

_lock = threading.Lock()
_cached: tuple[float, frozenset[str]] | None = None


class OwnersUnavailableError(Exception):
    """auth-server couldn't say who holds `care: view` (unreachable, not configured, unreadable): 503."""


def clear_cache() -> None:
    global _cached
    with _lock:
        _cached = None


def care_view_user_ids() -> frozenset[str]:
    """The ids of the users holding `care: view` (banned ones left out by auth-server)."""
    global _cached
    now = time.monotonic()
    with _lock:
        if _cached is not None and now - _cached[0] < CACHE_SECONDS:
            return _cached[1]
    try:
        ids = frozenset(users_with_permissions([CARE_VIEW]))
    except (AuthServerUnavailable, RuntimeError, KeyError, ValueError, TypeError) as exc:
        logger.warning("care owners: auth-server could not be asked (%s)", type(exc).__name__)
        raise OwnersUnavailableError from exc
    with _lock:
        _cached = (now, ids)
    return ids
