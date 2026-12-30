"""Exercise the same changes directly and over the in-memory MCP transport."""

import json

import pytest
from google.ads.googleads.errors import GoogleAdsException
from google.ads.googleads.v26.errors.types.errors import GoogleAdsFailure
from mcp.shared.memory import create_connected_server_and_client_session
from test_fastmcp_tools import (
    AD,
    CAMPAIGN,
    CUSTOMER,
    GROUP,
    ITEM,
    LINK,
    SEARCH_AD,
    live_ad,
    server,
)

pytestmark = pytest.mark.asyncio


async def both(tool, args, allow_tool_error=False):
    direct = await getattr(server, tool)(**args)
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as client:
        reply = await client.call_tool(tool, args)
    text = reply.content[0].text
    if allow_tool_error and reply.isError:
        return direct, {"success": False, "error": text}
    assert not reply.isError, text
    return direct, json.loads(text)


PARENT = {"customer_id": CUSTOMER, "campaign_id": CAMPAIGN}
GROUP_ARGS = {"customer_id": CUSTOMER, "ad_group_id": GROUP}
WORD = GROUP_ARGS | {"keyword_id": ITEM}
NEW_GROUP = PARENT | {"name": "Taxes"}
NEW_AD = GROUP_ARGS | SEARCH_AD
ADD = GROUP_ARGS | {"keywords": [{"text": "tax"}, {"text": "benefits", "cpc_bid_micros": 123}]}
NEGATIVE = {"keywords": ["jobs", "demo"]}
CASES = [
    ("pause_campaign", PARENT, "campaign_id", CAMPAIGN),
    ("enable_campaign", PARENT, "campaign_id", CAMPAIGN),
    ("create_ad_group", NEW_GROUP, "ad_group_id", "90"),
    ("pause_ad_group", GROUP_ARGS, "ad_group_id", GROUP),
    ("enable_ad_group", GROUP_ARGS, "ad_group_id", GROUP),
    ("add_keywords", ADD, "keywords", "keyword_id"),
    ("add_negative_keywords", GROUP_ARGS | NEGATIVE, "negative_keywords", "negative_keyword_id"),
    ("add_negative_keywords", PARENT | NEGATIVE, "negative_keywords", "negative_keyword_id"),
    ("pause_keyword", WORD, "keyword_id", ITEM),
    ("enable_keyword", WORD, "keyword_id", ITEM),
    ("create_responsive_search_ad", NEW_AD, "ad_id", "90"),
    ("update_ad", AD, "ad_id", ITEM),
    ("update_ad", GROUP_ARGS | {"ad_id": ITEM, "path1": "a"}, "ad_id", ITEM),
    ("update_ad", AD | {"path1": "a"}, "ad_id", ITEM),
    ("pause_asset_link", LINK, "asset_id", ITEM),
    ("pause_asset_link", LINK | {"level": "campaign", "parent_id": CAMPAIGN}, "asset_id", ITEM),
    ("pause_asset_link", LINK | {"level": "ad_group", "parent_id": GROUP}, "asset_id", ITEM),
]


@pytest.mark.parametrize("tool, args, field, expected", CASES)
async def test_validate_only_sends_the_same_change_and_default_returns_ids(google, tool, args, field, expected):
    google.rows = [live_ad()]
    for result in await both(tool, args | {"validate_only": True}):
        assert result["success"] and result["validate_only"] is True
        assert "nothing" in result["message"].lower()
    for result in await both(tool, args):
        assert result["success"] and not result.get("validate_only"), result
        if field in ("keywords", "negative_keywords"):
            assert result["count"] == 2
            assert [entry[expected] for entry in result[field]] == ["90", "91"]
        else:
            assert result[field] == expected
    check, mcp_check, applied, mcp_applied = google.requests
    assert check == mcp_check and applied == mcp_applied
    assert check.validate_only and not applied.validate_only and applied.customer_id == CUSTOMER
    check.validate_only = False
    assert check == applied


