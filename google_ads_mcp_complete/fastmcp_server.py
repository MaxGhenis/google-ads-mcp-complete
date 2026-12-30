"""Google Ads v26 over FastMCP stdio."""

import os
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import StrictBool, StrictInt

from .auth import GoogleAdsAuthManager
from .error_handler import ErrorHandler
from .tools_ad_groups import AdGroupTools
from .tools_ads import AdTools
from .tools_campaigns import CampaignTools
from .tools_keywords import KeywordTools
from .tools_reporting import ReportingTools


class StrictFastMCP(FastMCP):
    """Refuses arguments FastMCP would drop, so a misspelled one can't change the wrong thing.

    FastMCP ignores names a tool doesn't have, and reads the text "null" as
    "not given" for an optional argument. Either way a call would run without
    something it asked for. A required text, such as a name, can still be "null".
    """

    async def call_tool(self, name, arguments):
        tool = self._tool_manager.get_tool(name)
        if tool:
            known = tool.parameters["properties"]
            unknown = sorted(set(arguments) - set(known))
            if unknown:
                raise ToolError(
                    f"{name} has no {', '.join(unknown)}; it takes {', '.join(known)}. Nothing was run"
                )
            read = tool.fn_metadata.pre_parse_json(arguments)
            null = sorted(k for k, v in arguments.items() if v is not None and read[k] is None)
            if null:
                raise ToolError(
                    f'{", ".join(null)} can\'t be the text "null"; leave it out instead. Nothing was run'
                )
        return await super().call_tool(name, arguments)


mcp = StrictFastMCP(
    "google-ads-complete",
    instructions="Use the target customer ID without dashes. One currency unit is 1,000,000 micros. "
    "Set validate_only to true to check a change without applying it. Verify uncertain outcomes before retrying.",
)

_auth_manager = None


def _get_tools():
    global _auth_manager
    if _auth_manager is None:
        path = os.getenv("GOOGLE_ADS_CONFIG_PATH")
        defaults = (Path.home() / ".config/google-ads-mcp/config.json", Path.home() / ".google-ads-mcp.json")
        config = Path(path) if path else next((p for p in defaults if p.exists()), None)
        _auth_manager = GoogleAdsAuthManager(config)
    classes = {
        "keywords": KeywordTools,
        "campaigns": CampaignTools,
        "ad_groups": AdGroupTools,
        "ads": AdTools,
        "reporting": ReportingTools,
    }
    return {name: cls(_auth_manager, ErrorHandler()) for name, cls in classes.items()}


@mcp.tool()
async def add_keywords(
    customer_id: str, ad_group_id: str, keywords: list[dict[str, Any]], validate_only: StrictBool = False
) -> dict[str, Any]:
    """Add enabled keywords with text, optional match_type (BROAD by default, PHRASE or EXACT) and optional cpc_bid_micros."""
    tools = _get_tools()
    return await tools["keywords"].add_keywords(customer_id, ad_group_id, keywords, validate_only)


@mcp.tool()
async def add_negative_keywords(
    customer_id: str,
    keywords: list[str],
    campaign_id: str | None = None,
    ad_group_id: str | None = None,
    match_type: str = "BROAD",
    validate_only: StrictBool = False,
) -> dict[str, Any]:
    """Block words in one campaign or one ad group. Use BROAD, PHRASE or EXACT."""
    tools = _get_tools()
    return await tools["keywords"].add_negative_keywords(
        customer_id, keywords, campaign_id, ad_group_id, match_type, validate_only
    )


@mcp.tool()
async def pause_keyword(
    customer_id: str, ad_group_id: str, keyword_id: str, validate_only: StrictBool = False
) -> dict[str, Any]:
    """Pause one keyword by its criterion ID in this ad group."""
    tools = _get_tools()
    return await tools["keywords"].keyword_status(
        customer_id, ad_group_id, keyword_id, "PAUSED", validate_only
    )


@mcp.tool()
async def enable_keyword(
    customer_id: str, ad_group_id: str, keyword_id: str, validate_only: StrictBool = False
) -> dict[str, Any]:
    """Enable one keyword by its criterion ID in this ad group."""
    tools = _get_tools()
    return await tools["keywords"].keyword_status(
        customer_id, ad_group_id, keyword_id, "ENABLED", validate_only
    )


@mcp.tool()
async def list_keywords(
    customer_id: str, ad_group_id: str | None = None, campaign_id: str | None = None
) -> dict[str, Any]:
    """List keywords and negative keywords. For results, use get_keyword_performance."""
    tools = _get_tools()
    return await tools["keywords"].list_keywords(customer_id, ad_group_id, campaign_id)


@mcp.tool()
async def get_keyword_performance(
    customer_id: str, ad_group_id: str | None = None, date_range: str = "LAST_30_DAYS"
) -> dict[str, Any]:
    """Get keyword performance and quality scores for a date range such as LAST_30_DAYS."""
    tools = _get_tools()
    return await tools["keywords"].get_keyword_performance(customer_id, ad_group_id, date_range)


