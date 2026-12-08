"""Business logic for the device handover sheet.

All mutating operations are transactional and serialised per event through a
locked :class:`HandoverBoard` row (``SELECT ... FOR UPDATE`` on PostgreSQL;
SQLite relies on the conditional state updates below).  Every transition is a
guarded state change: duplicate submissions and stale sheets can never move a
device a second time.

The reconciliation entry point :func:`reconcile_schedule` is invoked from the
``schedule_release`` signal, i.e. inside the same transaction as
``Schedule.freeze`` when a new agenda version is published through Pretalx'
real release entry.
"""

from __future__ import annotations

import uuid
from collections import defaultdict

from django.db import transaction
from django.db.models import F
from django.utils.timezone import now as timezone_now

from pretalx.devicehandover.errors import (
    DeviceConflict,
    HandoverPermissionDenied,
    InvalidHandoverState,
    StaleHandoverSheet,
    ValidationError,
)
from pretalx.devicehandover.models import (
    Device,
    DeviceHandler,
    HandoverBoard,
    HandoverLeg,
    HandoverOrder,
    LegKind,
    LegStatus,
    LocationKind,
    OrderPhase,
)

# Team flags that count as master control for an event.
MASTER_PERMISSIONS = {
    "can_change_submissions",
    "can_change_event_settings",
    "can_change_teams",
    "can_change_organiser_settings",
    "can_create_events",
}


# ---------------------------------------------------------------------------
# Permission helpers
# ---------------------------------------------------------------------------


def is_master_control(user, event) -> bool:
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_administrator", False):
        return True
    try:
        return bool(user.get_permissions_for_event(event) & MASTER_PERMISSIONS)
    except Exception:  # pragma: no cover - defensive
        return False


def assert_master_control(user, event):
    if not is_master_control(user, event):
        raise HandoverPermissionDenied(
            "Only the event's master-control organizers may manage devices and handlers."
        )


def handler_locations(user, event):
    """Return the location descriptors the user is designated for."""
    rows = DeviceHandler.objects.filter(event=event, user=user).select_related("room")
    return [
        {
            "kind": row.location_kind,
            "room_id": row.room_id,
            "room_name": str(row.room) if row.room_id else None,
            "handler_id": row.pk,
        }
        for row in rows
    ]


def assert_location_handler(user, event, kind: str, room_id: int | None = None):
    """Require that ``user`` is the designated handler for ``kind``/``room``."""
    if user is None or not getattr(user, "is_authenticated", False):
        raise HandoverPermissionDenied("Authentication required.")
    if getattr(user, "is_administrator", False):
        return True
    qs = DeviceHandler.objects.filter(event=event, user=user, location_kind=kind)
    if kind == LocationKind.ROOM:
        qs = qs.filter(room_id=room_id)
    else:
        qs = qs.filter(room__isnull=True)
    if not qs.exists():
        target = (
            "the warehouse" if kind == LocationKind.WAREHOUSE else f"room {room_id}"
        )
        raise HandoverPermissionDenied(
            f"You are not the designated {kind} handler for {target}."
        )
    return True


# ---------------------------------------------------------------------------
# Board lock / revision helpers
# ---------------------------------------------------------------------------


@transaction.atomic
def lock_board(event) -> HandoverBoard:
    board, _ = HandoverBoard.objects.get_or_create(event=event)
    # select_for_update is a no-op on SQLite but gives real row locks on
    # PostgreSQL, serialising publish-reconcile against sign-off transactions.
    return HandoverBoard.objects.select_for_update().get(pk=board.pk)


def _check_revision(order: HandoverOrder, expected_revision) -> None:
    if expected_revision is not None and int(expected_revision) != order.revision:
        raise StaleHandoverSheet(
            f"Handover sheet revision {expected_revision} is outdated "
            f"(current revision {order.revision}); please reload the sheet."
        )


def _bump(order: HandoverOrder, fields: list[str] | None = None) -> None:
    order.revision = F("revision") + 1
    update = ["revision", "updated"]
    if fields:
        update.extend(fields)
    order.save(update_fields=list(set(update)))
    order.refresh_from_db(fields=["revision"])


def _location_descriptor(kind: str, room=None) -> dict:
    return {
        "kind": kind,
        "room_id": room.pk if room is not None else None,
        "room_name": str(room) if room is not None else None,
    }


# ---------------------------------------------------------------------------
# Device / handler management (master control)
# ---------------------------------------------------------------------------


@transaction.atomic
def create_device(event, code: str, label: str = "", actor=None) -> Device:
    assert_master_control(actor, event)
    code = (code or "").strip()
    if not code:
        raise ValidationError("Device code is required.")
    if Device.objects.filter(event=event, code__iexact=code).exists():
        raise ValidationError(
            f"A device with code {code!r} already exists for this event."
        )
    device = Device.objects.create(event=event, code=code, label=(label or "").strip())
    device.log_action(
        "devicehandover.device.create", data={"code": code}, person=actor, orga=True
    )
    return device


