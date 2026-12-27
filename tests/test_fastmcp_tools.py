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
    MutateGoogleAdsRequest,
    MutateGoogleAdsResponse,
    MutateOperationResponse,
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
    # GAQL uses type, the Python v26 descriptors use type_.
    paths = [path + "_" if path.endswith(".type") else path for path in fields]
    FieldMask(paths=paths).MergeMessage(GoogleAdsRow.pb(row), GoogleAdsRow.pb(answer))
    return answer


def _campaign_response(request):
    if request.validate_only:
        return MutateGoogleAdsResponse()
    results, groups = [], {}
    for i, op in enumerate(request.mutate_operations, start=90):
        operation = op._pb.WhichOneof("operation")
        kind = operation.removesuffix("_operation")
        new = getattr(op, operation).create
        if kind in ("campaign", "ad_group"):
            groups[new.resource_name] = i
        if kind == "ad_group_ad":
            path = f"customers/{request.customer_id}/adGroupAds/{groups[new.ad_group]}~{i}"
        elif kind == "campaign_criterion":
            path = f"customers/{request.customer_id}/campaignCriteria/{groups[new.campaign]}~{i}"
        elif kind == "ad_group_criterion":
            path = f"customers/{request.customer_id}/adGroupCriteria/{groups[new.ad_group]}~{i}"
        else:
            path = new.resource_name.rsplit("/", 1)[0] + f"/{i}"
        results.append({f"{kind}_result": {"resource_name": path}})
    return MutateGoogleAdsResponse(mutate_operation_responses=results)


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
                self.client.targets.append(kwargs["customer_id"])
                self.client.queries.append(kwargs["query"])
                fields = _selected(kwargs["query"])
                if self.client.read_error:
                    raise self.client.read_error
                rows = self.client.responses.pop(0) if self.client.responses else self.client.rows
                rows = [_only(fields, row) for row in rows]
                batch = SimpleNamespace(results=rows, field_mask=FieldMask(paths=fields))
                return rows if method == "search" else [batch]
            inspect.signature(real).bind(None, **kwargs)
            assert kwargs["retry"] is None
            request = kwargs["request"]
            request_type = "MutateGoogleAds" if method == "mutate" else method.title().replace("_", "")
            assert type(request).__name__ == request_type + "Request"
            assert not request.partial_failure
            ops = list(request.mutate_operations if method == "mutate" else request.operations)
            self.client.requests.append(request)
            self.client.sent.append((method, ops))
            if self.client.rejection:
                raise self.client.rejection
            response = self.client.get_type(request_type + "Response")
            if method == "mutate":
                if "campaign_budget_operation" in ops[0]:
                    response = _campaign_response(request)
                elif not request.validate_only:
                    for op in ops:
                        key = op._pb.WhichOneof("operation")
                        name = getattr(op, key).update.resource_name
                        response.mutate_operation_responses.append({
                            key.replace("_operation", "_result"): {"resource_name": name}
                        })
            elif not request.validate_only:
                for i, op in enumerate(ops, 90):
                    if "update" in op:
                        name = op.update.resource_name
                    else:
                        root = f"customers/{request.customer_id}"
                        if method == "mutate_ad_groups":
                            name = f"{root}/adGroups/{i}"
                        elif method == "mutate_campaign_criteria":
                            name = f"{root}/campaignCriteria/{op.create.campaign.split('/')[-1]}~{i}"
                        else:
                            resource = "adGroupAds" if method == "mutate_ad_group_ads" else "adGroupCriteria"
                            name = f"{root}/{resource}/{op.create.ad_group.split('/')[-1]}~{i}"
                    response.results.append({"resource_name": name})
            if self.client.corrupt:
                self.client.corrupt(response)
            return response

        return call


class FakeClient:
    def __init__(self):
        real = GoogleAdsClient(AnonymousCredentials(), developer_token="x", use_proto_plus=True)
        self.enums, self.get_type, self.copy_from = real.enums, real.get_type, real.copy_from
        self.sent, self.queries, self.rows, self.targets = [], [], [], []
        self.requests, self.rejection = [], None
        self.responses, self.read_error, self.corrupt = [], None, None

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
    result = await server.update_ad(CUSTOMER, GROUP, ITEM, status="PAUSED")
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
    result = await server.create_search_campaign(**SEARCH, start_date="2027-01-02", end_date="2027-02-03")
    assert result["success"], result
    campaign = google.sent[-1][1][1].campaign_operation.create
    assert campaign.start_date_time == "2027-01-02 00:00:00"
    assert campaign.end_date_time == "2027-02-03 23:59:59"


