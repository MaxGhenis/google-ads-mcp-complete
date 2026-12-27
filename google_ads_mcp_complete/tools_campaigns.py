"""Campaign management tools for Google Ads."""

import re
from typing import Annotated, Any, Dict, List, Literal, Optional
from urllib.parse import urlsplit

from google.ads.googleads.errors import GoogleAdsException
from google.protobuf.field_mask_pb2 import FieldMask
from pydantic import AfterValidator, BaseModel, Field, ValidationError, model_validator

from .tools_ads import _content_error
from .utils import parse_date


def _nonblank(text):
    if not text.strip():
        raise ValueError("must not be blank")
    if text.splitlines() != [text] or "\0" in text:
        raise ValueError("must be one line of text")
    return text


def _keyword_text(text):
    if len(text) > 80 or len(text.split()) > 10:
        raise ValueError("must be at most 80 characters and 10 words")
    return _nonblank(text)


def _digits(value):
    if not value.isascii() or not value.isdigit():
        raise ValueError("must contain only digits")
    return value


def _web_address(url):
    if re.search(r"[\s\x00-\x1f\x7f]", url) or not re.match("https?://", url, re.I) or not urlsplit(url).hostname:
        raise ValueError("must be a web address starting with http:// or https://")
    return url


def _campaign_date(value):
    if parse_date(value).isoformat() != value:
        raise ValueError("use YYYY-MM-DD")
    return value


class _Keyword(BaseModel, extra="forbid"):
    text: Annotated[str, AfterValidator(_keyword_text)]
    match_type: Literal["BROAD", "PHRASE", "EXACT"]

    def key(self):
        return " ".join(self.text.casefold().split()), self.match_type


def _unique_keywords(words):
    seen = set()
    for word in words:
        if word.key() in seen:
            raise ValueError(f"duplicate keyword {word.text!r} ({word.match_type})")
        seen.add(word.key())
    return words


def _check_not_blocked(keywords, negatives):
    blocked = {word.key() for word in negatives}
    for word in keywords:
        if word.key() in blocked:
            raise ValueError(f"keyword {word.text!r} ({word.match_type}) is also a negative keyword")


_Keywords = Annotated[List[_Keyword], AfterValidator(_unique_keywords)]
_ID = Annotated[str, AfterValidator(_digits)]
_Date = Annotated[str, AfterValidator(_campaign_date)]
_Micros = Annotated[int, Field(gt=0, le=2**63 - 1)]


class _SearchAd(BaseModel, extra="forbid"):
    headlines: List[Annotated[str, Field(max_length=30)]]
    descriptions: List[Annotated[str, Field(max_length=90)]]
    final_urls: List[Annotated[str, AfterValidator(_web_address)]]
    path1: Optional[str] = Field(None, max_length=15)
    path2: Optional[str] = Field(None, max_length=15)

    @model_validator(mode="after")
    def check_content(self):
        if error := _content_error(self.headlines, self.descriptions, self.final_urls):
            raise ValueError(error.removesuffix("; nothing changed"))
        if self.path2 and not self.path1:
            raise ValueError("path2 needs path1")
        return self


class _SearchGroup(BaseModel, extra="forbid"):
    name: Annotated[str, AfterValidator(_nonblank)]
    keywords: _Keywords = Field(min_length=1)
    negative_keywords: _Keywords = Field(default_factory=list)
    ads: List[_SearchAd] = Field(min_length=1)

    @model_validator(mode="after")
    def check_keywords(self):
        _check_not_blocked(self.keywords, self.negative_keywords)
        return self


class _SearchCampaign(BaseModel, extra="forbid", strict=True):
    customer_id: _ID
    name: Annotated[str, AfterValidator(_nonblank)]
    daily_budget_micros: _Micros
    bidding: Literal["MAXIMIZE_CLICKS", "MAXIMIZE_CONVERSIONS"]
    contains_eu_political_ads: bool
    ad_groups: List[_SearchGroup] = Field(min_length=1)
    max_cpc_micros: Optional[_Micros] = None
    negative_keywords: Optional[_Keywords] = None
    # An empty list would target everywhere, so leave these out for the defaults.
    location_ids: Optional[Annotated[List[_ID], Field(min_length=1)]] = None
    language_ids: Optional[Annotated[List[_ID], Field(min_length=1)]] = None
    start_date: Optional[_Date] = None
    end_date: Optional[_Date] = None
    status: Literal["PAUSED", "ENABLED"] = "PAUSED"
    validate_only: bool = False

    @model_validator(mode="after")
    def check_settings(self):
        if self.max_cpc_micros is not None and self.bidding == "MAXIMIZE_CONVERSIONS":
            raise ValueError("max_cpc_micros cannot be used with MAXIMIZE_CONVERSIONS")
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError("end_date is before start_date")
        for group in self.ad_groups:
            _check_not_blocked(group.keywords, self.negative_keywords or [])
        return self