@transaction.atomic
def designate_handler(
    event,
    user,
    location_kind: str,
    room=None,
    actor=None,
) -> DeviceHandler:
    assert_master_control(actor, event)
    if location_kind not in LocationKind.values:
        raise ValidationError("location_kind must be 'warehouse' or 'room'.")
    if location_kind == LocationKind.ROOM:
        if room is None or getattr(room, "event_id", None) != event.pk:
            raise ValidationError("A room of this event is required for room handlers.")
    else:
        room = None
    if user is None or getattr(user, "pk", None) is None:
        raise ValidationError("An existing organizer account (user) is required.")
    existing = DeviceHandler.objects.filter(
        event=event, user=user, location_kind=location_kind, room=room
    ).first()
    if existing:
        return existing
    handler = DeviceHandler.objects.create(
        event=event,
        user=user,
        location_kind=location_kind,
        room=room,
        designated_by=actor if getattr(actor, "pk", None) else None,
    )
    handler.log_action(
        "devicehandover.handler.designate",
        data={
            "user": user.email,
            "location": location_kind,
            "room": room.pk if room else None,
        },
        person=actor,
        orga=True,
    )
    return handler


@transaction.atomic
def remove_handler(event, handler_id: int, actor=None) -> None:
    assert_master_control(actor, event)
    handler = DeviceHandler.objects.filter(pk=handler_id, event=event).first()
    if handler is None:
        from pretalx.devicehandover.errors import HandoverNotFound

        raise HandoverNotFound("Handler designation not found.")
    handler.log_action(
        "devicehandover.handler.remove",
        data={"user": handler.user.email},
        person=actor,
        orga=True,
    )
    handler.delete()


# ---------------------------------------------------------------------------
# Conflict detection
# ---------------------------------------------------------------------------


def compute_conflicts(event) -> dict[int, set[int]]:
    """Return ``{order_id: {conflicting_order_id, ...}}`` for device overlaps.

    Two planned intervals overlap only when they intersect strictly; sessions
    that touch end-to-start (``a.end == b.start``) are adjacent and allowed.
    """
    orders = list(
        HandoverOrder.objects.filter(event=event)
        .exclude(phase=OrderPhase.WITHDRAWN)
        .exclude(plan_start__isnull=True)
        .exclude(plan_end__isnull=True)
        .only("id", "device_id", "plan_start", "plan_end")
    )
    by_device: dict[int, list[HandoverOrder]] = defaultdict(list)
    for order in orders:
        by_device[order.device_id].append(order)

    conflicts: dict[int, set[int]] = defaultdict(set)
    for group in by_device.values():
        group.sort(key=lambda o: (o.plan_start, o.pk))
        for index, current in enumerate(group):
            for other in group[index + 1 :]:
                # Strict intersection: touching endpoints are back-to-back, not overlap.
                if (
                    current.plan_start < other.plan_end
                    and other.plan_start < current.plan_end
                ):
                    conflicts[current.pk].add(other.pk)
                    conflicts[other.pk].add(current.pk)
    return dict(conflicts)


def order_conflict(order: HandoverOrder, conflicts: dict | None = None) -> set[int]:
    if conflicts is None:
        conflicts = compute_conflicts(order.event)
    return conflicts.get(order.pk, set())


# ---------------------------------------------------------------------------
# Assignment
# ---------------------------------------------------------------------------


def _current_public_slot(event, submission):
    schedule = event.current_schedule
    if schedule is None:
        return None, None
    slot = (
        schedule.scheduled_talks.filter(submission=submission)
        .select_related("room")
        .order_by("start")
        .first()
    )
    return schedule, slot


@transaction.atomic
def assign_device(
    event,
    submission,
    device: Device,
    actor=None,
    expected_revision: int | None = None,
) -> HandoverOrder:
    """Assign ``device`` to a report in the currently published agenda.

    Assignment-time overlap with another plan of the same device is rejected;
    overlaps introduced later by agenda edits are tolerated on release and
    flagged by reconciliation (and pause new warehouse hand-outs).
    """
    assert_master_control(actor, event)
    lock_board(event)
    if device.event_id != event.pk:
        raise ValidationError("The device belongs to a different event.")
    if getattr(submission, "event_id", None) != event.pk:
        raise ValidationError("The report belongs to a different event.")

    schedule, slot = _current_public_slot(event, submission)
    if slot is None:
        raise ValidationError(
            "Only reports in the currently published public agenda can be assigned a device."
        )

    existing = HandoverOrder.objects.filter(event=event, submission=submission).first()
    if existing is not None:
        _check_revision(existing, expected_revision)
        if existing.device_id != device.pk:
            if existing.phase in (OrderPhase.WAIT_RECEIVE, OrderPhase.READY):
                raise InvalidHandoverState(
                    "The device is already in a handover flow or held by a room; "
                    "complete the handover or return the device before reassigning."
                )
            open_leg = existing.open_leg
            if open_leg is not None and (open_leg.given_at or open_leg.received_at):
                raise InvalidHandoverState(
                    "A hand-over has already been confirmed for this order; "
                    "it cannot be reassigned until the cycle is closed."
                )
            # Nothing physical has moved: cancel the stale leg and re-point.
            if open_leg is not None:
                open_leg.status = LegStatus.CANCELED
                open_leg.canceled_at = timezone_now()
                open_leg.cancel_reason = "device reassigned by master control"
                open_leg.save(update_fields=["status", "canceled_at", "cancel_reason"])
            existing.device = device
            existing.schedule = schedule
            existing.plan_room = slot.room
            existing.plan_start = slot.start
            existing.plan_end = slot.real_end
            existing.phase = OrderPhase.WAIT_GIVE
            existing.continuation_of = None
            existing.custody_room = None
            existing.last_change = "device_reassigned"
            existing.save()
            _bump(existing)
            order = existing
        else:
            order = existing
    else:
        order = HandoverOrder.objects.create(
            event=event,
            submission=submission,
            device=device,
            schedule=schedule,
            plan_room=slot.room,
            plan_start=slot.start,
            plan_end=slot.real_end,
            phase=OrderPhase.WAIT_GIVE,
            revision=1,
            last_change="assigned",
        )

    # Planning overlap check against all *other* current orders.
    conflicts = compute_conflicts(event)
    if order.pk in conflicts:
        raise DeviceConflict(
            "This device is already planned for an overlapping time slot; "
            "adjacent (back-to-back) sessions are allowed."
        )

    _configure_initial_step(order)
    rebuild_continuation_links(event)
    order.log_action(
        "devicehandover.assign",
        data={"device": device.code, "submission": submission.code},
        person=actor,
        orga=True,
    )
    order.refresh_from_db()
    return order


