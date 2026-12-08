"""Backend tests for the device handover sheet.

These tests exercise the same service/API/URL paths used in production,
including publishing two agenda versions through Pretalx' real release
endpoint (the orga ``schedule.release`` view).
"""

import datetime as dt
from zoneinfo import ZoneInfo

import pytest
from django_scopes import scope
from rest_framework.test import APIClient

from pretalx.devicehandover import services
from pretalx.devicehandover.errors import HandoverPermissionDenied, InvalidHandoverState
from pretalx.devicehandover.models import (
    Device,
    DeviceHandler,
    HandoverLeg,
    HandoverOrder,
    LegStatus,
    OrderPhase,
)
from pretalx.event.models import Team
from pretalx.person.models import User
from pretalx.person.models.auth_token import UserApiToken
from pretalx.schedule.models import Room, TalkSlot
from pretalx.submission.models import Submission, SubmissionType

UTC = ZoneInfo("UTC")
ANCHOR = dt.datetime(2026, 12, 8, 9, 0, tzinfo=UTC)


def at(hour: int, minute: int = 0) -> dt.datetime:
    return ANCHOR + dt.timedelta(hours=hour - 9, minutes=minute)


# ---------------------------------------------------------------------------
# World builder
# ---------------------------------------------------------------------------


class HandoverWorld:
    def __init__(self, event, master):
        self.event = event
        self.master = master
        self.team = event.organiser.teams.get(name="Organisers")
        # Venue/warehouse accounts are existing organizer accounts in a team
        # without scheduling permissions; the DeviceHandler rows below are the
        # actual location-scoped designations.
        self.staff_team = Team.objects.create(
            organiser=event.organiser, name="Device venue staff"
        )
        self.staff_team.limit_events.add(event)
        self.rooms = {}
        for key, name in [
            ("r1", "Hall 1"),
            ("r2", "Hall 2"),
            ("r3", "Hall 3"),
            ("r4", "Hall 4"),
            ("r5", "Hall 5"),
        ]:
            self.rooms[key] = Room.objects.create(event=event, name=name)
        self.users = {}
        self.tokens = {}
        self._make_user("wh", "warehouse@example.org")
        self._make_user("h1", "hall1@example.org")
        self._make_user("h2", "hall2@example.org")
        self._make_user("h3", "hall3@example.org")
        self._make_user("h4", "hall4@example.org")
        self._make_user("h5", "hall5@example.org")
        self.devices = {}
        for i in range(1, 7):
            code = f"D-{i:03d}"
            self.devices[f"d{i}"] = services.create_device(
                event, code=code, label=f"Receiver {i}", actor=master
            )
        services.designate_handler(event, self.users["wh"], "warehouse", actor=master)
        for key, room_key in [
            ("h1", "r1"),
            ("h2", "r2"),
            ("h3", "r3"),
            ("h4", "r4"),
            ("h5", "r5"),
        ]:
            services.designate_handler(
                event, self.users[key], "room", room=self.rooms[room_key], actor=master
            )
        self.submissions = {}

    def _make_user(self, key, email):
        user = User.objects.create_user(email=email, password="handlerpass1!", name=key)
        self.staff_team.members.add(user)
        token = UserApiToken.objects.create(name=f"token-{key}", user=user)
        token.events.add(self.event)
        self.users[key] = user
        self.tokens[key] = token.token

    def api(self, user_key):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {self.tokens[user_key]}")
        return client

    def master_api(self):
        token = UserApiToken.objects.create(name="master-token", user=self.master)
        token.events.add(self.event)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {token.token}")
        return client

    def add_report(self, key, code, title, room_key, start, minutes=60):
        submission_type = self.event.submission_types.first()
        if submission_type is None:
            submission_type = SubmissionType.objects.create(
                event=self.event, name="Talk", default_duration=minutes
            )
        sub = Submission.objects.create(
            event=self.event,
            title=title,
            submission_type=submission_type,
            content_locale="en",
            state="confirmed",
            code=code,
        )
        TalkSlot.objects.create(
            schedule=self.event.wip_schedule,
            submission=sub,
            room=self.rooms[room_key],
            start=start,
            end=start + dt.timedelta(minutes=minutes),
            is_visible=True,
        )
        self.submissions[key] = sub
        return sub

    def release(self, version, orga_client=None):
        if orga_client is not None:
            response = orga_client.post(
                self.event.orga_urls.release_schedule,
                data={"version": version},
            )
            assert response.status_code == 302, response.content
            return self.event.schedules.get(version=version)
        return self.event.release_schedule(version, user=self.master)

    def move_wip_slot(
        self, report_key, room_key=None, start=None, minutes=None, delete=False
    ):
        slot = self.event.wip_schedule.talks.get(
            submission=self.submissions[report_key]
        )
        if delete:
            slot.delete()
            return None
        if room_key is not None:
            slot.room = self.rooms[room_key]
        if start is not None:
            slot.start = start
            slot.end = start + dt.timedelta(minutes=minutes or slot.duration or 60)
        slot.save()
        return slot

    def assign(self, report_key, device_key, client=None):
        client = client or self.master_api()
        return client.post(
            f"/api/events/{self.event.slug}/device-handover/assignments/",
            {
                "submission_code": self.submissions[report_key].code,
                "device_code": self.devices[device_key].code,
            },
            format="json",
        )

    def order_for(self, report_key):
        return HandoverOrder.objects.get(
            event=self.event, submission=self.submissions[report_key]
        )

    def action(self, user_key, order_id, name, payload=None):
        client = self.api(user_key)
        url = f"/api/events/{self.event.slug}/device-handover/orders/{order_id}/{name}/"
        return client.post(url, payload or {}, format="json")

    def sheet(self, user_key="master"):
        client = self.master_api() if user_key == "master" else self.api(user_key)
        return client.get(f"/api/events/{self.event.slug}/device-handover/sheet/")