@mcp.tool()
async def create_search_campaign(
    customer_id: str,
    name: str,
    daily_budget_micros: StrictInt,
    bidding: str,
    contains_eu_political_ads: StrictBool,
    ad_groups: list[dict[str, Any]],
    max_cpc_micros: StrictInt | None = None,
    negative_keywords: list[dict[str, Any]] | None = None,
    location_ids: list[str] | None = None,
    language_ids: list[str] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    status: str = "PAUSED",
    validate_only: StrictBool = False,
) -> dict[str, Any]:
    """Create a Google Search campaign and all its contents in one transaction.

    Give a positive daily budget in micros and choose MAXIMIZE_CLICKS (optional
    max_cpc_micros) or MAXIMIZE_CONVERSIONS. Declare whether the campaign
    contains EU political ads. The campaign starts PAUSED unless set to ENABLED.
    All ad groups, keywords and ads start ENABLED.

    Each ad group needs a name, keywords, ads and optionally negative_keywords.
    Each keyword, including campaign and group negatives, needs text and
    match_type (BROAD, PHRASE or EXACT). Each ad needs lists of headlines
    (3-15, up to 30 characters each), descriptions (2-4, up to 90 each)
    and final_urls. Optional path1 and path2 allow 15 characters each.

    Targeting defaults to the US (2840) and English (1000); an empty list is
    refused. Use YYYY-MM-DD for dates. Set validate_only to check with Google
    without creating anything. If the answer says may_have_been_created, look
    for the campaign before trying again.
    """
    tools = _get_tools()
    return await tools["campaigns"].create_search_campaign(
        customer_id=customer_id,
        name=name,
        daily_budget_micros=daily_budget_micros,
        bidding=bidding,
        contains_eu_political_ads=contains_eu_political_ads,
        ad_groups=ad_groups,
        max_cpc_micros=max_cpc_micros,
        negative_keywords=negative_keywords,
        location_ids=location_ids,
        language_ids=language_ids,
        start_date=start_date,
        end_date=end_date,
        status=status,
        validate_only=validate_only,
    )


@mcp.tool()
async def list_campaigns(customer_id: str) -> dict[str, Any]:
    """List all campaigns for an account."""
    tools = _get_tools()
    return await tools["campaigns"].list_campaigns(customer_id)


@mcp.tool()
async def get_campaign_performance(
    customer_id: str, campaign_id: str | None = None, date_range: str = "LAST_30_DAYS"
) -> dict[str, Any]:
    """Get campaign performance metrics."""
    tools = _get_tools()
    return await tools["reporting"].get_campaign_performance(customer_id, campaign_id, date_range)


@mcp.tool()
async def pause_campaign(
    customer_id: str, campaign_id: str, validate_only: StrictBool = False
) -> dict[str, Any]:
    """Pause a campaign."""
    tools = _get_tools()
    return await tools["campaigns"].campaign_status(customer_id, campaign_id, "PAUSED", validate_only)


@mcp.tool()
async def enable_campaign(
    customer_id: str, campaign_id: str, validate_only: StrictBool = False
) -> dict[str, Any]:
    """Enable/resume a paused campaign."""
    tools = _get_tools()
    return await tools["campaigns"].campaign_status(customer_id, campaign_id, "ENABLED", validate_only)


@mcp.tool()
async def update_campaign(
    customer_id: str,
    campaign_id: str,
    name: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    validate_only: StrictBool = False,
) -> dict[str, Any]:
    """Change the campaign name or dates (YYYY-MM-DD). Give at least one field."""
    tools = _get_tools()
    return await tools["campaigns"].update_campaign(
        customer_id, campaign_id, name, start_date, end_date, validate_only
    )


@mcp.tool()
async def set_campaign_budget(
    customer_id: str, campaign_id: str, daily_budget_micros: StrictInt, validate_only: StrictBool = False
) -> dict[str, Any]:
    """Replace a campaign's daily amount in micros. Shared budgets are refused."""
    tools = _get_tools()
    return await tools["campaigns"].set_campaign_budget(
        customer_id, campaign_id, daily_budget_micros, validate_only
    )


@mcp.tool()
async def list_ad_groups(customer_id: str, campaign_id: str | None = None) -> dict[str, Any]:
    """List ad groups, optionally filtered by campaign."""
    tools = _get_tools()
    return await tools["ad_groups"].list_ad_groups(customer_id, campaign_id)


@mcp.tool()
async def create_ad_group(
    customer_id: str,
    campaign_id: str,
    name: str,
    cpc_bid_micros: StrictInt = 1000000,
    validate_only: StrictBool = False,
) -> dict[str, Any]:
    """Create an enabled search ad group. Supply a positive CPC bid in micros."""
    tools = _get_tools()
    return await tools["ad_groups"].create_ad_group(
        customer_id, campaign_id, name, cpc_bid_micros, validate_only
    )


