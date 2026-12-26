"""Check every tool's route, and the exact request each write tool builds. Nothing is sent."""

import ast
import importlib
import inspect
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.ads.googleads.client import GoogleAdsClient
from google.ads.googleads.v26.services.types.google_ads_service import (
    GoogleAdsRow,
    MutateGoogleAdsResponse,
)
from google.auth.credentials import AnonymousCredentials
from google.protobuf.field_mask_pb2 import FieldMask
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session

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


ROOT = GoogleAdsRow.pb(GoogleAdsRow()).DESCRIPTOR


def _missing(parts, query=False):
    """The first part of a field path that v26 doesn't have, or None.

    In code, what follows a plain value is Python, such as `.name`. In a query it's a mistake.
    """
    message = ROOT
    for part in parts:
        if message is None:
            return part if query else None
        field = message.fields_by_name.get(part) or message.fields_by_name.get(f"{part}_")
        if field is None:
            return part
        message = None if field.is_repeated else field.message_type
    return None


def _selected(query):
    """The fields a query selects. Fails on any field, or table, that v26 doesn't have."""
    paths = re.findall(r"[a-z_]\w*(?:\.\w+)+", re.sub(r"'[^']*'", "", query))
    assert [p for p in paths if _missing(p.split("."), query=True)] == []
    fields, table = re.fullmatch(r"\s*SELECT\s+(.+?)\s+FROM\s+(\w+)\b.*", query, re.S).groups()
    assert table in ROOT.fields_by_name and table not in ("metrics", "segments")
    return re.split(r"\s*,\s*", fields)


def _only(fields, row):
    """The row with just these fields filled in, as Google returns it."""
    answer = GoogleAdsRow()
    FieldMask(paths=fields).MergeMessage(GoogleAdsRow.pb(row), GoogleAdsRow.pb(answer))
    return answer


class FakeService:
    """Records requests and never opens a connection.

    Paths and method names come from Google's own client class, so a call to a
    method that doesn't exist fails here as it would live.
    """

    def __init__(self, client, name):
        module = importlib.import_module(
            "google.ads.googleads.v26.services.services."
            + re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()
        )
        self.real, self.client = getattr(module, f"{name}Client"), client

    def __getattr__(self, method):
        real = getattr(self.real, method)
        if method.endswith("_path"):
            return real

        def call(*args, **kwargs):
            if method in ("search", "search_stream"):
                self.client.queries.append(kwargs["query"])
                fields = _selected(kwargs["query"])
                rows = [_only(fields, row) for row in self.client.rows]
                batch = SimpleNamespace(results=rows, field_mask=FieldMask(paths=fields))
                return rows if method == "search" else [batch]
            operations = list(kwargs.get("operations") or kwargs["mutate_operations"])
            self.client.sent.append((method, operations))
            if method == "mutate":
                return MutateGoogleAdsResponse(mutate_operation_responses=[
                    {"ad_group_ad_result": {"resource_name": f"customers/{CUSTOMER}/adGroupAds/{GROUP}~{ITEM}"}},
                    {"ad_result": {"resource_name": f"customers/{CUSTOMER}/ads/{ITEM}"}},
                ])
            names = [f"customers/{CUSTOMER}/things/{GROUP}~{90 + i}" for i in range(len(operations))]
            return SimpleNamespace(results=[SimpleNamespace(resource_name=n) for n in names])

        return call


class FakeClient:
    def __init__(self):
        real = GoogleAdsClient(AnonymousCredentials(), developer_token="x", use_proto_plus=True)
        self.enums, self.get_type, self.copy_from = real.enums, real.get_type, real.copy_from
        self.sent, self.queries, self.rows = [], [], []

    def get_service(self, name, *args, **kwargs):
        return FakeService(self, name)


@pytest.fixture
def google(monkeypatch):
    client = FakeClient()
    auth = SimpleNamespace(get_client=lambda *args: client)
    tools = {name: cls(auth, ErrorHandler()) for name, cls in CLASSES.items()}
    monkeypatch.setattr(server, "_get_tools", lambda: tools)
    return client


