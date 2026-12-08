"""Server-rendered orga entry points for the device handover sheet.

The JSON API is the primary integration entry; these views give venue staff
and master control a browser page using the same existing organizer accounts
and the same guarded service layer.
"""

from django.contrib import messages
from django.shortcuts import redirect
from django.views import View
from django.views.generic import TemplateView

from pretalx.common.views.mixins import EventPermissionRequired
from pretalx.devicehandover import services
from pretalx.devicehandover.errors import HandoverError
from pretalx.devicehandover.models import Device, DeviceHandler
from pretalx.person.models import User
from pretalx.schedule.models import Room
from pretalx.submission.models import Submission


class DeviceHandoverBoardView(EventPermissionRequired, TemplateView):
    template_name = "devicehandover/board.html"
    # The middleware already requires an orga login for /orga/ URLs; the
    # service layer additionally enforces master/handler authorization.
    permission_required = "devicehandover.view"

    def has_permission(self):
        user = self.request.user
        event = self.request.event
        if user.is_anonymous:
            return False
        if services.is_master_control(user, event):
            return True
        return DeviceHandler.objects.filter(event=event, user=user).exists() or (
            event in user.get_events_with_any_permission()
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        event = self.request.event
        context["board"] = services.board_data(event)
        context["worklist"] = services.location_worklist(event, self.request.user)
        context["my_action_order_ids"] = {
            item["order_id"] for item in context["worklist"]["actions"]
        }
        context["my_locations"] = services.handler_locations(self.request.user, event)
        context["rooms"] = event.rooms.all().order_by("name")
        context["devices"] = Device.objects.filter(event=event).order_by("code")
        context["handlers"] = DeviceHandler.objects.filter(event=event).select_related(
            "user", "room"
        )
        context["is_master"] = services.is_master_control(self.request.user, event)
        return context


class _HandoverActionPostView(EventPermissionRequired, View):
    permission_required = "devicehandover.view"
    action_name = None

    def has_permission(self):
        return not self.request.user.is_anonymous

    def post(self, request, event, pk):
        # The URL ``event`` kwarg is the slug; the middleware resolves the
        # actual Event object on ``request.event``.
        event = request.event
        try:
            revision = request.POST.get("revision") or None
            revision = int(revision) if revision else None
            token = request.POST.get("step_token") or None
            getattr(services, self.action_name)(
                event,
                int(pk),
                request.user,
                expected_revision=revision,
                step_token=token,
            )
            messages.success(request, "Handover confirmation recorded.")
        except HandoverError as error:
            messages.error(request, str(error))
        except (ValueError, TypeError):
            messages.error(request, "Invalid handover request.")
        return redirect("orga:devicehandover.board", event=event.slug)


class GiveConfirmView(_HandoverActionPostView):
    action_name = "confirm_give"


class ReceiveConfirmView(_HandoverActionPostView):
    action_name = "confirm_receive"


class ContinueConfirmView(_HandoverActionPostView):
    action_name = "confirm_continue"


class MasterManageView(EventPermissionRequired, View):
    """Handle the small master-control forms on the board page."""

    permission_required = "devicehandover.view"

    def has_permission(self):
        return services.is_master_control(self.request.user, self.request.event)

    def post(self, request, event):
        event = request.event
        kind = request.POST.get("form")
        try:
            if kind == "device":
                services.create_device(
                    event,
                    request.POST.get("code", ""),
                    request.POST.get("label", ""),
                    actor=request.user,
                )
                messages.success(request, f"Device {request.POST.get('code')} added.")
            elif kind == "handler":
                user = User.objects.filter(
                    email__iexact=request.POST.get("user_email", "")
                ).first()
                room = None
                if request.POST.get("location_kind") == "room":
                    room = Room.objects.filter(
                        pk=request.POST.get("room_id"), event=event
                    ).first()
                    if room is None:
                        raise HandoverError("Please choose a room.")
                services.designate_handler(
                    event,
                    user,
                    request.POST.get("location_kind", "room"),
                    room=room,
                    actor=request.user,
                )
                messages.success(request, "Handler designated.")
            elif kind == "assignment":
                submission = None
                if request.POST.get("submission_id"):
                    submission = Submission.objects.filter(
                        pk=request.POST["submission_id"], event=event
                    ).first()
                elif request.POST.get("submission_code"):
                    submission = Submission.objects.filter(
                        code__iexact=request.POST["submission_code"], event=event
                    ).first()
                device = Device.objects.filter(
                    pk=request.POST.get("device_id"), event=event
                ).first()
                services.assign_device(event, submission, device, actor=request.user)
                messages.success(request, "Device assigned to the report.")
            elif kind == "remove_handler":
                services.remove_handler(
                    event, int(request.POST.get("handler_id")), actor=request.user
                )
                messages.success(request, "Handler designation removed.")
            else:
                raise HandoverError("Unknown management action.")
        except HandoverError as error:
            messages.error(request, str(error))
        except (ValueError, TypeError) as error:
            messages.error(request, f"Invalid request: {error}")
        return redirect("orga:devicehandover.board", event=event.slug)


class ReconcileNowView(EventPermissionRequired, View):
    permission_required = "devicehandover.view"

    def has_permission(self):
        return services.is_master_control(self.request.user, self.request.event)

    def post(self, request, event):
        event = request.event
        schedule = event.current_schedule
        if schedule is None:
            messages.error(request, "No published schedule version yet.")
        else:
            try:
                board = services.reconcile_schedule(schedule, request.user)
                messages.success(
                    request, f"Sheet reconciled (revision {board.revision})."
                )
            except HandoverError as error:
                messages.error(request, str(error))
        return redirect("orga:devicehandover.board", event=event.slug)