@pytest.fixture
def world(event, orga_user):
    # Core Pretalx models use django-scopes managers; the test's direct ORM
    # setup runs inside the same event scope that request middleware opens.
    with scope(event=event):
        handover_world = HandoverWorld(event, orga_user)
        yield handover_world


# ---------------------------------------------------------------------------
# Management / permissions
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_anonymous_cannot_access_sheet(world):
    client = APIClient()
    response = client.get(f"/api/events/{world.event.slug}/device-handover/sheet/")
    assert response.status_code in (401, 403)


@pytest.mark.django_db
def test_only_master_can_create_device_and_designate(world):
    # A designated room handler cannot manage devices.
    response = world.api("h1").post(
        f"/api/events/{world.event.slug}/device-handover/devices/",
        {"code": "D-999"},
        format="json",
    )
    assert response.status_code == 403

    # Master creates a device via the API.
    response = world.master_api().post(
        f"/api/events/{world.event.slug}/device-handover/devices/",
        {"code": "D-999", "label": "Spare"},
        format="json",
    )
    assert response.status_code == 201, response.data
    assert Device.objects.get(code="D-999").label == "Spare"

    # Duplicate code rejected.
    response = world.master_api().post(
        f"/api/events/{world.event.slug}/device-handover/devices/",
        {"code": "D-999"},
        format="json",
    )
    assert response.status_code == 400

    # Designating an existing organizer account works; duplicate is idempotent.
    target = User.objects.create_user(email="new-hall@example.org", password="x")
    world.staff_team.members.add(target)
    url = f"/api/events/{world.event.slug}/device-handover/handlers/"
    payload = {
        "user_email": "new-hall@example.org",
        "location_kind": "room",
        "room_id": world.rooms["r2"].pk,
    }
    response = world.master_api().post(url, payload, format="json")
    assert response.status_code == 201, response.data
    response = world.master_api().post(url, payload, format="json")
    assert response.status_code == 201
    assert DeviceHandler.objects.filter(event=world.event, user=target).count() == 1

    # A non-organizer account cannot be designated.
    User.objects.create_user(email="outsider@example.org", password="x")
    response = world.master_api().post(
        url,
        {"user_email": "outsider@example.org", "location_kind": "warehouse"},
        format="json",
    )
    assert response.status_code == 400


@pytest.mark.django_db
def test_assignment_requires_published_agenda(world):
    world.add_report("a", "RPT-A", "Unreleased talk", "r1", at(10))
    response = world.assign("a", "d1")
    assert response.status_code == 400
    assert "published" in response.data["detail"].lower()


