"""A transient error is safe to repeat only when the operation cannot have taken effect."""

import pytest
from google.ads.googleads.errors import GoogleAdsException
from google.ads.googleads.v26.errors.types.errors import GoogleAdsFailure
from google.api_core.exceptions import (
    DeadlineExceeded,
    ResourceExhausted,
    ServiceUnavailable,
)
from test_fastmcp_tools import CUSTOMER, SEARCH
from test_writes import PARENT, assert_uncertain, both

pytestmark = pytest.mark.asyncio
READ = {"customer_id": CUSTOMER, "query": "SELECT campaign.id FROM campaign"}


def rejection(*codes):
    failure = GoogleAdsFailure(errors=[{
        "error_code": code, "message": "Problem", "trigger": {"int64_value": 0},
        "location": {"field_path_elements": [{"field_name": "operations", "index": 0}]},
    } for code in codes])
    return GoogleAdsException(None, None, failure, "req-1")


@pytest.mark.parametrize("field, code, retry, unknown", [
    ("internal_error", "DEADLINE_EXCEEDED", True, True),
    ("internal_error", "TRANSIENT_ERROR", True, True),
    ("internal_error", "INTERNAL_ERROR", True, True),
    ("internal_error", "ERROR_CODE_NOT_PUBLISHED", False, True),
    ("quota_error", "RESOURCE_EXHAUSTED", True, False),
    ("quota_error", "RESOURCE_TEMPORARILY_EXHAUSTED", True, False),
    ("quota_error", "ACCESS_PROHIBITED", False, False),
    ("database_error", "CONCURRENT_MODIFICATION", True, False),
    ("request_error", "INVALID_CUSTOMER_ID", False, False),
])
async def test_retry_depends_on_the_code_and_the_operation(google, field, code, retry, unknown):
    google.rejection = google.read_error = rejection({field: code})
    for tool, args in (("execute_gaql", READ), ("pause_campaign", PARENT), ("create_search_campaign", SEARCH)):
        for check in ([False] if tool == "execute_gaql" else [True, False]):
            uncertain = unknown and tool != "execute_gaql" and not check
            for result in await both(tool, args | ({"validate_only": True} if check else {})):
                assert not result["success"] and result["request_id"] == "req-1"
                assert result["error_count"] == 1
                [detail] = result["errors"]
                assert detail["type"] == f"{field}.{code}"
                assert detail["trigger"] == "0" and detail["location"] == "operations[0]"
                assert "documentation_url" not in detail
                assert result["is_retryable"] is detail["is_retryable"] is (retry and not uncertain)
                if uncertain:
                    assert_uncertain(tool, result)
                else:
                    assert not any(key.startswith("may_have_been_") for key in result)
    assert len(google.sent) == 8 and len(google.queries) == 2


@pytest.mark.parametrize("error", [
    rejection({"quota_error": "RESOURCE_EXHAUSTED"}, {"internal_error": "TRANSIENT_ERROR"}),
    GoogleAdsException(None, None, None, "no-details"),
    rejection({}), rejection(), ResourceExhausted("response too large"), DeadlineExceeded("timeout"), ServiceUnavailable("unavailable"),
])
async def test_incomplete_or_uncertain_refusal(google, error):
    google.rejection = error
    for result in await both("pause_campaign", PARENT):
        assert_uncertain("pause_campaign", result)
        assert not any(e["is_retryable"] for e in result.get("errors", []))


@pytest.mark.parametrize("problem", [TimeoutError("timeout"), ConnectionResetError(), ServiceUnavailable("busy")])
async def test_transport_error_during_read_or_check(google, problem):
    google.read_error = google.rejection = problem
    for tool, args in (("list_campaigns", {"customer_id": CUSTOMER}),
                       ("pause_campaign", PARENT | {"validate_only": True})):
        for result in await both(tool, args):
            assert not result["success"] and result["is_retryable"]
            assert "may_have_been_applied" not in result


async def test_one_lasting_refusal_makes_the_whole_request_not_retryable(google):
    google.rejection = google.read_error = rejection(
        {"quota_error": "RESOURCE_EXHAUSTED"}, {"request_error": "INVALID_CUSTOMER_ID"})
    for tool, args in (("list_campaigns", {"customer_id": CUSTOMER}), ("pause_campaign", PARENT)):
        for result in await both(tool, args):
            assert result["is_retryable"] is False
            assert [e["is_retryable"] for e in result["errors"]] == [True, False]


async def test_an_unknown_problem_is_not_retryable(google):
    google.read_error = RuntimeError("surprise")
    for result in await both("list_campaigns", {"customer_id": CUSTOMER}):
        assert not result["success"] and result["is_retryable"] is False


async def test_unsupported_validation_never_falls_back_to_a_live_change(google):
    google.rejection = rejection({"mutate_error": "RESOURCE_DOES_NOT_SUPPORT_VALIDATE_ONLY"})
    for result in await both("pause_campaign", PARENT | {"validate_only": True}):
        assert not result["success"] and result["validate_only"] and not result["is_retryable"]
        assert "Nothing changed" in result["error"]
        assert "may_have_been_applied" not in result
    assert len(google.requests) == 2 and all(r.validate_only for r in google.requests)