@pytest.fixture
def sent(google):
    return google.sent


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
    assert op.update.resource_name == f"customers/{CUSTOMER}/adGroups/{GROUP}"
    assert list(op.update_mask.paths) == ["status"]


@pytest.mark.asyncio
async def test_pause_keyword(sent):
    result = await server.pause_keyword(CUSTOMER, GROUP, ITEM)
    assert result["success"], result
    [(method, [op])] = sent
    assert method == "mutate_ad_group_criteria"
    assert op.update.resource_name == f"customers/{CUSTOMER}/adGroupCriteria/{GROUP}~{ITEM}"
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
    assert {o.create.ad_group for o in [*added, negative]} == {f"customers/{CUSTOMER}/adGroups/{GROUP}"}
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
    assert new.create.ad_group == f"customers/{CUSTOMER}/adGroups/{GROUP}"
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
        ("campaign", CAMPAIGN, "mutate_campaign_assets", f"campaignAssets/{CAMPAIGN}~{ITEM}~SITELINK"),
        ("ad_group", GROUP, "mutate_ad_group_assets", f"adGroupAssets/{GROUP}~{ITEM}~SITELINK"),
        ("customer", None, "mutate_customer_assets", f"customerAssets/{ITEM}~SITELINK"),
    ],
)
async def test_pause_asset_link(sent, level, parent, method, name):
    result = await server.pause_asset_link(CUSTOMER, level, ITEM, "sitelink", parent)
    assert result["success"], result
    [(sent_method, [op])] = sent
    assert (sent_method, op.update.resource_name) == (method, f"customers/{CUSTOMER}/{name}")
    assert op.update.status.name == "PAUSED"
    assert list(op.update_mask.paths) == ["status"]


@pytest.mark.asyncio
@pytest.mark.parametrize("level, parent", [("campaign", None), ("customer", GROUP), ("other", GROUP)])
async def test_pause_asset_link_refuses_a_mismatched_level(sent, level, parent):
    result = await server.pause_asset_link(CUSTOMER, level, ITEM, "SITELINK", parent)
    assert not result["success"]
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("customer", ["", " ", "000-000-0000"])
async def test_pause_asset_link_refuses_an_unusable_customer_id(sent, customer):
    for level, parent in (("customer", None), ("campaign", CAMPAIGN)):
        result = await server.pause_asset_link(customer, level, ITEM, "SITELINK", parent)
        assert not result["success"] and "nothing changed" in result["error"]
    assert sent == []


@pytest.mark.asyncio
async def test_a_required_name_can_be_the_word_null(sent):
    await server.mcp.call_tool("create_ad_group", {"customer_id": CUSTOMER, "campaign_id": CAMPAIGN, "name": "null"})
    assert sent[0][1][0].create.name == "null"


@pytest.mark.asyncio
@pytest.mark.parametrize("level, asset, kind, parent", [
    ("campaign", ITEM, "SITELINK", ""), ("ad_group", ITEM, "SITELINK", "  "), ("ad_group", ITEM, "SITELINK", "2~9"),
    ("customer", "", "SITELINK", None), ("campaign", ITEM, "", CAMPAIGN), ("campaign", ITEM, "SITELNK", CAMPAIGN),
    ("campaign", ITEM, "UNKNOWN", CAMPAIGN),
])
async def test_pause_asset_link_refuses_unusable_ids_and_types(sent, level, asset, kind, parent):
    result = await server.pause_asset_link(CUSTOMER, level, asset, kind, parent)
    assert not result["success"] and "nothing changed" in result["error"]
    assert sent == []


