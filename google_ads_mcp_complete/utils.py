"""Shared input checks and the single path for sending mutations."""

import re
from functools import wraps
from typing import Annotated

from google.ads.googleads.errors import GoogleAdsException
from pydantic import AfterValidator, Field, ValidationError, validate_call


def nonblank(text):
    if not text.strip():
        raise ValueError("must not be blank")
    if text.splitlines() != [text] or "\0" in text:
        raise ValueError("must be one line of text")
    return text


ID = Annotated[str, Field(pattern=r"^[0-9]+$")]
Name = Annotated[str, AfterValidator(nonblank)]
Micros = Annotated[int, Field(gt=0, le=2**63 - 1)]


def micros_to_currency(micros):
    return micros / 1_000_000


def resource_id(name):
    return name.rsplit("/", 1)[-1].rsplit("~", 1)[-1]


def guarded(method):
    """Handle validation, setup and reads. send() handles everything after dispatch."""

    @wraps(method)
    async def call(self, *args, **kwargs):
        try:
            return await method(self, *args, **kwargs)
        except ValueError as exc:
            if isinstance(exc, ValidationError):
                first = exc.errors()[0]
                field = ".".join(map(str, first["loc"]))
                reason = first["msg"].removeprefix("Value error, ")
                exc = f"{field} {reason}".strip()
            return {
                "success": False,
                "error_type": "ValidationError",
                "error": f"{exc}. Nothing was created, nothing changed",
                "is_retryable": False,
            }
        except Exception as exc:
            return self.error_handler.format_error_response(exc)

    return call


def checked(method):
    return guarded(validate_call(config={"strict": True})(method))


def _names(response, operations, combined):
    if not combined:
        return [item.resource_name for item in response.results]
    names = []
    for result in response.mutate_operation_responses:
        field = result._pb.WhichOneof("response")
        names.append(getattr(getattr(result, field), "resource_name", "") if field else "")
    if any(names):
        sent = [op._pb.WhichOneof("operation").removesuffix("_operation") for op in operations]
        actual = [r._pb.WhichOneof("response") for r in response.mutate_operation_responses]
        if actual != [f"{kind}_result" for kind in sent]:
            raise ValueError(f"{sum(map(bool, names))} new IDs for {len(sent)} items")
    return names


class Tools:
    def __init__(self, auth_manager, error_handler):
        self.auth_manager = auth_manager
        self.error_handler = error_handler

    def send(
        self,
        client,
        customer_id,
        validate_only,
        service,
        method,
        operations,
        *,
        details=None,
        create_prefix=None,
        campaign=None,
    ):
        """Send once, with partial failure disabled. Verify the whole answer before reporting success."""
        combined = method == "mutate"
        kind = "MutateGoogleAds" if combined else method.title().replace("_", "")
        request = client.get_type(kind + "Request")
        request.customer_id = customer_id
        request.validate_only = validate_only
        target = request.mutate_operations if combined else request.operations
        target.extend(operations)
        mutate = getattr(client.get_service(service), method)
        creating = create_prefix is not None or campaign is not None
        nothing = "Nothing was created" if creating else "Nothing changed"

        def unclear(problem):
            if campaign:
                advice = (
                    f"The campaign may have been created. Look for {campaign!r} with list_campaigns "
                    "before trying again, and keep that name so Google refuses a second one"
                )
            else:
                advice = "Check the account before trying again"
            flag = "may_have_been_created" if creating else "may_have_been_applied"
            return {"success": False, flag: True, "error": f"{problem}. {advice}", "is_retryable": False}

        try:
            response = mutate(request=request, retry=None)
        except Exception as exc:
            answer = self.error_handler.format_error_response(exc, writing=not validate_only)
            if answer.pop("may_have_been_applied", False):
                answer.update(
                    unclear(f"No confirmation from Google ({type(exc).__name__}: {answer['error']})")
                )
            elif validate_only:
                answer.update(
                    validate_only=True,
                    error=f"{answer['error']}. {nothing}, and the result of the check is unknown"
                    if not isinstance(exc, GoogleAdsException)
                    else f"{answer['error']}. {nothing}",
                )
            elif campaign:
                answer.pop("error")
            return answer

        try:
            if response.partial_failure_error.code:
                return unclear("Google reported a partial failure")
            names = _names(response, operations, combined)
            if validate_only:
                if any(names):
                    return unclear("Google returned IDs for a validate_only request")
                return {
                    "success": True,
                    "validate_only": True,
                    "message": f"Google validated the request. {nothing}.",
                }
            if len(names) != len(operations) or not all(names):
                return unclear(f"Google returned {sum(map(bool, names))} new IDs for {len(operations)} items")
            if create_prefix is not None:
                if len(set(names)) != len(names) or not all(
                    re.fullmatch(re.escape(create_prefix) + "[0-9]+", name) for name in names
                ):
                    return unclear("Google returned missing, repeated or unexpected IDs")
            elif not campaign:
                expected = [
                    getattr(op, op._pb.WhichOneof("operation")) if combined else op for op in operations
                ]
                if names != [op.update.resource_name for op in expected]:
                    return unclear("Google returned a different target")
            result = details(names) if creating else details
            if campaign:
                return {"success": True, **result}
            return {"success": True, "resource_name": names[0], "resource_names": names, **result}
        except Exception as exc:
            return unclear(f"Google's answer doesn't match the request ({exc})")

    def update(self, client, customer_id, validate_only, kind, method, path, fields, details):
        op = client.get_type(kind + "Operation")
        op.update.resource_name = path
        for key, value in fields.items():
            setattr(op.update, key, value)
        op.update_mask.paths.extend(fields)
        return self.send(client, customer_id, validate_only, kind + "Service", method, [op], details=details)
