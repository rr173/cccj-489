"""Signal wiring: reconcile the handover sheet when an agenda is published."""

import logging

from django.dispatch import receiver

from pretalx.schedule.signals import schedule_release

logger = logging.getLogger(__name__)


@receiver(schedule_release, dispatch_uid="devicehandover.reconcile_on_release")
def reconcile_handover_sheet(sender, schedule, user=None, **kwargs):
    """Update the device handover sheet to the newly published schedule.

    The signal is sent inside ``Schedule.freeze``'s transaction, so the
    reconciliation commits atomically with the release.  Errors are logged and
    re-raised?  ``send_robust`` would swallow them; we log and let the service
    handle its own guarded transitions.  A manual re-sync endpoint/command is
    provided as a safety net.
    """
    from pretalx.devicehandover.services import reconcile_schedule

    try:
        board = reconcile_schedule(schedule, user=user)
        logger.info(
            "Device handover sheet reconciled for %s version %s (board revision %s)",
            sender.slug,
            schedule.version,
            board.revision,
        )
    except Exception:  # pragma: no cover - defensive logging
        logger.exception(
            "Failed to reconcile device handover sheet for event %s schedule %s",
            getattr(sender, "slug", sender),
            getattr(schedule, "pk", None),
        )
        raise
