"""Check every tool's route, and the exact request each write tool builds. Nothing is sent."""

import inspect
import json
import re
from types import SimpleNamespace

import pytest
from google.ads.googleads.client import GoogleAdsClient
from google.auth.credentials import AnonymousCredentials

from google_ads_mcp_complete import fastmcp_server as server
from google_ads_mcp_complete.error_handler import ErrorHandler
from google_ads_mcp_complete.tools_ad_groups import AdGroupTools
from google_ads_mcp_complete.tools_ads import AdTools
from google_ads_mcp_complete.tools_campaigns import CampaignTools
from google_ads_mcp_complete.tools_keywords import KeywordTools
from google_ads_mcp_complete.tools_reporting import ReportingTools

CLASSES = {
    "keywords": KeywordTools,
    "campaigns": CampaignTools,
    "ad_groups": AdGroupTools,
    "ads": AdTools,
    "reporting": ReportingTools,
}
CUSTOMER, CAMPAIGN, GROUP, ITEM = "0000000000", "1", "2", "3"


class FakeService:
    """Records mutate calls and never opens a connection."""

    def __init__(self, sent):
        self.sent = sent

    def __getattr__(self, method):
        if method.endswith("_path"):
            return lambda *parts: "~".join(map(str, parts))

        def call(*args, **kwargs):
            operations = list(kwargs["operations"])
            self.sent.append((method, operations))
            results = [SimpleNamespace(resource_name=f"x/{i}") for i in range(len(operations))]
            return SimpleNamespace(results=results)

        return call


class FakeClient:
    def __init__(self, sent):
        real = GoogleAdsClient(AnonymousCredentials(), developer_token="x", use_proto_plus=True)
        self.enums, self.get_type, self.sent = real.enums, real.get_type, sent
        self.copy_from = real.copy_from

    def get_service(self, name, *args, **kwargs):
        return FakeService(self.sent)


@pytest.fixture
def sent(monkeypatch):
    calls = []
    auth = SimpleNamespace(get_client=lambda *args: FakeClient(calls))
    tools = {name: cls(auth, ErrorHandler()) for name, cls in CLASSES.items()}
    monkeypatch.setattr(server, "_get_tools", lambda: tools)
    return calls


def test_every_tool_calls_a_method_that_exists():
    routes = re.findall(r'tools\["(\w+)"\]\.(\w+)\(', inspect.getsource(server))
    assert len(routes) >= 17
    assert [r for r in routes if not hasattr(CLASSES[r[0]], r[1])] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, status", [("enable_ad_group", "ENABLED"), ("pause_ad_group", "PAUSED")])
async def test_ad_group_status(sent, tool, status):
    result = await getattr(server, tool)(CUSTOMER, GROUP)
    assert result["success"], result
    [(method, [op])] = sent
    assert method == "mutate_ad_groups"
    assert op.update.status.name == status
    assert op.update.resource_name == f"{CUSTOMER}~{GROUP}"
    assert list(op.update_mask.paths) == ["status"]


@pytest.mark.asyncio
async def test_pause_keyword(sent):
    result = await server.pause_keyword(CUSTOMER, GROUP, ITEM)
    assert result["success"], result
    [(method, [op])] = sent
    assert method == "mutate_ad_group_criteria"
    assert op.update.resource_name == f"{CUSTOMER}~{GROUP}~{ITEM}"
    assert op.update.status.name == "PAUSED"
    assert list(op.update_mask.paths) == ["status"]


@pytest.mark.asyncio
async def test_add_keywords_and_negatives(sent):
    words = [{"text": "a b", "match_type": "PHRASE"}, {"text": "c d", "match_type": "EXACT"}]
    assert (await server.add_keywords(CUSTOMER, GROUP, words))["success"]
    assert (await server.add_negative_keywords(CUSTOMER, ["e f"], ad_group_id=GROUP))["success"]
    (_, added), (method, [negative]) = sent
    assert [(o.create.keyword.text, o.create.keyword.match_type.name) for o in added] == [
        ("a b", "PHRASE"),
        ("c d", "EXACT"),
    ]
    assert not any(o.create.negative for o in added)
    assert method == "mutate_ad_group_criteria"
    assert negative.create.negative and negative.create.keyword.text == "e f"
    assert negative.create.keyword.match_type.name == "BROAD"


