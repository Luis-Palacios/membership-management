"""Unit tests for JWT verification, permission gating, small group access rules, and internal auth."""

from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import SecretStr

from membership_management.api import jwt_auth
from membership_management.api.config import api_settings
from membership_management.api.jwt_auth import (
    AuthClaims,
    get_current_claims,
    has_permission,
    require_permission,
)
from membership_management.api.routers.internal import require_internal_token
from membership_management.data.small_groups.access_rules import (
    SmallGroupScope,
    can_read_group_conversations,
    small_group_scope_for,
)


def _credentials(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


class JwtVerificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.private_key = Ed25519PrivateKey.generate()
        self.public_key = self.private_key.public_key()
        self.other_key = Ed25519PrivateKey.generate()

    def _encode(
        self,
        payload: dict[str, object],
        *,
        key: Ed25519PrivateKey | None = None,
    ) -> str:
        return jwt.encode(payload, key or self.private_key, algorithm="EdDSA")

    def _base_payload(self, **overrides: object) -> dict[str, object]:
        now = int(time.time())
        payload: dict[str, object] = {
            "sub": "user-123",
            "iss": api_settings.jwt_issuer,
            "aud": api_settings.jwt_audience,
            "iat": now,
            "exp": now + 300,
            "church": "petra-managua",
            "roles": ["leader"],
            "perms": {"smallGroups": ["view"]},
        }
        payload.update(overrides)
        return payload

    def test_valid_eddsa_token_parses_claims(self) -> None:
        token = self._encode(self._base_payload())
        with patch.object(
            jwt_auth._jwks_client,
            "get_signing_key_from_jwt",
            return_value=SimpleNamespace(key=self.public_key),
        ):
            claims = get_current_claims(_credentials(token))

        self.assertEqual("user-123", claims.sub)
        self.assertEqual("petra-managua", claims.church)
        self.assertEqual(["leader"], claims.roles)
        self.assertEqual({"smallGroups": ["view"]}, claims.perms)

    def test_expired_wrong_issuer_audience_key_or_missing_sub_returns_401(self) -> None:
        now = int(time.time())
        bad_tokens = [
            self._encode(self._base_payload(exp=now - 60)),
            self._encode(self._base_payload(iss="https://wrong-issuer.example")),
            self._encode(self._base_payload(aud="https://wrong-audience.example")),
            self._encode(self._base_payload(), key=self.other_key),
            self._encode(
                {
                    "iss": api_settings.jwt_issuer,
                    "aud": api_settings.jwt_audience,
                    "exp": now + 300,
                }
            ),
        ]
        with patch.object(
            jwt_auth._jwks_client,
            "get_signing_key_from_jwt",
            return_value=SimpleNamespace(key=self.public_key),
        ):
            for token in bad_tokens:
                with self.subTest(token=token[:16]), self.assertRaises(HTTPException) as ctx:
                    get_current_claims(_credentials(token))
                self.assertEqual(401, ctx.exception.status_code)
                self.assertEqual({"WWW-Authenticate": "Bearer"}, ctx.exception.headers)


class PermissionGatingTests(unittest.TestCase):
    def test_require_permission_is_all_of_and_fails_closed(self) -> None:
        dep = require_permission("members", "view", "all")

        full = AuthClaims(sub="u1", perms={"members": ["view", "all"]})
        self.assertIs(full, dep(full))

        partial = AuthClaims(sub="u2", perms={"members": ["view"]})
        with self.assertRaises(HTTPException) as partial_ctx:
            dep(partial)
        self.assertEqual(403, partial_ctx.exception.status_code)

        missing_perms = AuthClaims(sub="u3", roles=["admin"])
        self.assertFalse(has_permission(missing_perms, "members", "view"))
        with self.assertRaises(HTTPException) as missing_ctx:
            dep(missing_perms)
        self.assertEqual(403, missing_ctx.exception.status_code)


class SmallGroupAccessRulesTests(unittest.TestCase):
    def test_scope_requires_small_groups_view_and_respects_all(self) -> None:
        self.assertIsNone(small_group_scope_for({}, frozenset({1, 2}), member_id=10))

        full_scope = small_group_scope_for({"smallGroups": ["view", "all"]}, frozenset({1}), member_id=10)
        self.assertEqual(SmallGroupScope(full=True, group_ids=frozenset(), member_id=10), full_scope)
        self.assertIsNotNone(full_scope)
        if full_scope is not None:
            self.assertTrue(full_scope.includes(999))

        scoped = small_group_scope_for({"smallGroups": ["view"]}, frozenset({1, 2}), member_id=10)
        self.assertEqual(SmallGroupScope(full=False, group_ids=frozenset({1, 2}), member_id=10), scoped)
        self.assertIsNotNone(scoped)
        if scoped is not None:
            self.assertTrue(scoped.includes(1))
            self.assertFalse(scoped.includes(3))

    def test_can_read_group_conversations_rules(self) -> None:
        full_scope = SmallGroupScope(full=True, group_ids=frozenset(), member_id=10)
        led_scope = SmallGroupScope(full=False, group_ids=frozenset({5}), member_id=10)

        self.assertFalse(can_read_group_conversations({"smallGroups": ["view", "all"]}, full_scope, 5))
        self.assertFalse(
            can_read_group_conversations(
                {"smallGroups": ["view", "all"], "smallGroupReports": ["view"]},
                full_scope,
                5,
            )
        )
        self.assertTrue(
            can_read_group_conversations(
                {"smallGroups": ["view", "all"], "smallGroupReports": ["view", "viewObservations"]},
                full_scope,
                5,
            )
        )

        self.assertTrue(
            can_read_group_conversations(
                {"smallGroups": ["view"], "smallGroupReports": ["view"]},
                led_scope,
                5,
            )
        )
        self.assertFalse(
            can_read_group_conversations(
                {"smallGroups": ["view"], "smallGroupReports": ["view"]},
                led_scope,
                6,
            )
        )
        self.assertFalse(can_read_group_conversations({"smallGroupReports": ["view"]}, None, 5))


class InternalTokenTests(unittest.TestCase):
    def test_disabled_when_unset_returns_404(self) -> None:
        with (
            patch.object(api_settings, "internal_api_token", None),
            self.assertRaises(HTTPException) as ctx,
        ):
            require_internal_token("anything")
        self.assertEqual(404, ctx.exception.status_code)

    def test_requires_exact_token_when_configured(self) -> None:
        with patch.object(api_settings, "internal_api_token", SecretStr("ci-internal-secret")):
            with self.assertRaises(HTTPException) as missing_ctx:
                require_internal_token(None)
            self.assertEqual(401, missing_ctx.exception.status_code)

            with self.assertRaises(HTTPException) as wrong_ctx:
                require_internal_token("wrong-secret")
            self.assertEqual(401, wrong_ctx.exception.status_code)

            require_internal_token("ci-internal-secret")
