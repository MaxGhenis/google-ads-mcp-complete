"""Format Google Ads errors as JSON."""
from typing import Any, Optional, List
from google.ads.googleads.errors import GoogleAdsException


def _trigger_text(trigger: Any) -> Optional[str]:
    """The value that caused the error, as text (a protobuf Value can't become JSON)."""
    for name in ("string_value", "int64_value", "double_value", "float_value", "boolean_value"):
        if trigger is not None and name in trigger:
            return str(getattr(trigger, name))
    return None


def _location_text(location: Any) -> Optional[str]:
    """The path to the field that caused the error, such as operations[0].create.name."""
    parts = []
    for element in getattr(location, "field_path_elements", None) or []:
        parts.append(f"{element.field_name}[{element.index}]" if "index" in element else element.field_name)
    return ".".join(parts) or None


class GoogleAdsError:
    """Structured representation of a Google Ads API error."""

    def __init__(self, error: Any):
        self.error_code = error.error_code
        self.message = error.message
        self.trigger = _trigger_text(getattr(error, "trigger", None))
        self.location = _location_text(getattr(error, "location", None))
        self.details = getattr(error, "details", None)

    def is_retryable(self) -> bool:
        """Check if this error is retryable."""
        retryable_codes = {
            "INTERNAL_ERROR",
            "TRANSIENT_ERROR",
            "DEADLINE_EXCEEDED",
            "RESOURCE_EXHAUSTED",
            "QUOTA_ERROR",
        }

        # Check if any error code component is retryable
        for attr in dir(self.error_code):
            if not attr.startswith("_") and getattr(self.error_code, attr) in retryable_codes:
                return True
        return False

    def get_error_type(self) -> str:
        """Get the primary error type."""
        # Find the first non-UNSPECIFIED error code
        for attr in dir(self.error_code):
            if not attr.startswith("_"):
                value = getattr(self.error_code, attr)
                if value and value != "UNSPECIFIED":
                    return f"{attr}.{getattr(value, 'name', value)}"
        return "UNKNOWN_ERROR"

    def get_documentation_url(self) -> Optional[str]:
        """Get documentation URL for this error type."""
        error_type = self.get_error_type()
        if "." in error_type:
            category, _ = error_type.split(".", 1)
            category_lower = category.lower().replace("_", "-")
            return f"https://developers.google.com/google-ads/api/reference/rpc/v20/errors#{category_lower}"
        return None


class ErrorHandler:
    def parse_exception(self, exception: GoogleAdsException) -> List[GoogleAdsError]:
        """Parse a GoogleAdsException into structured errors."""
        errors = []
        for error in exception.failure.errors:
            errors.append(GoogleAdsError(error))
        return errors

    def format_error_response(self, exception: GoogleAdsException, include_docs: bool = True) -> dict:
        """Format an exception into a structured response."""
        errors = self.parse_exception(exception)

        response = {
            "success": False,
            "error_count": len(errors),
            "errors": [],
            "is_retryable": any(e.is_retryable() for e in errors),
            "request_id": getattr(exception, "request_id", None),
        }

        for error in errors:
            error_info = {
                "type": error.get_error_type(),
                "message": error.message,
                "trigger": error.trigger,
                "location": error.location,
                "is_retryable": error.is_retryable(),
            }

            if include_docs and (doc_url := error.get_documentation_url()):
                error_info["documentation_url"] = doc_url

            response["errors"].append(error_info)

        return response