AD = {"customer_id": CUSTOMER, "ad_group_id": GROUP, "ad_id": ITEM, "status": "ENABLED"}
LINK = {"customer_id": CUSTOMER, "level": "customer", "asset_id": ITEM, "field_type": "SITELINK"}
WORDS_TO_BLOCK = {"customer_id": CUSTOMER, "keywords": ["x"], "ad_group_id": GROUP}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, call", [
    ("update_ad", AD | {"final_url": "https://example.com/"}),
    ("update_ad", AD | {"final_urls": "null"}),
    ("update_ad", AD | {"path1": " null "}),
    ("pause_asset_link", LINK | {"ad_group_id": GROUP}),
    ("pause_asset_link", LINK | {"parent_id": "null"}),
    ("add_negative_keywords", WORDS_TO_BLOCK | {"campaign_id": "null"}),
    ("add_negative_keywords", WORDS_TO_BLOCK | {"match": "EXACT"}),
])
async def test_a_client_call_with_an_argument_that_would_be_dropped_changes_nothing(google, tool, call):
    google.rows = [live_ad()]
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as client:
        answer = await client.call_tool(tool, call)
        assert answer.isError and "Nothing was run" in answer.content[0].text
        assert google.sent == []
        good = {"update_ad": AD, "pause_asset_link": LINK, "add_negative_keywords": WORDS_TO_BLOCK}[tool]
        assert not (await client.call_tool(tool, good)).isError
    assert len(google.sent) == 1


@pytest.mark.asyncio
async def test_every_tool_refuses_an_argument_it_does_not_have(google):
    tools = await server.mcp.list_tools()
    assert len(tools) >= 17
    for tool in tools:
        with pytest.raises(ToolError, match="has no not_a_setting"):
            await server.mcp.call_tool(tool.name, {"not_a_setting": 1})
    assert google.sent == google.queries == []


def test_the_older_server_offers_match_type_for_blocked_words():
    from google_ads_mcp_complete.tools_complete import GoogleAdsTools as Older

    for name, setting in Older(None, None)._tools_registry.items():
        taken = set(inspect.signature(setting["handler"]).parameters)
        assert set(setting["parameters"]) <= taken, name
    assert "match_type" in Older(None, None)._tools_registry["add_negative_keywords"]["parameters"]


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


URLS = ["https://example.com/"]
WORDS = (["h1", "h2", "h3"], ["d1", "d2"], URLS)


@pytest.mark.asyncio
async def test_a_new_ad_is_paused_unless_asked(sent):
    default = await server.create_responsive_search_ad(CUSTOMER, GROUP, *WORDS)
    enabled = await server.create_responsive_search_ad(CUSTOMER, GROUP, *WORDS, status="enabled")
    assert [op.create.status.name for _, [op] in sent] == ["PAUSED", "ENABLED"]
    assert (default["status"], enabled["status"]) == ("PAUSED", "ENABLED")
    assert not (await server.create_responsive_search_ad(CUSTOMER, GROUP, *WORDS, status="REMOVED"))["success"]
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_new_ids_work_in_the_next_call(sent):
    ad = await server.create_responsive_search_ad(CUSTOMER, GROUP, *WORDS)
    word = await server.add_keywords(CUSTOMER, GROUP, [{"text": "a", "match_type": "EXACT"}])
    negative = await server.add_negative_keywords(CUSTOMER, ["b"], ad_group_id=GROUP)
    assert ad["ad_id"] == "90"
    assert word["keywords"][0]["keyword_id"] == "90"
    assert negative["negative_keywords"][0]["negative_keyword_id"] == "90"
    await server.update_ad(CUSTOMER, GROUP, ad["ad_id"], status="PAUSED")
    assert sent[-1][1][0].update.resource_name == f"customers/{CUSTOMER}/adGroupAds/{GROUP}~90"


def live_ad(headlines=(), descriptions=()):
    """An ad as Google returns it: texts with the position each is pinned to, or None."""
    texts = lambda pairs: [{"text": t, "pinned_field": p or 0} for t, p in pairs]  # noqa: E731
    return GoogleAdsRow(ad_group_ad={"ad": {"id": int(ITEM), "responsive_search_ad": {
        "headlines": texts(headlines), "descriptions": texts(descriptions)}}})