@pytest.mark.django_db
def test_assignment_overlap_rules_back_to_back_allowed(world):
    world.add_report("a", "RPT-A", "Talk A", "r1", at(10), 60)  # 10:00-11:00
    world.add_report("b", "RPT-B", "Talk B", "r1", at(11), 60)  # 11:00-12:00 touching
    world.add_report(
        "c", "RPT-C", "Talk C", "r2", at(10, 30), 60
    )  # overlaps A 10:30-11:30
    world.release("v1")

    assert world.assign("a", "d1").status_code == 201
    # Back-to-back same device/room is allowed.
    response_b = world.assign("b", "d1")
    assert response_b.status_code == 201, response_b.data
    # Overlapping use of the same device is rejected at assignment time.
    response_c = world.assign("c", "d1")
    assert response_c.status_code == 409
    # A different device is fine even with overlapping time.
    assert world.assign("c", "d2").status_code == 201


# ---------------------------------------------------------------------------
# Happy path + location authorization + duplicate protection
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_first_checkout_two_party_flow_and_ready_status(world):
    world.add_report("a", "RPT-A", "Opening report", "r1", at(10))
    world.add_report("b", "RPT-B", "Second report", "r1", at(12))
    world.release("v1")
    assert world.assign("a", "d1").status_code == 201
    assert world.assign("b", "d2").status_code == 201

    order_a = world.order_for("a")
    # Before warehouse give, the room cannot receive.
    response = world.action("h1", order_a.pk, "receive")
    assert response.status_code == 409

    # Only the warehouse handler can confirm the first hand-out.
    response = world.action("h1", order_a.pk, "give")
    assert response.status_code == 403
    response = world.action("wh", order_a.pk, "give")
    assert response.status_code == 200, response.data
    assert response.data["phase"] == OrderPhase.WAIT_RECEIVE
    token = response.data["next_action"]["step_token"]

    # Duplicate give while the step is already confirmed is rejected.
    assert world.action("wh", order_a.pk, "give").status_code == 409

    # The wrong room handler cannot receive for Hall 1.
    response = world.action("h2", order_a.pk, "receive")
    assert response.status_code == 403
    # A stale/old step token is rejected.
    response = world.action(
        "h1",
        order_a.pk,
        "receive",
        {"step_token": "00000000-0000-0000-0000-000000000000"},
    )
    assert response.status_code == 409
    # Correct Hall 1 handler receives.
    response = world.action("h1", order_a.pk, "receive", {"step_token": token})
    assert response.status_code == 200, response.data
    assert response.data["phase"] == OrderPhase.READY
    assert response.data["ready"] is True
    assert response.data["custody_room"]["room_id"] == world.rooms["r1"].pk

    # Duplicate receipt cannot move the device again.
    response = world.action("h1", order_a.pk, "receive")
    assert response.status_code == 409
    # Once the room holds the device, only that room's handler may initiate
    # the return hand-over; the warehouse cannot give on the room's behalf.
    response = world.action("wh", order_a.pk, "give")
    assert response.status_code == 403

    # Board shows the report as ready.
    board = world.master_api().get(
        f"/api/events/{world.event.slug}/device-handover/board/"
    )
    assert board.status_code == 200
    assert board.data["summary"]["ready"] == 1
    assert all(p["report"]["code"] != "RPT-A" for p in board.data["pending_reports"])

    # The Hall 1 worklist offers the return hand-over (no continuation successor).
    worklist = (
        world.api("h1")
        .get(f"/api/events/{world.event.slug}/device-handover/my-actions/")
        .data
    )
    a_items = [i for i in worklist["actions"] if i["report"]["code"] == "RPT-A"]
    assert len(a_items) == 1
    assert a_items[0]["next_action"]["action"] == "give"
    assert a_items[0]["next_action"]["kind"] == "return"

    # Complete the return cycle: Hall 1 gives back, warehouse confirms receipt.
    response = world.action("h1", order_a.pk, "give")
    assert response.status_code == 200, response.data
    response = world.action("wh", order_a.pk, "receive")
    assert response.status_code == 200, response.data
    assert response.data["phase"] == OrderPhase.RETURNED