KEYWORD = {"text": "tax estimate", "match_type": "EXACT"}
SEARCH_AD = dict(zip(("headlines", "descriptions", "final_urls"), WORDS))
SEARCH_GROUP = {"name": "Taxes", "keywords": [KEYWORD], "ads": [SEARCH_AD]}
SEARCH = {
    "customer_id": CUSTOMER, "name": "Calculators", "daily_budget_micros": 13_000_000,
    "bidding": "MAXIMIZE_CLICKS", "contains_eu_political_ads": False, "ad_groups": [SEARCH_GROUP],
}


@pytest.mark.asyncio
async def test_create_search_campaign_is_one_atomic_request(google):
    second_ad = {
        "headlines": ["a" * 30, "b", "c"], "descriptions": ["d" * 90, "e"],
        "final_urls": ["https://example.com/b"], "path1": "f" * 15, "path2": "estimate",
    }
    groups = [
        SEARCH_GROUP | {"ads": [SEARCH_AD, second_ad], "negative_keywords": [{"text": "jobs", "match_type": "BROAD"}]},
        {"name": "Benefits", "keywords": [{"text": "income", "match_type": "PHRASE"}, KEYWORD], "ads": [second_ad]},
    ]
    result = await server.create_search_campaign(**(SEARCH | {
        "ad_groups": groups, "negative_keywords": [{"text": "free trial", "match_type": "PHRASE"}],
        "max_cpc_micros": 700_000, "start_date": "2027-01-02", "end_date": "2027-02-03",
    }))
    assert result["success"], result
    [(method, ops)] = google.sent
    [request] = google.requests
    assert method == "mutate" and google.queries == []
    assert isinstance(request, MutateGoogleAdsRequest) and request.customer_id == CUSTOMER
    assert not request.partial_failure and not request.validate_only
    assert [op._pb.WhichOneof("operation") for op in ops] == [
        "campaign_budget_operation", "campaign_operation",
        "campaign_criterion_operation", "campaign_criterion_operation", "campaign_criterion_operation",
        "ad_group_operation", "ad_group_operation",
        "ad_group_criterion_operation", "ad_group_criterion_operation",
        "ad_group_criterion_operation", "ad_group_criterion_operation",
        "ad_group_ad_operation", "ad_group_ad_operation", "ad_group_ad_operation",
    ]
    budget = ops[0].campaign_budget_operation.create
    campaign = ops[1].campaign_operation.create
    assert budget.resource_name == campaign.campaign_budget == f"customers/{CUSTOMER}/campaignBudgets/-1"
    assert budget.amount_micros == 13_000_000 and budget.period.name == "DAILY"
    assert budget.delivery_method.name == "STANDARD"
    assert "explicitly_shared" in budget and not budget.explicitly_shared
    assert campaign.resource_name == f"customers/{CUSTOMER}/campaigns/-2"
    assert campaign.name == "Calculators" and campaign.advertising_channel_type.name == "SEARCH"
    assert campaign.status.name == result["status"] == "PAUSED"
    assert campaign.contains_eu_political_advertising.name == "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING"
    assert campaign.start_date_time == "2027-01-02 00:00:00"
    assert campaign.end_date_time == "2027-02-03 23:59:59"
    assert campaign.target_spend.cpc_bid_ceiling_micros == 700_000
    assert campaign.geo_target_type_setting.positive_geo_target_type.name == "PRESENCE"
    network = campaign.network_settings
    assert network.target_google_search
    for field in ("target_search_network", "target_partner_search_network", "target_content_network"):
        assert field in network and not getattr(network, field)
    assert "enable_ai_max" in campaign.ai_max_setting and not campaign.ai_max_setting.enable_ai_max
    assert [(s.asset_automation_type.name, s.asset_automation_status.name) for s in campaign.asset_automation_settings] == [
        ("TEXT_ASSET_AUTOMATION", "OPTED_OUT"), ("FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION", "OPTED_OUT"),
    ]

    location, language, blocked = [op.campaign_criterion_operation.create for op in ops[2:5]]
    first, second = [op.ad_group_operation.create for op in ops[5:7]]
    for child in (location, language, blocked, first, second):
        assert child.campaign == campaign.resource_name
    assert first.status.name == second.status.name == "ENABLED"
    # Google refuses a status on a negative, and doesn't need one on a target.
    assert [c.status.name for c in (location, language, blocked)] == ["UNSPECIFIED"] * 3
    assert not location.negative and location.location.geo_target_constant == "geoTargetConstants/2840"
    assert not language.negative and language.language.language_constant == "languageConstants/1000"
    assert blocked.negative and (blocked.keyword.text, blocked.keyword.match_type.name) == ("free trial", "PHRASE")
    assert (first.name, second.name) == ("Taxes", "Benefits")
    assert first.type_.name == second.type_.name == "SEARCH_STANDARD"
    a, b = first.resource_name, second.resource_name
    assert (a, b) == (f"customers/{CUSTOMER}/adGroups/-3", f"customers/{CUSTOMER}/adGroups/-4")
    words = [op.ad_group_criterion_operation.create for op in ops[7:11]]
    assert [(w.ad_group, w.negative, w.keyword.text, w.keyword.match_type.name) for w in words] == [
        (a, False, "tax estimate", "EXACT"), (a, True, "jobs", "BROAD"),
        (b, False, "income", "PHRASE"), (b, False, "tax estimate", "EXACT"),
    ]
    ads = [op.ad_group_ad_operation.create for op in ops[11:]]
    assert [ad.ad_group for ad in ads] == [a, a, b]
    assert [w.status.name for w in words] == ["ENABLED", "UNSPECIFIED", "ENABLED", "ENABLED"]
    assert all(ad.status.name == "ENABLED" for ad in ads)
    for link, expected in zip(ads, [SEARCH_AD, second_ad, second_ad]):
        rsa = link.ad.responsive_search_ad
        assert [h.text for h in rsa.headlines] == expected["headlines"]
        assert [d.text for d in rsa.descriptions] == expected["descriptions"]
        assert list(link.ad.final_urls) == expected["final_urls"]
        assert (rsa.path1, rsa.path2) == (expected.get("path1", ""), expected.get("path2", ""))
    assert (result["budget_id"], result["campaign_id"]) == ("90", "91")
    assert result["ad_groups"] == [
        {"name": "Taxes", "ad_group_id": "95", "ad_ids": ["101", "102"]},
        {"name": "Benefits", "ad_group_id": "96", "ad_ids": ["103"]},
    ]


