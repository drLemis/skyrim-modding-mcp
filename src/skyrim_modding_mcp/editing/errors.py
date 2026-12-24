"""Typed errors raised by the editing core."""

from __future__ import annotations

from typing import Any


class EditingError(Exception):
    """Base error for editing operations with a structured payload."""

    code = "edit_error"

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "error": self.message,
            "errorType": self.code,
        }
        payload.update(self.details)
        return payload


class PlanNotFoundError(EditingError):
    """The requested plan id does not exist under the server home."""

    code = "plan_not_found"


class PlanStateError(EditingError):
    """The plan is not in the state required for the requested action."""

    code = "invalid_plan_state"


class StaleFileError(EditingError):
    """The target file changed after the plan was created."""

    code = "stale_file"


class ValidationFailedError(EditingError):
    """Validation rejected the staged draft or temporary file."""

    code = "validation_failed"


class PathOutsideWorkspaceError(EditingError):
    """A relative target path escapes the workspace root."""

    code = "path_outside_workspace"
