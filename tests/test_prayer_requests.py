"""Prayer requests through the routes, stage 2: who sees and changes what (rules 18 to 20), add, edit,
delete, the list with its tabs and filters, and the counts."""

from __future__ import annotations

import base64
from datetime import date, timedelta

from prayer_support import ELDER, LEADER, NOTHING, VIEW_ONLY, PrayerRoutesTestCase, days_ago
from sqlalchemy import select

from membership_management.api.church_time import church_today
from membership_management.data.prayer.access_rules import PrayerViewer
from membership_management.data.prayer.models import PrayerRequest, PrayerStatus, PrayerVisibility
from membership_management.data.prayer.queries import prayer_visible_condition
from membership_management.data.small_groups.models import SmallGroupMember


class VisibilityTest(PrayerRoutesTestCase):
    """Rule 18, through the list and the single route, and the same answer from the access function."""

    def setUp(self) -> None:
        super().setUp()
        self.mine_g1 = self.request(self.lena, group=self.g1)  # group, lena's group
        self.group_g2 = self.request(self.luis, group=self.g2)
        self.private_by_luis = self.request(self.luis, visibility=PrayerVisibility.PRIVATE)
        self.private_by_lena = self.request(self.lena, visibility=PrayerVisibility.PRIVATE)
        self.everyone = self.request(self.luis, visibility=PrayerVisibility.ALL_LEADERS)
        self.everything = {
            self.mine_g1.id,
            self.group_g2.id,
            self.private_by_luis.id,
            self.private_by_lena.id,
            self.everyone.id,
        }

    def listed(self) -> set[int]:
        response = self.client.get("/prayer-requests?tab=all")
        self.assertEqual(200, response.status_code, response.text)
        return {row["id"] for row in response.json()["items"]}

    def test_all_sees_every_request(self) -> None:
        self.assertEqual(self.everything, self.listed())

    def test_a_leader_sees_own_group_own_requests_and_all_leaders(self) -> None:
        self.as_(self.lena, LEADER)
        self.assertEqual({self.mine_g1.id, self.private_by_lena.id, self.everyone.id}, self.listed())

    def test_the_author_keeps_a_private_request_and_another_leader_does_not(self) -> None:
        self.as_(self.luis, LEADER)
        self.assertEqual({self.group_g2.id, self.private_by_luis.id, self.everyone.id}, self.listed())
        self.assertEqual(404, self.client.get(f"/prayer-requests/{self.private_by_lena.id}").status_code)
        self.assertEqual(404, self.client.get(f"/prayer-requests/{self.mine_g1.id}").status_code)

    def test_a_deacon_who_leads_nothing_sees_only_all_leaders_and_own(self) -> None:
        self.as_(self.dina, LEADER)
        own = self.request(self.dina, visibility=PrayerVisibility.PRIVATE)
        self.assertEqual({self.everyone.id, own.id}, self.listed())

    def test_without_view_there_is_nothing(self) -> None:
        self.as_(self.lena, NOTHING)
        self.assertEqual(403, self.client.get("/prayer-requests").status_code)
        self.assertEqual(403, self.client.get(f"/prayer-requests/{self.everyone.id}").status_code)

    def test_a_leader_who_steps_down_loses_the_groups_requests_on_the_next_request(self) -> None:
        # Written by someone else, so only leading G1 shows it to Lena.
        by_other = self.request(self.elder, group=self.g1)
        self.as_(self.lena, LEADER)
        self.assertIn(by_other.id, self.listed())
        row = self.db.scalars(
            select(SmallGroupMember).where(
                SmallGroupMember.member_id == self.lena.id, SmallGroupMember.small_group_id == self.g1.id
            )
        ).one()
        row.left_at = date(2026, 12, 1)
        self.db.flush()
        self.assertNotIn(by_other.id, self.listed())

    def test_the_tagged_person_is_not_hidden_from_it(self) -> None:
        request = self.request(self.luis, group=self.g2, tagged=[self.pia])
        self.as_(self.pia, LEADER)
        self.assertEqual(404, self.client.get(f"/prayer-requests/{request.id}").status_code)
        all_leaders = self.request(self.luis, tagged=[self.pia])
        self.assertEqual(200, self.client.get(f"/prayer-requests/{all_leaders.id}").status_code)

    def test_the_sql_condition_is_what_the_routes_use(self) -> None:
        viewer = PrayerViewer(
            user_id="user-lena",
            member_id=self.lena.id,
            sees_all=False,
            can_view=True,
            can_update=True,
            led_group_ids=frozenset({self.g1.id}),
        )
        ids = set(self.db.scalars(select(PrayerRequest.id).where(prayer_visible_condition(viewer))))
        self.assertEqual({self.mine_g1.id, self.private_by_lena.id, self.everyone.id}, ids)
        no_view = PrayerViewer("user-lena", self.lena.id, False, False, True)
        self.assertEqual(
            [], list(self.db.scalars(select(PrayerRequest.id).where(prayer_visible_condition(no_view))))
        )