@pytest.mark.django_db
def test_stale_sheet_revision_rejected(world):
    world.add_report("a", "RPT-A", "Talk", "r1", at(10))
    world.release("v1")
    world.assign("a", "d1")
    order = world.order_for("a")
    response = world.action("wh", order.pk, "give", {"revision": order.revision + 5})
    assert response.status_code == 409
    assert "revision" in response.data["detail"].lower()


@pytest.mark.django_db
def test_unhandled_arrangement_follows_new_room_and_time(world, orga_client):
    # The assignment exists but nothing has been handed out yet.
    world.add_report("a", "RPT-A", "Not yet handed", "r1", at(10))
    world.release("v1")
    assert world.assign("a", "d1").status_code == 201
    order = world.order_for("a")
    assert order.phase == OrderPhase.WAIT_GIVE

    # Draft edit: move to Hall 2 and shift the time, then publish v2 for real.
    world.move_wip_slot("a", room_key="r2", start=at(11))
    world.release("v2", orga_client=orga_client)

    order.refresh_from_db()
    assert order.plan_room_id == world.rooms["r2"].pk
    assert order.plan_start == at(11)
    assert order.phase == OrderPhase.WAIT_GIVE
    leg = order.open_leg
    assert leg.kind == "out" and leg.given_at is None
    assert leg.dest_room_id == world.rooms["r2"].pk

    # The old hall handler has no step here; warehouse gives, new hall receives.
    assert world.action("h1", order.pk, "receive").status_code == 409
    assert world.action("h2", order.pk, "give").status_code == 403
    assert world.action("wh", order.pk, "give").status_code == 200
    assert world.action("h1", order.pk, "receive").status_code == 403
    response = world.action("h2", order.pk, "receive")
    assert response.status_code == 200
    assert response.data["phase"] == OrderPhase.READY
    assert response.data["custody_room"]["room_id"] == world.rooms["r2"].pk


# ---------------------------------------------------------------------------
# Scenario 1: signed before a room change -> old room must hand over
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_scenario_signed_before_room_change_via_real_release(world, orga_client):
    world.add_report("a", "RPT-A", "Moving report", "r1", at(10))
    world.release("v1")  # first version through the service (same release code path)
    assert world.assign("a", "d1").status_code == 201
    order = world.order_for("a")
    assert world.action("wh", order.pk, "give").status_code == 200
    assert world.action("h1", order.pk, "receive").status_code == 200
    order.refresh_from_db()
    old_revision = order.revision

    # Edit the WIP agenda: move the report from Hall 1 to Hall 2.
    world.move_wip_slot("a", room_key="r2")
    # Publish the NEW version through Pretalx' real orga release entry.
    schedule_v2 = world.release("v2", orga_client=orga_client)
    assert schedule_v2.version == "v2"

    order = world.order_for("a")
    assert order.schedule_id == schedule_v2.pk
    assert order.plan_room_id == world.rooms["r2"].pk
    assert order.phase == OrderPhase.WAIT_GIVE
    leg = order.open_leg
    assert leg.kind == "transfer" and leg.status == LegStatus.OPEN
    assert leg.source_room_id == world.rooms["r1"].pk
    assert leg.dest_room_id == world.rooms["r2"].pk

    sheet = world.sheet().data
    row = next(o for o in sheet["orders"] if o["report"]["code"] == "RPT-A")
    assert row["next_action"]["action"] == "give"
    assert row["next_action"]["location"]["kind"] == "room"
    assert row["next_action"]["location"]["room_id"] == world.rooms["r1"].pk
    assert row["ready"] is False

    # The new hall handler cannot perform the OLD room's give.
    assert world.action("h2", order.pk, "give").status_code == 403
    # An old sheet revision is rejected.
    assert (
        world.action("h1", order.pk, "give", {"revision": old_revision}).status_code
        == 409
    )
    # Old Hall 1 confirms the cross-venue hand-over.
    response = world.action("h1", order.pk, "give")
    assert response.status_code == 200, response.data
    # Only Hall 2 can now receive.
    assert world.action("h1", order.pk, "receive").status_code == 403
    response = world.action("h2", order.pk, "receive")
    assert response.status_code == 200, response.data
    assert response.data["phase"] == OrderPhase.READY
    assert response.data["custody_room"]["room_id"] == world.rooms["r2"].pk

    board = (
        world.master_api()
        .get(f"/api/events/{world.event.slug}/device-handover/board/")
        .data
    )
    a_pending = [p for p in board["pending_reports"] if p["report"]["code"] == "RPT-A"]
    assert a_pending == []  # now ready