@pytest.mark.asyncio
async def test_create_search_campaign_conversions_and_custom_targets(google):
    result = await server.create_search_campaign(**(SEARCH | {
        "bidding": "MAXIMIZE_CONVERSIONS", "contains_eu_political_ads": True, "status": "ENABLED",
        "location_ids": ["2826", "2124"], "language_ids": ["1002", "1003"],
    }))
    assert result["success"], result
    [(_, ops)] = google.sent
    campaign = ops[1].campaign_operation.create
    assert "maximize_conversions" in campaign and "target_spend" not in campaign
    assert campaign.status.name == "ENABLED"
    assert campaign.contains_eu_political_advertising.name == "CONTAINS_EU_POLITICAL_ADVERTISING"
    assert "start_date_time" not in campaign and "end_date_time" not in campaign
    targets = [op.campaign_criterion_operation.create for op in ops if "campaign_criterion_operation" in op]
    assert [t.location.geo_target_constant or t.language.language_constant for t in targets] == [
        "geoTargetConstants/2826", "geoTargetConstants/2124", "languageConstants/1002", "languageConstants/1003",
    ]


@pytest.mark.asyncio
async def test_create_search_campaign_allows_the_longest_keywords_and_a_narrower_block(google):
    longest = [{"text": "a" * 80, "match_type": "BROAD"}, {"text": " ".join("abcdefghij"), "match_type": "BROAD"}]
    narrower = [KEYWORD | {"match_type": "PHRASE"}]
    group = SEARCH_GROUP | {"keywords": [KEYWORD, *longest], "negative_keywords": narrower}
    assert (await server.create_search_campaign(**(SEARCH | {"ad_groups": [group]})))["success"]


