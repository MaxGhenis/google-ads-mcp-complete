import re
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import AfterValidator, BaseModel, Field, model_validator

from .utils import ID, Name, Tools, checked, guarded, resource_id


def _web_address(url):
    if (
        re.search(r"[\s\x00-\x1f\x7f]", url)
        or not re.match("https?://", url, re.I)
        or not urlsplit(url).hostname
    ):
        raise ValueError("must be a web address starting with http:// or https://")
    return url


Headlines = Annotated[list[Annotated[Name, Field(max_length=30)]], Field(min_length=3, max_length=15)]
Descriptions = Annotated[list[Annotated[Name, Field(max_length=90)]], Field(min_length=2, max_length=4)]
Urls = Annotated[list[Annotated[str, AfterValidator(_web_address)]], Field(min_length=1, max_length=20)]
PathText = Annotated[str, Field(max_length=15)]


class SearchAd(BaseModel, extra="forbid", strict=True):
    headlines: Headlines
    descriptions: Descriptions
    final_urls: Urls
    path1: PathText | None = None
    path2: PathText | None = None

    @model_validator(mode="after")
    def check_paths(self):
        if self.path2 and not self.path1:
            raise ValueError("path2 needs path1")
        return self

    def fill(self, ad):
        ad.final_urls.extend(self.final_urls)
        rsa = ad.responsive_search_ad
        rsa.headlines.extend([{"text": text} for text in self.headlines])
        rsa.descriptions.extend([{"text": text} for text in self.descriptions])
        if self.path1:
            rsa.path1 = self.path1
        if self.path2:
            rsa.path2 = self.path2


def _status(status):
    if status.upper() not in ("ENABLED", "PAUSED"):
        raise ValueError("Use ENABLED or PAUSED for status")
    return status.upper()