def _create_out_leg(order: HandoverOrder, *, recovery: bool = False) -> HandoverLeg:
    return HandoverLeg.objects.create(
        order=order,
        event=order.event,
        kind=LegKind.OUT,
        status=LegStatus.OPEN,
        source_kind=LocationKind.WAREHOUSE,
        source_room=None,
        dest_kind=LocationKind.ROOM,
        dest_room=order.plan_room,
        recovery=recovery,
    )


def _configure_initial_step(order: HandoverOrder) -> None:
    """Create the first open leg for a freshly assigned/reset order unless it
    is part of a same-room adjacent continuation chain."""
    if order.phase == OrderPhase.WAIT_CONTINUE and order.continuation_of_id:
        return
    if order.open_leg is None:
        _create_out_leg(order)
        order.phase = OrderPhase.WAIT_GIVE
        order.save(update_fields=["phase", "updated"])


# ---------------------------------------------------------------------------
# Continuation chains
# ---------------------------------------------------------------------------


def _predecessor_for(order: HandoverOrder, candidates) -> HandoverOrder | None:
    """Find the immediately preceding same-device/same-room adjacent order."""
    if not order.plan_room_id or not order.plan_start or not order.plan_end:
        return None
    best = None
    for candidate in candidates:
        if candidate.pk == order.pk:
            continue
        if candidate.device_id != order.device_id:
            continue
        if candidate.plan_room_id != order.plan_room_id:
            continue
        if not candidate.plan_end or not candidate.plan_start:
            continue
        if candidate.plan_end > order.plan_start:
            continue  # overlaps or starts after this order
        if (
            best is None
            or candidate.plan_end > best.plan_end
            or (candidate.plan_end == best.plan_end and candidate.pk > best.pk)
        ):
            best = candidate
    return best


@transaction.atomic
def rebuild_continuation_links(event) -> None:
    """(Re)build same-room in-place continuation links for the current plan.

    Only orders that have not yet completed any physical confirmation are moved
    onto a continuation path; already-received/continued orders keep their
    custody and are handled by the room-move rules during reconciliation.
    """
    orders = list(
        HandoverOrder.objects.filter(event=event)
        .exclude(phase=OrderPhase.WITHDRAWN)
        .select_related("plan_room", "continuation_of")
        .order_by("plan_start", "pk")
    )

    for order in orders:
        predecessor = _predecessor_for(order, orders)
        eligible = predecessor is not None

        if order.phase == OrderPhase.WAIT_CONTINUE:
            if eligible and order.continuation_of_id != predecessor.pk:
                order.continuation_of = predecessor
                order.save(update_fields=["continuation_of", "updated"])
            elif not eligible:
                order.continuation_of = None
                order.phase = OrderPhase.WAIT_GIVE
                order.save(update_fields=["continuation_of", "phase", "updated"])
                if order.open_leg is None:
                    _create_out_leg(order)
        elif order.phase == OrderPhase.WAIT_GIVE:
            leg = order.open_leg
            if (
                eligible
                and leg is not None
                and leg.kind == LegKind.OUT
                and leg.status == LegStatus.OPEN
                and leg.given_at is None
                and leg.received_at is None
            ):
                # The device will already be in this room via the predecessor.
                leg.status = LegStatus.CANCELED
                leg.canceled_at = timezone_now()
                leg.cancel_reason = "same-room adjacent continuation"
                leg.save(update_fields=["status", "canceled_at", "cancel_reason"])
                order.continuation_of = predecessor
                order.phase = OrderPhase.WAIT_CONTINUE
                order.last_change = "continuation_linked"
                order.save(
                    update_fields=[
                        "continuation_of",
                        "phase",
                        "last_change",
                        "updated",
                    ]
                )
        elif order.phase == OrderPhase.READY and order.continuation_of_id:
            # Historical link after a completed continuation: keep it.
            pass


# ---------------------------------------------------------------------------
# Publish reconciliation
# ---------------------------------------------------------------------------


