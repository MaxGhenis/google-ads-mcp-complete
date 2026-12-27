"""Reporting and analytics tools for Google Ads API."""

from typing import Any, Dict, List, Optional

from google.ads.googleads.errors import GoogleAdsException
from google.protobuf.json_format import MessageToDict

from .utils import micros_to_currency


# How to total a rate or average across campaigns: total the first part, then
# divide by the total of the second.
RATIOS = {
    "ctr": ("clicks", "impressions"),
    "average_cpc": ("cost_micros", "clicks"),
    "cost_per_conversion": ("cost_micros", "conversions"),
}
# Google gives no numerator for this one, so weight it by its denominator.
WEIGHTED = {"conversions_from_interactions_rate": "interactions"}

# Counts and amounts that add up across campaigns: every v26 metric except
# rates, averages, scores, estimates and people or ads counted more than once.
# The rest are named in "not_totaled".
ADDITIVE = frozenset("""
    active_view_audibility_measurable_impressions active_view_audible_impressions
    active_view_audible_thirty_seconds_impressions active_view_audible_two_seconds_impressions
    active_view_impressions active_view_measurable_cost_micros
    active_view_measurable_impressions all_conversions all_conversions_by_conversion_date
    all_conversions_from_click_to_call all_conversions_from_directions
    all_conversions_from_location_asset_click_to_call
    all_conversions_from_location_asset_directions all_conversions_from_location_asset_menu
    all_conversions_from_location_asset_order
    all_conversions_from_location_asset_other_engagement
    all_conversions_from_location_asset_store_visits all_conversions_from_location_asset_website
    all_conversions_from_menu all_conversions_from_order all_conversions_from_other_engagement
    all_conversions_from_store_visit all_conversions_from_store_website all_conversions_value
    all_conversions_value_by_conversion_date all_cost_of_goods_sold_micros
    all_cross_sell_cost_of_goods_sold_micros all_cross_sell_gross_profit_micros
    all_cross_sell_revenue_micros all_cross_sell_units_sold all_gross_profit_micros
    all_lead_cost_of_goods_sold_micros all_lead_gross_profit_micros all_lead_revenue_micros
    all_lead_units_sold all_new_customer_lifetime_value all_orders all_revenue_micros
    all_units_sold all_value_adjustment biddable_app_install_conversions
    biddable_app_post_install_conversions biddable_cohort_app_post_install_conversions
    biddable_indirect_install_first_in_app_conversion_micros clicks combined_clicks
    combined_queries control_clicks control_conversion_value control_conversions
    control_cost_micros control_impressions conversions conversions_by_conversion_date
    conversions_value conversions_value_by_conversion_date cost_micros cost_of_goods_sold_micros
    coviewed_impressions cross_device_conversions cross_device_conversions_by_conversion_date
    cross_device_conversions_value cross_device_conversions_value_by_conversion_date
    cross_device_conversions_value_micros cross_sell_cost_of_goods_sold_micros
    cross_sell_gross_profit_micros cross_sell_revenue_micros cross_sell_units_sold
    current_model_attributed_conversions current_model_attributed_conversions_value
    eligible_impressions_from_location_asset_store_reach engagements general_invalid_clicks
    gmail_forwards gmail_saves gmail_secondary_clicks gross_profit_micros
    hotel_eligible_impressions hotel_expected_commission_cost impressions
    impressions_from_store_reach interactions invalid_clicks lead_cost_of_goods_sold_micros
    lead_gross_profit_micros lead_revenue_micros lead_units_sold message_chats
    message_impressions new_customer_lifetime_value orders organic_clicks organic_impressions
    organic_queries original_conversion_value phone_calls phone_impressions
    platform_comparable_conversions platform_comparable_conversions_by_conversion_date
    platform_comparable_conversions_value
    platform_comparable_conversions_value_by_conversion_date primary_impressions
    publisher_organic_clicks publisher_purchased_clicks publisher_unknown_clicks
    results_conversions_purchase revenue_micros sk_ad_network_installs
    sk_ad_network_total_conversions store_visits_last_click_model_attributed_conversions
    units_sold value_adjustment vertical_ads_potential_impressions video_trueview_views
    video_watch_time_duration_millis view_through_conversions
    view_through_conversions_from_location_asset_click_to_call
    view_through_conversions_from_location_asset_directions
    view_through_conversions_from_location_asset_menu
    view_through_conversions_from_location_asset_order
    view_through_conversions_from_location_asset_other_engagement
    view_through_conversions_from_location_asset_store_visits
    view_through_conversions_from_location_asset_website youtube_comments youtube_likes
    youtube_shares
""".split())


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
            sums = {m: 0 for m in selected if m in WEIGHTED or m in ADDITIVE}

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
            return self.error_handler.format_error_response(e)
        except Exception as e:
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
            return self.error_handler.format_error_response(e)
        except Exception as e:
            raise