async def test_enable_keyword_targets_one_criterion(google):
    name = f"customers/{CUSTOMER}/adGroupCriteria/{GROUP}~{ITEM}"
    for result in await both("enable_keyword", WORD):
        assert result["resource_name"] == name and result["status"] == "ENABLED"
    assert len(google.sent) == 2
    for method, [op] in google.sent:
        assert method == "mutate_ad_group_criteria"
        assert op.update.resource_name == name
        assert op.update.status.name == "ENABLED" and list(op.update_mask.paths) == ["status"]


async def test_bid_and_match_defaults(google):
    await both("create_ad_group", NEW_GROUP)
    await both("add_keywords", ADD)
    for _, [op] in google.sent[:2]:
        assert op.create.cpc_bid_micros == 1_000_000 and op.create.status.name == "ENABLED"
        assert op.create.campaign == f"customers/{CUSTOMER}/campaigns/{CAMPAIGN}"
        assert op.create.type_.name == "SEARCH_STANDARD" and op.create.name == "Taxes"
    for _, [first, second] in google.sent[2:]:
        for op in first, second:
            assert op.create.ad_group == f"customers/{CUSTOMER}/adGroups/{GROUP}"
            assert op.create.status.name == "ENABLED"
        assert first.create.keyword.match_type.name == "BROAD"
        assert second.create.cpc_bid_micros == 123


async def test_a_null_bid_means_the_ad_group_bid(google):
    for result in await both("add_keywords", ADD | {"keywords": [{"text": "tax", "cpc_bid_micros": None}]}):
        assert result["success"], result
    for _, [op] in google.sent:
        assert "cpc_bid_micros" not in op.create


@pytest.mark.parametrize("tool, args", [(tool, args) for tool, args, *_ in CASES])
async def test_write_refuses_bad_ids_and_non_boolean_checks_before_sending(google, tool, args):
    google.rows = [live_ad()]
    for invalid in [{"validate_only": 0}, *({k: "9~8"} for k in args if k.endswith("_id"))]:
        direct, mcp = await both(tool, args | invalid, allow_tool_error=True)
        assert direct["error_type"] == "ValidationError", direct
        for result in direct, mcp:
            assert not result["success"] and result["error"], (tool, invalid)
    assert google.sent == google.queries == []


@pytest.mark.parametrize("tool, args", [
    ("create_ad_group", NEW_GROUP | {"name": " "}),
    ("create_ad_group", NEW_GROUP | {"name": "a\nb"}),
    *(("create_ad_group", NEW_GROUP | {"cpc_bid_micros": value})
      for value in (0, -1, True, "2", 2**63)),
    *(("add_keywords", ADD | {"keywords": words}) for words in (
        [], [{}], [{"text": " "}], [{"text": "a", "match": "EXACT"}],
        [{"text": "a"}, {"text": "b", "match_type": "EXAKT"}],
        [{"text": "word " * 11}], [{"text": "x" * 81}],
        [{"text": "tax"}, {"text": " TAX", "match_type": "broad"}],
    )),
    *(("add_keywords", ADD | {"keywords": [{"text": "a", "cpc_bid_micros": value}]})
      for value in (0, -1, True, "2", 2**63)),
    ("add_negative_keywords", PARENT | {"keywords": []}),
    ("add_negative_keywords", GROUP_ARGS | {"keywords": ["x", " "]}),
    ("add_negative_keywords", PARENT | {"keywords": ["word " * 11]}),
    ("add_negative_keywords", GROUP_ARGS | NEGATIVE | {"match_type": "UNKNOWN"}),
    ("create_responsive_search_ad", NEW_AD | {"path2": "second"}),
    *((tool, args | change)
      for tool, args in [("create_responsive_search_ad", NEW_AD), ("update_ad", AD)]
      for change in [
          {"headlines": ["a", "b", "c" * 31]}, {"descriptions": ["a", "b" * 91]},
          {"final_urls": ["https://example.org", "ftp://example.org"]},
          {"final_urls": ["https://no spaces.org"]}, {"path1": "a" * 16}, {"path2": "b" * 16},
      ]),
])
async def test_bad_input_never_reaches_google(google, tool, args):
    direct, mcp = await both(tool, args, allow_tool_error=True)
    assert direct["error_type"] == "ValidationError", direct
    for result in direct, mcp:
        assert not result["success"] and result["error"]
    assert google.sent == google.queries == []