@transaction.atomic
def reconcile_schedule(schedule, user=None) -> HandoverBoard:
    """Reconcile every order with the just-published ``schedule``.

    Runs inside the release transaction when invoked from the signal receiver.
    The state-aware transitions guarantee a linearisable order with concurrent
    sign-offs: a confirmation that committed first is observed here, and a
    reconciliation that committed first invalidates the old step so the
    late confirmation is rejected.
    """
    event = schedule.event
    board = lock_board(event)

    orders = list(
        HandoverOrder.objects.select_for_update()
        .filter(event=event)
        .select_related("plan_room", "custody_room", "submission", "device")
        .order_by("pk")
    )
    legs = list(
        HandoverLeg.objects.select_for_update().filter(event=event).order_by("pk")
    )
    legs_by_order: dict[int, list[HandoverLeg]] = defaultdict(list)
    for leg in legs:
        legs_by_order[leg.order_id].append(leg)

    effective_slots = {
        slot.submission_id: slot
        for slot in schedule.scheduled_talks
        if slot.submission_id
    }

    for order in orders:
        order_legs = legs_by_order.get(order.pk, [])
        open_leg = next(
            (leg for leg in reversed(order_legs) if leg.status == LegStatus.OPEN),
            None,
        )
        slot = effective_slots.get(order.submission_id)
        if slot is None:
            _reconcile_removed(order, open_leg, schedule, user)
        else:
            _reconcile_present(order, open_leg, slot, schedule, user)

    rebuild_continuation_links(event)

    board.revision = F("revision") + 1
    board.last_schedule = schedule
    board.reconciled_at = timezone_now()
    board.save(
        update_fields=["revision", "last_schedule_id", "reconciled_at", "updated"]
    )
    board.refresh_from_db(fields=["revision"])
    return board


def _cancel_leg(leg: HandoverLeg, reason: str) -> None:
    leg.status = LegStatus.CANCELED
    leg.canceled_at = timezone_now()
    leg.cancel_reason = reason[:190]
    leg.save(update_fields=["status", "canceled_at", "cancel_reason"])


def _open_recovery_return(
    order: HandoverOrder, old_leg: HandoverLeg, reason: str, *, re_dispatch: bool = True
) -> HandoverLeg:
    """Cancel an in-flight leg whose destination changed and open the warehouse
    recovery leg that must be received before re-dispatch."""
    _cancel_leg(old_leg, reason)
    recovery = HandoverLeg.objects.create(
        order=order,
        event=order.event,
        kind=LegKind.RETURN,
        status=LegStatus.OPEN,
        source_kind=old_leg.source_kind,
        source_room_id=old_leg.source_room_id,
        dest_kind=LocationKind.WAREHOUSE,
        dest_room=None,
        recovery=True,
        re_dispatch=re_dispatch,
        # The give side already happened under the old leg.
        given_at=old_leg.given_at or timezone_now(),
        given_by_id=old_leg.given_by_id,
        step_token=uuid.uuid4(),
    )
    order.phase = OrderPhase.WAIT_RECEIVE
    order.last_change = (
        "destination_changed_warehouse_recovery"
        if re_dispatch
        else "removed_in_transit_warehouse_recovery"
    )
    return recovery


def _reconcile_present(order, open_leg, slot, schedule, user):
    new_room = slot.room
    new_start = slot.start
    new_end = slot.real_end
    room_changed = order.plan_room_id != new_room.pk
    time_changed = order.plan_start != new_start or order.plan_end != new_end
    version_changed = order.schedule_id != schedule.pk

    order.schedule = schedule
    order.plan_room = new_room
    order.plan_start = new_start
    order.plan_end = new_end

    if (
        order.phase == OrderPhase.WAIT_GIVE
        and open_leg is not None
        and open_leg.given_at is None
    ):
        # Nothing has physically moved: the new hall/time are authoritative and
        # the same source confirmation simply targets the updated destination.
        if (
            open_leg.dest_kind == LocationKind.ROOM
            and open_leg.dest_room_id != new_room.pk
        ):
            open_leg.dest_room = new_room
            open_leg.save(update_fields=["dest_room_id", "updated"])
        if room_changed:
            order.last_change = "room_updated_before_handover"
        elif time_changed:
            order.last_change = "time_updated_before_handover"
    elif (
        order.phase == OrderPhase.WAIT_RECEIVE
        and open_leg is not None
        and open_leg.given_at
        and not open_leg.received_at
    ):
        if open_leg.kind == LegKind.RETURN:
            # A return already on its way to the warehouse still completes.
            order.last_change = "plan_updated_during_return"
        elif (
            open_leg.dest_kind == LocationKind.ROOM
            and open_leg.dest_room_id != new_room.pk
        ):
            # Given but not received and the destination changed: the old
            # destination may no longer confirm; warehouse recovery first.
            _open_recovery_return(
                order,
                open_leg,
                f"destination changed from room {open_leg.dest_room_id} to {new_room.pk} "
                "before receipt",
            )
            order.log_action(
                "devicehandover.reconcile.destination_change",
                data={
                    "old_destination_room": open_leg.dest_room_id,
                    "new_room": new_room.pk,
                },
                person=user,
                orga=True,
            )
        else:
            order.last_change = (
                "time_updated_in_transit" if time_changed else order.last_change
            )
    elif order.phase == OrderPhase.READY:
        if order.custody_room_id and order.custody_room_id != new_room.pk:
            # Device is still held by the actual receiving room; that room must
            # give before the new hall can receive.
            HandoverLeg.objects.create(
                order=order,
                event=order.event,
                kind=LegKind.TRANSFER,
                status=LegStatus.OPEN,
                source_kind=LocationKind.ROOM,
                source_room=order.custody_room,
                dest_kind=LocationKind.ROOM,
                dest_room=new_room,
            )
            order.phase = OrderPhase.WAIT_GIVE
            order.last_change = "moved_room_awaiting_old_room_give"
            order.log_action(
                "devicehandover.reconcile.room_move",
                data={
                    "old_room": order.custody_room_id,
                    "new_room": new_room.pk,
                },
                person=user,
                orga=True,
            )
        elif room_changed:
            order.last_change = "room_unchanged_custody"
    elif order.phase == OrderPhase.WAIT_CONTINUE:
        order.last_change = "plan_updated_awaiting_continuation"
    elif order.phase == OrderPhase.RETURNED:
        # A new published version still lists this report with the device:
        # start a fresh dispatch cycle.
        if open_leg is None:
            _create_out_leg(order)
            order.phase = OrderPhase.WAIT_GIVE
            order.last_change = "new_version_redispatch"
    elif order.phase == OrderPhase.WITHDRAWN:
        order.withdrawn_at = None
        if open_leg is None:
            _create_out_leg(order)
            order.phase = OrderPhase.WAIT_GIVE
            order.last_change = "reappeared_in_agenda"

    order.save()
    if version_changed or room_changed or time_changed:
        _bump(order)