@pytest.mark.asyncio
async def test_text_and_status_go_to_google_as_one_request(google):
    google.rows = [live_ad()]
    result = await server.update_ad(CUSTOMER, GROUP, ITEM, headlines=WORDS[0], final_urls=URLS, status="PAUSED")
    assert result["success"], result
    [(method, [status, text])] = google.sent
    assert method == "mutate"
    assert status.ad_group_ad_operation.update.status.name == "PAUSED"
    assert status.ad_group_ad_operation.update.resource_name == f"customers/{CUSTOMER}/adGroupAds/{GROUP}~{ITEM}"
    assert list(status.ad_group_ad_operation.update_mask.paths) == ["status"]
    assert text.ad_operation.update.resource_name == f"customers/{CUSTOMER}/ads/{ITEM}"
    assert [h.text for h in text.ad_operation.update.responsive_search_ad.headlines] == WORDS[0]
    assert list(text.ad_operation.update.final_urls) == URLS
    assert list(text.ad_operation.update_mask.paths) == ["responsive_search_ad.headlines", "final_urls"]
    assert len(result["resource_names"]) == 2 and all(result["resource_names"])


@pytest.mark.asyncio
async def test_text_only_changes_name_just_those_fields(google):
    google.rows = [live_ad()]
    result = await server.update_ad(CUSTOMER, GROUP, ITEM, descriptions=WORDS[1], path1="", path2="b")
    assert result["success"], result
    [(method, [op])] = google.sent
    assert method == "mutate_ads"
    assert op.update.resource_name == f"customers/{CUSTOMER}/ads/{ITEM}"
    assert [d.text for d in op.update.responsive_search_ad.descriptions] == WORDS[1]
    assert op.update.responsive_search_ad.path2 == "b"
    assert list(op.update_mask.paths) == [
        "responsive_search_ad.descriptions", "responsive_search_ad.path1", "responsive_search_ad.path2",
    ]
    assert f"ad_group.id = {GROUP} " in google.queries[0] and google.queries[0].endswith(f"ad.id = {ITEM}")


@pytest.mark.asyncio
async def test_kept_text_keeps_its_pin_and_lost_pins_are_reported(google):
    google.rows = [live_ad([("h1", "HEADLINE_1"), ("old", "HEADLINE_2"), ("h2", None)], [("d2", "DESCRIPTION_1")])]
    result = await server.update_ad(CUSTOMER, GROUP, ITEM, headlines=WORDS[0], descriptions=WORDS[1])
    [(_, [op])] = google.sent
    ad = op.update.responsive_search_ad
    assert [(h.text, h.pinned_field.name) for h in ad.headlines] == [
        ("h1", "HEADLINE_1"), ("h2", "UNSPECIFIED"), ("h3", "UNSPECIFIED"),
    ]
    assert [(d.text, d.pinned_field.name) for d in ad.descriptions] == [("d1", "UNSPECIFIED"), ("d2", "DESCRIPTION_1")]
    assert result["dropped_pins"] == [{"text": "old", "position": "HEADLINE_2"}]


@pytest.mark.asyncio
async def test_text_change_refuses_an_ad_from_another_ad_group(google):
    result = await server.update_ad(CUSTOMER, GROUP, ITEM, headlines=WORDS[0], status="ENABLED")
    assert not result["success"] and "not in ad group" in result["error"]
    assert google.sent == []


BAD_CONTENT = [
    {"headlines": []}, {"headlines": ["a", "b"]}, {"headlines": ["a", "b", " "]}, {"headlines": ["a"] * 16},
    {"descriptions": []}, {"descriptions": ["a"]}, {"descriptions": ["a"] * 5}, {"final_urls": []}, {"final_urls": [""]},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", BAD_CONTENT)
async def test_unusable_content_changes_nothing(google, bad):
    google.rows = [live_ad()]
    assert not (await server.update_ad(CUSTOMER, GROUP, ITEM, status="ENABLED", **bad))["success"]
    new = dict(zip(("headlines", "descriptions", "final_urls"), WORDS)) | bad
    assert not (await server.create_responsive_search_ad(CUSTOMER, GROUP, **new))["success"]
    assert google.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{}, {"status": ""}, {"status": "", "final_urls": URLS}, {"status": "REMOVED"}])