class AddTest(PrayerRoutesTestCase):
    def test_a_leader_adds_a_request_for_the_church(self) -> None:
        self.as_(self.lena, LEADER)
        response = self.post_request(visibility="private")
        self.assertEqual(201, response.status_code, response.text)
        body = response.json()
        self.assertEqual("praying", body["status"])
        self.assertIsNone(body["smallGroup"])
        self.assertEqual("private", body["visibility"])
        self.assertEqual({"memberId": self.lena.id, "name": "Lena Leader"}, body["author"])
        self.assertTrue(body["canChange"])
        self.assertTrue(body["canDelete"])
        self.assertIsNone(body["source"])
        self.assertEqual(["created"], [item["kind"] for item in body["stream"]])
        self.assertEqual("user-lena", self.written(body["id"]).author_user_id)

    def test_a_leader_adds_a_group_request_with_tags(self) -> None:
        self.as_(self.lena, LEADER)
        segments = [
            {"type": "text", "text": "For "},
            {"type": "person", "person": {"type": "member", "id": self.pia.id}},
            {"type": "text", "text": "'s surgery"},
        ]
        response = self.post_request(smallGroupId=self.g1.id, visibility="group", segments=segments)
        self.assertEqual(201, response.status_code, response.text)
        body = response.json()
        self.assertEqual({"id": self.g1.id, "name": "G1"}, body["smallGroup"])
        person = body["segments"][1]["person"]
        self.assertEqual(
            {"type": "member", "id": self.pia.id, "name": "Pia Person"},
            {k: person[k] for k in ("type", "id", "name")},
        )
        stored = self.written(body["id"])
        self.assertEqual(f"For @{{member:{self.pia.id}}}'s surgery", stored.text)
        self.assertEqual([self.pia.id], [p.member_id for p in stored.people])

    def test_without_a_linked_member_it_is_a_409(self) -> None:
        # Signed in as a user no member is linked to (the claims' `sub` is empty for a member with no user).
        self.who = self.member("No Link")
        response = self.post_request()
        self.assertEqual(409, response.status_code)
        self.assertEqual("link", response.json()["code"])
        self.assertIn("Link your account to a member to add a prayer request.", response.json()["detail"])

    def test_the_errors_staff_app_tells_apart(self) -> None:
        self.as_(self.lena, LEADER)
        response = self.post_request(visibility="group")
        self.assertEqual((422, "visibility"), (response.status_code, response.json()["code"]))
        self.assertIn("visibility", response.json()["detail"])
        future = (church_today() + timedelta(days=1)).isoformat()
        self.assertEqual(422, self.post_request(requestedOn=future).status_code)
        self.assertEqual(422, self.post_request(segments=[{"type": "text", "text": "  "}]).status_code)
        too_many = [{"type": "person", "person": {"type": "member", "id": i}} for i in range(1, 12)]
        response = self.post_request(segments=too_many)
        self.assertEqual(422, response.status_code)
        self.assertIn("items", response.json()["detail"])
        unknown = [{"type": "person", "person": {"type": "member", "id": 999999}}]
        response = self.post_request(segments=unknown)
        self.assertEqual(422, response.status_code)
        self.assertIn("tag", response.json()["detail"])
        self.assertEqual(422, self.post_request(others="x" * 201).status_code)

    def test_a_leader_can_only_add_for_a_group_they_lead(self) -> None:
        self.as_(self.lena, LEADER)
        response = self.post_request(smallGroupId=self.g2.id, visibility="group")
        self.assertEqual(404, response.status_code)
        self.as_(self.elder, ELDER)
        self.assertEqual(201, self.post_request(smallGroupId=self.g2.id, visibility="group").status_code)

    def test_viewing_alone_cannot_add(self) -> None:
        self.as_(self.lena, VIEW_ONLY)
        self.assertEqual(403, self.post_request().status_code)