# ---------------------------------------------------------------------------
# Scenario 2: device in transit when destination changes
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_scenario_in_transit_destination_change(world, orga_client):
    world.add_report("b", "RPT-B", "In-transit report", "r1", at(12))
    world.release("v1")
    assert world.assign("b", "d2").status_code == 201
    order = world.order_for("b")
    # Warehouse hands the device out; Hall 1 never confirms receipt.
    give_response = world.action("wh", order.pk, "give")
    assert give_response.status_code == 200
    old_token = give_response.data["next_action"]["step_token"]

    # Change destination to Hall 2 and publish v2 via the real entry.
    world.move_wip_slot("b", room_key="r2")
    world.release("v2", orga_client=orga_client)

    order = world.order_for("b")
    assert order.phase == OrderPhase.WAIT_RECEIVE
    legs = list(order.legs.order_by("pk"))
    old_leg = legs[0]
    assert old_leg.status == LegStatus.CANCELED
    recovery = order.open_leg
    assert recovery.kind == "return" and recovery.recovery is True
    assert recovery.dest_kind == "warehouse"
    assert recovery.given_at is not None  # the original give stands
    assert recovery.received_at is None

    row = world.sheet().data["orders"]
    row = next(o for o in row if o["report"]["code"] == "RPT-B")
    assert row["next_action"]["action"] == "receive"
    assert row["next_action"]["location"]["kind"] == "warehouse"

    # The old destination (Hall 1) must not be able to confirm receipt.
    assert world.action("h1", order.pk, "receive").status_code == 403
    # The old step token from the v1 sheet is no longer valid.
    assert (
        world.action("wh", order.pk, "receive", {"step_token": old_token}).status_code
        == 409
    )
    # Warehouse receives the recovery return.
    response = world.action("wh", order.pk, "receive")
    assert response.status_code == 200, response.data
    assert response.data["phase"] == OrderPhase.WAIT_GIVE
    new_out = order.open_leg
    assert new_out.kind == "out" and new_out.dest_room_id == world.rooms["r2"].pk

    # Re-dispatch to the new hall and complete receipt there.
    assert world.action("wh", order.pk, "give").status_code == 200
    response = world.action("h2", order.pk, "receive")
    assert response.status_code == 200
    assert response.data["phase"] == OrderPhase.READY
    assert response.data["custody_room"]["room_id"] == world.rooms["r2"].pk


# ---------------------------------------------------------------------------
# Scenario 3: same room / same device adjacent continuation
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_scenario_same_room_continuation(world):
    world.add_report(
        "c1", "RPT-C1", "First adjacent talk", "r3", at(9), 60
    )  # 09-00-10:00
    world.add_report(
        "c2", "RPT-C2", "Second adjacent talk", "r3", at(10), 60
    )  # 10:00-11:00
    world.release("v1")
    assert world.assign("c1", "d3").status_code == 201
    assert world.assign("c2", "d3").status_code == 201

    c1 = world.order_for("c1")
    c2 = world.order_for("c2")
    # C2 is linked as a continuation and has no live outbound leg.
    c2.refresh_from_db()
    assert c2.phase == OrderPhase.WAIT_CONTINUE
    assert c2.continuation_of_id == c1.pk
    assert c2.open_leg is None  # its initial OUT leg was canceled

    # Continuation before the predecessor is received is blocked.
    assert world.action("h3", c2.pk, "continue").status_code == 409

    # Complete the first session's chain warehouse -> Hall 3.
    assert world.action("wh", c1.pk, "give").status_code == 200
    assert world.action("h3", c1.pk, "receive").status_code == 200
    c1.refresh_from_db()
    assert c1.phase == OrderPhase.READY

    # Now Hall 3 confirms the in-place continuation for C2 (single confirmation).
    response = world.action("h3", c2.pk, "continue")
    assert response.status_code == 200, response.data
    assert response.data["phase"] == OrderPhase.READY
    assert response.data["custody_room"]["room_id"] == world.rooms["r3"].pk
    continue_leg = c2.legs.filter(kind="continue").first()
    assert continue_leg is not None and continue_leg.status == LegStatus.COMPLETE
    assert continue_leg.given_by_id == world.users["h3"].pk
    assert continue_leg.received_by_id == world.users["h3"].pk

    # Duplicate continuation is rejected.
    assert world.action("h3", c2.pk, "continue").status_code == 409

    board = (
        world.master_api()
        .get(f"/api/events/{world.event.slug}/device-handover/board/")
        .data
    )
    codes_ready = {p["report"]["code"]: p for p in board["pending_reports"]}
    assert "RPT-C1" not in codes_ready and "RPT-C2" not in codes_ready
    assert board["summary"]["ready"] == 2


