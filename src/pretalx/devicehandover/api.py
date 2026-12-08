"""JSON API entry points for the device handover sheet.

All routes are mounted under ``/api/events/<event>/device-handover/`` and use
the event's existing organizer accounts (Pretalx API tokens or session).
Confirmation authorization is performed by :mod:`pretalx.devicehandover.services`
against the master-designated location handlers.
"""

from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.exceptions import APIException
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from pretalx.devicehandover import services
from pretalx.devicehandover.errors import HandoverError
from pretalx.devicehandover.models import Device, DeviceHandler, HandoverOrder
from pretalx.person.models import User
from pretalx.submission.models import Submission


class HandoverAPIException(APIException):
    def __init__(self, error: HandoverError):  # noqa: B042
        self.status_code = error.status_code
        self.default_code = error.code
        super().__init__(detail=str(error) or error.code)


def call_service(func, *args, **kwargs):
    try:
        return func(*args, **kwargs)
    except HandoverError as error:
        raise HandoverAPIException(error) from error


def get_event(request):
    return getattr(request, "event", None)


# ---------------------------------------------------------------------------
# Input serializers
# ---------------------------------------------------------------------------


class DeviceCreateSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=64)
    label = serializers.CharField(
        max_length=190, required=False, allow_blank=True, default=""
    )


class HandlerCreateSerializer(serializers.Serializer):
    user_email = serializers.EmailField(required=False)
    user_id = serializers.IntegerField(required=False)
    location_kind = serializers.ChoiceField(choices=["warehouse", "room"])
    room_id = serializers.IntegerField(required=False, allow_null=True)

    def validate(self, data):
        event = self.context["event"]
        user = None
        if data.get("user_id"):
            user = User.objects.filter(pk=data["user_id"]).first()
        elif data.get("user_email"):
            user = User.objects.filter(email__iexact=data["user_email"]).first()
        if user is None:
            raise serializers.ValidationError(
                {"user": "An existing organizer account is required."}
            )
        if not (
            getattr(user, "is_administrator", False)
            or event in user.get_events_with_any_permission()
        ):
            raise serializers.ValidationError(
                {"user": f"{user.email} is not an organizer of event {event.slug}."}
            )
        data["user"] = user
        if data["location_kind"] == "room":
            room_id = data.get("room_id")
            if not room_id:
                raise serializers.ValidationError(
                    {"room_id": "room_id is required for room handlers."}
                )
            from pretalx.schedule.models import Room

            room = Room.objects.filter(pk=room_id, event=event).first()
            if room is None:
                raise serializers.ValidationError(
                    {"room_id": "Unknown room for this event."}
                )
            data["room"] = room
        else:
            data["room"] = None
        return data


class AssignmentSerializer(serializers.Serializer):
    submission_code = serializers.CharField(required=False)
    submission_id = serializers.IntegerField(required=False)
    device_code = serializers.CharField(required=False)
    device_id = serializers.IntegerField(required=False)
    revision = serializers.IntegerField(required=False, allow_null=True)

    def validate(self, data):
        event = self.context["event"]
        submission = None
        if data.get("submission_id"):
            submission = Submission.objects.filter(
                pk=data["submission_id"], event=event
            ).first()
        elif data.get("submission_code"):
            submission = Submission.objects.filter(
                code__iexact=data["submission_code"], event=event
            ).first()
        if submission is None:
            raise serializers.ValidationError(
                {
                    "submission": "A report in this event is required (submission_code/id)."
                }
            )
        data["submission"] = submission

        device = None
        if data.get("device_id"):
            device = Device.objects.filter(pk=data["device_id"], event=event).first()
        elif data.get("device_code"):
            device = Device.objects.filter(
                code__iexact=data["device_code"], event=event
            ).first()
        if device is None:
            raise serializers.ValidationError(
                {"device": "A device of this event is required (device_code/id)."}
            )
        data["device"] = device
        return data


class ActionSerializer(serializers.Serializer):
    revision = serializers.IntegerField(required=False, allow_null=True)
    step_token = serializers.UUIDField(required=False, allow_null=True)


# ---------------------------------------------------------------------------
# Permission helpers
# ---------------------------------------------------------------------------


def _can_view_sheet(user, event) -> bool:
    return services.is_master_control(user, event) or bool(
        DeviceHandler.objects.filter(event=event, user=user).exists()
    )


def _forbidden(message="Forbidden."):
    return HandoverAPIException(HandoverError(message, status_code=403))


# ---------------------------------------------------------------------------
# Query endpoints
# ---------------------------------------------------------------------------


class SheetView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, event=None):
        event = get_event(request)
        if not _can_view_sheet(request.user, event):
            raise _forbidden("You are not involved in this event's device handover.")
        return Response(call_service(services.sheet_data, event))