def _reconcile_removed(order, open_leg, schedule, user):
    order.schedule = schedule
    if order.withdrawn_at is None:
        order.withdrawn_at = timezone_now()

    if order.phase == OrderPhase.READY and order.custody_room_id:
        # Report pulled from the agenda while the old room holds the device:
        # the old room must hand over before the warehouse can take it back.
        if open_leg is None:
            HandoverLeg.objects.create(
                order=order,
                event=order.event,
                kind=LegKind.RETURN,
                status=LegStatus.OPEN,
                source_kind=LocationKind.ROOM,
                source_room=order.custody_room,
                dest_kind=LocationKind.WAREHOUSE,
                dest_room=None,
            )
            order.phase = OrderPhase.WAIT_GIVE
            order.last_change = "removed_awaiting_room_return_give"
    elif (
        order.phase == OrderPhase.WAIT_GIVE
        and open_leg is not None
        and open_leg.given_at is None
    ):
        _cancel_leg(open_leg, "report removed from published agenda before hand-over")
        order.phase = OrderPhase.WITHDRAWN
        order.last_change = "removed_before_handover"
    elif (
        order.phase == OrderPhase.WAIT_RECEIVE
        and open_leg is not None
        and open_leg.given_at
        and not open_leg.received_at
        and open_leg.kind != LegKind.RETURN
    ):
        _open_recovery_return(
            order,
            open_leg,
            "report removed from published agenda while device in transit",
            re_dispatch=False,
        )
    elif order.phase == OrderPhase.RETURNED:
        order.phase = OrderPhase.WITHDRAWN
        order.last_change = "report_removed_after_return"
    elif order.phase == OrderPhase.WAIT_CONTINUE:
        order.phase = OrderPhase.WITHDRAWN
        order.continuation_of = None
        order.last_change = "removed_before_continuation"

    order.save()
    _bump(order)
    order.log_action(
        "devicehandover.reconcile.removed",
        data={"schedule": schedule.version},
        person=user,
        orga=True,
    )


# ---------------------------------------------------------------------------
# Confirmation actions
# ---------------------------------------------------------------------------


def _get_locked_order(event, order_id) -> HandoverOrder:
    order = (
        HandoverOrder.objects.select_for_update()
        .filter(pk=order_id, event=event)
        .first()
    )
    if order is None:
        from pretalx.devicehandover.errors import HandoverNotFound

        raise HandoverNotFound("Handover order not found for this event.")
    return order


@transaction.atomic
def confirm_give(
    event,
    order_id: int,
    user,
    expected_revision: int | None = None,
    step_token: str | None = None,
) -> HandoverOrder:
    board = lock_board(event)  # noqa: F841 - serialises with reconciliation
    order = _get_locked_order(event, order_id)
    _check_revision(order, expected_revision)

    leg = order.open_leg
    if leg is not None and leg.status == LegStatus.OPEN and leg.given_at is None:
        if step_token and str(leg.step_token) != str(step_token):
            raise StaleHandoverSheet(
                "The hand-over step token is outdated; reload the sheet."
            )
        assert_location_handler(user, event, leg.source_kind, leg.source_room_id)

        # Conflicts pause *new* warehouse hand-outs; transfer/return gives and
        # all receipt/return steps remain possible.
        if leg.kind == LegKind.OUT:
            conflicts = compute_conflicts(event)
            if order.pk in conflicts:
                raise DeviceConflict(
                    "The planned times for this device overlap; resolve the conflict "
                    "at master control before new devices are handed out."
                )

        # Conditional transition: the guard makes duplicate/concurrent submits
        # race-safe on every database backend, not only where FOR UPDATE locks.
        new_token = uuid.uuid4()
        updated = HandoverLeg.objects.filter(
            pk=leg.pk, status=LegStatus.OPEN, given_at__isnull=True
        ).update(
            given_at=timezone_now(),
            given_by=user,
            step_token=new_token,
        )
        if updated == 0:
            raise InvalidHandoverState(
                "This hand-over step was already confirmed; the device cannot be moved twice."
            )
        HandoverOrder.objects.filter(pk=order.pk).update(
            phase=OrderPhase.WAIT_RECEIVE, revision=F("revision") + 1
        )
        order.log_action(
            "devicehandover.give",
            data={"leg": leg.pk, "kind": leg.kind, "from": leg.source_kind},
            person=user,
        )
        order.refresh_from_db()
        return order

    if order.phase == OrderPhase.READY and order.custody_room_id:
        # No open leg: the holding room initiates the return to the warehouse
        # and confirms the give side in the same step. Guard the phase flip so
        # two concurrent return submits cannot create two return legs.
        assert_location_handler(user, event, LocationKind.ROOM, order.custody_room_id)
        flipped = HandoverOrder.objects.filter(
            pk=order.pk, phase=OrderPhase.READY
        ).update(
            phase=OrderPhase.WAIT_RECEIVE,
            last_change="return_initiated_by_room",
            revision=F("revision") + 1,
        )
        if flipped == 0:
            raise InvalidHandoverState("The order state changed; reload the sheet.")
        leg = HandoverLeg.objects.create(
            order=order,
            event=event,
            kind=LegKind.RETURN,
            status=LegStatus.OPEN,
            source_kind=LocationKind.ROOM,
            source_room=order.custody_room,
            dest_kind=LocationKind.WAREHOUSE,
            dest_room=None,
            given_at=timezone_now(),
            given_by=user,
        )
        order.log_action(
            "devicehandover.return_give",
            data={"leg": leg.pk, "room": order.custody_room_id},
            person=user,
        )
        order.refresh_from_db()
        return order

    raise InvalidHandoverState(
        "No pending hand-over (give) step for this order; reload the handover sheet."
    )