@pytest.mark.asyncio
@pytest.mark.parametrize("given, field, value", [
    ({"start_date": "2027-01-02"}, "start_date_time", "2027-01-02 00:00:00"),
    ({"end_date": "2027-02-03"}, "end_date_time", "2027-02-03 23:59:59"),
])
async def test_create_search_campaign_takes_one_date_alone(google, given, field, value):
    assert (await server.create_search_campaign(**(SEARCH | given)))["success"]
    campaign = google.requests[0].mutate_operations[1].campaign_operation.create
    assert getattr(campaign, field) == value
    assert len({"start_date_time", "end_date_time"} & {f.name for f, _ in campaign._pb.ListFields()}) == 1


@pytest.mark.asyncio
async def test_create_search_campaign_sends_every_item_of_every_list(google):
    def words(*texts):
        return [{"text": text, "match_type": "BROAD"} for text in texts]

    urls = ["https://example.com/a", "http://example.com/b?c=d"]
    group = {"name": "g", "keywords": words("a", "b", "c"), "negative_keywords": words("d", "e", "f"),
             "ads": [SEARCH_AD | {"final_urls": urls}]}
    result = await server.create_search_campaign(**(SEARCH | {
        "ad_groups": [group], "negative_keywords": words("g", "h", "i"), "status": "ENABLED", "validate_only": True,
    }))
    assert result["success"], result
    [request] = google.requests
    ops = request.mutate_operations
    # What Google checks is what a real call would create, status included.
    assert request.validate_only and ops[1].campaign_operation.create.status.name == "ENABLED"
    blocked = [op.campaign_criterion_operation.create for op in ops if "campaign_criterion_operation" in op]
    assert [c.keyword.text for c in blocked if c.negative] == ["g", "h", "i"]
    own = [op.ad_group_criterion_operation.create for op in ops if "ad_group_criterion_operation" in op]
    assert [(c.negative, c.keyword.text) for c in own] == [
        (False, "a"), (False, "b"), (False, "c"), (True, "d"), (True, "e"), (True, "f"),
    ]
    assert list(ops[-1].ad_group_ad_operation.create.ad.final_urls) == urls


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"daily_budget_micros": "100000000"}, {"daily_budget_micros": True}, {"max_cpc_micros": "1"},
    {"max_cpc_micros": True}, {"contains_eu_political_ads": "no"}, {"contains_eu_political_ads": 0},
    {"validate_only": "off"}, {"validate_only": 0}, {"location_ids": "[]"}, {"language_ids": "[]"},
    {"location_ids": []}, {"language_ids": []}, {"location_ids": [2840]},
])
async def test_create_search_campaign_reads_values_strictly_both_ways(google, bad):
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as client:
        answer = await client.call_tool("create_search_campaign", SEARCH | {"status": "ENABLED"} | bad)
    assert answer.isError or not json.loads(answer.content[0].text)["success"]
    result = await server.create_search_campaign(**(SEARCH | {"status": "ENABLED"} | bad))
    assert not result["success"] and next(iter(bad)) in result["error"]
    assert google.sent == google.queries == []


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", [TimeoutError("slow"), ConnectionResetError("cut off")])
async def test_create_search_campaign_without_an_answer_may_have_worked(google, problem):
    google.rejection = problem
    result = await server.create_search_campaign(**SEARCH)
    assert not result["success"] and result["may_have_been_created"]
    assert str(problem) in result["error"] and "list_campaigns" in result["error"] and "Calculators" in result["error"]
    assert "Nothing was created" not in result["error"]
    checked = await server.create_search_campaign(**SEARCH, validate_only=True)
    assert not checked["success"] and "may_have_been_created" not in checked
    assert "Nothing was created" in checked["error"] and "result of the check is unknown" in checked["error"]
    assert len(google.sent) == 2


