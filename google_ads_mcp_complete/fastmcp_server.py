"""FastMCP-based server for Google Ads API - wraps existing tools."""

import os
import sys
from typing import Any, Dict, List, Optional
from pathlib import Path

import structlog
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import StrictBool, StrictInt

# stdout carries the MCP JSON-RPC protocol; structlog must write to stderr or
# log lines (auth, tool activity) corrupt protocol messages.
structlog.configure(logger_factory=structlog.PrintLoggerFactory(sys.stderr))

from .auth import GoogleAdsAuthManager
from .error_handler import ErrorHandler
from .tools_keywords import KeywordTools
from .tools_campaigns import CampaignTools
from .tools_ad_groups import AdGroupTools
from .tools_ads import AdTools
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
                raise ToolError(f"{name} has no {', '.join(unknown)}; it takes {', '.join(known)}. Nothing was run")
            read = tool.fn_metadata.pre_parse_json(arguments)
            null = sorted(k for k, v in arguments.items() if v is not None and read[k] is None)
            if null:
                raise ToolError(f'{", ".join(null)} can\'t be the text "null"; leave it out instead. Nothing was run')
        return await super().call_tool(name, arguments)


# Initialize FastMCP server
mcp = StrictFastMCP(
    "google-ads-complete",
    instructions="""Google Ads MCP Server with COMPLETE read AND write capabilities.

This server provides comprehensive tools to manage Google Ads accounts:
- Campaign management (create, pause, enable, delete)
- Ad group management
- Keyword management (add, remove, update bids)
- Ad creation (responsive search ads)
- Reporting and analytics
- Geographic targeting

IMPORTANT:
- customer_id: Use 9682183278 for PolicyEngine
- login_customer_id: Use 8928125449 (MCC account)
- Budget amounts are in MICROS (1,000,000 = $1.00)
""",
)

# Global instances
_auth_manager = None
_error_handler = None
_keyword_tools = None
_campaign_tools = None
_ad_group_tools = None
_ad_tools = None
_reporting_tools = None


def _get_tools():
    """Initialize tools lazily."""
    global _auth_manager, _error_handler, _keyword_tools, _campaign_tools
    global _ad_group_tools, _ad_tools, _reporting_tools

    if _auth_manager is None:
        config_path = os.environ.get("GOOGLE_ADS_CONFIG_PATH")
        if config_path:
            config_path = Path(config_path)
        else:
            # Check standard locations
            for path in [
                Path.home() / ".config" / "google-ads-mcp" / "config.json",
                Path.home() / ".google-ads-mcp.json",
            ]:
                if path.exists():
                    config_path = path
                    break

        _auth_manager = GoogleAdsAuthManager(config_path)
        _error_handler = ErrorHandler()
        _keyword_tools = KeywordTools(_auth_manager, _error_handler)
        _campaign_tools = CampaignTools(_auth_manager, _error_handler)
        _ad_group_tools = AdGroupTools(_auth_manager, _error_handler)
        _ad_tools = AdTools(_auth_manager, _error_handler)
        _reporting_tools = ReportingTools(_auth_manager, _error_handler)

    return {
        "keywords": _keyword_tools,
        "campaigns": _campaign_tools,
        "ad_groups": _ad_group_tools,
        "ads": _ad_tools,
        "reporting": _reporting_tools,
    }


# =============================================================================
# KEYWORD TOOLS
# =============================================================================

