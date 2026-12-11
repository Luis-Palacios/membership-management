"""Row Level Security (multi-tenancy spec, rules 26-28), tested for real: these run as the application role
(CARE_TEST_DATABASE_URL must be a role without BYPASSRLS that owns nothing), so what the database filters
is what is checked, not what the ORM adds on top."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from care_db_support import CareDbTestCase
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from membership_management.data.database import MemberManagementBase
from membership_management.data.outbox.models import OutboxEvent
from membership_management.data.rls import NO_RLS_TABLES, POLICY_CONDITION, POLICY_NAME, rls_bypass_reason
from membership_management.data.tenancy import _current, use_church

# How `pg_policies` renders data/rls.py's POLICY_CONDITION (Postgres adds the casts).
RENDERED_CONDITION = "((church_id)::text = current_setting('app.church_id'::text, true))"


class AppRoleTest(CareDbTestCase):
    def test_the_tests_run_as_a_role_that_rls_applies_to(self) -> None:
        role = self.db.execute(
            text("SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")
        ).one()
        self.assertFalse(
            role.rolsuper or role.rolbypassrls,
            f"{role.rolname} bypasses RLS: run the tests as the app role "
            "(docs/MULTI-TENANCY-API-HANDOFF.md, Local setup)",
        )
        owners = self.db.scalar(
            text("SELECT count(*) FROM pg_tables WHERE schemaname = 'public' AND tableowner = current_user")
        )
        self.assertEqual(0, owners, "the app role must not own any table (an owner bypasses RLS)")


class PolicyTest(CareDbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.sur = self.other_church()
        self.ana = self.member("Ana Managua")
        with use_church(self.sur):
            self.bea = self.member("Bea Sur")

    def names(self, sql: str) -> list[str]:
        return list(self.db.scalars(text(sql)))

    def test_a_query_that_forgets_the_church_sees_only_the_current_one(self) -> None:
        self.assertEqual(["Ana Managua"], self.names("SELECT name FROM members"))
        with use_church(self.sur):
            self.assertEqual(["Bea Sur"], self.names("SELECT name FROM members"))
        self.assertEqual(["Ana Managua"], self.names("SELECT name FROM members"))

    def test_no_church_set_means_no_rows(self) -> None:
        self.db.execute(text("RESET app.church_id"))
        self.db.info.pop("rls_church_id", None)
        try:
            # Straight on the connection: nothing re-sets the church.
            count = self.connection.execute(text("SELECT count(*) FROM members")).scalar()
            self.assertEqual(0, count)
        finally:
            self.db.info.pop("rls_church_id", None)

    def test_an_empty_context_means_no_rows(self) -> None:
        token = _current.set(None)
        try:
            self.assertEqual([], self.names("SELECT name FROM members"))
        finally:
            _current.reset(token)

    def test_with_check_refuses_a_row_of_another_church(self) -> None:
        with self.assertRaises(DBAPIError) as raised, self.db.begin_nested():
            self.db.execute(
                text("INSERT INTO members (name, church_id, status) VALUES ('Mal', 'petra-sur', 'active')")
            )
        self.assertIn("row-level security", str(raised.exception).lower())

    def test_an_update_or_delete_without_a_where_touches_only_the_current_church(self) -> None:
        self.db.execute(text("UPDATE members SET phone = '555'"))
        self.db.execute(text("DELETE FROM guests"))
        with use_church(self.sur):
            self.assertEqual([None], self.names("SELECT phone FROM members"))

    def test_churches_are_not_filtered(self) -> None:
        self.assertEqual(2, self.db.scalar(text("SELECT count(*) FROM churches WHERE id LIKE 'petra-%'")))

    def test_outbox_events_are_not_filtered(self) -> None:
        # Worker-only table, no RLS: every church's events are visible whatever church is set.
        for church in (self.church, self.sur):
            with use_church(church):
                self.db.add(
                    OutboxEvent(
                        event_type="x",
                        schema_version=1,
                        aggregate_type="x",
                        aggregate_id=1,
                        payload={},
                        created_at=datetime.now(UTC),
                        next_attempt_at=datetime.now(UTC),
                        expires_at=datetime.now(UTC) + timedelta(days=1),
                    )
                )
                self.db.flush()
        churches = sorted(self.db.scalars(text("SELECT church_id FROM outbox_events")))
        self.assertEqual(["petra-managua", "petra-sur"], churches)

    def test_a_column_load_follows_the_church_too(self) -> None:
        # A refresh of one column is a column load (the ORM criteria skip it); the database setting must
        # still follow the context, or RLS would hide the other church's row under a stale setting.
        self.names("SELECT name FROM members")  # the setting is now petra-managua
        with use_church(self.sur):
            self.db.refresh(self.bea, ["name"])
            self.assertEqual("Bea Sur", self.bea.name)


class CoverageTest(CareDbTestCase):
    """Every table is either on the no-RLS list (with a reason) or has `church_id`, RLS enabled and its
    policy. A new table that forgets any of these fails here."""

    def tables(self) -> dict[str, bool]:
        rows = self.db.execute(
            text(
                "SELECT c.relname, c.relrowsecurity FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relkind = 'r'"
            )
        )
        return {name: enabled for name, enabled in rows}

    def test_every_table_has_church_id_rls_and_its_policy_or_a_reason_not_to(self) -> None:
        with_church_id = {
            t
            for (t,) in self.db.execute(
                text("SELECT table_name FROM information_schema.columns WHERE column_name = 'church_id'")
            )
        }
        # Every policy of every table, as the database renders it: exactly one per tenant table, so an
        # extra permissive `USING (true)` (which would open the table) fails here.
        policies: dict[str, list[tuple[str, str, str, str, str]]] = {}
        for table, name, permissive, cmd, qual, check in self.db.execute(
            text(
                "SELECT tablename, policyname, permissive, cmd, qual, with_check "
                "FROM pg_policies WHERE schemaname = 'public'"
            )
        ):
            policies.setdefault(table, []).append((name, permissive, cmd, qual, check))
        expected = (
            POLICY_NAME,
            "PERMISSIVE",
            "ALL",
            RENDERED_CONDITION,
            RENDERED_CONDITION,
        )
        problems = []
        for table, rls_enabled in sorted(self.tables().items()):
            if table in NO_RLS_TABLES:
                continue
            if table not in with_church_id:
                problems.append(f"{table}: no church_id (add it, or list it in data/rls.py with a reason)")
            if not rls_enabled:
                problems.append(f"{table}: row level security is not enabled")
            found = policies.get(table, [])
            if not found:
                problems.append(f"{table}: no {POLICY_NAME} policy")
            elif found != [expected]:
                problems.append(f"{table}: policies are {found}, expected exactly [{expected}]")
        for table in NO_RLS_TABLES:
            if table in policies:
                problems.append(f"{table}: is on the no-RLS list but has a policy")
        self.assertEqual([], problems)

    def test_the_models_and_the_database_agree_on_the_list(self) -> None:
        in_database = set(self.tables())
        in_models = {t.name for t in MemberManagementBase.metadata.sorted_tables}
        self.assertEqual(set(), in_models - in_database)
        self.assertEqual(set(), set(NO_RLS_TABLES) - in_database - {"alembic_version"})
        self.assertIn("church_id", POLICY_CONDITION)


class SettingFollowsTheTransactionTest(CareDbTestCase):
    """`app.church_id` is set in every transaction a session begins, not once per request: a route that
    commits mid-request (and the tenant dependency, which reads `churches` before the church is set) must
    not leave a later transaction without it. Uses a session of its own on the engine, outside the test's
    rolled-back transaction."""

    def setting(self, session: Session) -> str | None:
        return session.scalar(text("SELECT current_setting('app.church_id', true)"))

    def test_a_new_transaction_after_a_commit_has_the_church(self) -> None:
        with Session(self.engine) as session, use_church(self.church):
            self.assertEqual("petra-managua", self.setting(session))
            session.commit()
            self.assertEqual("petra-managua", self.setting(session))
            session.rollback()
            self.assertEqual("petra-managua", self.setting(session))

    def test_a_transaction_begun_before_the_church_is_set_follows_the_context(self) -> None:
        token = _current.set(None)  # no church yet, as when the dependency reads `churches`
        try:
            with Session(self.engine) as session:
                session.execute(text("SELECT 1"))
                self.assertIn(self.setting(session), (None, ""))
                with use_church(self.church):
                    self.assertEqual("petra-managua", self.setting(session))
                self.assertIn(self.setting(session), (None, ""))
        finally:
            _current.reset(token)

    def test_a_rolled_back_savepoint_does_not_leave_a_stale_setting(self) -> None:
        with Session(self.engine) as session, use_church(self.church):
            session.execute(text("SELECT 1"))
            with session.begin_nested():
                session.info.pop("rls_church_id")
                session.execute(text("SELECT 1"))  # sets inside the savepoint...
                session.rollback()  # ...which is undone
            self.assertEqual("petra-managua", self.setting(session))


class BypassCheckTest(CareDbTestCase):
    def test_the_startup_check_is_quiet_for_the_app_role(self) -> None:
        self.assertIsNone(rls_bypass_reason(self.engine))
