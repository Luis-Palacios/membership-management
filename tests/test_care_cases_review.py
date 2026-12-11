"""Care Part 2 review fixes: rule 43 (a person of the care is never an owner), ownership following the
account link (rules 18, 21), prayer summaries about the caller, the attention order (rule 39) and the stubs
of deleted entries."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from test_care_cases import ELDER, LEADER, CareRoutesTestCase, in_days

from membership_management.api.jwt_auth import AuthClaims, get_current_claims
from membership_management.api.main import app
from membership_management.data.care.models import CareCase, CareCaseOwner, CareLogEntry


class PersonOfTheCareIsNeverAnOwnerTest(CareRoutesTestCase):
    def about_elder(self, **overrides: object) -> int:
        return self.started(people=[{"memberId": self.elder.id}], owners=[], **overrides)

    def test_start_refuses_an_owner_who_is_one_of_the_people(self) -> None:
        response = self.start(people=[{"memberId": self.elder.id}], owners=[self.elder.id])
        self.assertEqual((422, "owner"), (response.status_code, response.json()["code"]))

    def test_adding_an_owner_who_is_one_of_the_people_is_refused(self) -> None:
        care_id = self.about_elder()
        self.db.commit()
        response = self.client.post(f"/care-cases/{care_id}/owners", json={"memberId": self.elder.id})
        self.assertEqual((422, "owner"), (response.status_code, response.json()["code"]))

    def test_taking_is_refused_and_not_offered_to_a_person_of_the_care(self) -> None:
        care_id = self.about_elder(visibility="allLeaders")
        detail = self.client.get(f"/care-cases/{care_id}").json()  # `care: all` still opens it
        self.assertFalse(detail["canTake"])
        response = self.client.post(f"/care-cases/{care_id}/take")
        self.assertEqual((422, "owner"), (response.status_code, response.json()["code"]))
        # Somebody else, in the same position, can take it.
        self.as_(self.lena, LEADER)
        self.assertTrue(self.client.get(f"/care-cases/{care_id}").json()["canTake"])

    def test_adding_a_person_who_is_already_an_owner_is_refused(self) -> None:
        care_id = self.started()  # Lena owns it
        self.db.commit()
        response = self.client.patch(
            f"/care-cases/{care_id}", json={"people": [{"memberId": self.pia.id}, {"memberId": self.lena.id}]}
        )
        self.assertEqual((422, "people"), (response.status_code, response.json()["code"]))


class OwnershipFollowsTheAccountLinkTest(CareRoutesTestCase):
    def sign_in_as(self, sub: str, perms: dict[str, list[str]]) -> None:
        """A JWT whose `sub` is fixed, whatever the members' links say."""
        app.dependency_overrides[get_current_claims] = lambda: AuthClaims(
            sub=sub, church="petra-managua", perms=perms
        )

    def test_an_unlinked_owner_stays_listed_but_opens_nothing_and_relinking_restores_it(self) -> None:
        care_id = self.started(visibility="private")
        self.sign_in_as("user-lena", LEADER)
        self.assertEqual(200, self.client.get(f"/care-cases/{care_id}").status_code)
        self.assertEqual(
            [care_id], [c["id"] for c in self.client.get("/care-cases?tab=open").json()["items"]]
        )

        self.lena.user_id = None  # the member is unlinked from the account
        self.db.commit()
        self.assertEqual(404, self.client.get(f"/care-cases/{care_id}").status_code)
        self.assertEqual([], self.client.get("/care-cases?tab=open").json()["items"])
        self.assertEqual(0, self.client.get("/care-cases/counts").json()["open"])
        self.sign_in_as("user-elder", ELDER)
        owners = self.client.get(f"/care-cases/{care_id}").json()["owners"]
        self.assertEqual([self.lena.id], [o["memberId"] for o in owners])  # still listed

        self.lena.user_id = "user-lena"  # linked again
        self.db.commit()
        self.sign_in_as("user-lena", LEADER)
        self.assertEqual(200, self.client.get(f"/care-cases/{care_id}").status_code)

    def test_a_new_account_on_the_same_member_takes_over_the_ownership(self) -> None:
        care_id = self.started(visibility="private")
        self.sign_in_as("user-lena-new", LEADER)
        self.assertEqual(404, self.client.get(f"/care-cases/{care_id}").status_code)  # not linked yet
        self.lena.user_id = "user-lena-new"
        self.db.commit()
        self.assertEqual(200, self.client.get(f"/care-cases/{care_id}").status_code)
        audit = self.db.scalars(select(CareCaseOwner).where(CareCaseOwner.care_case_id == care_id)).all()
        self.assertEqual(["user-lena"], [o.user_id for o in audit])  # the audit copy is never read


class PrayerAboutTheCallerTest(CareRoutesTestCase):
    def share(self, care_id: int) -> None:
        care = self.db.get_one(CareCase, care_id)
        care.prayer_summary = "Pray for her"
        care.prayer_summary_at = datetime.now(UTC)
        care.prayer_summary_by_member_id = self.elder.id
        self.db.commit()

    def test_a_summary_about_the_caller_is_hidden_unless_care_all(self) -> None:
        about_lena = self.started(people=[{"memberId": self.lena.id}], owners=[self.luis.id])
        about_pia = self.started(owners=[self.lena.id])
        self.share(about_lena)
        self.share(about_pia)
        self.as_(self.lena, LEADER)
        self.assertEqual(1, len(self.client.get("/care-cases/prayer-summaries").json()))
        self.assertEqual(1, self.client.get("/care-cases/counts").json()["prayer"])
        self.as_(self.elder, ELDER)
        self.assertEqual(2, len(self.client.get("/care-cases/prayer-summaries").json()))
        self.assertEqual(2, self.client.get("/care-cases/counts").json()["prayer"])


class AttentionOrderTest(CareRoutesTestCase):
    def test_inside_a_rank_the_earliest_check_in_comes_first(self) -> None:
        later = self.started(title="Later", owners=[], nextCheckInOn=in_days(14))
        sooner = self.started(title="Sooner", owners=[], nextCheckInOn=in_days(7))
        rows = self.client.get("/care-cases?tab=attention").json()["items"]
        self.assertEqual([sooner, later], [r["id"] for r in rows])


class DeletedEntryStubsTest(CareRoutesTestCase):
    def test_stubs_are_newest_first_and_carry_the_entrys_creation_time(self) -> None:
        care_id = self.started()
        ids = []
        for day in ("2026-11-20", "2026-11-21"):
            created = self.client.post(
                "/care-log",
                json={
                    "kind": "call",
                    "occurredOn": day,
                    "text": "Spoke",
                    "people": [{"memberId": self.pia.id}],
                    "careCaseId": care_id,
                },
            )
            self.assertEqual(201, created.status_code, created.text)
            ids.append(created.json()["id"])
        for entry_id in ids:
            self.assertEqual(204, self.client.delete(f"/care-log/{entry_id}").status_code)
        self.db.expire_all()
        stream = self.client.get(f"/care-cases/{care_id}").json()["stream"]
        stubs = [item for item in stream if item["type"] == "entryDeleted"]
        self.assertEqual(list(reversed(ids)), [s["entryId"] for s in stubs])
        newest = self.db.get_one(CareLogEntry, ids[-1])
        self.assertEqual(newest.created_at, datetime.fromisoformat(stubs[0]["at"]))