@mcp.tool()
async def add_keywords(
    customer_id: str,
    ad_group_id: str,
    keywords: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Add keywords to an ad group.

    Args:
        customer_id: Google Ads customer ID (e.g., "9682183278")
        ad_group_id: Target ad group ID
        keywords: List of keyword dicts with "text" and optional "match_type" (BROAD/PHRASE/EXACT)

    Example:
        add_keywords(
            customer_id="9682183278",
            ad_group_id="197796293248",
            keywords=[
                {"text": "uk tax calculator", "match_type": "BROAD"},
                {"text": "benefits calculator uk", "match_type": "BROAD"}
            ]
        )
    """
    tools = _get_tools()
    return await tools["keywords"].add_keywords(customer_id, ad_group_id, keywords)


@mcp.tool()
async def add_negative_keywords(
    customer_id: str,
    keywords: List[str],
    campaign_id: Optional[str] = None,
    ad_group_id: Optional[str] = None,
    match_type: str = "BROAD",
) -> Dict[str, Any]:
    """Add negative keywords at campaign or ad group level.

    Args:
        customer_id: Google Ads customer ID
        keywords: List of keyword strings to add as negatives
        campaign_id: Campaign ID (for campaign-level negatives)
        ad_group_id: Ad group ID (for ad group-level negatives)
        match_type: BROAD (blocks the words in any order), PHRASE or EXACT

    Note: Provide either campaign_id OR ad_group_id, not both.
    """
    tools = _get_tools()
    return await tools["keywords"].add_negative_keywords(
        customer_id, keywords, campaign_id, ad_group_id, match_type
    )


@mcp.tool()
async def pause_keyword(
    customer_id: str,
    ad_group_id: str,
    keyword_id: str,
) -> Dict[str, Any]:
    """Pause one keyword in an ad group.

    Args:
        customer_id: Google Ads customer ID
        ad_group_id: Ad group that holds the keyword
        keyword_id: Criterion ID of the keyword (ad_group_criterion.criterion_id)
    """
    tools = _get_tools()
    return await tools["keywords"].pause_keyword(customer_id, ad_group_id, keyword_id)


@mcp.tool()
async def list_keywords(
    customer_id: str,
    ad_group_id: Optional[str] = None,
    campaign_id: Optional[str] = None,
) -> Dict[str, Any]:
    """List keywords with performance data.

    Args:
        customer_id: Google Ads customer ID
        ad_group_id: Filter by ad group (optional)
        campaign_id: Filter by campaign (optional)
    """
    tools = _get_tools()
    return await tools["keywords"].list_keywords(customer_id, ad_group_id, campaign_id)


@mcp.tool()
async def get_keyword_performance(
    customer_id: str,
    ad_group_id: Optional[str] = None,
    date_range: str = "LAST_30_DAYS",
) -> Dict[str, Any]:
    """Get keyword performance with quality scores.

    Args:
        customer_id: Google Ads customer ID
        ad_group_id: Filter by ad group (optional)
        date_range: LAST_7_DAYS, LAST_30_DAYS, LAST_90_DAYS, etc.
    """
    tools = _get_tools()
    return await tools["keywords"].get_keyword_performance(
        customer_id, ad_group_id, date_range
    )


# =============================================================================
# CAMPAIGN TOOLS
# =============================================================================

@mcp.tool()
async def create_search_campaign(
    customer_id: str,
    name: str,
    daily_budget_micros: StrictInt,
    bidding: str,
    contains_eu_political_ads: StrictBool,
    ad_groups: List[Dict[str, Any]],
    max_cpc_micros: Optional[StrictInt] = None,
    negative_keywords: Optional[List[Dict[str, Any]]] = None,
    location_ids: Optional[List[str]] = None,
    language_ids: Optional[List[str]] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    status: str = "PAUSED",
    validate_only: StrictBool = False,
) -> Dict[str, Any]:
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
        customer_id=customer_id, name=name, daily_budget_micros=daily_budget_micros,
        bidding=bidding, contains_eu_political_ads=contains_eu_political_ads, ad_groups=ad_groups,
        max_cpc_micros=max_cpc_micros, negative_keywords=negative_keywords,
        location_ids=location_ids, language_ids=language_ids, start_date=start_date,
        end_date=end_date, status=status, validate_only=validate_only,
    )


@mcp.tool()
async def list_campaigns(customer_id: str) -> Dict[str, Any]:
    """List all campaigns for an account."""
    tools = _get_tools()
    return await tools["campaigns"].list_campaigns(customer_id)


@mcp.tool()
async def get_campaign_performance(
    customer_id: str,
    campaign_id: Optional[str] = None,
    date_range: str = "LAST_30_DAYS",
) -> Dict[str, Any]:
    """Get campaign performance metrics."""
    tools = _get_tools()
    return await tools["reporting"].get_campaign_performance(
        customer_id, campaign_id, date_range
    )


@mcp.tool()
async def pause_campaign(customer_id: str, campaign_id: str) -> Dict[str, Any]:
    """Pause a campaign."""
    tools = _get_tools()
    return await tools["campaigns"].pause_campaign(customer_id, campaign_id)


@mcp.tool()
async def enable_campaign(customer_id: str, campaign_id: str) -> Dict[str, Any]:
    """Enable/resume a paused campaign."""
    tools = _get_tools()
    return await tools["campaigns"].resume_campaign(customer_id, campaign_id)


# =============================================================================
# AD GROUP TOOLS
# =============================================================================

@mcp.tool()
async def list_ad_groups(
    customer_id: str,
    campaign_id: Optional[str] = None,
) -> Dict[str, Any]:
    """List ad groups, optionally filtered by campaign."""
    tools = _get_tools()
    return await tools["ad_groups"].list_ad_groups(customer_id, campaign_id)


@mcp.tool()
async def create_ad_group(
    customer_id: str,
    campaign_id: str,
    name: str,
    cpc_bid_micros: int = 1000000,
) -> Dict[str, Any]:
    """Create a new ad group.

    Args:
        customer_id: Google Ads customer ID
        campaign_id: Parent campaign ID
        name: Ad group name
        cpc_bid_micros: Default CPC bid in micros (1000000 = $1.00)
    """
    tools = _get_tools()
    return await tools["ad_groups"].create_ad_group(
        customer_id, campaign_id, name, cpc_bid_micros
    )


@mcp.tool()
async def pause_ad_group(customer_id: str, ad_group_id: str) -> Dict[str, Any]:
    """Pause an ad group."""
    tools = _get_tools()
    return await tools["ad_groups"].update_ad_group(
        customer_id, ad_group_id, status="PAUSED"
    )


@mcp.tool()
async def enable_ad_group(customer_id: str, ad_group_id: str) -> Dict[str, Any]:
    """Enable an ad group."""
    tools = _get_tools()
    return await tools["ad_groups"].update_ad_group(
        customer_id, ad_group_id, status="ENABLED"
    )


# =============================================================================
# AD TOOLS
# =============================================================================

@mcp.tool()
async def list_ads(
    customer_id: str,
    ad_group_id: Optional[str] = None,
    campaign_id: Optional[str] = None,
    status: Optional[str] = None,
) -> Dict[str, Any]:
    """List ads with headlines, descriptions, final URLs, and statuses.

    Args:
        customer_id: Google Ads customer ID
        ad_group_id: Filter by ad group (optional)
        campaign_id: Filter by campaign (optional)
        status: Filter by ad status: ENABLED, PAUSED, or REMOVED (optional)
    """
    tools = _get_tools()
    return await tools["ads"].list_ads(customer_id, ad_group_id, campaign_id, status)


@mcp.tool()
async def create_responsive_search_ad(
    customer_id: str,
    ad_group_id: str,
    headlines: List[str],
    descriptions: List[str],
    final_urls: List[str],
    path1: Optional[str] = None,
    path2: Optional[str] = None,
    status: str = "PAUSED",
) -> Dict[str, Any]:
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
        customer_id, ad_group_id, headlines, descriptions, final_urls, path1, path2, status
    )


@mcp.tool()
async def update_ad(
    customer_id: str,
    ad_group_id: str,
    ad_id: str,
    headlines: Optional[List[str]] = None,
    descriptions: Optional[List[str]] = None,
    final_urls: Optional[List[str]] = None,
    path1: Optional[str] = None,
    path2: Optional[str] = None,
    status: Optional[str] = None,
) -> Dict[str, Any]:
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
    )


@mcp.tool()
async def pause_asset_link(
    customer_id: str,
    level: str,
    asset_id: str,
    field_type: str,
    parent_id: Optional[str] = None,
) -> Dict[str, Any]:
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
        customer_id, level, asset_id, field_type, parent_id
    )


# =============================================================================
# REPORTING TOOLS
# =============================================================================

@mcp.tool()
async def execute_gaql(
    customer_id: str,
    query: str,
) -> Dict[str, Any]:
    """Execute a Google Ads Query Language (GAQL) query.

    Use for any custom reporting or data retrieval.

    Example queries:
    - Campaigns: SELECT campaign.id, campaign.name, campaign.status FROM campaign
    - Keywords: SELECT ad_group_criterion.keyword.text, metrics.clicks FROM keyword_view
    - Geography: SELECT geographic_view.country_criterion_id, metrics.cost_micros FROM geographic_view
    """
    tools = _get_tools()
    return await tools["reporting"].run_gaql_query(customer_id, query)


@mcp.tool()
async def get_account_overview(
    customer_id: str,
    date_range: str = "LAST_30_DAYS",
) -> Dict[str, Any]:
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