@pytest.mark.asyncio
async def test_create_search_campaign_checks_what_google_returned(google, monkeypatch):
    real = _campaign_response

    def swapped(request):
        other = MutateGoogleAdsRequest(request)
        other.validate_only = not request.validate_only
        return real(other)

    monkeypatch.setitem(globals(), "_campaign_response", swapped)
    created = await server.create_search_campaign(**SEARCH, validate_only=True)
    assert not created["success"] and created["may_have_been_created"] and "validate_only" in created["error"]
    empty = await server.create_search_campaign(**SEARCH)
    assert not empty["success"] and empty["may_have_been_created"] and "0 new IDs for 7" in empty["error"]

    def changed(change):
        def answer(request):
            response = real(request)
            change(response.mutate_operation_responses)
            return response
        return answer

    def swap(results):
        results[0], results[1] = MutateOperationResponse(results[1]), MutateOperationResponse(results[0])

    def blank(results):
        results[-1].ad_group_ad_result.resource_name = ""

    def extra(results):
        results.insert(0, MutateOperationResponse())

    for change, ids in [(lambda results: results.pop(), 6), (blank, 6), (swap, 7), (extra, 7)]:
        monkeypatch.setitem(globals(), "_campaign_response", changed(change))
        wrong = await server.create_search_campaign(**SEARCH)
        assert not wrong["success"] and wrong["may_have_been_created"] and f"{ids} new IDs for 7" in wrong["error"]

    def ads_reversed(results):
        results[8], results[9] = MutateOperationResponse(results[9]), MutateOperationResponse(results[8])
        assert all("ad_group_ad_result" in results[i] for i in (8, 9)) and len(results) == 10

    two = SEARCH | {"ad_groups": [SEARCH_GROUP, SEARCH_GROUP | {"name": "Other"}]}
    monkeypatch.setitem(globals(), "_campaign_response", real)
    expected = await server.create_search_campaign(**two)
    monkeypatch.setitem(globals(), "_campaign_response", changed(ads_reversed))
    assert await server.create_search_campaign(**two) == expected
    assert [len(group["ad_ids"]) for group in expected["ad_groups"]] == [1, 1]

    # A check may answer with empty results; only an ID means something was made.
    monkeypatch.setitem(globals(), "_campaign_response", lambda request: MutateGoogleAdsResponse(
        mutate_operation_responses=[{"campaign_result": {}}] * 7))
    assert (await server.create_search_campaign(**SEARCH, validate_only=True))["success"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ads_in_first_group", [1, 2])
async def test_create_search_campaign_never_trusts_a_garbled_answer(google, monkeypatch, ads_in_first_group):
    """However one item of the answer is wrong, the caller is warned, not misled or left with a crash."""
    real = _campaign_response
    settings = SEARCH | {"ad_groups": [SEARCH_GROUP | {"ads": [SEARCH_AD] * ads_in_first_group}, SEARCH_GROUP | {"name": "Other"}]}
    expected = await server.create_search_campaign(**settings)
    assert expected["success"]
    whole = real(google.requests[0]).mutate_operation_responses
    kinds = [r._pb.WhichOneof("response") for r in whole]
    names = [getattr(r, kind).resource_name for r, kind in zip(whole, kinds)]

    def answer(items):
        return MutateGoogleAdsResponse(mutate_operation_responses=[
            {kind: {"resource_name": name}} if kind else {} for kind, name in items])

    items = list(zip(kinds, names))
    garbled = [items[:i] + items[i + 1:] for i in range(len(items))]
    garbled += [items[:i] + [extra] + items[i:] for i in range(len(items) + 1) for extra in [(None, ""), items[0], items[-1]]]
    garbled += [items[:i] + [(None, "")] + items[i + 1:] for i in range(len(items))]
    for i, (kind, name) in enumerate(items):
        start, end = name.rsplit("/", 1)
        ends = [""] if "criterion" in kind else ["", "x", "~", f"~{end}", f"{end}~", f"{end}~~9", f"{end}~9", "9 9", "999~265", f".{end[1:]}", "٣"]
        garbled += [items[:i] + [(kind, start and f"{start}/{e}" if e else "")] + items[i + 1:] for e in ends]
    garbled += [
        items[:i] + [other] + items[i + 1:] for i, item in enumerate(items) for other in items
        if other != item and (other[0] != item[0] or item[0] in ("ad_group_result", "ad_group_ad_result"))
    ]
    for wrong in garbled:
        monkeypatch.setitem(globals(), "_campaign_response", lambda request: answer(wrong))
        result = await server.create_search_campaign(**settings)
        assert not result["success"] and result["may_have_been_created"], wrong
    assert len(garbled) > 150
    booked = MutateGoogleAdsResponse(mutate_operation_responses=[*whole, {"book_campaigns_result": {}}])
    monkeypatch.setitem(globals(), "_campaign_response", lambda request: booked)
    assert (await server.create_search_campaign(**settings))["may_have_been_created"]


@pytest.mark.asyncio
@pytest.mark.parametrize("code, unclear", [
    ({"internal_error": "DEADLINE_EXCEEDED"}, True), ({"internal_error": "TRANSIENT_ERROR"}, True),
    ({"internal_error": "INTERNAL_ERROR"}, True), ({"campaign_error": "DUPLICATE_CAMPAIGN_NAME"}, False),
])
async def test_create_search_campaign_after_googles_own_failure(google, code, unclear):
    from google.ads.googleads.errors import GoogleAdsException
    from google.ads.googleads.v26.errors.types.errors import GoogleAdsFailure

    google.rejection = GoogleAdsException(
        None, None, GoogleAdsFailure(errors=[{"error_code": code, "message": "m"}]), "req-18")
    result = await server.create_search_campaign(**SEARCH)
    assert not result["success"] and result["request_id"] == "req-18" and result["errors"][0]["message"] == "m"
    assert ("may_have_been_created" in result, "error" in result) == (unclear, unclear)
    checked = await server.create_search_campaign(**SEARCH, validate_only=True)
    assert not checked["success"] and "may_have_been_created" not in checked


@pytest.mark.asyncio
async def test_create_search_campaign_reads_a_list_sent_as_text_as_that_list(google):
    """Some MCP clients send lists as JSON text."""
    lists = {"location_ids": ["2840", "2124"], "ad_groups": [SEARCH_GROUP], "negative_keywords": [KEYWORD | {"text": "x"}]}
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as client:
        for given in (lists, {name: json.dumps(value) for name, value in lists.items()}):
            answer = await client.call_tool("create_search_campaign", SEARCH | given)
            assert json.loads(answer.content[0].text)["success"]
    assert google.requests[0] == google.requests[1]


@pytest.mark.asyncio
async def test_create_search_campaign_allows_any_web_address_and_empty_paths(google):
    ad = SEARCH_AD | {"final_urls": ["HTTPS://Example.com", "http://example.com/a?b#c", "https://example.org/کتاب\u200cها"], "path1": "", "path2": ""}
    assert (await server.create_search_campaign(**(SEARCH | {"ad_groups": [SEARCH_GROUP | {"ads": [ad]}]})))["success"]
    sent_ad = google.requests[0].mutate_operations[-1].ad_group_ad_operation.create.ad
    assert list(sent_ad.final_urls) == ad["final_urls"]
    assert "path1" not in sent_ad.responsive_search_ad and "path2" not in sent_ad.responsive_search_ad


@pytest.mark.asyncio
async def test_create_search_campaign_through_mcp(google):
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as client:
        tool = next(tool for tool in (await client.list_tools()).tools if tool.name == "create_search_campaign")
        assert set(tool.inputSchema["required"]) == set(SEARCH)
        bad = await client.call_tool("create_search_campaign", SEARCH | {"ad_groups": [SEARCH_GROUP | {"keywrods": []}]})
        assert "keywrods" in bad.content[0].text and "Nothing was created" in bad.content[0].text
        assert google.sent == google.queries == []
        checked = await client.call_tool("create_search_campaign", SEARCH | {"validate_only": True})
        assert not checked.isError, checked
        result = json.loads(checked.content[0].text)
        assert result["success"] and result["validate_only"] and "Nothing was created" in result["message"]
        assert not {"campaign_id", "budget_id", "ad_groups"} & result.keys()
        [request] = google.requests
        assert request.validate_only and not request.partial_failure
        campaign = request.mutate_operations[1].campaign_operation.create
        assert "target_spend" in campaign and "cpc_bid_ceiling_micros" not in campaign.target_spend
        created = await client.call_tool("create_search_campaign", SEARCH)
        assert not created.isError and json.loads(created.content[0].text)["campaign_id"] == "91"
    assert len(google.sent) == 2
    assert request.mutate_operations == google.requests[1].mutate_operations
    assert not google.requests[1].validate_only


@pytest.mark.asyncio
@pytest.mark.parametrize("bad, problem", [
    ({"customer_id": "123-456"}, "customer_id"),
    ({"customer_id": ""}, "customer_id"),
    ({"location_ids": ["2840", "12a"]}, "location_ids"),
    ({"language_ids": ["١٢"]}, "language_ids"),
    ({"name": "  "}, "name"),
    ({"name": "two\nlines"}, "name"),
    ({"name": "line\n"}, "name"),
    ({"name": "a\0b"}, "name"),
    ({"daily_budget_micros": 2**63}, "daily_budget_micros"),
    ({"max_cpc_micros": 2**63}, "max_cpc_micros"),
    ({"max_cpc_micros": -1}, "max_cpc_micros"),
    ({"negative_keywords": [KEYWORD | {"text": " Tax  ESTIMATE"}]}, "also a negative keyword"),
    ({"daily_budget_micros": 0}, "daily_budget_micros"),
    ({"daily_budget_micros": -1}, "daily_budget_micros"),
    ({"daily_budget_micros": 1.5}, "daily_budget_micros"),
    ({"max_cpc_micros": 0}, "max_cpc_micros"),
    ({"bidding": "MANUAL_CPC"}, "bidding"),
    ({"bidding": "MAXIMIZE_CONVERSIONS", "max_cpc_micros": 100}, "max_cpc_micros"),
    ({"contains_eu_political_ads": None}, "contains_eu_political_ads"),
    ({"status": "REMOVED"}, "status"),
    ({"start_date": "2027-02-29"}, "start_date"),
    ({"end_date": "20270101"}, "end_date"),
    ({"start_date": "2027-01-02", "end_date": "2027-01-01"}, "end_date"),
    ({"ad_groups": []}, "ad_groups"),
    ({"negative_keywords": [KEYWORD, KEYWORD]}, "duplicate"),
    ({"negative_keywords": [KEYWORD | {"text": ""}]}, "text"),
    ({"negative_keywords": [KEYWORD | {"match_type": "UNKNOWN"}]}, "match_type"),
    ({"negative_keywords": [KEYWORD | {"match": "EXACT"}]}, "match"),
])
async def test_create_search_campaign_refuses_invalid_settings(google, bad, problem):
    result = await server.create_search_campaign(**(SEARCH | bad))
    assert not result["success"] and problem in result["error"] and "Nothing was created" in result["error"]
    assert google.sent == google.queries == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad, problem", [
    ({"name": " "}, "name"),
    ({"negatives": []}, "negatives"),
    ({"keywords": []}, "keywords"),
    ({"keywords": [{"text": "a"}]}, "match_type"),
    ({"keywords": [KEYWORD | {"text": " "}]}, "text"),
    ({"keywords": [KEYWORD, KEYWORD | {"text": " TAX  Estimate "}]}, "duplicate"),
    ({"keywords": [KEYWORD | {"match_type": "UNSPECIFIED"}]}, "match_type"),
    ({"keywords": [KEYWORD | {"bid": 100}]}, "bid"),
    ({"negative_keywords": [KEYWORD, KEYWORD]}, "duplicate"),
    ({"negative_keywords": [KEYWORD | {"text": " "}]}, "text"),
    ({"negative_keywords": [KEYWORD | {"match_type": "TYPO"}]}, "match_type"),
    ({"negative_keywords": [KEYWORD | {"negative": True}]}, "negative"),
    ({"keywords": [KEYWORD | {"text": "a" * 81}]}, "80 characters"),
    ({"keywords": [KEYWORD | {"text": "a " * 11}]}, "10 words"),
    ({"negative_keywords": [KEYWORD | {"text": "a" * 81}]}, "80 characters"),
    ({"negative_keywords": [KEYWORD | {"text": "Tax estimate"}]}, "also a negative keyword"),
    ({"ads": []}, "ads"),
    ({"ads": [{}]}, "headlines"),
    *[({"ads": [SEARCH_AD | change]}, next(iter(change))) for change in [
        *BAD_CONTENT, {"final_urls": ["url"] * 21}, {"final_urls": None}, {"final_url": "url"},
        {"headlines": ["h1", "h2", "h" * 31]}, {"descriptions": ["d1", "d" * 91]},
        {"path1": "a" * 16}, {"path2": "b" * 16}, {"path2": "b"},
        {"final_urls": ["example.com"]}, {"final_urls": ["https://"]}, {"final_urls": ["https://?q=1"]}, {"final_urls": ["https://:443/a"]}, {"final_urls": ["https://user@:443/a"]},
        {"final_urls": ["https://a.com/\0"]}, {"final_urls": ["https://a.com/\tb"]}, {"final_urls": ["https://a.com/\x7f"]}, {"final_urls": ["https://a.com/\u00a0b"]},
        {"final_urls": ["https://[a/b"]},
        {"final_urls": ["ftp://a.com"]},
        {"final_urls": ["https://example.com/a b"]},
    ]],
])
async def test_create_search_campaign_refuses_a_bad_second_group(google, bad, problem):
    other = SEARCH_GROUP | {"name": "Other"} | bad
    result = await server.create_search_campaign(**(SEARCH | {"ad_groups": [SEARCH_GROUP, other]}), validate_only=True)
    assert not result["success"] and problem in result["error"] and "Nothing was created" in result["error"]
    assert google.sent == google.queries == []