@transaction.atomic
def confirm_receive(
    event,
    order_id: int,
    user,
    expected_revision: int | None = None,
    step_token: str | None = None,
) -> HandoverOrder:
    board = lock_board(event)  # noqa: F841
    order = _get_locked_order(event, order_id)
    _check_revision(order, expected_revision)

    leg = order.open_leg
    if (
        leg is None
        or leg.status != LegStatus.OPEN
        or not leg.given_at
        or leg.received_at
    ):
        raise InvalidHandoverState(
            "No pending receipt step for this order; the sheet may be outdated."
        )
    if step_token and str(leg.step_token) != str(step_token):
        raise StaleHandoverSheet(
            "The receipt step token is outdated; reload the sheet."
        )

    assert_location_handler(user, event, leg.dest_kind, leg.dest_room_id)

    updated = HandoverLeg.objects.filter(
        pk=leg.pk,
        status=LegStatus.OPEN,
        given_at__isnull=False,
        received_at__isnull=True,
    ).update(
        received_at=timezone_now(),
        received_by=user,
        status=LegStatus.COMPLETE,
    )
    if updated == 0:
        raise InvalidHandoverState(
            "This receipt was already confirmed; the device cannot be received twice."
        )

    if leg.kind in (LegKind.OUT, LegKind.TRANSFER):
        HandoverOrder.objects.filter(pk=order.pk).update(
            phase=OrderPhase.READY,
            custody_room=leg.dest_room,
            last_change="received_by_room",
            revision=F("revision") + 1,
        )
    elif leg.kind == LegKind.RETURN:
        if leg.recovery and leg.re_dispatch:
            # Warehouse took the recovery return after a destination change:
            # re-dispatch to the current effective destination as the single
            # next executable step.
            HandoverOrder.objects.filter(pk=order.pk).update(
                phase=OrderPhase.WAIT_GIVE,
                custody_room=None,
                last_change="recovery_returned_redispatch",
                revision=F("revision") + 1,
            )
            _create_out_leg(order)
            order.log_action(
                "devicehandover.recovery_received_redispatch",
                data={"leg": leg.pk, "new_room": order.plan_room_id},
                person=user,
            )
            order.refresh_from_db()
            return order
        HandoverOrder.objects.filter(pk=order.pk).update(
            phase=OrderPhase.RETURNED,
            custody_room=None,
            last_change=(
                "removed_in_transit_returned"
                if leg.recovery
                else "returned_to_warehouse"
            ),
            revision=F("revision") + 1,
        )

    order.log_action(
        "devicehandover.receive",
        data={"leg": leg.pk, "kind": leg.kind, "to": leg.dest_kind},
        person=user,
    )
    order.refresh_from_db()
    return order


@transaction.atomic
def confirm_continue(
    event,
    order_id: int,
    user,
    expected_revision: int | None = None,
    step_token: str | None = None,
) -> HandoverOrder:
    board = lock_board(event)  # noqa: F841
    order = _get_locked_order(event, order_id)
    _check_revision(order, expected_revision)

    if order.phase != OrderPhase.WAIT_CONTINUE or not order.continuation_of_id:
        raise InvalidHandoverState(
            "This order is not waiting for a same-room in-place continuation confirmation."
        )
    predecessor = (
        HandoverOrder.objects.filter(pk=order.continuation_of_id, event=event)
        .select_related("custody_room")
        .first()
    )
    if predecessor is None or predecessor.phase != OrderPhase.READY:
        raise InvalidHandoverState(
            "The preceding session has not been received in the room yet."
        )
    if (
        not predecessor.custody_room_id
        or predecessor.custody_room_id != order.plan_room_id
        or predecessor.device_id != order.device_id
    ):
        raise InvalidHandoverState(
            "The continuation no longer matches the current room/device arrangement."
        )
    if (
        predecessor.plan_end
        and order.plan_start
        and predecessor.plan_end > order.plan_start
    ):
        raise DeviceConflict(
            "The adjacent sessions overlap; continuation is not allowed."
        )

    assert_location_handler(user, event, LocationKind.ROOM, order.plan_room_id)

    # Conditional phase flip prevents duplicate continuation confirms.
    flipped = HandoverOrder.objects.filter(
        pk=order.pk, phase=OrderPhase.WAIT_CONTINUE
    ).update(
        phase=OrderPhase.READY,
        custody_room=order.plan_room,
        last_change="continued_in_place",
        revision=F("revision") + 1,
    )
    if flipped == 0:
        raise InvalidHandoverState("Continuation was already confirmed for this order.")

    leg = HandoverLeg.objects.create(
        order=order,
        event=event,
        kind=LegKind.CONTINUE,
        status=LegStatus.COMPLETE,
        source_kind=LocationKind.ROOM,
        source_room=order.plan_room,
        dest_kind=LocationKind.ROOM,
        dest_room=order.plan_room,
        given_at=timezone_now(),
        given_by=user,
        received_at=timezone_now(),
        received_by=user,
    )
    order.log_action(
        "devicehandover.continue",
        data={"leg": leg.pk, "continues_from": predecessor.pk},
        person=user,
    )
    order.refresh_from_db()
    return order