@mcp.tool()
async def pause_ad_group(
    customer_id: str, ad_group_id: str, validate_only: StrictBool = False
) -> dict[str, Any]:
    """Pause an ad group."""
    tools = _get_tools()
    return await tools["ad_groups"].group_status(customer_id, ad_group_id, "PAUSED", validate_only)


@mcp.tool()
async def enable_ad_group(
    customer_id: str, ad_group_id: str, validate_only: StrictBool = False
) -> dict[str, Any]:
    """Enable an ad group."""
    tools = _get_tools()
    return await tools["ad_groups"].group_status(customer_id, ad_group_id, "ENABLED", validate_only)


@mcp.tool()
async def list_ads(
    customer_id: str,
    ad_group_id: str | None = None,
    campaign_id: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """List ads, optionally filtered by ad group, campaign or status (ENABLED, PAUSED or REMOVED)."""
    tools = _get_tools()
    return await tools["ads"].list_ads(customer_id, ad_group_id, campaign_id, status)


@mcp.tool()
async def create_responsive_search_ad(
    customer_id: str,
    ad_group_id: str,
    headlines: list[str],
    descriptions: list[str],
    final_urls: list[str],
    path1: str | None = None,
    path2: str | None = None,
    status: str = "PAUSED",
    validate_only: StrictBool = False,
) -> dict[str, Any]:
    """Create a responsive search ad. It starts paused unless you ask for ENABLED.

    Args:
        customer_id: Google Ads customer ID
        ad_group_id: Target ad group ID
        headlines: 3-15 headlines (30 chars max each)
        descriptions: 2-4 descriptions (90 chars max each)
        final_urls: Landing page URLs
        path1: Display path 1 (optional)
        path2: Display path 2 (optional)
        status: PAUSED (default) or ENABLED
    """
    tools = _get_tools()
    return await tools["ads"].create_responsive_search_ad(
        customer_id, ad_group_id, headlines, descriptions, final_urls, path1, path2, status, validate_only
    )


@mcp.tool()
async def update_ad(
    customer_id: str,
    ad_group_id: str,
    ad_id: str,
    headlines: list[str] | None = None,
    descriptions: list[str] | None = None,
    final_urls: list[str] | None = None,
    path1: str | None = None,
    path2: str | None = None,
    status: str | None = None,
    validate_only: StrictBool = False,
) -> dict[str, Any]:
    """Update an existing ad's content, final URLs, or status.

    Only the provided fields change. Content and URL changes trigger ad
    re-review by Google.

    Args:
        customer_id: Google Ads customer ID
        ad_group_id: Parent ad group ID
        ad_id: Ad ID to update
        headlines: The full new list of 3-15 headlines. Kept text keeps its pin
        descriptions: The full new list of 2-4 descriptions. Kept text keeps its pin
        final_urls: Replacement landing page URLs
        path1: Display path 1
        path2: Display path 2
        status: ENABLED or PAUSED
    """
    tools = _get_tools()
    return await tools["ads"].update_ad(
        customer_id,
        ad_group_id,
        ad_id,
        headlines,
        descriptions,
        final_urls,
        path1,
        path2,
        status,
        validate_only,
    )


@mcp.tool()
async def pause_asset_link(
    customer_id: str,
    level: str,
    asset_id: str,
    field_type: str,
    parent_id: str | None = None,
    validate_only: StrictBool = False,
) -> dict[str, Any]:
    """Stop one sitelink, callout or other asset from showing at one level.

    Args:
        customer_id: Google Ads customer ID
        level: "campaign", "ad_group" or "customer" (the whole account)
        asset_id: Asset ID
        field_type: SITELINK, CALLOUT, STRUCTURED_SNIPPET, ...
        parent_id: Campaign or ad group ID; leave out for "customer"
    """
    tools = _get_tools()
    return await tools["ads"].pause_asset_link(
        customer_id, level, asset_id, field_type, parent_id, validate_only
    )


@mcp.tool()
async def execute_gaql(customer_id: str, query: str) -> dict[str, Any]:
    """Run a Google Ads Query Language SELECT query and return the selected fields."""
    tools = _get_tools()
    return await tools["reporting"].run_gaql_query(customer_id, query)


@mcp.tool()
async def get_account_overview(customer_id: str, date_range: str = "LAST_30_DAYS") -> dict[str, Any]:
    """Get high-level account performance overview."""
    tools = _get_tools()
    return await tools["reporting"].run_gaql_query(
        customer_id,
        "SELECT customer.id, customer.descriptive_name, metrics.impressions, "
        "metrics.clicks, metrics.cost_micros, metrics.ctr, metrics.conversions "
        f"FROM customer WHERE segments.date DURING {date_range}",
    )


def main():
    """Run the FastMCP server."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
