Device handover sheet
=====================

The ``pretalx.devicehandover`` app adds a numbered interpretation-device
handover manifest that stays in sync with every published agenda version.
It is implemented as a normal Pretalx app (registered in
``pretalx.settings.LOCAL_APPS``) and hooks the existing
``schedule_release`` signal, so publishing through the real orga release
entry point (``ScheduleReleaseView`` → ``Event.release_schedule`` →
``Schedule.freeze``) reconciles the sheet inside the release transaction.

The runnable end-to-end demonstration with a recorded transcript and
curl examples lives in ``demo/`` at the repository root
(``demo/walkthrough.py``, ``demo/walkthrough-output.txt``,
``demo/README.md``). Backend tests are in
``src/tests/devicehandover/test_handover.py``.

Domain model
------------

* ``Device`` — numbered shared device belonging to an event (unique code
  per event).
* ``DeviceHandler`` — an existing organizer account designated by master
  control for exactly one location: the warehouse (``location_kind=
  warehouse``, ``room=None``) or one ``Room`` (``location_kind=room``).
  Only the handler matching a leg's source/destination location may confirm
  that step.
* ``HandoverOrder`` — one sheet row per published-agenda report
  (``Submission``, unique per event). It stores the current effective plan
  snapshot (room/start/end copied from the latest published schedule), the
  phase, an optimistic ``revision``, the room currently holding the device
  (``custody_room``) and an optional ``continuation_of`` link to the
  preceding same-room/device adjacent order.
* ``HandoverLeg`` — one movement leg with separate ``given_*`` and
  ``received_*`` confirmations. Kinds are ``out`` (warehouse→room),
  ``transfer`` (room→room), ``return`` (room→warehouse) and ``continue``
  (same room in-place continuation, one room confirmation). A leg carries
  a random ``step_token`` and a guarded ``status`` (open/complete/canceled).

State transitions and version reconciliation
--------------------------------------------

``pretalx.devicehandover.services`` is the only place that mutates state;
the API views and orga views are thin adapters.

* Assignment is only allowed for a report visible in the event's current
  published schedule. Same-device intervals must not overlap at assignment
  time; intervals touching end-to-start are adjacent and allowed.
* After a release, ``reconcile_schedule`` diffs orders against
  ``Schedule.scheduled_talks``:

  * Nothing handed yet (``wait_give``, give side unset): the open leg's
    destination/plan follows the new room and time.
  * Given but not received and the destination room changed: the old leg is
    canceled and a warehouse recovery return leg is opened; the old
    destination can no longer receive. Completing the warehouse recovery
    opens a fresh outbound leg to the new destination.
  * Already received (``ready``) and the report moved rooms: a
    room→room transfer leg is opened from the actual holding room; that
    room must give before the new room can receive.
  * Report removed from the agenda: a held device requires the old room to
    give (return leg) before the warehouse confirms return; an in-transit
    device goes through the warehouse recovery path and closes.
  * Same room/device adjacent orders are linked automatically
    (``continuation_of``); once the predecessor is ready, the successor's
    single ``continue`` confirmation makes it ready without a warehouse
    round trip.
  * Overlaps introduced by edited times are *not* rejected at publish time:
    the agenda is published as usual, conflicting orders are flagged in the
    board/sheet, new warehouse hand-outs for them return
    ``409 device_time_conflict``, while receipts, transfers, continuations
    and returns keep working.

Concurrency and stale sheets
-----------------------------

Every mutating service call locks the event's ``HandoverBoard`` row and runs
in a transaction (real row locks on PostgreSQL; the same board lock
serialises against the signal-driven reconciliation). The actual state
transition is additionally a conditional ``UPDATE ... WHERE status/
given_at/received_at`` guard, so duplicate submissions and racing
sign-offs can never move a device twice. Clients may echo the order
``revision`` and the current ``next_action.step_token``; mismatches raise
``409 stale_handover_sheet``. This gives a single linearisable order between
a completed sign-off and the post-publish effective arrangement and at most
one executable next step per现场 location at any time.

Entry points
------------

JSON API (token or session auth; mounted under
``/api/events/<event>/device-handover/``):

``GET sheet/``, ``GET board/``, ``GET my-actions/``,
``GET|POST devices/``, ``GET|POST handlers/``,
``DELETE handlers/<pk>/``, ``POST assignments/``, ``POST reconcile/``,
``GET orders/<pk>/``, ``POST orders/<pk>/give|receive|continue/``.

Server-rendered orga entry (existing organizer session accounts, same
service layer and CSRF protection): ``/orga/event/<slug>/device-handover/``
with action forms under ``orders/<pk>/give|receive|continue/`` and
master-control forms under ``manage/``.

Tests
-----

``src/tests/devicehandover/test_handover.py`` covers the two-party flow,
location authorization, stale revision/token and duplicate submission
rejection, all three demo situations driven through the real release view,
conflict pause/return semantics, removal flows, continuation chains,
phase/board summaries and the HTML entry. Run with::

    cd src
    PRETALX_CONFIG_FILE=tests/ci_sqlite.cfg \
      python -m pytest tests/devicehandover -q
