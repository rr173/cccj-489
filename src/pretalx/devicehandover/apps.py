from django.apps import AppConfig


class DeviceHandoverConfig(AppConfig):
    name = "pretalx.devicehandover"
    label = "devicehandover"
    verbose_name = "Device handover"

    def ready(self):
        # Connect the schedule-release receiver so that publishing a new agenda
        # version (through the real release entry point) reconciles the sheet.
        from . import signals  # noqa: F401