async def test_an_update_without_a_usable_change_is_refused(google, change):
    google.rows = [live_ad()]
    assert not (await server.update_ad(CUSTOMER, GROUP, ITEM, **change))["success"]
    assert google.sent == []


@pytest.mark.asyncio
async def test_pausing_an_ad_still_returns_its_resource_name(sent):
    result = await server._get_tools()["ads"].pause_ad(CUSTOMER, GROUP, ITEM)
    assert result["resource_name"] == result["resource_names"][0]
    assert sent[0][1][0].update.resource_name == f"customers/{CUSTOMER}/adGroupAds/{GROUP}~{ITEM}"


@pytest.mark.asyncio
@pytest.mark.parametrize("where", [
    {}, {"campaign_id": CAMPAIGN, "ad_group_id": GROUP}, {"campaign_id": CAMPAIGN, "ad_group_id": ""},
    {"campaign_id": "", "ad_group_id": GROUP}, {"campaign_id": " "}, {"ad_group_id": ""},
])
async def test_blocked_words_need_exactly_one_place(sent, where):
    result = await server.add_negative_keywords(CUSTOMER, ["x"], **where)
    assert not result["success"]
    assert sent == []


@pytest.mark.asyncio
async def test_campaign_blocked_words_and_status(sent):
    assert (await server.add_negative_keywords(CUSTOMER, ["x"], CAMPAIGN, match_type="EXACT"))["success"]
    assert (await server.pause_campaign(CUSTOMER, CAMPAIGN))["success"]
    assert (await server.enable_campaign(CUSTOMER, CAMPAIGN))["success"]
    (m1, [word]), (m2, [pause]), (m3, [enable]) = sent
    assert (m1, m2, m3) == ("mutate_campaign_criteria", "mutate_campaigns", "mutate_campaigns")
    assert word.create.negative and word.create.campaign == f"customers/{CUSTOMER}/campaigns/{CAMPAIGN}"
    assert word.create.keyword.text == "x" and word.create.keyword.match_type.name == "EXACT"
    assert (pause.update.status.name, enable.update.status.name) == ("PAUSED", "ENABLED")
    assert {o.update.resource_name for o in (pause, enable)} == {f"customers/{CUSTOMER}/campaigns/{CAMPAIGN}"}
    assert list(pause.update_mask.paths) == list(enable.update_mask.paths) == ["status"]


@pytest.mark.asyncio
async def test_campaign_dates_use_v26_fields(google):
    tools = server._get_tools()["campaigns"]
    result = await tools.update_campaign(CUSTOMER, CAMPAIGN, start_date="2027-01-02", end_date="2027-02-03")
    assert result["success"], result
    [(_, [op])] = google.sent
    assert op.update.start_date_time == "2027-01-02 00:00:00"
    assert op.update.end_date_time == "2027-02-03 23:59:59"
    assert list(op.update_mask.paths) == ["start_date_time", "end_date_time"]


@pytest.mark.asyncio
async def test_new_campaign_dates_use_v26_fields(google):
    tools = server._get_tools()["campaigns"]
    result = await tools.create_campaign(
        CUSTOMER, "c", 1.0, "SEARCH", "MANUAL_CPC", start_date="2027-01-02", end_date="2027-02-03"
    )
    assert result["success"], result
    campaign = google.sent[-1][1][0].create
    assert campaign.start_date_time == "2027-01-02 00:00:00"
    assert campaign.end_date_time == "2027-02-03 23:59:59"


def campaign_row(clicks, impressions, cost, conversions, **more):
    return GoogleAdsRow(campaign={"id": 1, "name": "c"}, metrics={
        "clicks": clicks, "impressions": impressions, "interactions": clicks, "cost_micros": cost,
        "conversions": conversions, "ctr": clicks / impressions, "average_cpc": cost / clicks,
        "cost_per_conversion": cost / conversions if conversions else 0,
        "conversions_from_interactions_rate": conversions / clicks,
    } | more)


