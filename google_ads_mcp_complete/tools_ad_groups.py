from typing import Any

from .utils import (
    ID,
    Micros,
    Name,
    Tools,
    checked,
    guarded,
    micros_to_currency,
    resource_id,
)


class AdGroupTools(Tools):
    @guarded
    async def list_ad_groups(self, customer_id: str, campaign_id: str | None = None) -> dict[str, Any]:
        """List ad groups, optionally filtered by campaign."""
        client = self.auth_manager.get_client(customer_id)
        googleads_service = client.get_service("GoogleAdsService")

        query = """
            SELECT
                ad_group.id,
                ad_group.name,
                ad_group.status,
                ad_group.type,
                ad_group.cpc_bid_micros,
                campaign.id,
                campaign.name
            FROM ad_group
        """

        if campaign_id:
            query += f" WHERE campaign.id = {campaign_id}"

        response = googleads_service.search(customer_id=customer_id, query=query)

        ad_groups = []
        for row in response:
            ad_groups.append(
                {
                    "id": str(row.ad_group.id),
                    "name": str(row.ad_group.name),
                    "status": str(row.ad_group.status.name),
                    "type": str(row.ad_group.type_.name),
                    "cpc_bid": micros_to_currency(row.ad_group.cpc_bid_micros),
                    "campaign_id": str(row.campaign.id),
                    "campaign_name": str(row.campaign.name),
                }
            )

        return {
            "success": True,
            "ad_groups": ad_groups,
            "count": len(ad_groups),
            "filtered_by_campaign": campaign_id is not None,
        }

    @checked
    async def create_ad_group(
        self, customer_id: ID, campaign_id: ID, name: Name, cpc_bid_micros: Micros, validate_only: bool
    ):
        client = self.auth_manager.get_client(customer_id)
        op = client.get_type("AdGroupOperation")
        op.create.name = name
        op.create.campaign = f"customers/{customer_id}/campaigns/{campaign_id}"
        op.create.type_ = "SEARCH_STANDARD"
        op.create.status = "ENABLED"
        op.create.cpc_bid_micros = cpc_bid_micros

        def details(names):
            return {
                "ad_group_id": resource_id(names[0]),
                "ad_group_resource_name": names[0],
                "name": name,
                "campaign_id": campaign_id,
                "cpc_bid": micros_to_currency(cpc_bid_micros),
                "status": "ENABLED",
                "type": "SEARCH_STANDARD",
            }

        return self.send(
            client,
            customer_id,
            validate_only,
            "AdGroupService",
            "mutate_ad_groups",
            [op],
            create_prefix=f"customers/{customer_id}/adGroups/",
            details=details,
        )

    @checked
    async def group_status(self, customer_id: ID, ad_group_id: ID, status: str, validate_only: bool):
        client = self.auth_manager.get_client(customer_id)
        return self.update(
            client,
            customer_id,
            validate_only,
            "AdGroup",
            "mutate_ad_groups",
            f"customers/{customer_id}/adGroups/{ad_group_id}",
            {"status": status},
            {
                "ad_group_id": ad_group_id,
                "updated_fields": ["status"],
                "status": status,
                "message": f"Successfully updated ad group {ad_group_id}",
            },
        )
