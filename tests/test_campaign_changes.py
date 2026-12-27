"""Check the campaign and budget selected for each change, directly and over MCP."""

import pytest
from google.ads.googleads.v26.resources.types.campaign import Campaign
from google.ads.googleads.v26.resources.types.campaign_budget import CampaignBudget
from mcp.shared.memory import create_connected_server_and_client_session
from test_fastmcp_tools import CUSTOMER, GoogleAdsRow, server
from test_writes import assert_uncertain, both

pytestmark = pytest.mark.asyncio

TARGET = {"customer_id": CUSTOMER, "campaign_id": "8157"}
BUDGET = TARGET | {"daily_budget_micros": 23_000_000}
BUDGET_PATH = f"customers/{CUSTOMER}/campaignBudgets/48"
DATES = {"start_date": "2031-01-01", "end_date": "2031-03-31"}


def budget_row(campaign=8157, name="Winter", **overrides):
    return GoogleAdsRow(
        campaign={"id": campaign, "name": name, "campaign_budget": BUDGET_PATH},
        campaign_budget={
            "id": 48, "resource_name": BUDGET_PATH, "amount_micros": 12_000_000,
            "explicitly_shared": False, "reference_count": 1, "period": "DAILY",
        } | overrides,
    )


@pytest.mark.parametrize("change", [
    {"name": "Sale"}, {"start_date": DATES["start_date"]}, {"end_date": DATES["end_date"]},
    {"name": "Sale", **DATES},
])
async def test_update_campaign_changes_only_given_fields(google, change):
    fields = {}
    if "name" in change:
        fields["name"] = "Sale"
    if "start_date" in change:
        fields["start_date_time"] = "2031-01-01 00:00:00"
    if "end_date" in change:
        fields["end_date_time"] = "2031-03-31 23:59:59"
    for result in await both("update_campaign", TARGET | change):
        assert result["success"] and result["campaign_id"] == "8157"
        assert set(result["updated_fields"]) == change.keys()
    assert len(google.sent) == 2
    for method, [op] in google.sent:
        assert method == "mutate_campaigns"
        assert set(op.update_mask.paths) == fields.keys()
        assert op.update == Campaign(resource_name=f"customers/{CUSTOMER}/campaigns/8157", **fields)


async def test_update_campaign_does_not_accept_status(google):
    args = TARGET | {"name": "Sale", "status": "ENABLED"}
    with pytest.raises(TypeError):
        await server.update_campaign(**args)
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as client:
        reply = await client.call_tool("update_campaign", args)
        assert reply.isError and "status" in reply.content[0].text
    assert google.sent == google.queries == []


async def test_set_campaign_budget_reads_then_changes_only_the_amount(google):
    google.rows = [budget_row()]
    for result in await both("set_campaign_budget", BUDGET):
        assert result["success"] and result["campaign_id"] == "8157" and result["budget_id"] == "48"
        assert result["old_daily_budget_micros"] == 12_000_000
        assert result["new_daily_budget_micros"] == 23_000_000
    assert len(google.sent) == len(google.queries) == 2
    assert all("campaign.id = 8157" in query for query in google.queries)
    for method, [op] in google.sent:
        assert method == "mutate_campaign_budgets"
        assert list(op.update_mask.paths) == ["amount_micros"]
        assert op.update == CampaignBudget(resource_name=BUDGET_PATH, amount_micros=23_000_000)


@pytest.mark.parametrize("sharing", [{"explicitly_shared": True}, {"reference_count": 2}])
@pytest.mark.parametrize("check", [False, True])
async def test_shared_budget_names_the_campaigns_and_never_mutates(google, sharing, check):
    first = budget_row(**sharing)
    google.responses = [[first], [first, budget_row(6124, "Summer")]] * 2
    for result in await both("set_campaign_budget", BUDGET | {"validate_only": check}):
        assert not result["success"]
        for detail in ("8157", "Winter", "6124", "Summer"):
            assert detail in result["error"]
    assert google.sent == [] and len(google.queries) == 4
    assert all("48" in query and "budget" in query for query in google.queries[1::2])


@pytest.mark.parametrize("rows", [[], [budget_row(period="CUSTOM_PERIOD")]])
async def test_no_daily_budget(google, rows):
    google.rows = rows
    for result in await both("set_campaign_budget", BUDGET):
        assert not result["success"] and result["error"]
    assert google.sent == []


async def test_budget_read_timeout_prevents_the_change(google):
    google.read_error = TimeoutError("budget lookup")
    for result in await both("set_campaign_budget", BUDGET):
        assert not result["success"] and result["is_retryable"]
        assert "may_have_been_applied" not in result
    assert google.sent == [] and len(google.queries) == 2


@pytest.mark.parametrize("tool, args", [
    ("update_campaign", TARGET | {"name": "Sale", **DATES}), ("set_campaign_budget", BUDGET),
])
async def test_validation_and_lost_replies(google, tool, args):
    google.rows = [budget_row()]
    for result in await both(tool, args | {"validate_only": True}):
        assert result["success"] and result["validate_only"] and "nothing" in result["message"].lower()
        if tool == "set_campaign_budget":
            assert result["budget_id"] == "48" and result["campaign_id"] == "8157"
            assert result["old_daily_budget_micros"] == 12_000_000
            assert result["new_daily_budget_micros"] == 23_000_000
    google.rejection = TimeoutError("no reply")
    for result in await both(tool, args):
        assert_uncertain(tool, result)
    check, mcp_check, sent, mcp_sent = google.requests
    assert check == mcp_check and sent == mcp_sent
    assert check.validate_only and not sent.validate_only and sent.customer_id == CUSTOMER
    check.validate_only = False
    assert check == sent


@pytest.mark.parametrize("tool, args", [
    *(("update_campaign", TARGET | change) for change in (
        {}, {"name": " "}, {"name": "a\nb"}, {"start_date": "2031-02-29"},
        {"end_date": "20310101"}, {"start_date": "2031-02-01", "end_date": "2031-01-01"},
    )),
    *(("set_campaign_budget", BUDGET | {"daily_budget_micros": amount})
      for amount in (0, -1, True, "1000000", 2**63)),
    *((tool, args | bad)
      for tool, args in (("update_campaign", TARGET | DATES), ("set_campaign_budget", BUDGET))
      for bad in ({"customer_id": "1-2"}, {"campaign_id": "1~2"}, {"validate_only": 0})),
])
async def test_invalid_changes_never_reach_google(google, tool, args):
    for result in await both(tool, args, allow_tool_error=True):
        assert not result["success"] and result["error"]
    assert google.sent == google.queries == []


@pytest.mark.parametrize("rows", [
    [budget_row(6124)], [budget_row(), budget_row()], [budget_row(id=47)],
    [budget_row(explicitly_shared=None)], [budget_row(reference_count=0)], [budget_row(amount_micros=None)],
])
async def test_budget_must_be_identifiable_and_exclusive(google, rows):
    google.rows = rows
    for result in await both("set_campaign_budget", BUDGET):
        assert not result["success"] and result["error"]
    assert google.sent == []