@pytest.mark.django_db
def test_continuation_requires_matching_room_and_device(world):
    world.add_report("c1", "RPT-C1", "Talk one", "r3", at(9))
    world.add_report("c2", "RPT-C2", "Talk two in other room", "r4", at(10))
    world.release("v1")
    world.assign("c1", "d3")
    world.assign(
        "c2", "d3"
    )  # same device but different room -> overlap-free? times touch but rooms differ
    c2 = world.order_for("c2")
    # Different room means no continuation link; C2 keeps a normal OUT leg.
    c2.refresh_from_db()
    assert c2.phase == OrderPhase.WAIT_GIVE
    assert c2.continuation_of_id is None
    assert c2.open_leg.kind == "out"


# ---------------------------------------------------------------------------
# Conflicts after publish: flag, pause new hand-outs, returns still work
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_conflict_on_publish_pauses_handout_but_allows_return(world, orga_client):
    # v1: F1/F2 back-to-back on D5 (assignable), U on D4 fully signed.
    world.add_report("f1", "RPT-F1", "Conflict talk 1", "r5", at(13), 60)  # 13-14
    world.add_report(
        "f2", "RPT-F2", "Conflict talk 2", "r5", at(14), 60
    )  # 14-15 touching
    world.add_report("u", "RPT-U", "Unrelated stable talk", "r4", at(9), 60)
    world.release("v1")
    assert world.assign("f1", "d5").status_code == 201
    assert world.assign("f2", "d5").status_code == 201
    assert world.assign("u", "d4").status_code == 201

    u = world.order_for("u")
    assert world.action("wh", u.pk, "give").status_code == 200
    assert world.action("h4", u.pk, "receive").status_code == 200
    u_leg_before = u.legs.filter(kind="out", status="complete").first()
    assert u_leg_before.received_at is not None

    # v2 adjustments: F2 moves earlier and overlaps F1; U only shifts time.
    world.move_wip_slot("f2", start=at(13, 30), minutes=60)  # 13:30-14:30 overlaps F1
    world.move_wip_slot("u", start=at(9, 30), minutes=60)  # unrelated time change
    world.release("v2", orga_client=orga_client)

    sheet = world.sheet().data
    f1 = next(o for o in sheet["orders"] if o["report"]["code"] == "RPT-F1")
    f2 = next(o for o in sheet["orders"] if o["report"]["code"] == "RPT-F2")
    assert f1["conflict"] and f2["conflict"]
    assert f1["next_action"]["paused"] is True
    board = (
        world.master_api()
        .get(f"/api/events/{world.event.slug}/device-handover/board/")
        .data
    )
    assert board["summary"]["conflict"] == 2
    conflict_pending = {p["report"]["code"]: p for p in board["pending_reports"]}
    assert conflict_pending["RPT-F1"]["conflict"] is True

    # New warehouse hand-out for a conflicted arrangement is paused.
    f1_order = world.order_for("f1")
    response = world.action("wh", f1_order.pk, "give")
    assert response.status_code == 409
    assert "conflict" in response.data["detail"].lower()

    # The unrelated report's completed handover remains valid after its time change.
    u.refresh_from_db()
    assert u.phase == OrderPhase.READY
    u_leg_after = u.legs.filter(pk=u_leg_before.pk).first()
    assert u_leg_after.status == LegStatus.COMPLETE
    assert u_leg_after.received_at == u_leg_before.received_at

    # Returns can still complete under the conflict: Hall 4 gives back, warehouse receives.
    response = world.action("h4", u.pk, "give")
    assert response.status_code == 200, response.data
    response = world.action("wh", u.pk, "receive")
    assert response.status_code == 200, response.data
    assert response.data["phase"] == OrderPhase.RETURNED