class AdTools(Tools):
    @guarded
    async def list_ads(
        self,
        customer_id: str,
        ad_group_id: str | None = None,
        campaign_id: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        """List ads with optional filters."""
        client = self.auth_manager.get_client(customer_id)
        googleads_service = client.get_service("GoogleAdsService")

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
                ad_group_ad.ad.expanded_text_ad.headline_part3,
                ad_group_ad.ad.expanded_text_ad.description,
                ad_group_ad.ad.expanded_text_ad.description2,
                ad_group.id,
                ad_group.name,
                campaign.id,
                campaign.name
            FROM ad_group_ad
        """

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

        response = googleads_service.search(customer_id=customer_id, query=query)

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
                "campaign_name": str(row.campaign.name),
            }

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
            "filters": {"ad_group_id": ad_group_id, "campaign_id": campaign_id, "status": status},
        }

    @checked
    async def pause_asset_link(
        self,
        customer_id: ID,
        level: Literal["customer", "campaign", "ad_group"],
        asset_id: ID,
        field_type: str,
        parent_id: ID | None,
        validate_only: bool,
    ):
        if (level == "customer") != (parent_id is None):
            raise ValueError("Give campaign or ad_group with parent_id, or customer without it")
        client = self.auth_manager.get_client(customer_id)
        field_type = field_type.upper()
        if field_type not in client.enums.AssetFieldTypeEnum.__members__ or field_type in (
            "UNKNOWN",
            "UNSPECIFIED",
        ):
            raise ValueError(f"Google has no asset type {field_type!r}")
        kind = level.title().replace("_", "") + "Asset"
        service = client.get_service(kind + "Service")
        ids = [parent_id, asset_id] if parent_id else [asset_id]
        path = getattr(service, level + "_asset_path")(customer_id, *ids, field_type)
        return self.update(
            client,
            customer_id,
            validate_only,
            kind,
            f"mutate_{level}_assets",
            path,
            {"status": "PAUSED"},
            {
                "status": "PAUSED",
                "asset_id": asset_id,
                "level": level,
                "field_type": field_type,
                "parent_id": parent_id,
            },
        )

    @checked
    async def create_responsive_search_ad(
        self,
        customer_id: ID,
        ad_group_id: ID,
        headlines,
        descriptions,
        final_urls,
        path1,
        path2,
        status: str,
        validate_only: bool,
    ):
        status = _status(status)
        spec = SearchAd(
            headlines=headlines, descriptions=descriptions, final_urls=final_urls, path1=path1, path2=path2
        )
        client = self.auth_manager.get_client(customer_id)
        op = client.get_type("AdGroupAdOperation")
        op.create.ad_group = f"customers/{customer_id}/adGroups/{ad_group_id}"
        op.create.status = status
        spec.fill(op.create.ad)

        def details(names):
            return {
                "ad_id": resource_id(names[0]),
                "ad_resource_name": names[0],
                "ad_group_id": ad_group_id,
                "ad_type": "RESPONSIVE_SEARCH_AD",
                "headlines_count": len(headlines),
                "descriptions_count": len(descriptions),
                "final_urls": final_urls,
                "status": status,
            }

        return self.send(
            client,
            customer_id,
            validate_only,
            "AdGroupAdService",
            "mutate_ad_group_ads",
            [op],
            create_prefix=f"customers/{customer_id}/adGroupAds/{ad_group_id}~",
            details=details,
        )

    @checked
    async def update_ad(
        self,
        customer_id: ID,
        ad_group_id: ID,
        ad_id: ID,
        headlines: Headlines | None,
        descriptions: Descriptions | None,
        final_urls: Urls | None,
        path1: PathText | None,
        path2: PathText | None,
        status: str | None,
        validate_only: bool,
    ):
        content = any(item is not None for item in (headlines, descriptions, final_urls, path1, path2))
        if not content and status is None:
            raise ValueError("No fields provided to update")
        client = self.auth_manager.get_client(customer_id)
        fields, dropped = [], []
        if status is not None:
            link = client.get_type("AdGroupAdOperation")
            link.update.resource_name = f"customers/{customer_id}/adGroupAds/{ad_group_id}~{ad_id}"
            link.update.status = _status(status)
            link.update_mask.paths.append("status")
            fields.append("status")

        if content:
            # AdService addresses the ad without its group. Verify membership before updating it.
            rows = client.get_service("GoogleAdsService").search(
                customer_id=customer_id,
                query=(
                    "SELECT ad_group_ad.ad.id, ad_group_ad.ad.responsive_search_ad.headlines, "
                    "ad_group_ad.ad.responsive_search_ad.descriptions FROM ad_group_ad "
                    f"WHERE ad_group.id = {ad_group_id} AND ad_group_ad.ad.id = {ad_id}"
                ),
            )
            current = next(iter(rows), None)
            if current is None or str(current.ad_group_ad.ad.id) != ad_id:
                raise ValueError(f"Ad {ad_id} is not in ad group {ad_group_id}")
            old = current.ad_group_ad.ad.responsive_search_ad
            edit = client.get_type("AdOperation")
            edit.update.resource_name = f"customers/{customer_id}/ads/{ad_id}"
            rsa = edit.update.responsive_search_ad
            for field, texts in (("headlines", headlines), ("descriptions", descriptions)):
                if texts is None:
                    continue
                pins = {a.text: a.pinned_field for a in getattr(old, field) if a.pinned_field}
                for text in texts:
                    asset = client.get_type("AdTextAsset")
                    asset.text = text
                    if text in pins:
                        asset.pinned_field = pins.pop(text)
                    getattr(rsa, field).append(asset)
                dropped.extend({"text": t, "position": p.name} for t, p in pins.items())
                edit.update_mask.paths.append(f"responsive_search_ad.{field}")
            if final_urls is not None:
                edit.update.final_urls.extend(final_urls)
                edit.update_mask.paths.append("final_urls")
            for field, value in (("path1", path1), ("path2", path2)):
                if value is not None:
                    setattr(rsa, field, value)
                    edit.update_mask.paths.append(f"responsive_search_ad.{field}")
            fields.extend(edit.update_mask.paths)

        if status is not None and content:
            first, second = client.get_type("MutateOperation"), client.get_type("MutateOperation")
            first.ad_group_ad_operation = link
            second.ad_operation = edit
            service, method, ops = "GoogleAdsService", "mutate", [first, second]
        elif content:
            service, method, ops = "AdService", "mutate_ads", [edit]
        else:
            service, method, ops = "AdGroupAdService", "mutate_ad_group_ads", [link]
        return self.send(
            client,
            customer_id,
            validate_only,
            service,
            method,
            ops,
            details={
                "ad_id": ad_id,
                "ad_group_id": ad_group_id,
                "updated_fields": fields,
                "dropped_pins": dropped,
            },
        )
