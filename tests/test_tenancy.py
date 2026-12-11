"""The tenant context (multi-tenancy spec, rules 23 and 26): the ORM only sees the current church's rows,
fills in `church_id` on insert, and the API refuses a request with no church or an unknown one."""

from __future__ import annotations

from care_db_support import CareDbTestCase
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import StatementError

from membership_management.api.dependencies import get_members_db
from membership_management.api.jwt_auth import AuthClaims, get_current_claims
from membership_management.api.main import app
from membership_management.api.tenant import get_church_context
from membership_management.data.guests.models import Guest
from membership_management.data.members.models import Member
from membership_management.data.small_groups.models import SmallGroupMember
from membership_management.data.tenancy import NoCurrentChurchError, _current, use_church

PERMS = {"members": ["view", "all"], "smallGroups": ["view", "all"]}


class TenantContextTest(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.sur = self.other_church()
        self.ana = self.member("Ana Managua")
        with use_church(self.sur):
            self.bea = self.member("Bea Sur")

    def test_an_insert_gets_the_current_church(self) -> None:
        self.assertEqual("petra-managua", self.ana.church_id)
        self.assertEqual("petra-sur", self.bea.church_id)

    def test_reads_only_see_the_current_church(self) -> None:
        self.assertEqual(["Ana Managua"], list(self.db.scalars(select(Member.name))))
        with use_church(self.sur):
            self.assertEqual(["Bea Sur"], list(self.db.scalars(select(Member.name))))

    def test_aggregates_joins_and_subqueries_are_filtered_too(self) -> None:
        self.assertEqual(1, self.db.scalar(select(func.count()).select_from(Member)))
        self.assertEqual(1, self.db.scalar(select(func.count(Member.id))))
        in_subquery = select(Member.id).where(Member.id.in_(select(Member.id).scalar_subquery().select()))
        self.assertEqual([self.ana.id], list(self.db.scalars(in_subquery)))
        other = select(Member.id).where(Member.id == self.bea.id)
        self.assertEqual([], list(self.db.scalars(other)))

    def test_a_row_of_another_church_is_not_found_by_id(self) -> None:
        bea_id = self.bea.id  # read before expiring: reloading it under this church's RLS would find nothing
        self.db.expire_all()
        self.assertIsNone(self.db.scalar(select(Member).where(Member.id == bea_id)))

    def test_no_church_means_no_rows_and_no_inserts(self) -> None:
        token = _current.set(None)
        try:
            self.assertEqual([], list(self.db.scalars(select(Member.name))))
            with self.assertRaises(StatementError) as raised:
                self.db.add(Member(name="Nobody's"))
                self.db.flush()
            self.assertIsInstance(raised.exception.orig, NoCurrentChurchError)
        finally:
            _current.reset(token)

    def test_a_guest_in_another_church_stays_there(self) -> None:
        with use_church(self.sur):
            guest = Guest(name="Gus")
            self.db.add(guest)
            self.db.flush()
        self.assertEqual(0, self.db.scalar(select(func.count()).select_from(Guest)))
        self.assertEqual(0, self.db.scalar(select(func.count()).select_from(SmallGroupMember)))


class TenantRoutesTest(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.sur = self.other_church()
        self.ana = self.member("Ana Managua", "user-ana")
        with use_church(self.sur):
            self.bea = self.member("Bea Sur", "user-bea")
        app.dependency_overrides[get_members_db] = lambda: self.db
        self.claims = AuthClaims(sub="user-ana", church="petra-managua", roles=["admin"], perms=PERMS)
        app.dependency_overrides[get_current_claims] = lambda: self.claims
        self.client = TestClient(app)
        self.addCleanup(app.dependency_overrides.clear)
        # A request has a session of its own with an empty identity map; `session.get` answers from the
        # identity map before any query, so the shared test session must start empty too.
        self.db.expunge_all()

    def test_a_member_of_another_church_is_404(self) -> None:
        self.assertEqual(200, self.client.get(f"/members/{self.ana.id}").status_code)
        self.assertEqual(404, self.client.get(f"/members/{self.bea.id}").status_code)

    def test_the_other_church_sees_its_own_member_and_not_ours(self) -> None:
        self.claims = AuthClaims(sub="user-bea", church="petra-sur", perms=PERMS)
        self.assertEqual(200, self.client.get(f"/members/{self.bea.id}").status_code)
        self.assertEqual(404, self.client.get(f"/members/{self.ana.id}").status_code)

    def test_no_active_church_is_403(self) -> None:
        self.claims = AuthClaims(sub="user-ana", church=None, perms=PERMS)
        response = self.client.get("/members/options")
        self.assertEqual((403, "no_active_church"), (response.status_code, response.json()["code"]))
        self.assertEqual(403, self.client.get("/me").status_code)

    def test_a_church_with_no_row_is_409(self) -> None:
        self.claims = AuthClaims(sub="user-ana", church="petra-nowhere", perms=PERMS)
        response = self.client.get("/me")
        self.assertEqual((409, "church_not_set_up"), (response.status_code, response.json()["code"]))

    def test_me_has_the_church_roles_and_features(self) -> None:
        body = self.client.get("/me").json()
        self.assertEqual("user-ana", body["userId"])
        self.assertEqual(["admin"], body["roles"])
        self.assertNotIn("role", body)
        self.assertEqual({"id": "petra-managua", "timezone": "America/Managua"}, body["church"])
        self.assertEqual({"id", "name"}, set(body["member"]))
        self.assertIn("guestGroups", body["features"])
        self.assertEqual(self.ana.id, body["member"]["id"])

    def test_me_reads_the_features_and_timezone_from_the_church_row(self) -> None:
        self.claims = AuthClaims(sub="user-bea", church="petra-sur", perms=PERMS)
        body = self.client.get("/me").json()
        self.assertEqual("petra-sur", body["church"]["id"])
        self.assertFalse(body["features"]["guestGroups"])
        self.assertEqual(self.bea.id, body["member"]["id"])


class EveryTenantRouteHasTheDependencyTest(CareDbTestCase):
    def test_every_route_behind_the_jwt_sets_the_tenant(self) -> None:
        unguarded = []
        for route in app.routes:
            if not isinstance(route, APIRoute) or route.path.startswith(("/internal", "/health")):
                continue
            if route.path == "/":
                continue
            calls = {d.call for d in route.dependant.dependencies}
            if get_church_context not in calls and not _has_nested(route.dependant, get_church_context):
                unguarded.append(route.path)
        self.assertEqual([], unguarded)


def _has_nested(dependant: object, target: object) -> bool:
    return any(
        sub.call is target or _has_nested(sub, target) for sub in getattr(dependant, "dependencies", [])
    )