# ---------------------------------------------------------------------------
# Removal flows
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_removed_after_receipt_requires_room_return(world, orga_client):
    world.add_report("a", "RPT-A", "Doomed talk", "r1", at(10))
    world.release("v1")
    world.assign("a", "d1")
    order = world.order_for("a")
    world.action("wh", order.pk, "give")
    world.action("h1", order.pk, "receive")

    # Remove the report from the WIP agenda and publish v2.
    world.move_wip_slot("a", delete=True)
    world.release("v2", orga_client=orga_client)

    order = world.order_for("a")
    assert order.phase == OrderPhase.WAIT_GIVE
    leg = order.open_leg
    assert leg.kind == "return"
    assert leg.source_room_id == world.rooms["r1"].pk
    assert leg.dest_kind == "warehouse"
    # Old room confirms the give, then warehouse confirms return.
    assert world.action("h1", order.pk, "give").status_code == 200
    assert world.action("wh", order.pk, "receive").status_code == 200
    order.refresh_from_db()
    assert order.phase == OrderPhase.RETURNED


@pytest.mark.django_db
def test_removed_while_in_transit_goes_to_warehouse_and_closes(world, orga_client):
    world.add_report("b", "RPT-B", "Doomed in transit", "r1", at(10))
    world.release("v1")
    world.assign("b", "d2")
    order = world.order_for("b")
    world.action("wh", order.pk, "give")

    world.move_wip_slot("b", delete=True)
    world.release("v2", orga_client=orga_client)

    order = world.order_for("b")
    recovery = order.open_leg
    assert recovery.recovery is True and recovery.re_dispatch is False
    response = world.action("wh", order.pk, "receive")
    assert response.status_code == 200
    assert response.data["phase"] == OrderPhase.RETURNED
    assert order.open_leg is None


@pytest.mark.django_db
def test_removed_before_handover_marks_withdrawn(world, orga_client):
    world.add_report("a", "RPT-A", "Never handed", "r1", at(10))
    world.release("v1")
    world.assign("a", "d1")
    order = world.order_for("a")
    world.move_wip_slot("a", delete=True)
    world.release("v2", orga_client=orga_client)
    order.refresh_from_db()
    assert order.phase == OrderPhase.WITHDRAWN
    assert order.open_leg is None


# ---------------------------------------------------------------------------
# Concurrency / linearisation invariants at service level
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_publish_after_receipt_uses_room_move_path(world, orga_client):
    """Serial order 1: receipt commits before publish reconciliation."""
    world.add_report("a", "RPT-A", "Talk", "r1", at(10))
    world.release("v1")
    world.assign("a", "d1")
    order = world.order_for("a")
    services.confirm_give(world.event, order.pk, world.users["wh"])
    services.confirm_receive(world.event, order.pk, world.users["h1"])

    world.move_wip_slot("a", room_key="r2")
    world.release("v2", orga_client=orga_client)

    order.refresh_from_db()
    assert order.phase == OrderPhase.WAIT_GIVE
    leg = order.open_leg
    assert leg.kind == "transfer"
    assert leg.source_room_id == world.rooms["r1"].pk


@pytest.mark.django_db
def test_publish_before_receipt_invalidates_old_destination(world, orga_client):
    """Serial order 2: reconciliation commits before the late receipt."""
    world.add_report("b", "RPT-B", "Talk", "r1", at(10))
    world.release("v1")
    world.assign("b", "d2")
    order = world.order_for("b")
    services.confirm_give(world.event, order.pk, world.users["wh"])

    world.move_wip_slot("b", room_key="r2")
    world.release("v2", orga_client=orga_client)

    # The old Hall 1 receipt is now rejected by the location check.
    with pytest.raises(HandoverPermissionDenied):
        services.confirm_receive(world.event, order.pk, world.users["h1"])
    # The warehouse recovery step is the single next action.
    action = services.compute_next_action(world.order_for("b"))
    assert action["action"] == "receive"
    assert action["location"]["kind"] == "warehouse"


