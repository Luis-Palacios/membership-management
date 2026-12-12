"""Unit tests for the per-user moving-window rate limiter dependency."""

from __future__ import annotations

import unittest

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from membership_management.api import rate_limit as rate_limit_module
from membership_management.api.jwt_auth import AuthClaims, get_current_claims
from membership_management.api.rate_limit import rate_limit


class RateLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        rate_limit_module._storage.reset()
        self.claims = AuthClaims(sub="user-1", church="petra-managua")

        app = FastAPI()
        app.dependency_overrides[get_current_claims] = lambda: self.claims

        @app.get("/a", dependencies=[Depends(rate_limit("2/minute", scope="test_a"))])
        def route_a() -> dict[str, bool]:
            return {"ok": True}

        @app.get("/b", dependencies=[Depends(rate_limit("2/minute", scope="test_b"))])
        def route_b() -> dict[str, bool]:
            return {"ok": True}

        self.client = TestClient(app)

    def tearDown(self) -> None:
        rate_limit_module._storage.reset()

    def test_limits_per_user_and_scope_with_headers(self) -> None:
        first = self.client.get("/a")
        self.assertEqual(200, first.status_code)
        self.assertEqual("2", first.headers["RateLimit-Limit"])
        self.assertEqual("1", first.headers["RateLimit-Remaining"])
        self.assertGreaterEqual(int(first.headers["RateLimit-Reset"]), 1)

        second = self.client.get("/a")
        self.assertEqual(200, second.status_code)
        self.assertEqual("0", second.headers["RateLimit-Remaining"])

        third = self.client.get("/a")
        self.assertEqual(429, third.status_code)
        self.assertEqual("2", third.headers["RateLimit-Limit"])
        self.assertEqual("0", third.headers["RateLimit-Remaining"])
        self.assertGreaterEqual(int(third.headers["Retry-After"]), 1)

        # Another scope for the same user has its own counter.
        other_scope = self.client.get("/b")
        self.assertEqual(200, other_scope.status_code)
        self.assertEqual("1", other_scope.headers["RateLimit-Remaining"])

        # Another user has their own counter on scope A.
        self.claims = AuthClaims(sub="user-2", church="petra-managua")
        other_user = self.client.get("/a")
        self.assertEqual(200, other_user.status_code)
        self.assertEqual("1", other_user.headers["RateLimit-Remaining"])
