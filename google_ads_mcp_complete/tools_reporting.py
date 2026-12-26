"""Reporting and analytics tools for Google Ads API v20."""

import re
from typing import Any, Dict, List, Optional
from datetime import datetime, date, timedelta
import structlog

from google.ads.googleads.client import GoogleAdsClient
from google.ads.googleads.errors import GoogleAdsException
from google.protobuf.json_format import MessageToDict

from .utils import micros_to_currency, format_date_range

logger = structlog.get_logger(__name__)

# How to total a rate or average across campaigns: total the first part, then
# divide by the total of the second.
RATIOS = {
    "ctr": ("clicks", "impressions"),
    "average_cpc": ("cost_micros", "clicks"),
    "cost_per_conversion": ("cost_micros", "conversions"),
}
# Google gives no numerator for this one, so weight it by its denominator.
WEIGHTED = {"conversions_from_interactions_rate": "interactions"}

# Counts and amounts that add up across campaigns.
COUNTS = re.compile(
    r"(?!.*(average|unique|lift|incremental|_per_|relative))"
    r"(\w+_)?("
    r"(clicks|impressions|interactions|engagements|queries|views|conversions|installs|calls|chats"
    r"|forwards|saves|orders|units_sold|likes|shares|comments|conversions_value)(_by_conversion_date)?"
    r"|conversions_from_(click_to_call|directions|menu|order|other_engagement|store_visit|store_website"
    r"|location_asset_\w+)"
    r"|(cost|revenue|gross_profit|cost_of_goods_sold|conversions_value)_micros"
    r")"
)


def _format_metric(name: str, value: float) -> Any:
    if name.endswith("_micros") or name in ("average_cpc", "cost_per_conversion"):
        return micros_to_currency(value)
    if name in ("ctr", "conversions_from_interactions_rate"):
        return f"{value:.2%}"
    return value