@pytest.mark.django_db
def test_duplicate_service_give_only_one_transition(world):
    world.add_report("a", "RPT-A", "Talk", "r1", at(10))
    world.release("v1")
    world.assign("a", "d1")
    order = world.order_for("a")
    services.confirm_give(world.event, order.pk, world.users["wh"])
    # A second direct call must fail the guarded state transition.
    with pytest.raises(InvalidHandoverState):
        services.confirm_give(world.event, order.pk, world.users["wh"])
    assert HandoverLeg.objects.filter(order=order, kind="out").count() == 1


# ---------------------------------------------------------------------------
# Orga HTML entry
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_orga_board_page_and_session_action(world, orga_client):
    world.add_report("a", "RPT-A", "Web talk", "r1", at(10))
    world.release("v1")
    world.assign("a", "d1")
    order = world.order_for("a")

    response = orga_client.get(f"/orga/event/{world.event.slug}/device-handover/")
    assert response.status_code == 200
    assert "Device handover".encode() in response.content

    # Log in as the Hall 1 handler via a session client and POST the give.
    from django.test import Client

    handler_client = Client()
    handler_client.force_login(world.users["h1"])
    # h1 is not the warehouse giver for the initial OUT leg -> 403 via service,
    # the view catches HandoverError and redirects with an error message.
    response = handler_client.post(
        f"/orga/event/{world.event.slug}/device-handover/orders/{order.pk}/give/",
        {"revision": order.revision},
    )
    assert response.status_code == 302
    order.refresh_from_db()
    assert order.phase == OrderPhase.WAIT_GIVE  # unchanged

    wh_client = Client()
    wh_client.force_login(world.users["wh"])
    response = wh_client.post(
        f"/orga/event/{world.event.slug}/device-handover/orders/{order.pk}/give/",
        {"revision": order.revision},
    )
    assert response.status_code == 302
    order.refresh_from_db()
    assert order.phase == OrderPhase.WAIT_RECEIVE

    response = handler_client.post(
        f"/orga/event/{world.event.slug}/device-handover/orders/{order.pk}/receive/",
        {"revision": order.revision},
    )
    assert response.status_code == 302
    order.refresh_from_db()
    assert order.phase == OrderPhase.READY


@pytest.mark.django_db
def test_board_api_summary_counts(world):
    world.add_report("a", "RPT-A", "A", "r1", at(10))
    world.add_report("c1", "RPT-C1", "C1", "r3", at(9))
    world.add_report("c2", "RPT-C2", "C2", "r3", at(10))
    world.release("v1")
    world.assign("a", "d1")
    world.assign("c1", "d3")
    world.assign("c2", "d3")
    board = (
        world.master_api()
        .get(f"/api/events/{world.event.slug}/device-handover/board/")
        .data
    )
    assert board["summary"]["total"] == 3
    assert board["summary"]["waiting_continue"] == 1
    assert board["summary"]["waiting_give"] == 2  # A and C1


@pytest.mark.django_db
def test_detail_list_delete_and_manual_reconcile_endpoints(world):
    world.add_report("a", "RPT-A", "Talk", "r1", at(10))
    world.release("v1")
    world.assign("a", "d1")
    order = world.order_for("a")
    base = f"/api/events/{world.event.slug}/device-handover"
    master = world.master_api()

    # Device list and order detail.
    devices = master.get(f"{base}/devices/")
    assert devices.status_code == 200
    assert any(d["code"] == "D-001" for d in devices.data)
    detail = master.get(f"{base}/orders/{order.pk}/")
    assert detail.status_code == 200
    assert detail.data["report"]["code"] == "RPT-A"

    # A handler account may read the sheet/worklist but not run reconcile.
    assert world.api("h1").post(f"{base}/reconcile/", {}).status_code == 403
    reconcile = master.post(f"{base}/reconcile/", {})
    assert reconcile.status_code == 200
    assert reconcile.data["schedule_version"] == "v1"

    # Master can remove a handler designation; the user then loses action rights.
    handler = DeviceHandler.objects.get(event=world.event, user=world.users["h1"])
    delete = master.delete(f"{base}/handlers/{handler.pk}/")
    assert delete.status_code == 204
    assert not DeviceHandler.objects.filter(pk=handler.pk).exists()
    response = world.action("h1", order.pk, "give")
    assert response.status_code == 403