def assert_uncertain(tool, result):
    flag = "may_have_been_created" if tool.startswith(("add_", "create_")) else "may_have_been_applied"
    assert not result["success"] and result[flag] is True and not result.get("is_retryable"), result
    assert "failed" not in result["error"].lower()


@pytest.mark.parametrize("tool, args", [(tool, args) for tool, args, *_ in CASES])
async def test_lost_reply_or_wrong_customer_cannot_confirm_a_write(google, tool, args):
    google.rows = [live_ad()]
    google.rejection = ConnectionResetError("disconnected")
    for result in await both(tool, args):
        assert_uncertain(tool, result)
    for result in await both(tool, args | {"validate_only": True}):
        assert not result["success"] and "nothing" in result["error"].lower()
        assert not any(key.startswith("may_have_been_") for key in result)

    def wrong_customer(response):
        if hasattr(response, "results"):
            item = response.results[-1]
        else:
            item = response.mutate_operation_responses[-1].ad_result
        item.resource_name = item.resource_name.replace(CUSTOMER, "1234567890")

    google.rejection, google.corrupt = None, wrong_customer
    for result in await both(tool, args):
        assert_uncertain(tool, result)
    assert len(google.sent) == 6


@pytest.mark.parametrize("tool, args", [
    ("add_keywords", ADD), ("enable_keyword", WORD), ("update_ad", AD | {"path1": "a"}),
])
@pytest.mark.parametrize("problem", [
    TimeoutError("no answer"),
    GoogleAdsException(None, None, GoogleAdsFailure(errors=[{
        "error_code": {"internal_error": "INTERNAL_ERROR"}, "message": "unknown",
    }]), "request-1"),
])
async def test_unknown_outcome_is_never_retried(google, tool, args, problem):
    google.rows, google.rejection = [live_ad()], problem
    for result in await both(tool, args):
        assert_uncertain(tool, result)
    assert len(google.sent) == 2


@pytest.mark.parametrize("corrupt", [
    lambda r: r.results.pop(),
    lambda r: r.results.append(r.results[0]),
    lambda r: setattr(r.results[1], "resource_name", r.results[0].resource_name),
    *(lambda r, end=end: setattr(r.results[1], "resource_name", f"customers/{CUSTOMER}/adGroupCriteria/{end}")
      for end in ("", "9~91", "2~٣", "2~91~3")),
])
async def test_untrustworthy_keyword_ids(google, corrupt):
    google.corrupt = corrupt
    for result in await both("add_keywords", ADD):
        assert_uncertain("add_keywords", result)


async def test_wrong_target_or_unexpected_result_during_validation(google):
    name = f"customers/{CUSTOMER}/campaigns/9"
    google.corrupt = lambda r: setattr(r.results[0], "resource_name", name)
    for result in await both("pause_campaign", PARENT):
        assert_uncertain("pause_campaign", result)
    google.corrupt = lambda r: r.results.append({"resource_name": name})
    for result in await both("pause_campaign", PARENT | {"validate_only": True}):
        assert_uncertain("pause_campaign", result)


async def test_unexpected_partial_failure_does_not_confirm_a_write(google):
    google.corrupt = lambda r: setattr(r.partial_failure_error, "code", 3)
    for result in await both("add_keywords", ADD):
        assert_uncertain("add_keywords", result)


async def test_keyword_match_case_and_bid_are_preserved(google):
    args = GROUP_ARGS | {"keywords": [{"text": "new", "match_type": "phrase", "cpc_bid_micros": 125000}]}
    for result in await both("add_keywords", args):
        [keyword] = result["keywords"]
        assert keyword["match_type"] == "phrase" and keyword["cpc_bid"] == 0.125
    for _, [op] in google.sent:
        assert op.create.keyword.match_type.name == "PHRASE"


async def test_list_ads_selects_all_returned_expanded_text(google):
    from test_fastmcp_tools import GoogleAdsRow

    google.rows = [GoogleAdsRow(ad_group_ad={"ad": {
        "type_": "EXPANDED_TEXT_AD",
        "expanded_text_ad": {"headline_part3": "third", "description2": "second"},
    }})]
    for result in await both("list_ads", GROUP_ARGS):
        [ad] = result["ads"]
        assert (ad["headline3"], ad["description2"]) == ("third", "second")