class ReportingTools:
    """Reporting and analytics tools."""
    
    def __init__(self, auth_manager, error_handler):
        self.auth_manager = auth_manager
        self.error_handler = error_handler
        
    async def get_campaign_performance(
        self,
        customer_id: str,
        campaign_id: Optional[str] = None,
        date_range: str = "LAST_30_DAYS",
        metrics: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Get campaign performance metrics."""
        try:
            client = self.auth_manager.get_client(customer_id)
            googleads_service = client.get_service("GoogleAdsService")
            
            # Default metrics if not specified
            if not metrics:
                metrics = [
                    "clicks", "impressions", "cost_micros", "conversions",
                    "ctr", "average_cpc", "conversions_from_interactions_rate", "cost_per_conversion"
                ]
                
            # Build metrics selection, with the parts the totals need
            parts = [part for m in metrics for part in RATIOS.get(m, ())]
            parts += [WEIGHTED[m] for m in metrics if m in WEIGHTED]
            selected = list(dict.fromkeys([*metrics, *parts, "cost_micros"]))
            metrics_fields = ", ".join([f"metrics.{m}" for m in selected])
            
            query = f"""
                SELECT
                    campaign.id,
                    campaign.name,
                    campaign.status,
                    {metrics_fields}
                FROM campaign
                WHERE segments.date DURING {date_range}
            """
            
            if campaign_id:
                query += f" AND campaign.id = {campaign_id}"
                
            query += " ORDER BY metrics.cost_micros DESC"
            
            response = googleads_service.search(
                customer_id=customer_id,
                query=query,
            )
            
            campaigns = []
            sums = {m: 0 for m in selected if m in WEIGHTED or COUNTS.fullmatch(m)}
            
            for row in response:
                campaign_data = {
                    "id": str(row.campaign.id),
                    "name": row.campaign.name,
                    "status": row.campaign.status.name,
                    "metrics": {}
                }
                
                # Process each metric
                for metric in metrics:
                    campaign_data["metrics"][metric.replace("_micros", "")] = _format_metric(
                        metric, getattr(row.metrics, metric)
                    )
                for metric in sums:
                    weight = getattr(row.metrics, WEIGHTED[metric]) if metric in WEIGHTED else 1
                    sums[metric] += getattr(row.metrics, metric) * weight
                        
                campaigns.append(campaign_data)
                
            # Format totals
            formatted_totals = {}
            not_totaled = []
            for metric in metrics:
                if metric in RATIOS or metric in WEIGHTED:
                    top, bottom = RATIOS.get(metric) or (metric, WEIGHTED[metric])
                    value = sums[top] / sums[bottom] if sums[bottom] else 0
                elif metric in sums:
                    value = sums[metric]
                else:
                    not_totaled.append(metric)
                    continue
                formatted_totals[metric.replace("_micros", "")] = _format_metric(metric, value)
                    
            return {
                "success": True,
                "date_range": date_range,
                "campaigns": campaigns,
                "total_metrics": formatted_totals,
                "not_totaled": not_totaled,
                "count": len(campaigns),
            }
            
        except GoogleAdsException as e:
            logger.error(f"Failed to get campaign performance: {e}")
            return self.error_handler.format_error_response(e)
        except Exception as e:
            logger.error(f"Unexpected error getting campaign performance: {e}")
            raise
            
    async def get_ad_group_performance(
        self,
        customer_id: str,
        ad_group_id: Optional[str] = None,
        date_range: str = "LAST_30_DAYS",
    ) -> Dict[str, Any]:
        """Get ad group performance metrics."""
        try:
            client = self.auth_manager.get_client(customer_id)
            googleads_service = client.get_service("GoogleAdsService")
            
            query = f"""
                SELECT
                    ad_group.id,
                    ad_group.name,
                    ad_group.status,
                    campaign.id,
                    campaign.name,
                    metrics.clicks,
                    metrics.impressions,
                    metrics.cost_micros,
                    metrics.conversions,
                    metrics.ctr,
                    metrics.average_cpc,
                    metrics.conversions,
                    metrics.cost_per_conversion
                FROM ad_group
                WHERE segments.date DURING {date_range}
            """
            
            if ad_group_id:
                query += f" AND ad_group.id = {ad_group_id}"
                
            query += " ORDER BY metrics.cost_micros DESC"
            
            response = googleads_service.search(
                customer_id=customer_id,
                query=query,
            )
            
            ad_groups = []
            for row in response:
                ad_groups.append({
                    "id": str(row.ad_group.id),
                    "name": row.ad_group.name,
                    "status": row.ad_group.status.name,
                    "campaign": {
                        "id": str(row.campaign.id),
                        "name": row.campaign.name,
                    },
                    "metrics": {
                        "clicks": row.metrics.clicks,
                        "impressions": row.metrics.impressions,
                        "cost": micros_to_currency(row.metrics.cost_micros),
                        "conversions": row.metrics.conversions,
                        "ctr": f"{row.metrics.ctr:.2%}",
                        "average_cpc": micros_to_currency(row.metrics.average_cpc),
                        "conversion_rate": f"{(row.metrics.conversions / row.metrics.clicks * 100):.2f}%" if row.metrics.clicks > 0 else "0.00%",
                        "cost_per_conversion": micros_to_currency(row.metrics.cost_per_conversion),
                    },
                })
                
            return {
                "success": True,
                "date_range": date_range,
                "ad_groups": ad_groups,
                "count": len(ad_groups),
            }
            
        except GoogleAdsException as e:
            logger.error(f"Failed to get ad group performance: {e}")
            return self.error_handler.format_error_response(e)
        except Exception as e:
            logger.error(f"Unexpected error getting ad group performance: {e}")
            raise
            
    async def get_keyword_performance(
        self,
        customer_id: str,
        ad_group_id: Optional[str] = None,
        date_range: str = "LAST_30_DAYS",
    ) -> Dict[str, Any]:
        """Get keyword performance metrics."""
        try:
            client = self.auth_manager.get_client(customer_id)
            googleads_service = client.get_service("GoogleAdsService")
            
            query = f"""
                SELECT
                    ad_group_criterion.keyword.text,
                    ad_group_criterion.keyword.match_type,
                    ad_group_criterion.status,
                    ad_group.id,
                    ad_group.name,
                    campaign.id,
                    campaign.name,
                    metrics.clicks,
                    metrics.impressions,
                    metrics.cost_micros,
                    metrics.conversions,
                    metrics.ctr,
                    metrics.average_cpc,
                    metrics.conversions
                FROM keyword_view
                WHERE segments.date DURING {date_range}
                    AND ad_group_criterion.type = 'KEYWORD'
            """
            
            if ad_group_id:
                query += f" AND ad_group.id = {ad_group_id}"
                
            query += " ORDER BY metrics.impressions DESC"
            
            response = googleads_service.search(
                customer_id=customer_id,
                query=query,
            )
            
            keywords = []
            for row in response:
                keywords.append({
                    "text": row.ad_group_criterion.keyword.text,
                    "match_type": row.ad_group_criterion.keyword.match_type.name,
                    "status": row.ad_group_criterion.status.name,
                    "ad_group": {
                        "id": str(row.ad_group.id),
                        "name": row.ad_group.name,
                    },
                    "campaign": {
                        "id": str(row.campaign.id),
                        "name": row.campaign.name,
                    },
                    "metrics": {
                        "clicks": row.metrics.clicks,
                        "impressions": row.metrics.impressions,
                        "cost": micros_to_currency(row.metrics.cost_micros),
                        "conversions": row.metrics.conversions,
                        "ctr": f"{row.metrics.ctr:.2%}",
                        "average_cpc": micros_to_currency(row.metrics.average_cpc),
                        "conversion_rate": f"{(row.metrics.conversions / row.metrics.clicks * 100):.2f}%" if row.metrics.clicks > 0 else "0.00%",
                    },
                })
                
            return {
                "success": True,
                "date_range": date_range,
                "keywords": keywords,
                "count": len(keywords),
            }
            
        except GoogleAdsException as e:
            logger.error(f"Failed to get keyword performance: {e}")
            return self.error_handler.format_error_response(e)
        except Exception as e:
            logger.error(f"Unexpected error getting keyword performance: {e}")
            raise
            
    async def run_gaql_query(self, customer_id: str, query: str) -> Dict[str, Any]:
        """Run custom GAQL queries."""
        try:
            client = self.auth_manager.get_client(customer_id)
            googleads_service = client.get_service("GoogleAdsService")

            # Clean up the query
            query = query.strip()
            if query.endswith(";"):
                query = query[:-1]

            # Use search_stream for large result sets
            stream = googleads_service.search_stream(
                customer_id=customer_id,
                query=query,
            )

            rows = []
            field_paths = []

            for batch in stream:
                if not field_paths:
                    field_paths = list(batch.field_mask.paths)
                for row in batch.results:
                    # MessageToDict only emits set fields, so each row contains
                    # exactly what the query selected.
                    rows.append(
                        MessageToDict(row._pb, preserving_proto_field_name=True)
                    )

            return {
                "success": True,
                "query": query,
                "rows": rows,
                "row_count": len(rows),
                "fields": field_paths,
            }

        except GoogleAdsException as e:
            logger.error(f"Failed to run GAQL query: {e}")
            return self.error_handler.format_error_response(e)
        except Exception as e:
            logger.error(f"Unexpected error running GAQL query: {e}")
            raise

    async def get_search_terms_report(
        self,
        customer_id: str,
        campaign_id: Optional[str] = None,
        ad_group_id: Optional[str] = None,
        date_range: str = "LAST_7_DAYS",
    ) -> Dict[str, Any]:
        """Get search terms report."""
        try:
            client = self.auth_manager.get_client(customer_id)
            googleads_service = client.get_service("GoogleAdsService")
            
            query = f"""
                SELECT
                    search_term_view.search_term,
                    search_term_view.status,
                    campaign.id,
                    campaign.name,
                    ad_group.id,
                    ad_group.name,
                    metrics.clicks,
                    metrics.impressions,
                    metrics.cost_micros,
                    metrics.conversions,
                    metrics.ctr,
                    metrics.average_cpc
                FROM search_term_view
                WHERE segments.date DURING {date_range}
            """
            
            conditions = []
            if campaign_id:
                conditions.append(f"campaign.id = {campaign_id}")
            if ad_group_id:
                conditions.append(f"ad_group.id = {ad_group_id}")
                
            if conditions:
                query += " AND " + " AND ".join(conditions)
                
            query += " ORDER BY metrics.impressions DESC LIMIT 100"
            
            response = googleads_service.search(
                customer_id=customer_id,
                query=query,
            )
            
            search_terms = []
            for row in response:
                search_terms.append({
                    "search_term": row.search_term_view.search_term,
                    "status": row.search_term_view.status.name,
                    "campaign": {
                        "id": str(row.campaign.id),
                        "name": row.campaign.name,
                    },
                    "ad_group": {
                        "id": str(row.ad_group.id),
                        "name": row.ad_group.name,
                    },
                    "metrics": {
                        "clicks": row.metrics.clicks,
                        "impressions": row.metrics.impressions,
                        "cost": micros_to_currency(row.metrics.cost_micros),
                        "conversions": row.metrics.conversions,
                        "ctr": f"{row.metrics.ctr:.2%}",
                        "average_cpc": micros_to_currency(row.metrics.average_cpc),
                    },
                })
                
            return {
                "success": True,
                "date_range": date_range,
                "search_terms": search_terms,
                "count": len(search_terms),
            }
            
        except GoogleAdsException as e:
            logger.error(f"Failed to get search terms report: {e}")
            return self.error_handler.format_error_response(e)
        except Exception as e:
            logger.error(f"Unexpected error getting search terms report: {e}")
            raise