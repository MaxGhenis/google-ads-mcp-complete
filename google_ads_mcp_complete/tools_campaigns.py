"""Build a Search campaign with all of its children in one request."""

import re
from datetime import date
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, model_validator

from .tools_ads import SearchAd
from .tools_keywords import Keyword, unique_keywords
from .utils import ID, Micros, Name, Tools, checked, guarded


def _campaign_date(value):
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("use YYYY-MM-DD")
    return value


def _check_not_blocked(keywords, negatives):
    blocked = {word.key() for word in negatives}
    for word in keywords:
        if word.key() in blocked:
            raise ValueError(f"keyword {word.text!r} ({word.match_type}) is also a negative keyword")


_Keywords = Annotated[list[Keyword], AfterValidator(unique_keywords)]
_Date = Annotated[str, AfterValidator(_campaign_date)]


class _SearchGroup(BaseModel, extra="forbid"):
    name: Name
    keywords: _Keywords = Field(min_length=1)
    negative_keywords: _Keywords = Field(default_factory=list)
    ads: list[SearchAd] = Field(min_length=1)

    @model_validator(mode="after")
    def check_keywords(self):
        _check_not_blocked(self.keywords, self.negative_keywords)
        return self


class _SearchCampaign(BaseModel, extra="forbid", strict=True):
    customer_id: ID
    name: Name
    daily_budget_micros: Micros
    bidding: Literal["MAXIMIZE_CLICKS", "MAXIMIZE_CONVERSIONS"]
    contains_eu_political_ads: bool
    ad_groups: list[_SearchGroup] = Field(min_length=1)
    max_cpc_micros: Micros | None = None
    negative_keywords: _Keywords | None = None
    # An empty list would target everywhere, so leave these out for the defaults.
    location_ids: Annotated[list[ID], Field(min_length=1)] | None = None
    language_ids: Annotated[list[ID], Field(min_length=1)] | None = None
    start_date: _Date | None = None
    end_date: _Date | None = None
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
        eu.CONTAINS_EU_POLITICAL_ADVERTISING
        if spec.contains_eu_political_ads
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
        campaign.asset_automation_settings.append(
            {
                "asset_automation_type": kind,
                "asset_automation_status": enums.AssetAutomationStatusEnum.OPTED_OUT,
            }
        )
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

    for location in ["2840"] if spec.location_ids is None else spec.location_ids:
        campaign_criterion().location.geo_target_constant = service.geo_target_constant_path(location)
    for language in ["1000"] if spec.language_ids is None else spec.language_ids:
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
            ad.fill(link.ad)
    return operations


def _created_campaign(spec, operations, names):
    root = f"customers/{spec.customer_id}/"
    ids = {}
    collections = {
        "campaign": "campaigns",
        "campaign_budget": "campaignBudgets",
        "campaign_criterion": "campaignCriteria",
        "ad_group": "adGroups",
        "ad_group_criterion": "adGroupCriteria",
        "ad_group_ad": "adGroupAds",
    }
    if len(names) != len(set(names)):
        raise ValueError("repeated resource names")
    for op, name in zip(operations, names):
        kind = op._pb.WhichOneof("operation").removesuffix("_operation")
        prefix = root + collections[kind] + "/"
        composite = kind.endswith(("_criterion", "_ad"))
        if not name.startswith(prefix) or not re.fullmatch(
            "[0-9]+~[0-9]+" if composite else "[0-9]+", name[len(prefix) :]
        ):
            raise ValueError(f"unexpected {kind} ID")
        ids.setdefault(kind, []).append(name[len(prefix) :])
    [campaign_id] = ids["campaign"]
    [budget_id] = ids["campaign_budget"]
    if any(not item.startswith(campaign_id + "~") for item in ids["campaign_criterion"]):
        raise ValueError("unexpected campaign for criterion")
    groups = []
    for spec_group, group_id in zip(spec.ad_groups, ids["ad_group"]):
        ads = [item.split("~")[1] for item in ids["ad_group_ad"] if item.startswith(group_id + "~")]
        words = [item for item in ids["ad_group_criterion"] if item.startswith(group_id + "~")]
        if len(ads) != len(spec_group.ads) or len(words) != len(spec_group.keywords) + len(
            spec_group.negative_keywords
        ):
            raise ValueError("unexpected ad group for ad or criterion")
        groups.append({"name": spec_group.name, "ad_group_id": group_id, "ad_ids": ads})
    return {"campaign_id": campaign_id, "budget_id": budget_id, "status": spec.status, "ad_groups": groups}


