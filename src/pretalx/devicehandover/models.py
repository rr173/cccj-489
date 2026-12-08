"""Models for the device handover sheet.

The sheet is centred on :class:`HandoverOrder`: one row per published-agenda
report (``submission``) that a device has been assigned to.  Each physical
movement is represented by a :class:`HandoverLeg` with separate giver and
receiver confirmations.  The models deliberately store the *effective plan
snapshot* (room/start/end copied from the latest published schedule) so that
reconciliation after a new release can apply the rules for not-yet-handed,
in-transit and already-received devices without touching history.
"""

import uuid

from django.db import models
from django.utils.translation import gettext_lazy as _

from pretalx.common.models.mixins import PretalxModel


class LocationKind(models.TextChoices):
    WAREHOUSE = "warehouse", _("Warehouse")
    ROOM = "room", _("Room")


class OrderPhase(models.TextChoices):
    """Current custody phase of a handover order.

    The phase always describes the single next executable step; the open
    :class:`HandoverLeg` carries the precise actor location.
    """

    WAIT_GIVE = "wait_give"
    """An open leg is waiting for the source location to confirm hand-over."""

    WAIT_RECEIVE = "wait_receive"
    """The giver has confirmed; the destination location must confirm receipt."""

    WAIT_CONTINUE = "wait_continue"
    """Same room/device adjacent successor; blocked until the predecessor is ready."""

    READY = "ready"
    """The destination room holds the device (or in-place continuation is done)."""

    RETURNED = "returned"
    """The warehouse has confirmed the device is back in stock."""

    WITHDRAWN = "withdrawn"
    """The report left the public agenda and no custody movement is pending."""


class LegKind(models.TextChoices):
    OUT = "out"
    """Warehouse -> room, first checkout or re-dispatch after recovery."""

    TRANSFER = "transfer"
    """Room -> room cross-venue transfer."""

    RETURN = "return"
    """Room -> warehouse return."""

    CONTINUE = "continue"
    """Same room, same device, adjacent session: one room confirmation."""


class LegStatus(models.TextChoices):
    OPEN = "open"
    COMPLETE = "complete"
    CANCELED = "canceled"


class Device(PretalxModel):
    """A numbered shared interpretation device belonging to an event."""

    event = models.ForeignKey(
        to="event.Event",
        on_delete=models.CASCADE,
        related_name="handover_devices",
        verbose_name=_("Event"),
    )
    code = models.CharField(
        max_length=64,
        verbose_name=_("Device number"),
        help_text=_("The printed number on the device, e.g. D-001."),
    )
    label = models.CharField(
        max_length=190, blank=True, default="", verbose_name=_("Label")
    )
    is_active = models.BooleanField(default=True, verbose_name=_("Active"))

    # Plain manager: every query is explicitly event-scoped by the service/API.
    objects = models.Manager()

    class Meta:
        ordering = ("code", "pk")
        unique_together = (("event", "code"),)
        verbose_name = _("Device")
        verbose_name_plural = _("Devices")

    def __str__(self):
        return self.code if not self.label else f"{self.code} ({self.label})"


class DeviceHandler(PretalxModel):
    """An organizer account designated by master control for one location.

    A row with ``location_kind=warehouse`` and ``room=None`` designates the
    warehouse operator.  A row with ``location_kind=room`` and a room FK
    designates the operator of that venue room.  Only a handler matching the
    acting location may confirm the corresponding hand-over step.
    """

    event = models.ForeignKey(
        to="event.Event",
        on_delete=models.CASCADE,
        related_name="device_handlers",
        verbose_name=_("Event"),
    )
    user = models.ForeignKey(
        to="person.User",
        on_delete=models.CASCADE,
        related_name="device_handler_roles",
        verbose_name=_("Organizer account"),
    )
    location_kind = models.CharField(
        max_length=16, choices=LocationKind.choices, default=LocationKind.ROOM
    )
    room = models.ForeignKey(
        to="schedule.Room",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="device_handlers",
        verbose_name=_("Room"),
    )
    designated_by = models.ForeignKey(
        to="person.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="designated_device_handlers",
        verbose_name=_("Designated by"),
    )

    objects = models.Manager()

    class Meta:
        ordering = ("location_kind", "room__name", "user__email")
        verbose_name = _("Device handler")
        verbose_name_plural = _("Device handlers")
        constraints = [
            models.UniqueConstraint(
                fields=("event", "user"),
                condition=models.Q(location_kind=LocationKind.WAREHOUSE),
                name="devicehandover_warehouse_handler_unique",
            ),
            models.UniqueConstraint(
                fields=("event", "user", "room"),
                condition=models.Q(location_kind=LocationKind.ROOM),
                name="devicehandover_room_handler_unique",
            ),
        ]

    def __str__(self):
        location = (
            "warehouse"
            if self.location_kind == LocationKind.WAREHOUSE
            else str(self.room)
        )
        return f"{self.user} @ {location} ({self.event.slug})"


class HandoverBoard(PretalxModel):
    """One serialization/version counter per event for the handover sheet."""

    event = models.OneToOneField(
        to="event.Event",
        on_delete=models.CASCADE,
        related_name="handover_board",
    )
    revision = models.PositiveIntegerField(default=0)
    last_schedule = models.ForeignKey(
        to="schedule.Schedule",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="handover_boards",
    )
    reconciled_at = models.DateTimeField(null=True, blank=True)

    objects = models.Manager()

    class Meta:
        verbose_name = _("Handover board")

    def __str__(self):
        return f"Handover board for {self.event.slug} (rev {self.revision})"