class ChangeTest(PrayerRoutesTestCase):
    def test_others_and_visibility_change_and_the_visibility_event_is_written(self) -> None:
        request = self.request(self.lena, group=self.g1)
        self.as_(self.lena, LEADER)
        response = self.client.patch(
            f"/prayer-requests/{request.id}", json={"others": "  a neighbour ", "visibility": "private"}
        )
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual("a neighbour", body["others"])
        self.assertEqual("private", body["visibility"])
        event = body["stream"][0]
        self.assertEqual("visibilityChanged", event["kind"])
        self.assertEqual({"from": "group", "to": "private"}, event["data"])

    def test_group_visibility_needs_a_group_on_a_patch_too(self) -> None:
        request = self.request(self.lena)
        self.as_(self.lena, LEADER)
        response = self.client.patch(f"/prayer-requests/{request.id}", json={"visibility": "group"})
        self.assertEqual(422, response.status_code)
        self.assertEqual("visibility", response.json()["code"])

    def test_the_text_and_tags_are_replaced_with_no_report(self) -> None:
        request = self.request(self.lena, tagged=[self.pia], text=f"For @{{member:{self.pia.id}}}")
        self.as_(self.lena, LEADER)
        response = self.client.patch(
            f"/prayer-requests/{request.id}", json={"segments": [{"type": "text", "text": "New words"}]}
        )
        self.assertEqual(200, response.status_code, response.text)
        stored = self.written(request.id)
        self.assertEqual("New words", stored.text)
        self.assertEqual([], list(stored.people))

    def test_a_leader_of_another_group_sees_but_may_not_change(self) -> None:
        request = self.request(self.luis, visibility=PrayerVisibility.ALL_LEADERS)
        self.as_(self.lena, LEADER)
        response = self.client.get(f"/prayer-requests/{request.id}")
        self.assertEqual(200, response.status_code)
        self.assertFalse(response.json()["canChange"])
        self.assertEqual(
            403, self.client.patch(f"/prayer-requests/{request.id}", json={"others": "x"}).status_code
        )
        self.assertEqual(403, self.client.delete(f"/prayer-requests/{request.id}").status_code)

    def test_the_group_leaders_change_a_group_request_they_did_not_write(self) -> None:
        request = self.request(self.luis, group=self.g2)
        self.as_(self.luis, LEADER)
        self.assertTrue(self.client.get(f"/prayer-requests/{request.id}").json()["canChange"])
        # ...but only its author deletes it.
        other = self.request(self.elder, group=self.g2)
        self.assertEqual(403, self.client.delete(f"/prayer-requests/{other.id}").status_code)

    def test_a_leader_who_makes_a_group_request_elders_only_gets_it_back_once_read_only(self) -> None:
        request = self.request(self.elder, group=self.g2)
        self.as_(self.luis, LEADER)
        response = self.client.patch(f"/prayer-requests/{request.id}", json={"visibility": "private"})
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual("private", body["visibility"])
        self.assertFalse(body["canChange"])
        self.assertFalse(body["canDelete"])
        self.db.expire_all()
        self.assertEqual(PrayerVisibility.PRIVATE, self.written(request.id).visibility)
        self.assertEqual(404, self.client.get(f"/prayer-requests/{request.id}").status_code)

    def test_viewing_alone_cannot_change(self) -> None:
        request = self.request(self.lena)
        self.as_(self.lena, VIEW_ONLY)
        self.assertEqual(
            403, self.client.patch(f"/prayer-requests/{request.id}", json={"others": "x"}).status_code
        )

    def test_viewing_alone_is_never_offered_delete(self) -> None:
        request = self.request(self.lena)
        self.as_(self.lena, VIEW_ONLY)
        self.assertFalse(self.client.get(f"/prayer-requests/{request.id}").json()["canDelete"])

    def test_the_author_deletes_with_the_updates(self) -> None:
        self.as_(self.lena, LEADER)
        request_id = self.post_request().json()["id"]
        self.assertEqual(204, self.client.delete(f"/prayer-requests/{request_id}").status_code)
        self.db.expire_all()
        self.assertIsNone(self.db.get(PrayerRequest, request_id))
        self.assertEqual(404, self.client.get(f"/prayer-requests/{request_id}").status_code)

    def test_all_deletes_anyones_request_with_no_report(self) -> None:
        request = self.request(self.lena)
        self.assertEqual(204, self.client.delete(f"/prayer-requests/{request.id}").status_code)

    def test_an_unknown_or_hidden_request_is_a_404_everywhere(self) -> None:
        hidden = self.request(self.luis, visibility=PrayerVisibility.PRIVATE)
        self.as_(self.lena, LEADER)
        for method in ("get", "patch", "delete"):
            response = self.client.request(
                method.upper(), f"/prayer-requests/{hidden.id}", json=None if method == "get" else {}
            )
            self.assertEqual(404, response.status_code, method)
        self.assertEqual(404, self.client.get("/prayer-requests/999999").status_code)


