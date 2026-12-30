"""Report errors without automatically repeating a request."""

import grpc
from google.ads.googleads.errors import GoogleAdsException
from google.api_core import exceptions

TRANSIENT = {
    "internal_error.INTERNAL_ERROR",
    "internal_error.TRANSIENT_ERROR",
    "internal_error.DEADLINE_EXCEEDED",
    "quota_error.RESOURCE_EXHAUSTED",
    "quota_error.RESOURCE_TEMPORARILY_EXHAUSTED",
    "database_error.CONCURRENT_MODIFICATION",
}


def _error(error):
    code = error.error_code
    field = code._pb.WhichOneof("error_code")
    value = getattr(code, field, None) if field else None
    kind = f"{field}.{getattr(value, 'name', 'UNKNOWN')}" if field else "UNKNOWN"
    trigger = error.trigger
    key = next(
        (
            k
            for k in ("string_value", "int64_value", "double_value", "float_value", "boolean_value")
            if k in trigger
        ),
        None,
    )
    path = [
        f"{e.field_name}[{e.index}]" if "index" in e else e.field_name
        for e in error.location.field_path_elements
    ]
    return {
        "type": kind,
        "message": error.message,
        "trigger": str(getattr(trigger, key)) if key else None,
        "location": ".".join(path) or None,
        "is_retryable": kind in TRANSIENT,
    }


class ErrorHandler:
    def format_error_response(self, exception, *, writing=False):
        """Only mark a mutation retryable if Google actually refused it."""
        answer = {"success": False, "error_type": "UnexpectedError", "error": str(exception)}
        if isinstance(exception, GoogleAdsException):
            errors = [_error(e) for e in getattr(exception.failure, "errors", ())]
            answer.update(
                error_type="GoogleAdsException",
                errors=errors,
                error_count=len(errors),
                request_id=exception.request_id,
                error=" | ".join(e["message"] for e in errors) or "Google returned no error details",
            )
            uncertain = not errors or any(
                e["type"].startswith("internal_error.") or e["type"].endswith(("UNKNOWN", "UNSPECIFIED"))
                for e in errors
            )
            retry = bool(errors) and all(e["is_retryable"] for e in errors)
        else:
            # A transport status alone (even RESOURCE_EXHAUSTED) need not be a refusal.
            uncertain = True
            code = exception.code() if isinstance(exception, grpc.Call) else None
            retry = isinstance(exception, (
                TimeoutError, ConnectionError, exceptions.ServerError, exceptions.TooManyRequests,
            )) or code in (
                grpc.StatusCode.INTERNAL, grpc.StatusCode.UNAVAILABLE,
                grpc.StatusCode.DEADLINE_EXCEEDED, grpc.StatusCode.RESOURCE_EXHAUSTED,
            )
        if writing and uncertain:
            answer["may_have_been_applied"] = True
            for detail in answer.get("errors", []):
                detail["is_retryable"] = False
            retry = False
        answer["is_retryable"] = retry
        return answer