class HandoverOrder(PretalxModel):
    """The handover sheet row for one report (submission) in an event.

    The order survives agenda re-publishes: its plan snapshot is reconciled to
    the newest released schedule while completed confirmations stay valid.
    """

    event = models.ForeignKey(
        to="event.Event",
        on_delete=models.CASCADE,
        related_name="handover_orders",
    )
    submission = models.ForeignKey(
        to="submission.Submission",
        on_delete=models.PROTECT,
        related_name="device_handover_orders",
        verbose_name=_("Report"),
    )
    device = models.ForeignKey(
        to=Device,
        on_delete=models.PROTECT,
        related_name="orders",
        verbose_name=_("Assigned device"),
    )
    schedule = models.ForeignKey(
        to="schedule.Schedule",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="handover_orders",
        verbose_name=_("Effective published schedule"),
    )
    plan_room = models.ForeignKey(
        to="schedule.Room",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="handover_orders",
        verbose_name=_("Planned room (current version)"),
    )
    plan_start = models.DateTimeField(
        null=True, blank=True, verbose_name=_("Planned start")
    )
    plan_end = models.DateTimeField(
        null=True, blank=True, verbose_name=_("Planned end")
    )

    phase = models.CharField(
        max_length=20, choices=OrderPhase.choices, default=OrderPhase.WAIT_GIVE
    )
    revision = models.PositiveIntegerField(
        default=1,
        help_text=_(
            "Optimistic sheet revision; clients may echo it back and stale sheets "
            "are rejected."
        ),
    )
    custody_room = models.ForeignKey(
        to="schedule.Room",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="custody_orders",
        verbose_name=_("Room currently holding the device"),
    )
    continuation_of = models.ForeignKey(
        to="self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="continuations",
        verbose_name=_("Preceding same-room order continued in place"),
    )
    last_change = models.CharField(max_length=64, blank=True, default="")
    withdrawn_at = models.DateTimeField(null=True, blank=True)

    objects = models.Manager()

    class Meta:
        ordering = ("plan_start", "pk")
        unique_together = (("event", "submission"),)
        verbose_name = _("Handover order")
        verbose_name_plural = _("Handover orders")

    def __str__(self):
        return f"Handover {self.submission.code} -> {self.device.code} ({self.phase})"

    @property
    def open_leg(self):
        return self.legs.filter(status=LegStatus.OPEN).order_by("-pk").first()

    def bump_revision(self, save=True):
        self.revision = models.F("revision") + 1
        if save:
            self.save(update_fields=["revision", "updated"])
        return self.revision


class HandoverLeg(PretalxModel):
    """A single movement leg with separate give and receive confirmations.

    For ``CONTINUE`` legs the room's single confirmation fills both the give
    side and completes the leg immediately.  A leg carries a random
    ``step_token`` that changes whenever the actionable step changes; together
    with the order revision this makes old printed sheets and duplicate
    submissions unable to move a device twice.
    """

    order = models.ForeignKey(
        to=HandoverOrder, on_delete=models.CASCADE, related_name="legs"
    )
    event = models.ForeignKey(
        to="event.Event", on_delete=models.CASCADE, related_name="handover_legs"
    )
    kind = models.CharField(max_length=16, choices=LegKind.choices)
    status = models.CharField(
        max_length=16, choices=LegStatus.choices, default=LegStatus.OPEN
    )
    source_kind = models.CharField(
        max_length=16, choices=LocationKind.choices, default=LocationKind.WAREHOUSE
    )
    source_room = models.ForeignKey(
        to="schedule.Room",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="outgoing_handover_legs",
    )
    dest_kind = models.CharField(
        max_length=16, choices=LocationKind.choices, default=LocationKind.ROOM
    )
    dest_room = models.ForeignKey(
        to="schedule.Room",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="incoming_handover_legs",
    )
    recovery = models.BooleanField(
        default=False,
        help_text=_(
            "Recovery leg after a destination change before receipt; completing "
            "it at the warehouse re-opens dispatch to the new destination."
        ),
    )
    re_dispatch = models.BooleanField(
        default=True,
        help_text=_(
            "After the warehouse completes a recovery return, open a new outbound "
            "leg. False when the report was removed from the agenda."
        ),
    )
    step_token = models.UUIDField(default=uuid.uuid4, editable=False, db_index=True)

    given_at = models.DateTimeField(null=True, blank=True)
    given_by = models.ForeignKey(
        to="person.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="handover_given_legs",
    )
    received_at = models.DateTimeField(null=True, blank=True)
    received_by = models.ForeignKey(
        to="person.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="handover_received_legs",
    )
    canceled_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.CharField(max_length=190, blank=True, default="")

    objects = models.Manager()

    class Meta:
        ordering = ("pk",)
        verbose_name = _("Handover leg")
        verbose_name_plural = _("Handover legs")

    def __str__(self):
        return f"{self.kind} {self.status} for order {self.order_id}"

    def rotate_token(self):
        self.step_token = uuid.uuid4()
