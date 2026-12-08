"""Domain errors for the device handover workflow.

Each error carries an HTTP status so that both the JSON API and the orga
views can translate it into a meaningful response without leaking internals.
"""


class HandoverError(Exception):
    status_code = 400
    code = "handover_error"

    def __init__(  # noqa: B042
        self, message: str = "", *, status_code: int = None, code: str = None
    ):
        super().__init__(message or self.__class__.__name__)
        if status_code is not None:
            self.status_code = status_code
        if code is not None:
            self.code = code


class HandoverNotFound(HandoverError):
    status_code = 404
    code = "not_found"


class HandoverPermissionDenied(HandoverError):
    status_code = 403
    code = "location_handler_required"


class StaleHandoverSheet(HandoverError):
    """Raised when an old sheet revision / expired step token is used."""

    status_code = 409
    code = "stale_handover_sheet"


class InvalidHandoverState(HandoverError):
    """Raised when an action does not match the current single next step."""

    status_code = 409
    code = "invalid_handover_state"


class DeviceConflict(HandoverError):
    """Raised when a new assignment overlaps another use of the same device."""

    status_code = 409
    code = "device_time_conflict"


class ValidationError(HandoverError):
    status_code = 400
    code = "validation_error"