# ---------------------------------------------------------------------------
# Read models / next-step computation
# ---------------------------------------------------------------------------


def compute_next_action(
    order: HandoverOrder, conflicts: dict | None = None
) -> dict | None:
    """Return the single executable next step for the现场, or ``None``."""
    conflict_ids = order_conflict(order, conflicts)
    leg = order.open_leg

    if leg is not None and leg.status == LegStatus.OPEN:
        if not leg.given_at:
            action = "give"
            location = _location_descriptor(leg.source_kind, leg.source_room)
            paused = leg.kind == LegKind.OUT and bool(conflict_ids)
            return {
                "action": action,
                "label": "confirm_hand_over",
                "location": location,
                "leg_id": leg.pk,
                "step_token": str(leg.step_token),
                "kind": leg.kind,
                "paused": paused,
                "blocked_reason": "device_time_conflict" if paused else None,
            }
        if not leg.received_at:
            return {
                "action": "receive",
                "label": "confirm_receipt",
                "location": _location_descriptor(leg.dest_kind, leg.dest_room),
                "leg_id": leg.pk,
                "step_token": str(leg.step_token),
                "kind": leg.kind,
                "paused": False,
                "blocked_reason": None,
            }

    if order.phase == OrderPhase.WAIT_CONTINUE:
        predecessor = order.continuation_of
        if predecessor is not None and predecessor.phase == OrderPhase.READY:
            return {
                "action": "continue",
                "label": "confirm_in_place_continuation",
                "location": _location_descriptor(LocationKind.ROOM, order.plan_room),
                "leg_id": None,
                "step_token": None,
                "kind": LegKind.CONTINUE,
                "paused": bool(conflict_ids),
                "blocked_reason": "device_time_conflict" if conflict_ids else None,
                "continues_from": predecessor.submission.code,
            }
        return {
            "action": None,
            "label": "waiting_for_previous_session",
            "location": _location_descriptor(LocationKind.ROOM, order.plan_room),
            "leg_id": None,
            "step_token": None,
            "kind": LegKind.CONTINUE,
            "paused": False,
            "blocked_reason": None,
            "waiting_for": predecessor.submission.code if predecessor else None,
        }

    if order.phase == OrderPhase.READY and order.custody_room_id:
        # If a linked successor is still waiting to continue, the room's next
        # step lives on that successor row, not on a return of this device.
        pending_successor = (
            HandoverOrder.objects.filter(
                continuation_of=order, phase=OrderPhase.WAIT_CONTINUE
            )
            .only("pk", "submission__code")
            .first()
        )
        if pending_successor is not None:
            return {
                "action": None,
                "label": "device_continues_to_next_session",
                "location": _location_descriptor(LocationKind.ROOM, order.custody_room),
                "leg_id": None,
                "step_token": None,
                "kind": LegKind.CONTINUE,
                "paused": False,
                "blocked_reason": None,
                "continues_to": pending_successor.submission.code,
            }
        return {
            "action": "give",
            "label": "confirm_return_to_warehouse",
            "location": _location_descriptor(LocationKind.ROOM, order.custody_room),
            "leg_id": None,
            "step_token": None,
            "kind": LegKind.RETURN,
            "paused": False,
            "blocked_reason": None,
        }

    return None


def serialize_order(order: HandoverOrder, conflicts: dict | None = None) -> dict:
    if conflicts is None:
        conflicts = compute_conflicts(order.event)
    conflict_with = sorted(conflicts.get(order.pk, set()))
    conflict_orders = {
        o.pk: o
        for o in HandoverOrder.objects.filter(pk__in=conflict_with).select_related(
            "submission", "plan_room"
        )
    }
    next_action = compute_next_action(order, conflicts)
    return {
        "id": order.pk,
        "revision": order.revision,
        "phase": order.phase,
        "ready": order.phase == OrderPhase.READY,
        "last_change": order.last_change,
        "device": {
            "id": order.device_id,
            "code": order.device.code,
            "label": order.device.label,
        },
        "report": {
            "id": order.submission_id,
            "code": order.submission.code,
            "title": order.submission.title,
        },
        "schedule_version": order.schedule.version if order.schedule_id else None,
        "plan": {
            "room_id": order.plan_room_id,
            "room_name": str(order.plan_room) if order.plan_room_id else None,
            "start": order.plan_start.isoformat() if order.plan_start else None,
            "end": order.plan_end.isoformat() if order.plan_end else None,
        },
        "custody_room": {
            "room_id": order.custody_room_id,
            "room_name": str(order.custody_room) if order.custody_room_id else None,
        },
        "continuation_of": (
            order.continuation_of.submission.code
            if order.continuation_of_id and order.continuation_of
            else None
        ),
        "conflict": bool(conflict_with),
        "conflict_with": [
            {
                "order_id": other_id,
                "report_code": (
                    conflict_orders.get(other_id).submission.code
                    if conflict_orders.get(other_id)
                    else None
                ),
                "room": (
                    str(conflict_orders[other_id].plan_room)
                    if other_id in conflict_orders
                    and conflict_orders[other_id].plan_room_id
                    else None
                ),
            }
            for other_id in conflict_with
        ],
        "next_action": next_action,
        "legs": [
            {
                "id": leg.pk,
                "kind": leg.kind,
                "status": leg.status,
                "source": _location_descriptor(leg.source_kind, leg.source_room),
                "destination": _location_descriptor(leg.dest_kind, leg.dest_room),
                "recovery": leg.recovery,
                "re_dispatch": leg.re_dispatch,
                "given_at": leg.given_at.isoformat() if leg.given_at else None,
                "given_by": leg.given_by.email if leg.given_by_id else None,
                "received_at": leg.received_at.isoformat() if leg.received_at else None,
                "received_by": leg.received_by.email if leg.received_by_id else None,
                "cancel_reason": leg.cancel_reason,
            }
            for leg in order.legs.select_related(
                "source_room", "dest_room", "given_by", "received_by"
            ).order_by("pk")
        ],
    }