class BoardView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, event=None):
        event = get_event(request)
        if not services.is_master_control(request.user, event):
            raise _forbidden("Master-control organizers only.")
        return Response(call_service(services.board_data, event))


class MyActionsView(APIView):
    """The venue/warehouse worklist for the authenticated user's locations."""

    permission_classes = [IsAuthenticated]

    def get(self, request, event=None):
        event = get_event(request)
        return Response(call_service(services.location_worklist, event, request.user))


# ---------------------------------------------------------------------------
# Master-control management endpoints
# ---------------------------------------------------------------------------


class DeviceListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, event=None):
        event = get_event(request)
        if not _can_view_sheet(request.user, event):
            raise _forbidden()
        return Response(
            [
                {"id": d.pk, "code": d.code, "label": d.label, "is_active": d.is_active}
                for d in Device.objects.filter(event=event).order_by("code")
            ]
        )

    def post(self, request, event=None):
        event = get_event(request)
        serializer = DeviceCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        device = call_service(
            services.create_device,
            event,
            serializer.validated_data["code"],
            serializer.validated_data.get("label", ""),
            request.user,
        )
        return Response(
            {"id": device.pk, "code": device.code, "label": device.label},
            status=status.HTTP_201_CREATED,
        )


class HandlerListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, event=None):
        event = get_event(request)
        if not services.is_master_control(request.user, event):
            raise _forbidden("Master control only.")
        handlers = DeviceHandler.objects.filter(event=event).select_related(
            "user", "room"
        )
        return Response(
            [
                {
                    "id": h.pk,
                    "user_id": h.user_id,
                    "user_email": h.user.email,
                    "location_kind": h.location_kind,
                    "room_id": h.room_id,
                    "room_name": str(h.room) if h.room_id else None,
                }
                for h in handlers
            ]
        )

    def post(self, request, event=None):
        event = get_event(request)
        serializer = HandlerCreateSerializer(
            data=request.data, context={"event": event}
        )
        serializer.is_valid(raise_exception=True)
        handler = call_service(
            services.designate_handler,
            event,
            serializer.validated_data["user"],
            serializer.validated_data["location_kind"],
            serializer.validated_data.get("room"),
            request.user,
        )
        return Response(
            {
                "id": handler.pk,
                "user_email": handler.user.email,
                "location_kind": handler.location_kind,
                "room_id": handler.room_id,
            },
            status=status.HTTP_201_CREATED,
        )


class HandlerDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, pk, event=None):
        event = get_event(request)
        call_service(services.remove_handler, event, pk, request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


class AssignmentView(APIView):
    """Master control assigns (or reassigns) a device to a published report."""

    permission_classes = [IsAuthenticated]

    def post(self, request, event=None):
        event = get_event(request)
        serializer = AssignmentSerializer(data=request.data, context={"event": event})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        order = call_service(
            services.assign_device,
            event,
            data["submission"],
            data["device"],
            request.user,
            expected_revision=data.get("revision"),
        )
        conflicts = services.compute_conflicts(event)
        return Response(
            services.serialize_order(order, conflicts), status=status.HTTP_201_CREATED
        )


class OrderDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk, event=None):
        event = get_event(request)
        if not _can_view_sheet(request.user, event):
            raise _forbidden()
        order = get_object_or_404(HandoverOrder, pk=pk, event=event)
        return Response(services.serialize_order(order))


class ReconcileView(APIView):
    """Manual re-sync against the latest published schedule (safety net)."""

    permission_classes = [IsAuthenticated]

    def post(self, request, event=None):
        event = get_event(request)
        if not services.is_master_control(request.user, event):
            raise _forbidden("Master control only.")
        schedule = event.current_schedule
        if schedule is None:
            raise HandoverAPIException(
                HandoverError(
                    "No published schedule version exists yet.", status_code=400
                )
            )
        board = call_service(services.reconcile_schedule, schedule, request.user)
        return Response(
            {"board_revision": board.revision, "schedule_version": schedule.version}
        )


# ---------------------------------------------------------------------------
# Confirmation actions
# ---------------------------------------------------------------------------


class _OrderActionView(APIView):
    permission_classes = [IsAuthenticated]
    service_action = None

    def post(self, request, pk, event=None):
        event = get_event(request)
        serializer = ActionSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        order = call_service(
            getattr(services, self.service_action),
            event,
            pk,
            request.user,
            expected_revision=data.get("revision"),
            step_token=str(data["step_token"]) if data.get("step_token") else None,
        )
        return Response(services.serialize_order(order))


class GiveView(_OrderActionView):
    service_action = "confirm_give"


class ReceiveView(_OrderActionView):
    service_action = "confirm_receive"


class ContinueView(_OrderActionView):
    service_action = "confirm_continue"