@pytest.mark.asyncio
@pytest.mark.parametrize("validate_only", [False, True])
async def test_create_search_campaign_returns_googles_error(google, validate_only):
    from google.ads.googleads.errors import GoogleAdsException
    from google.ads.googleads.v26.errors.types.errors import GoogleAdsFailure

    failure = GoogleAdsFailure(errors=[{
        "error_code": {"campaign_error": "DUPLICATE_CAMPAIGN_NAME"},
        "message": "A campaign with the given name already exists.",
    }])
    google.rejection = GoogleAdsException(None, None, failure, "req-17")
    result = await server.create_search_campaign(**SEARCH, validate_only=validate_only)
    assert not result["success"] and result["request_id"] == "req-17"
    assert result["errors"][0]["message"] == "A campaign with the given name already exists."
    assert len(google.sent) == 1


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


@pytest.mark.asyncio
async def test_fields_named_in_queries_help_and_row_reads_exist_in_v26(google):
    from google_ads_mcp_complete.tools_reporting import ADDITIVE, RATIOS, WEIGHTED

    unknown, resources, seen = [], set(), 0
    for file in sorted(Path(server.__file__).parent.glob("*.py")):
        for parts, query in _named_in(ast.parse(file.read_text())):
            resources.add(parts[0])
            seen += 1
            if _missing(parts, query):
                unknown.append((file.name, ".".join(parts)))
    names = {*ADDITIVE, *RATIOS, *WEIGHTED, *WEIGHTED.values(), *(part for pair in RATIOS.values() for part in pair)}
    unknown += [name for name in names if _missing(["metrics", name])]
    # Exercise the dynamically assembled fields too, including the parts needed for totals.
    report = server._get_tools()["reporting"]
    result = await report.get_campaign_performance(CUSTOMER, metrics=sorted(names))
    assert result["success"], result
    [query] = google.queries
    selected = _selected(query)
    assert {f"metrics.{name}" for name in names} <= set(selected)
    seen += len(names) + len(selected)
    assert seen > 500
    assert {"campaign", "campaign_budget", "ad_group", "ad_group_ad", "ad_group_criterion", "metrics", "customer"} <= resources
    assert unknown == []


@pytest.mark.asyncio
async def test_list_keywords_asks_only_for_what_google_offers(google):
    """Google refuses metrics and dates on ad_group_criterion, which the stand-in can't know."""
    google.rows = [GoogleAdsRow(
        ad_group_criterion={"criterion_id": 7, "negative": True, "status": "ENABLED",
                            "keyword": {"text": "jobs", "match_type": "PHRASE"}},
        ad_group={"id": int(GROUP), "name": "g"}, campaign={"id": int(CAMPAIGN), "name": "c"},
    )]
    result = await server.list_keywords(CUSTOMER, GROUP, CAMPAIGN)
    [query] = google.queries
    assert "metrics." not in query and "segments." not in query and "status != REMOVED" in query
    assert f"ad_group.id = {GROUP}" in query and f"campaign.id = {CAMPAIGN}" in query
    [word] = result["keywords"]
    assert (word["keyword_id"], word["text"], word["match_type"], word["negative"]) == ("7", "jobs", "PHRASE", True)
    assert "metrics" not in word and result["count"] == 1