def sheet_data(event) -> dict:
    board, _ = HandoverBoard.objects.get_or_create(event=event)
    conflicts = compute_conflicts(event)
    orders = list(
        HandoverOrder.objects.filter(event=event)
        .select_related(
            "device",
            "submission",
            "schedule",
            "plan_room",
            "custody_room",
            "continuation_of__submission",
        )
        .order_by("plan_start", "pk")
    )
    return {
        "event": event.slug,
        "board_revision": board.revision,
        "published_version": (
            event.current_schedule.version if event.current_schedule else None
        ),
        "reconciled_at": (
            board.reconciled_at.isoformat() if board.reconciled_at else None
        ),
        "devices": [
            {"id": d.pk, "code": d.code, "label": d.label, "is_active": d.is_active}
            for d in Device.objects.filter(event=event).order_by("code")
        ],
        "handlers": [
            {
                "id": h.pk,
                "user": h.user.email,
                "location": _location_descriptor(h.location_kind, h.room),
            }
            for h in DeviceHandler.objects.filter(event=event)
            .select_related("user", "room")
            .order_by("pk")
        ],
        "orders": [serialize_order(o, conflicts) for o in orders],
        "conflicts": [
            {"order_id": oid, "with": sorted(ids)} for oid, ids in conflicts.items()
        ],
    }


def board_data(event) -> dict:
    data = sheet_data(event)
    orders = data["orders"]
    # Mutually exclusive, phase-based counters.  "ready" means the device is
    # currently held by a venue room (or in-place continuation is done); the
    # eventual return is represented by the order's next_action, not by a
    # competing summary bucket.
    summary = {
        "total": len(orders),
        "ready": 0,
        "waiting_give": 0,
        "waiting_receive": 0,
        "waiting_continue": 0,
        "returned": 0,
        "withdrawn": 0,
        "conflict": sum(1 for o in orders if o["conflict"]),
    }
    for order in orders:
        phase = order["phase"]
        if phase == OrderPhase.READY:
            summary["ready"] += 1
        elif phase == OrderPhase.WAIT_GIVE:
            summary["waiting_give"] += 1
        elif phase == OrderPhase.WAIT_RECEIVE:
            summary["waiting_receive"] += 1
        elif phase == OrderPhase.WAIT_CONTINUE:
            summary["waiting_continue"] += 1
        elif phase == OrderPhase.RETURNED:
            summary["returned"] += 1
        elif phase == OrderPhase.WITHDRAWN:
            summary["withdrawn"] += 1
    data["summary"] = summary
    # Master-control readiness list: reports that still need a physical step.
    data["pending_reports"] = [
        {
            "order_id": o["id"],
            "report": o["report"],
            "device": o["device"]["code"],
            "room": o["plan"]["room_name"],
            "phase": o["phase"],
            "next_action": o["next_action"],
            "conflict": o["conflict"],
        }
        for o in orders
        if not o["ready"]
        and o["phase"] not in (OrderPhase.RETURNED, OrderPhase.WITHDRAWN)
    ]
    return data


def location_worklist(event, user) -> dict:
    """The venue/warehouse view: only steps actionable by this user's locations."""
    locations = handler_locations(user, event)
    sheet = sheet_data(event)
    items = []
    for order in sheet["orders"]:
        nxt = order.get("next_action")
        if not nxt or not nxt.get("action"):
            continue
        loc = nxt.get("location") or {}
        matched = any(
            h["kind"] == loc.get("kind")
            and (
                h["room_id"] == loc.get("room_id")
                or (
                    h["kind"] == LocationKind.WAREHOUSE
                    and loc.get("kind") == LocationKind.WAREHOUSE
                )
            )
            for h in locations
        )
        if matched:
            items.append(
                {
                    "order_id": order["id"],
                    "revision": order["revision"],
                    "report": order["report"],
                    "device": order["device"],
                    "plan": order["plan"],
                    "next_action": nxt,
                    "conflict": order["conflict"],
                }
            )
    return {
        "event": event.slug,
        "user": user.email,
        "locations": locations,
        "actions": items,
    }