@pytest.mark.asyncio
async def test_campaign_totals_of_rates_use_the_whole_account(google):
    google.rows = [campaign_row(10, 100, 20_000_000, 5), campaign_row(30, 900, 10_000_000, 0)]
    result = await server.get_campaign_performance(CUSTOMER)
    assert result["success"], result
    # $30 for 5 conversions is $6 each, including the campaign that had none.
    assert result["total_metrics"] == {
        "clicks": 40, "impressions": 1000, "cost": 30.0, "conversions": 5.0, "ctr": "4.00%",
        "average_cpc": pytest.approx(0.75), "conversions_from_interactions_rate": "12.50%",
        "cost_per_conversion": pytest.approx(6.0),
    }
    assert result["not_totaled"] == []


@pytest.mark.asyncio
async def test_other_counts_are_totaled_and_the_rest_named(google):
    google.rows = [
        campaign_row(1, 1, 1, 1, video_watch_time_duration_millis=5, new_customer_lifetime_value=4, unique_users=3,
                     search_impression_share=0.5),
        campaign_row(1, 1, 1, 1, video_watch_time_duration_millis=6, new_customer_lifetime_value=7, unique_users=3,
                     search_impression_share=0.7),
    ]
    asked = ["video_watch_time_duration_millis", "new_customer_lifetime_value", "unique_users", "search_impression_share"]
    result = await server._get_tools()["reporting"].get_campaign_performance(CUSTOMER, metrics=asked)
    assert result["success"], result
    assert result["total_metrics"] == {"video_watch_time_duration_millis": 11, "new_customer_lifetime_value": 11}
    assert result["not_totaled"] == ["unique_users", "search_impression_share"]
    assert result["campaigns"][1]["metrics"]["search_impression_share"] == 0.7


@pytest.mark.asyncio
async def test_a_conversion_rate_is_weighted_by_interactions_not_clicks(google):
    google.rows = [
        campaign_row(10, 100, 1, 5, interactions=20, conversions_from_interactions_rate=0.25),
        campaign_row(90, 900, 1, 0, interactions=30, conversions_from_interactions_rate=0.0),
    ]
    result = await server.get_campaign_performance(CUSTOMER)
    assert result["total_metrics"]["conversions_from_interactions_rate"] == "10.00%"


@pytest.mark.asyncio
async def test_a_report_on_one_campaign_asks_for_that_campaign(google):
    assert (await server.get_campaign_performance(CUSTOMER, CAMPAIGN))["success"]
    assert (await server.get_campaign_performance(CUSTOMER))["success"]
    one, every = google.queries
    assert f"AND campaign.id = {CAMPAIGN} " in one and "campaign.id =" not in every


@pytest.mark.asyncio
async def test_a_query_returns_plain_json_with_what_it_asked_for(google):
    google.rows = [campaign_row(10, 100, 20_000_000, 5)]
    result = await server.execute_gaql(CUSTOMER, "SELECT campaign.name, metrics.cost_micros FROM campaign")
    assert json.loads(json.dumps(result))["rows"] == [{"campaign": {"name": "c"}, "metrics": {"cost_micros": "20000000"}}]
    assert (result["row_count"], result["fields"]) == (1, ["campaign.name", "metrics.cost_micros"])


@pytest.mark.asyncio
@pytest.mark.parametrize("report, more", [
    ("list_campaigns", {}), ("list_ad_groups", {"campaign_id": CAMPAIGN}), ("list_ads", {"campaign_id": CAMPAIGN}),
    ("list_keywords", {"ad_group_id": GROUP}), ("get_keyword_performance", {"ad_group_id": GROUP}),
    ("get_account_overview", {}),
])
async def test_every_report_asks_v26_for_fields_it_has(google, report, more):
    google.rows = [campaign_row(10, 100, 20_000_000, 5)]
    result = await getattr(server, report)(CUSTOMER, **more)
    assert result["success"], result
    [query] = google.queries
    assert all(f" = {value}" in query for value in more.values())