def _search_operations(client, service, spec: _SearchCampaign):
    operations = []
    enums = client.enums

    def create(kind):
        op = client.get_type("MutateOperation")
        operations.append(op)
        return getattr(op, kind + "_operation").create

    budget = create("campaign_budget")
    budget.resource_name = service.campaign_budget_path(spec.customer_id, "-1")
    budget.amount_micros = spec.daily_budget_micros
    budget.explicitly_shared = False
    budget.delivery_method = enums.BudgetDeliveryMethodEnum.STANDARD
    budget.period = enums.BudgetPeriodEnum.DAILY

    campaign = create("campaign")
    campaign.resource_name = service.campaign_path(spec.customer_id, "-2")
    campaign.campaign_budget = budget.resource_name
    campaign.name = spec.name
    campaign.status = enums.CampaignStatusEnum[spec.status]
    campaign.advertising_channel_type = enums.AdvertisingChannelTypeEnum.SEARCH
    eu = enums.EuPoliticalAdvertisingStatusEnum
    campaign.contains_eu_political_advertising = (
        eu.CONTAINS_EU_POLITICAL_ADVERTISING if spec.contains_eu_political_ads
        else eu.DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING
    )
    campaign.network_settings.target_google_search = True
    campaign.network_settings.target_search_network = False
    campaign.network_settings.target_partner_search_network = False
    campaign.network_settings.target_content_network = False
    campaign.geo_target_type_setting.positive_geo_target_type = enums.PositiveGeoTargetTypeEnum.PRESENCE
    campaign.ai_max_setting.enable_ai_max = False
    automation = enums.AssetAutomationTypeEnum
    for kind in (automation.TEXT_ASSET_AUTOMATION, automation.FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION):
        campaign.asset_automation_settings.append({
            "asset_automation_type": kind,
            "asset_automation_status": enums.AssetAutomationStatusEnum.OPTED_OUT,
        })
    if spec.bidding == "MAXIMIZE_CLICKS":
        campaign.target_spend = client.get_type("TargetSpend")
        if spec.max_cpc_micros is not None:
            campaign.target_spend.cpc_bid_ceiling_micros = spec.max_cpc_micros
    else:
        campaign.maximize_conversions = client.get_type("MaximizeConversions")
    if spec.start_date:
        campaign.start_date_time = spec.start_date + " 00:00:00"
    if spec.end_date:
        campaign.end_date_time = spec.end_date + " 23:59:59"

    def campaign_criterion():
        criterion = create("campaign_criterion")
        criterion.campaign = campaign.resource_name
        return criterion

    for location in (["2840"] if spec.location_ids is None else spec.location_ids):
        campaign_criterion().location.geo_target_constant = service.geo_target_constant_path(location)
    for language in (["1000"] if spec.language_ids is None else spec.language_ids):
        campaign_criterion().language.language_constant = service.language_constant_path(language)
    for word in spec.negative_keywords or []:
        criterion = campaign_criterion()
        criterion.negative = True
        criterion.keyword.text = word.text
        criterion.keyword.match_type = enums.KeywordMatchTypeEnum[word.match_type]

    # Group operations by type, keeping parents ahead of all their children.
    groups = []
    for i, group in enumerate(spec.ad_groups, start=3):
        parent = create("ad_group")
        parent.resource_name = service.ad_group_path(spec.customer_id, str(-i))
        parent.campaign = campaign.resource_name
        parent.name = group.name
        parent.type_ = enums.AdGroupTypeEnum.SEARCH_STANDARD
        parent.status = enums.AdGroupStatusEnum.ENABLED
        groups.append((parent.resource_name, group))

    for parent_name, group in groups:
        for negative, words in ((False, group.keywords), (True, group.negative_keywords)):
            for word in words:
                criterion = create("ad_group_criterion")
                criterion.ad_group = parent_name
                criterion.negative = negative
                if not negative:  # Google refuses a status on a negative
                    criterion.status = enums.AdGroupCriterionStatusEnum.ENABLED
                criterion.keyword.text = word.text
                criterion.keyword.match_type = enums.KeywordMatchTypeEnum[word.match_type]

    for parent_name, group in groups:
        for ad in group.ads:
            link = create("ad_group_ad")
            link.ad_group = parent_name
            link.status = enums.AdGroupAdStatusEnum.ENABLED
            link.ad.final_urls.extend(ad.final_urls)
            rsa = link.ad.responsive_search_ad
            rsa.headlines.extend([{"text": text} for text in ad.headlines])
            rsa.descriptions.extend([{"text": text} for text in ad.descriptions])
            if ad.path1:
                rsa.path1 = ad.path1
            if ad.path2:
                rsa.path2 = ad.path2
    return operations