class CampaignTools(Tools):
    @guarded
    async def list_campaigns(self, customer_id: str):
        client = self.auth_manager.get_client(customer_id)
        rows = client.get_service("GoogleAdsService").search(
            customer_id=customer_id,
            query="SELECT campaign.id, campaign.name, campaign.status, campaign.advertising_channel_type "
            "FROM campaign ORDER BY campaign.name",
        )
        campaigns = [
            {
                "id": str(row.campaign.id),
                "name": row.campaign.name,
                "status": row.campaign.status.name,
                "type": row.campaign.advertising_channel_type.name,
            }
            for row in rows
        ]
        return {"success": True, "campaigns": campaigns, "count": len(campaigns)}

    @guarded
    async def create_search_campaign(self, **settings):
        spec = _SearchCampaign(**settings)
        client = self.auth_manager.get_client(spec.customer_id)
        operations = _search_operations(client, client.get_service("GoogleAdsService"), spec)
        return self.send(
            client,
            spec.customer_id,
            spec.validate_only,
            "GoogleAdsService",
            "mutate",
            operations,
            campaign=spec.name,
            details=lambda names: _created_campaign(spec, operations, names),
        )

    @checked
    async def campaign_status(
        self, customer_id: ID, campaign_id: ID, status: Literal["PAUSED", "ENABLED"], validate_only: bool
    ):
        return self._edit(customer_id, campaign_id, {"status": status}, validate_only)

    @checked
    async def update_campaign(
        self,
        customer_id: ID,
        campaign_id: ID,
        name: Name | None = None,
        start_date: _Date | None = None,
        end_date: _Date | None = None,
        validate_only: bool = False,
    ):
        if not (name or start_date or end_date):
            raise ValueError("Give name, start_date or end_date")
        if start_date and end_date and end_date < start_date:
            raise ValueError("end_date is before start_date")
        fields = {}
        if name:
            fields["name"] = name
        if start_date:
            fields["start_date_time"] = start_date + " 00:00:00"
        if end_date:
            fields["end_date_time"] = end_date + " 23:59:59"
        return self._edit(customer_id, campaign_id, fields, validate_only)

    def _edit(self, customer_id, campaign_id, fields, validate_only):
        client = self.auth_manager.get_client(customer_id)
        return self.update(
            client,
            customer_id,
            validate_only,
            "Campaign",
            "mutate_campaigns",
            f"customers/{customer_id}/campaigns/{campaign_id}",
            fields,
            {
                "campaign_id": campaign_id,
                "updated_fields": [key.removesuffix("_time") for key in fields],
                "message": f"Campaign {campaign_id} updated successfully",
            },
        )

    @checked
    async def set_campaign_budget(
        self, customer_id: ID, campaign_id: ID, daily_budget_micros: Micros, validate_only: bool
    ):
        client = self.auth_manager.get_client(customer_id)
        service = client.get_service("GoogleAdsService")
        rows = list(
            service.search(
                customer_id=customer_id,
                query="SELECT campaign.id, campaign.campaign_budget, campaign_budget.id, "
                "campaign_budget.amount_micros, campaign_budget.period, "
                "campaign_budget.explicitly_shared, campaign_budget.reference_count "
                f"FROM campaign WHERE campaign.id = {campaign_id}",
            )
        )
        if len(rows) != 1 or str(rows[0].campaign.id) != campaign_id:
            raise ValueError(f"Could not identify campaign {campaign_id} and its budget")
        row = rows[0]
        budget = row.campaign_budget
        path = f"customers/{customer_id}/campaignBudgets/{budget.id}"
        if not budget.id or row.campaign.campaign_budget != path:
            raise ValueError(f"Could not identify the budget for campaign {campaign_id}")
        if budget.explicitly_shared or budget.reference_count > 1:
            users = service.search(
                customer_id=customer_id,
                query="SELECT campaign.id, campaign.name FROM campaign "
                f"WHERE campaign.campaign_budget = '{path}'",
            )
            campaigns = ", ".join(f"{r.campaign.name} ({r.campaign.id})" for r in users)
            raise ValueError(f"Budget {budget.id} is shared. Campaigns using it: {campaigns or 'unknown'}")
        if budget.period.name != "DAILY" or "amount_micros" not in budget:
            raise ValueError(f"Budget {budget.id} has no daily amount")
        if "explicitly_shared" not in budget or budget.reference_count != 1:
            raise ValueError(f"Could not verify exclusive use of budget {budget.id}")
        amounts = {
            "budget_id": str(budget.id),
            "campaign_id": campaign_id,
            "old_daily_budget_micros": budget.amount_micros,
            "new_daily_budget_micros": daily_budget_micros,
        }
        result = self.update(
            client, customer_id, validate_only, "CampaignBudget", "mutate_campaign_budgets",
            path, {"amount_micros": daily_budget_micros}, amounts,
        )
        if validate_only and result["success"]:
            result.update(amounts)
        return result