def test_the_list_of_metrics_to_total_covers_v26_exactly():
    from google_ads_mcp_complete.tools_reporting import ADDITIVE

    # The rule that sorted v26's metrics into ones that add up and ones that don't. I checked the
    # result against Google's field descriptions. It fails when Google adds or renames a metric.
    not_additive = re.compile(
        r"average|unique|_rate|percent|_share$|ctr|cp[cemv]$|_per_|^cost_per|^value_per|margin|p_value|_bound|score"
        r"|viewability|measurability|lift|relative|incremental|point_estimate|^partner_match|^svr$|^linked_|_pinned_"
    )
    numbers = [f.name for f in ROOT.fields_by_name["metrics"].message_type.fields
               if f.cpp_type in (f.CPPTYPE_DOUBLE, f.CPPTYPE_INT64) and not f.is_repeated]
    assert len(numbers) > 350
    assert {n for n in numbers if not not_additive.search(n)} == ADDITIVE


def test_the_client_always_uses_proto_plus(monkeypatch):
    from google_ads_mcp_complete import auth

    made = {}
    monkeypatch.setattr(auth, "GoogleAdsClient", lambda **options: made.update(options))
    manager = auth.GoogleAdsAuthManager.__new__(auth.GoogleAdsAuthManager)
    manager.config, manager._client_cache = {"developer_token": "x", "use_proto_plus": False}, {}
    monkeypatch.setattr(manager, "_get_oauth_credentials", lambda: None)
    manager.get_client(CUSTOMER)
    assert made["use_proto_plus"] is True


def _named_in(tree):
    """Every field path in queries, in other text and in code that reads a result row.

    Yields the path and whether it stands in a query. A query runs from SELECT to a blank line,
    a code fence or the end of the text.
    """
    for node in ast.walk(tree):
        if isinstance(node, (ast.JoinedStr, ast.Constant)):
            parts = node.values if isinstance(node, ast.JoinedStr) else [node]
            text = "".join(str(p.value) if isinstance(p, ast.Constant) else "{}" for p in parts)
            for query in re.findall(r"\bSELECT\s(?:(?!\n\s*\n|```).)+?\sFROM\s+[a-z_]+\b(?:(?!\n\s*\n|```).)*", text, re.S):
                named = re.findall(r"[a-z_]+(?:\.\w+)+", re.sub(r"'[^']*'", "", query))
                yield from ((path.split("."), True) for path in named)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for path in re.findall(r"(?<![\w./])[a-z_]+(?:\.[a-z_][a-z_0-9]*)+", node.value):
                if path.split(".")[0] in ROOT.fields_by_name:
                    yield path.split("."), False
        elif isinstance(node, ast.Attribute):
            parts, value = [node.attr], node.value
            while isinstance(value, ast.Attribute):
                parts.insert(0, value.attr)
                value = value.value
            if isinstance(value, ast.Name) and value.id == "row" and parts != ["_pb"]:
                yield parts, False


def test_fields_named_in_queries_help_and_row_reads_exist_in_v26():
    from google_ads_mcp_complete.tools_reporting import RATIOS, WEIGHTED

    unknown, seen = [], 0
    for file in sorted(Path(server.__file__).parent.glob("*.py")):
        for parts, query in _named_in(ast.parse(file.read_text())):
            seen += 1
            # list_extensions in the older server reads a table Google removed. Renaming can't fix that.
            if _missing(parts, query) and parts[0] != "extension_feed_item":
                unknown.append((file.name, ".".join(parts)))
    names = {*RATIOS, *WEIGHTED, *WEIGHTED.values(), *(part for pair in RATIOS.values() for part in pair)}
    unknown += [name for name in names if _missing(["metrics", name])]
    assert seen > 500
    assert unknown == []