class CampaignTools:
    """Campaign management tools."""

    def __init__(self, auth_manager, error_handler):
        self.auth_manager = auth_manager
        self.error_handler = error_handler

    async def create_search_campaign(self, **settings) -> Dict[str, Any]:
        """Create the budget, campaign and its contents atomically."""
        try:
            spec = _SearchCampaign(**settings)
        except ValidationError as e:
            error = e.errors()[0]
            field = ".".join(map(str, error["loc"]))
            reason = error["msg"].removeprefix("Value error, ")
            return {"success": False, "error": f"{field} {reason}. Nothing was created".strip()}

        def unclear(what):
            return {
                "success": False,
                "may_have_been_created": True,
                "error": f"{what}. The campaign may have been created: look for {spec.name!r} with list_campaigns "
                "before trying again, and keep that name so Google refuses a second one",
            }

        client = self.auth_manager.get_client(spec.customer_id)
        service = client.get_service("GoogleAdsService")
        request = client.get_type("MutateGoogleAdsRequest")
        request.customer_id = spec.customer_id
        request.validate_only = spec.validate_only
        operations = _search_operations(client, service, spec)
        request.mutate_operations.extend(operations)
        try:
            response = service.mutate(request=request)
        except GoogleAdsException as e:
            answer = self.error_handler.format_error_response(e)
            if not spec.validate_only and any("internal_error" in error.error_code for error in e.failure.errors):
                answer |= unclear("Google had an internal error or ran out of time")
            return answer
        except Exception as e:  # a timeout or dropped connection says nothing about what Google did
            problem = f"No answer from Google ({type(e).__name__}: {e})"
            if spec.validate_only:
                return {"success": False, "error": f"{problem}. Nothing was created, and the result of the check is unknown"}
            return unclear(problem)

        # Each new item's kind and the end of its resource name: an ID, or <parent ID>~<ID>.
        made = []
        for result in response.mutate_operation_responses:
            kind = result._pb.WhichOneof("response")
            name = getattr(getattr(result, kind), "resource_name", "") if kind else ""
            made.append((kind.removesuffix("_result"), name.split("/")[-1]) if name else None)
        new = len(made) - made.count(None)
        if spec.validate_only:
            if new:
                return unclear("Google returned new IDs for a validate_only request")
            return {
                "success": True,
                "validate_only": True,
                "message": "Google validated the campaign. Nothing was created.",
            }

        sent = [op._pb.WhichOneof("operation").removesuffix("_operation") for op in operations]
        mismatch = f"Google's answer doesn't match the request ({new} new IDs for {len(sent)} items)"
        if [item and item[0] for item in made] != sent:
            return unclear(mismatch)
        ids = {kind: [end for k, end in made if k == kind] for kind in sent}
        groups = [
            {"name": group.name, "ad_group_id": group_id,
             "ad_ids": [end.split("~")[1] for end in ids["ad_group_ad"] if re.fullmatch(rf"{group_id}~[0-9]+", end)]}
            for group, group_id in zip(spec.ad_groups, ids["ad_group"]) if re.fullmatch("[0-9]+", group_id)
        ]
        [budget_id], [campaign_id] = ids["campaign_budget"], ids["campaign"]
        if (
            not re.fullmatch("[0-9]+ [0-9]+", f"{budget_id} {campaign_id}")
            or any(len(set(ids[kind])) < len(ids[kind]) for kind in ("ad_group", "ad_group_ad"))
            or [len(group["ad_ids"]) for group in groups] != [len(group.ads) for group in spec.ad_groups]
        ):
            return unclear(mismatch)
        return {
            "success": True,
            "campaign_id": campaign_id,
            "budget_id": budget_id,
            "status": spec.status,
            "ad_groups": groups,
        }

    async def update_campaign(
        self,
        customer_id: str,
        campaign_id: str,
        name: Optional[str] = None,
        status: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        bidding_strategy: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update campaign settings.

        Args:
            customer_id: The customer ID
            campaign_id: The campaign ID to update
            name: New campaign name
            status: New campaign status (ENABLED, PAUSED, REMOVED)
            start_date: New start date (YYYY-MM-DD format)
            end_date: New end date (YYYY-MM-DD format)
            bidding_strategy: Portfolio bidding strategy resource name (e.g., customers/123/biddingStrategies/456)
        """
        try:
            client = self.auth_manager.get_client(customer_id)
            campaign_service = client.get_service("CampaignService")

            campaign_operation = client.get_type("CampaignOperation")
            campaign = campaign_operation.update
            campaign.resource_name = f"customers/{customer_id}/campaigns/{campaign_id}"

            update_mask = []

            if name is not None:
                campaign.name = name
                update_mask.append("name")

            if status is not None:
                status_enum = client.enums.CampaignStatusEnum
                status_map = {
                    "ENABLED": status_enum.ENABLED,
                    "PAUSED": status_enum.PAUSED,
                    "REMOVED": status_enum.REMOVED,
                }
                campaign.status = status_map.get(status.upper(), status_enum.PAUSED)
                update_mask.append("status")

            if start_date is not None:
                campaign.start_date_time = parse_date(start_date).strftime("%Y-%m-%d 00:00:00")
                update_mask.append("start_date_time")

            if end_date is not None:
                campaign.end_date_time = parse_date(end_date).strftime("%Y-%m-%d 23:59:59")
                update_mask.append("end_date_time")

            if bidding_strategy is not None:
                campaign.bidding_strategy = bidding_strategy
                update_mask.append("bidding_strategy")

            # Set the update mask
            campaign_operation.update_mask.CopyFrom(
                FieldMask(paths=update_mask)
            )

            response = campaign_service.mutate_campaigns(
                customer_id=customer_id,
                operations=[campaign_operation],
            )

            return {
                "success": True,
                "campaign_id": campaign_id,
                "updated_fields": update_mask,
                "message": f"Campaign {campaign_id} updated successfully",
            }

        except GoogleAdsException as e:
            return self.error_handler.format_error_response(e)
        except Exception as e:
            raise

    async def pause_campaign(self, customer_id: str, campaign_id: str) -> Dict[str, Any]:
        """Pause a running campaign."""
        return await self.update_campaign(customer_id, campaign_id, status="PAUSED")

    async def resume_campaign(self, customer_id: str, campaign_id: str) -> Dict[str, Any]:
        """Resume a paused campaign."""
        return await self.update_campaign(customer_id, campaign_id, status="ENABLED")

    async def list_campaigns(
        self,
        customer_id: str,
        status: Optional[str] = None,
        campaign_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List all campaigns with optional filters."""
        try:
            client = self.auth_manager.get_client(customer_id)
            googleads_service = client.get_service("GoogleAdsService")

            query = """
                SELECT
                    campaign.id,
                    campaign.name,
                    campaign.status,
                    campaign.advertising_channel_type
                FROM campaign
            """

            conditions = []
            if status:
                conditions.append(f"campaign.status = '{status.upper()}'")
            if campaign_type:
                conditions.append(f"campaign.advertising_channel_type = '{campaign_type.upper()}'")

            if conditions:
                query += " AND " + " AND ".join(conditions)

            query += " ORDER BY campaign.name"

            response = googleads_service.search(
                customer_id=customer_id,
                query=query,
            )

            campaigns = []
            for row in response:
                # Convert all protobuf/enum values to strings explicitly
                campaigns.append({
                    "id": str(row.campaign.id),
                    "name": str(row.campaign.name),
                    "status": str(row.campaign.status.name),
                    "type": str(row.campaign.advertising_channel_type.name),
                })

            return {
                "success": True,
                "campaigns": campaigns,
                "count": len(campaigns),
            }

        except GoogleAdsException as e:
            return {
                "success": False,
                "error": str(e),
                "error_type": "GoogleAdsException"
            }
        except Exception as e:
            raise
