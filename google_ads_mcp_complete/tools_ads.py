"""Ad management tools for Google Ads API."""

import re
from typing import Any, Dict, List, Optional

from google.ads.googleads.errors import GoogleAdsException
from google.protobuf.field_mask_pb2 import FieldMask

from .utils import resource_id


def _content_error(headlines, descriptions, final_urls) -> Optional[str]:
    """Say what is wrong with the ad content given, or return None. None means not given."""
    limits = {
        "headlines": (headlines, 3, 15),
        "descriptions": (descriptions, 2, 4),
        "final_urls": (final_urls, 1, 20),
    }
    for name, (values, low, high) in limits.items():
        if values is None:
            continue
        if not low <= len(values) <= high or not all(v.strip() for v in values):
            return f"Give {low} to {high} {name}, none of them blank (got {values}); nothing changed"
    return None


class AdTools:
    """Ad management tools."""

    def __init__(self, auth_manager, error_handler):
        self.auth_manager = auth_manager
        self.error_handler = error_handler

    async def pause_asset_link(
        self,
        customer_id: str,
        level: str,
        asset_id: str,
        field_type: str,
        parent_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Pause the link between an asset and a campaign, ad group or account."""
        kinds = {
            "campaign": ("CampaignAsset", "campaign_asset", "mutate_campaign_assets"),
            "ad_group": ("AdGroupAsset", "ad_group_asset", "mutate_ad_group_assets"),
            "customer": ("CustomerAsset", "customer_asset", "mutate_customer_assets"),
        }
        if level not in kinds or (level == "customer") != (parent_id is None):
            return {"success": False, "error": "Give campaign or ad_group with parent_id, or customer without it"}
        ids = [asset_id] if parent_id is None else [parent_id, asset_id]
        if not all(re.fullmatch("[0-9]+", i) for i in (customer_id, *ids)):
            return {"success": False, "error": f"IDs must be numbers (got {[customer_id, *ids]}); nothing changed"}
        type_name, path, mutate = kinds[level]
        try:
            client = self.auth_manager.get_client(customer_id)
            kind = field_type.upper()
            if kind not in client.enums.AssetFieldTypeEnum.__members__ or kind in ("UNSPECIFIED", "UNKNOWN"):
                return {"success": False, "error": f"Google has no asset type {field_type!r}; nothing changed"}
            service = client.get_service(f"{type_name}Service")
            operation = client.get_type(f"{type_name}Operation")
            operation.update.resource_name = getattr(service, f"{path}_path")(customer_id, *ids, kind)
            operation.update.status = client.enums.AssetLinkStatusEnum.PAUSED
            client.copy_from(operation.update_mask, FieldMask(paths=["status"]))
            response = getattr(service, mutate)(customer_id=customer_id, operations=[operation])
            return {"success": True, "status": "PAUSED", "resource_name": response.results[0].resource_name}
        except GoogleAdsException as e:
            return {"success": False, "error": str(e), "error_type": "GoogleAdsException"}

    async def create_responsive_search_ad(
        self,
        customer_id: str,
        ad_group_id: str,
        headlines: List[str],
        descriptions: List[str],
        final_urls: List[str],
        path1: Optional[str] = None,
        path2: Optional[str] = None,
        status: str = "PAUSED",
    ) -> Dict[str, Any]:
        """Create a responsive search ad, paused unless status is ENABLED."""
        status = status.upper()
        if status not in ("ENABLED", "PAUSED"):
            return {
                "success": False,
                "error": f"Unsupported status: {status} (use ENABLED or PAUSED)",
            }
        if error := _content_error(headlines, descriptions, final_urls):
            return {"success": False, "error": error}
        try:
            client = self.auth_manager.get_client(customer_id)
            ad_group_ad_service = client.get_service("AdGroupAdService")

            # Create ad group ad operation
            ad_group_ad_operation = client.get_type("AdGroupAdOperation")
            ad_group_ad = ad_group_ad_operation.create

            # Set ad group
            ad_group_ad.ad_group = client.get_service("AdGroupService").ad_group_path(
                customer_id, ad_group_id
            )

            # Set ad status
            ad_group_ad.status = client.enums.AdGroupAdStatusEnum[status]

            # Create the responsive search ad
            ad_group_ad.ad.type_ = client.enums.AdTypeEnum.RESPONSIVE_SEARCH_AD
            responsive_search_ad_info = ad_group_ad.ad.responsive_search_ad

            # Add headlines
            for headline_text in headlines:
                headline_asset = client.get_type("AdTextAsset")
                headline_asset.text = headline_text
                responsive_search_ad_info.headlines.append(headline_asset)

            # Add descriptions
            for description_text in descriptions:
                description_asset = client.get_type("AdTextAsset")
                description_asset.text = description_text
                responsive_search_ad_info.descriptions.append(description_asset)

            # Set final URLs
            ad_group_ad.ad.final_urls.extend(final_urls)

            # Set display paths if provided
            if path1:
                responsive_search_ad_info.path1 = path1
            if path2:
                responsive_search_ad_info.path2 = path2

            # Create the ad
            response = ad_group_ad_service.mutate_ad_group_ads(
                customer_id=customer_id,
                operations=[ad_group_ad_operation],
            )

            # Extract ad ID from response
            ad_resource_name = response.results[0].resource_name
            ad_id = resource_id(ad_resource_name)


            return {
                "success": True,
                "ad_id": ad_id,
                "ad_resource_name": ad_resource_name,
                "ad_group_id": ad_group_id,
                "ad_type": "RESPONSIVE_SEARCH_AD",
                "headlines_count": len(headlines),
                "descriptions_count": len(descriptions),
                "final_urls": final_urls,
                "status": status
            }

        except GoogleAdsException as e:
            return {
                "success": False,
                "error": str(e),
                "error_type": "GoogleAdsException"
            }
        except Exception as e:
            return {
                "success": False,
                "error": str(e),
                "error_type": "UnexpectedError"
            }

    async def list_ads(
        self,
        customer_id: str,
        ad_group_id: Optional[str] = None,
        campaign_id: Optional[str] = None,
        status: Optional[str] = None
    ) -> Dict[str, Any]:
        """List ads with optional filters."""
        try:
            client = self.auth_manager.get_client(customer_id)
            googleads_service = client.get_service("GoogleAdsService")

            # Build query
            query = """
                SELECT
                    ad_group_ad.ad.id,
                    ad_group_ad.ad.type,
                    ad_group_ad.status,
                    ad_group_ad.ad.final_urls,
                    ad_group_ad.ad.responsive_search_ad.headlines,
                    ad_group_ad.ad.responsive_search_ad.descriptions,
                    ad_group_ad.ad.expanded_text_ad.headline_part1,
                    ad_group_ad.ad.expanded_text_ad.headline_part2,
                    ad_group_ad.ad.expanded_text_ad.description,
                    ad_group.id,
                    ad_group.name,
                    campaign.id,
                    campaign.name
                FROM ad_group_ad
            """

            # Add filters
            conditions = []
            if ad_group_id:
                conditions.append(f"ad_group.id = {ad_group_id}")
            if campaign_id:
                conditions.append(f"campaign.id = {campaign_id}")
            if status:
                status_enum = f"ad_group_ad.status = {status.upper()}"
                conditions.append(status_enum)

            if conditions:
                query += " WHERE " + " AND ".join(conditions)

            response = googleads_service.search(
                customer_id=customer_id, query=query
            )

            ads = []
            for row in response:
                ad_data = {
                    "id": str(row.ad_group_ad.ad.id),
                    "type": str(row.ad_group_ad.ad.type_.name),
                    "status": str(row.ad_group_ad.status.name),
                    "final_urls": list(row.ad_group_ad.ad.final_urls),
                    "ad_group_id": str(row.ad_group.id),
                    "ad_group_name": str(row.ad_group.name),
                    "campaign_id": str(row.campaign.id),
                    "campaign_name": str(row.campaign.name)
                }

                # Add type-specific details
                if row.ad_group_ad.ad.type_.name == "RESPONSIVE_SEARCH_AD":
                    rsa = row.ad_group_ad.ad.responsive_search_ad
                    ad_data["headlines"] = [h.text for h in rsa.headlines]
                    ad_data["descriptions"] = [d.text for d in rsa.descriptions]
                elif row.ad_group_ad.ad.type_.name == "EXPANDED_TEXT_AD":
                    eta = row.ad_group_ad.ad.expanded_text_ad
                    ad_data["headline1"] = eta.headline_part1
                    ad_data["headline2"] = eta.headline_part2
                    ad_data["headline3"] = eta.headline_part3 if eta.headline_part3 else None
                    ad_data["description1"] = eta.description
                    ad_data["description2"] = eta.description2 if eta.description2 else None

                ads.append(ad_data)

            return {
                "success": True,
                "ads": ads,
                "count": len(ads),
                "filters": {
                    "ad_group_id": ad_group_id,
                    "campaign_id": campaign_id,
                    "status": status
                }
            }

        except GoogleAdsException as e:
            return {
                "success": False,
                "error": str(e),
                "error_type": "GoogleAdsException"
            }
        except Exception as e:
            return {
                "success": False,
                "error": str(e),
                "error_type": "UnexpectedError"
            }

    async def update_ad(
        self,
        customer_id: str,
        ad_group_id: str,
        ad_id: str,
        headlines: Optional[List[str]] = None,
        descriptions: Optional[List[str]] = None,
        final_urls: Optional[List[str]] = None,
        path1: Optional[str] = None,
        path2: Optional[str] = None,
        status: Optional[str] = None
    ) -> Dict[str, Any]:
        """Update an existing ad.

        Status changes go through AdGroupAdService (status lives on the
        AdGroupAd resource). Ad content changes (headlines, descriptions,
        final URLs, display paths) go through AdService, the only service
        that can mutate Ad fields. Content and URL changes trigger ad
        re-review by Google. A call that changes both sends them in one
        request, so Google applies both or neither.

        New headlines or descriptions replace the whole list. Text that stays
        keeps its pinned position; pins on text that goes are reported in
        dropped_pins.
        """
        if error := _content_error(headlines, descriptions, final_urls):
            return {"success": False, "error": error}
        try:
            client = self.auth_manager.get_client(customer_id)

            updated_fields = []
            dropped_pins = []
            ad_group_ad_operation = None
            ad_operation = None

            if status is not None:
                ad_group_ad_service = client.get_service("AdGroupAdService")
                ad_group_ad_operation = client.get_type("AdGroupAdOperation")
                ad_group_ad = ad_group_ad_operation.update
                ad_group_ad.resource_name = ad_group_ad_service.ad_group_ad_path(
                    customer_id, ad_group_id, ad_id
                )
                if status.upper() == "ENABLED":
                    ad_group_ad.status = client.enums.AdGroupAdStatusEnum.ENABLED
                elif status.upper() == "PAUSED":
                    ad_group_ad.status = client.enums.AdGroupAdStatusEnum.PAUSED
                else:
                    return {
                        "success": False,
                        "error": f"Unsupported status: {status} (use ENABLED or PAUSED)",
                    }
                client.copy_from(
                    ad_group_ad_operation.update_mask, FieldMask(paths=["status"])
                )
                updated_fields.append("status")

            if any(value is not None for value in (headlines, descriptions, final_urls, path1, path2)):
                # An ad's own resource name leaves out its ad group, so Google
                # would accept a mismatched ad_group_id. Check it here.
                matches = client.get_service("GoogleAdsService").search(
                    customer_id=customer_id,
                    query=(
                        "SELECT ad_group_ad.ad.id, "
                        "ad_group_ad.ad.responsive_search_ad.headlines, "
                        "ad_group_ad.ad.responsive_search_ad.descriptions "
                        "FROM ad_group_ad "
                        f"WHERE ad_group.id = {int(ad_group_id)} "
                        f"AND ad_group_ad.ad.id = {int(ad_id)}"
                    ),
                )
                current = next(iter(matches), None)
                if current is None:
                    return {
                        "success": False,
                        "error": f"Ad {ad_id} is not in ad group {ad_group_id}; nothing changed",
                    }

                ad_service = client.get_service("AdService")
                ad_operation = client.get_type("AdOperation")
                ad = ad_operation.update
                ad.resource_name = ad_service.ad_path(customer_id, ad_id)
                mask_paths = []

                for field, texts in (("headlines", headlines), ("descriptions", descriptions)):
                    if texts is None:
                        continue
                    pins = {
                        asset.text: asset.pinned_field
                        for asset in getattr(current.ad_group_ad.ad.responsive_search_ad, field)
                        if asset.pinned_field
                    }
                    for text in texts:
                        asset = client.get_type("AdTextAsset")
                        asset.text = text
                        if text in pins:
                            asset.pinned_field = pins.pop(text)
                        getattr(ad.responsive_search_ad, field).append(asset)
                    dropped_pins += [{"text": t, "position": p.name} for t, p in pins.items()]
                    mask_paths.append(f"responsive_search_ad.{field}")

                if final_urls is not None:
                    ad.final_urls.extend(final_urls)
                    mask_paths.append("final_urls")

                if path1 is not None:
                    ad.responsive_search_ad.path1 = path1
                    mask_paths.append("responsive_search_ad.path1")

                if path2 is not None:
                    ad.responsive_search_ad.path2 = path2
                    mask_paths.append("responsive_search_ad.path2")

                client.copy_from(ad_operation.update_mask, FieldMask(paths=mask_paths))
                updated_fields.extend(mask_paths)

            if ad_group_ad_operation is not None and ad_operation is not None:
                both = [client.get_type("MutateOperation") for _ in range(2)]
                client.copy_from(both[0].ad_group_ad_operation, ad_group_ad_operation)
                client.copy_from(both[1].ad_operation, ad_operation)
                response = client.get_service("GoogleAdsService").mutate(
                    customer_id=customer_id,
                    mutate_operations=both,
                )
                first, second = response.mutate_operation_responses
                resource_names = [
                    first.ad_group_ad_result.resource_name,
                    second.ad_result.resource_name,
                ]
            elif ad_group_ad_operation is not None:
                response = ad_group_ad_service.mutate_ad_group_ads(
                    customer_id=customer_id,
                    operations=[ad_group_ad_operation],
                )
                resource_names = [response.results[0].resource_name]
            elif ad_operation is not None:
                response = ad_service.mutate_ads(
                    customer_id=customer_id,
                    operations=[ad_operation],
                )
                resource_names = [response.results[0].resource_name]
            else:
                return {"success": False, "error": "No fields provided to update"}

            return {
                "success": True,
                "ad_id": ad_id,
                "updated_fields": updated_fields,
                "resource_name": resource_names[0],
                "resource_names": resource_names,
                "dropped_pins": dropped_pins,
            }

        except GoogleAdsException as e:
            raise