@pytest.mark.asyncio
async def test_create_ad_and_pause_ad(sent):
    created = await server.create_responsive_search_ad(
        CUSTOMER, GROUP, ["h1", "h2", "h3"], ["d1", "d2"], ["https://example.com/"], "p"
    )
    paused = await server.update_ad(CUSTOMER, GROUP, ITEM, status="PAUSED")
    assert created["success"] and paused["success"], (created, paused)
    (_, [new]), (method, [old]) = sent
    ad = new.create.ad
    assert [h.text for h in ad.responsive_search_ad.headlines] == ["h1", "h2", "h3"]
    assert [d.text for d in ad.responsive_search_ad.descriptions] == ["d1", "d2"]
    assert list(ad.final_urls) == ["https://example.com/"]
    assert ad.responsive_search_ad.path1 == "p"
    assert method == "mutate_ad_group_ads"
    assert old.update.status.name == "PAUSED"
    assert list(old.update_mask.paths) == ["status"]


@pytest.mark.asyncio
async def test_phrase_negative(sent):
    result = await server.add_negative_keywords(
        CUSTOMER, ["non cash"], ad_group_id=GROUP, match_type="phrase"
    )
    assert result["success"], result
    [(_, [op])] = sent
    assert op.create.negative and op.create.keyword.match_type.name == "PHRASE"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "level, parent, method, name",
    [
        ("campaign", CAMPAIGN, "mutate_campaign_assets", f"{CUSTOMER}~{CAMPAIGN}~{ITEM}~SITELINK"),
        ("ad_group", GROUP, "mutate_ad_group_assets", f"{CUSTOMER}~{GROUP}~{ITEM}~SITELINK"),
        ("customer", None, "mutate_customer_assets", f"{CUSTOMER}~{ITEM}~SITELINK"),
    ],
)
async def test_pause_asset_link(sent, level, parent, method, name):
    result = await server.pause_asset_link(CUSTOMER, level, ITEM, "sitelink", parent)
    assert result["success"], result
    [(sent_method, [op])] = sent
    assert (sent_method, op.update.resource_name) == (method, name)
    assert op.update.status.name == "PAUSED"
    assert list(op.update_mask.paths) == ["status"]


@pytest.mark.asyncio
@pytest.mark.parametrize("level, parent", [("campaign", None), ("customer", GROUP), ("other", GROUP)])
async def test_pause_asset_link_refuses_a_mismatched_level(sent, level, parent):
    result = await server.pause_asset_link(CUSTOMER, level, ITEM, "SITELINK", parent)
    assert not result["success"]
    assert sent == []


def test_a_rejected_query_returns_googles_message_as_plain_json():
    from google.ads.googleads.errors import GoogleAdsException
    from google.ads.googleads.v26.errors.types.errors import GoogleAdsFailure

    failure = GoogleAdsFailure(errors=[{
        "error_code": {"query_error": "PROHIBITED_RESOURCE_TYPE_IN_SELECT_CLAUSE"},
        "message": "Cannot select fields from the following resource: 'CAMPAIGN_BUDGET'",
        "trigger": {"string_value": "campaign_budget.amount_micros"},
        "location": {"field_path_elements": [{"field_name": "query"}]},
    }])
    answer = ErrorHandler().format_error_response(GoogleAdsException(None, None, failure, "id"))
    text = json.dumps(answer)
    assert "CAMPAIGN_BUDGET" in text
    assert answer["errors"][0]["type"] == "query_error.PROHIBITED_RESOURCE_TYPE_IN_SELECT_CLAUSE"
    assert answer["errors"][0]["trigger"] == "campaign_budget.amount_micros"
    assert answer["errors"][0]["location"] == "query"