class ListTest(PrayerRoutesTestCase):
    def test_tabs_and_counts(self) -> None:
        praying = self.request(self.lena)
        answered = self.request(self.lena, status=PrayerStatus.ANSWERED, answered_on=church_today())
        closed = self.request(self.lena, status=PrayerStatus.CLOSED)
        stale = self.request(self.lena, last_activity=days_ago(60))
        self.assertEqual({praying.id, stale.id}, self.ids("praying"))
        self.assertEqual({answered.id}, self.ids("answered"))
        self.assertEqual({stale.id}, self.ids("needsUpdate"))
        self.assertEqual({praying.id, answered.id, closed.id, stale.id}, self.ids("all"))
        counts = self.client.get("/prayer-requests/counts").json()
        self.assertEqual({"praying": 2, "answered": 1, "needsUpdate": 1, "all": 4}, counts)

    def ids(self, tab: str, query: str = "") -> set[int]:
        response = self.client.get(f"/prayer-requests?tab={tab}{query}")
        self.assertEqual(200, response.status_code, response.text)
        return {row["id"] for row in response.json()["items"]}

    def test_needs_an_update_is_56_church_days_and_only_what_the_viewer_can_change(self) -> None:
        old = self.request(self.luis, last_activity=days_ago(57))
        recent = self.request(self.luis, last_activity=days_ago(40))
        self.assertEqual({old.id}, self.ids("needsUpdate"))
        # lena sees it (all leaders) but cannot change it: not on her tab, and not in her count.
        self.as_(self.lena, LEADER)
        self.assertEqual(set(), self.ids("needsUpdate"))
        self.assertEqual({old.id, recent.id}, self.ids("praying"))
        self.assertEqual(0, self.client.get("/prayer-requests/counts").json()["needsUpdate"])
        rows = {row["id"]: row for row in self.client.get("/prayer-requests?tab=praying").json()["items"]}
        self.assertTrue(rows[old.id]["needsUpdate"])
        self.assertFalse(rows[recent.id]["needsUpdate"])

    def test_a_closed_groups_requests_are_left_out_of_needs_an_update(self) -> None:
        request = self.request(self.lena, group=self.g1, last_activity=days_ago(90))
        self.assertEqual({request.id}, self.ids("needsUpdate"))
        self.g1.closed_at = date(2026, 12, 1)
        self.db.flush()
        self.assertEqual(set(), self.ids("needsUpdate"))

    def test_search_ignores_the_stored_tag_tokens(self) -> None:
        tagged = self.request(self.luis, text=f"For @{{member:{self.pia.id}}} today", tagged=[self.pia])
        words = self.request(self.luis, text="Every member of the church")
        self.assertEqual({words.id}, self.ids("all", "&q=member"))
        self.assertEqual(set(), self.ids("all", "&q=guest"))
        self.assertEqual(set(), self.ids("all", f"&q={self.pia.id}"))
        # The words around the tag, and the tagged person's name, still match.
        self.assertEqual({tagged.id}, self.ids("all", "&q=today"))
        self.assertEqual({tagged.id}, self.ids("all", "&q=pia"))

    def test_filters_group_no_group_mine_and_search(self) -> None:
        in_g1 = self.request(self.lena, group=self.g1, text="For rain")
        in_g2 = self.request(self.luis, group=self.g2, text="For work")
        church = self.request(self.luis, text="For the Álvarez family")
        tagged = self.request(self.luis, text=f"For @{{member:{self.pia.id}}}", tagged=[self.pia])
        self.assertEqual({in_g1.id}, self.ids("all", f"&groupId={self.g1.id}"))
        self.assertEqual({church.id, tagged.id}, self.ids("all", "&noGroup=true"))
        self.assertEqual(
            422, self.client.get(f"/prayer-requests?groupId={self.g1.id}&noGroup=true").status_code
        )
        self.assertEqual({church.id}, self.ids("all", "&q=alvarez"))
        self.assertEqual({tagged.id}, self.ids("all", "&q=pia"))
        self.as_(self.lena, LEADER)
        self.assertEqual({in_g1.id}, self.ids("all", "&mine=true"))
        self.assertEqual({in_g1.id, church.id, tagged.id}, self.ids("all"))
        self.assertNotIn(in_g2.id, self.ids("all"))

    def test_the_answered_tab_takes_a_range_on_answered_on(self) -> None:
        today = church_today()
        recent = self.request(self.lena, status=PrayerStatus.ANSWERED, answered_on=today - timedelta(days=10))
        old = self.request(self.lena, status=PrayerStatus.ANSWERED, answered_on=today - timedelta(days=200))
        self.assertEqual({recent.id}, self.ids("answered"))
        wide = f"&from={today - timedelta(days=300)}&to={today}"
        self.assertEqual({recent.id, old.id}, self.ids("answered", wide))
        too_long = f"&from={today - timedelta(days=900)}&to={today}"
        response = self.client.get(f"/prayer-requests?tab=answered{too_long}")
        self.assertEqual(422, response.status_code)
        self.assertIn("range", response.json()["detail"])
        counts = self.client.get("/prayer-requests/counts").json()
        self.assertEqual(2, counts["answered"])  # the counts never take the range

    def test_cursor_paging_has_no_gaps_or_repeats(self) -> None:
        made = [self.request(self.lena, last_activity=days_ago(i)) for i in range(30)]
        first = self.client.get("/prayer-requests?tab=praying").json()
        self.assertEqual(25, len(first["items"]))
        self.assertIsNotNone(first["nextCursor"])
        # A request added meanwhile doesn't shift the next page.
        self.request(self.lena)
        second = self.client.get(f"/prayer-requests?tab=praying&cursor={first['nextCursor']}").json()
        self.assertEqual(5, len(second["items"]))
        self.assertIsNone(second["nextCursor"])
        seen = [row["id"] for row in first["items"]] + [row["id"] for row in second["items"]]
        self.assertEqual(sorted(r.id for r in made), sorted(seen))
        self.assertEqual(len(seen), len(set(seen)))

    def test_ties_in_the_sort_value_page_by_id(self) -> None:
        same = days_ago(3)
        made = [self.request(self.lena, last_activity=same) for _ in range(27)]
        first = self.client.get("/prayer-requests?tab=praying").json()
        second = self.client.get(f"/prayer-requests?tab=praying&cursor={first['nextCursor']}").json()
        seen = [row["id"] for row in first["items"] + second["items"]]
        self.assertEqual(sorted(r.id for r in made), sorted(seen))

    def test_a_bad_cursor_is_a_422(self) -> None:
        self.assertEqual(422, self.client.get("/prayer-requests?cursor=nonsense").status_code)

    def test_a_cursor_id_that_is_not_a_postgres_integer_is_a_422(self) -> None:
        for request_id in ("true", "0", str(10**20), '"7"'):
            raw = f'["2026-12-01T00:00:00+00:00", {request_id}]'.encode()
            cursor = base64.urlsafe_b64encode(raw).decode().rstrip("=")
            response = self.client.get(f"/prayer-requests?tab=praying&cursor={cursor}")
            self.assertEqual((422, "cursor"), (response.status_code, response.json()["code"]), request_id)

    def test_the_answered_tab_pages_by_answered_on(self) -> None:
        today = church_today()
        made = [
            self.request(self.lena, status=PrayerStatus.ANSWERED, answered_on=today - timedelta(days=i % 40))
            for i in range(30)
        ]
        first = self.client.get("/prayer-requests?tab=answered").json()
        second = self.client.get(f"/prayer-requests?tab=answered&cursor={first['nextCursor']}").json()
        self.assertEqual(
            sorted(r.id for r in made), sorted(row["id"] for row in first["items"] + second["items"])
        )
        dates = [row["answeredOn"] for row in first["items"] + second["items"]]
        self.assertEqual(sorted(dates, reverse=True), dates)
