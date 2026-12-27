from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, Field, field_validator

from .utils import (
    ID,
    Micros,
    Tools,
    checked,
    guarded,
    micros_to_currency,
    nonblank,
    resource_id,
)


def _keyword_text(text):
    if len(text) > 80 or len(text.split()) > 10:
        raise ValueError("must be at most 80 characters and 10 words")
    return nonblank(text)


class Keyword(BaseModel, extra="forbid", strict=True):
    text: Annotated[str, AfterValidator(_keyword_text)]
    match_type: Literal["BROAD", "PHRASE", "EXACT"]

    def key(self):
        return " ".join(self.text.casefold().split()), self.match_type.upper()


def unique_keywords(words):
    seen = set()
    for word in words:
        if word.key() in seen:
            raise ValueError(f"duplicate keyword {word.text!r} ({word.match_type})")
        seen.add(word.key())
    return words


class BidKeyword(Keyword):
    match_type: str = "BROAD"
    cpc_bid_micros: Micros = None

    @field_validator("match_type")
    @classmethod
    def check_match(cls, value):
        if value.upper() not in ("BROAD", "PHRASE", "EXACT"):
            raise ValueError("Use BROAD, PHRASE or EXACT for match_type")
        return value


class KeywordTools(Tools):
    @guarded
    async def list_keywords(
        self, customer_id: str, ad_group_id: str | None = None, campaign_id: str | None = None
    ) -> dict[str, Any]:
        """List keywords with performance data."""
        client = self.auth_manager.get_client(customer_id)
        googleads_service = client.get_service("GoogleAdsService")

        query = """
            SELECT
                ad_group_criterion.criterion_id,
                ad_group_criterion.keyword.text,
                ad_group_criterion.keyword.match_type,
                ad_group_criterion.status,
                ad_group_criterion.cpc_bid_micros,
                ad_group_criterion.negative,
                ad_group.id,
                ad_group.name,
                campaign.id,
                campaign.name,
                metrics.clicks,
                metrics.impressions,
                metrics.cost_micros,
                metrics.conversions
            FROM ad_group_criterion
            WHERE ad_group_criterion.type = KEYWORD
        """

        conditions = []
        if ad_group_id:
            conditions.append(f"ad_group.id = {ad_group_id}")
        if campaign_id:
            conditions.append(f"campaign.id = {campaign_id}")

        if conditions:
            query += " AND " + " AND ".join(conditions)

        query += " AND segments.date DURING LAST_30_DAYS"

        response = googleads_service.search(customer_id=customer_id, query=query)

        keywords = []
        for row in response:
            keyword_data = {
                "keyword_id": str(row.ad_group_criterion.criterion_id),
                "text": str(row.ad_group_criterion.keyword.text),
                "match_type": str(row.ad_group_criterion.keyword.match_type.name),
                "status": str(row.ad_group_criterion.status.name),
                "negative": row.ad_group_criterion.negative,
                "cpc_bid": micros_to_currency(row.ad_group_criterion.cpc_bid_micros),
                "ad_group_id": str(row.ad_group.id),
                "ad_group_name": str(row.ad_group.name),
                "campaign_id": str(row.campaign.id),
                "campaign_name": str(row.campaign.name),
            }

            if hasattr(row, "metrics"):
                keyword_data["metrics"] = {
                    "clicks": int(row.metrics.clicks),
                    "impressions": int(row.metrics.impressions),
                    "cost": micros_to_currency(row.metrics.cost_micros),
                    "conversions": float(row.metrics.conversions),
                }

            keywords.append(keyword_data)

        return {
            "success": True,
            "keywords": keywords,
            "count": len(keywords),
            "filters": {"ad_group_id": ad_group_id, "campaign_id": campaign_id},
        }

    @guarded
    async def get_keyword_performance(
        self, customer_id: str, ad_group_id: str | None = None, date_range: str = "LAST_30_DAYS"
    ) -> dict[str, Any]:
        """Get keyword performance data with quality scores."""
        client = self.auth_manager.get_client(customer_id)
        googleads_service = client.get_service("GoogleAdsService")

        query = """
            SELECT
                ad_group_criterion.criterion_id,
                ad_group_criterion.keyword.text,
                ad_group_criterion.keyword.match_type,
                ad_group_criterion.status,
                ad_group_criterion.cpc_bid_micros,
                ad_group_criterion.quality_info.quality_score,
                metrics.clicks,
                metrics.impressions,
                metrics.cost_micros,
                metrics.conversions,
                metrics.ctr,
                metrics.average_cpc,
                ad_group.name,
                ad_group.id
            FROM keyword_view
        """

        conditions = [f"segments.date DURING {date_range}"]
        if ad_group_id:
            conditions.append(f"ad_group.id = {ad_group_id}")

        query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY metrics.clicks DESC"

        response = googleads_service.search(customer_id=customer_id, query=query)

        keywords = []
        for row in response:
            keyword_data = {
                "keyword_id": str(row.ad_group_criterion.criterion_id),
                "text": str(row.ad_group_criterion.keyword.text),
                "match_type": str(row.ad_group_criterion.keyword.match_type.name),
                "status": str(row.ad_group_criterion.status.name),
                "cpc_bid": micros_to_currency(row.ad_group_criterion.cpc_bid_micros),
                "ad_group_name": str(row.ad_group.name),
                "ad_group_id": str(row.ad_group.id),
                "quality_score": row.ad_group_criterion.quality_info.quality_score or "N/A",
                "performance": {
                    "clicks": int(row.metrics.clicks) if hasattr(row, "metrics") else 0,
                    "impressions": int(row.metrics.impressions) if hasattr(row, "metrics") else 0,
                    "cost": micros_to_currency(row.metrics.cost_micros) if hasattr(row, "metrics") else 0,
                    "conversions": float(row.metrics.conversions) if hasattr(row, "metrics") else 0,
                    "ctr": f"{row.metrics.ctr:.2%}"
                    if hasattr(row, "metrics") and row.metrics.ctr
                    else "0.00%",
                    "avg_cpc": micros_to_currency(row.metrics.average_cpc) if hasattr(row, "metrics") else 0,
                },
            }
            keywords.append(keyword_data)

        return {
            "success": True,
            "date_range": date_range,
            "ad_group_id": ad_group_id,
            "keywords": keywords,
            "count": len(keywords),
        }

    @checked
    async def add_keywords(
        self,
        customer_id: ID,
        ad_group_id: ID,
        keywords: Annotated[list[BidKeyword], Field(min_length=1)],
        validate_only: bool = False,
    ):
        unique_keywords(keywords)
        client = self.auth_manager.get_client(customer_id)
        operations = []
        for word in keywords:
            op = client.get_type("AdGroupCriterionOperation")
            op.create.ad_group = f"customers/{customer_id}/adGroups/{ad_group_id}"
            op.create.status = "ENABLED"
            op.create.keyword.text = word.text
            op.create.keyword.match_type = word.match_type.upper()
            if word.cpc_bid_micros is not None:
                op.create.cpc_bid_micros = word.cpc_bid_micros
            operations.append(op)

        def details(names):
            added = [
                {
                    "keyword_id": resource_id(name),
                    "text": word.text,
                    "match_type": word.match_type,
                    "cpc_bid": micros_to_currency(word.cpc_bid_micros or 0),
                    "resource_name": name,
                }
                for word, name in zip(keywords, names)
            ]
            return {"keywords": added, "count": len(added), "ad_group_id": ad_group_id}

        return self.send(
            client,
            customer_id,
            validate_only,
            "AdGroupCriterionService",
            "mutate_ad_group_criteria",
            operations,
            details=details,
            create_prefix=f"customers/{customer_id}/adGroupCriteria/{ad_group_id}~",
        )

    @checked
    async def add_negative_keywords(
        self,
        customer_id: ID,
        keywords: Annotated[list[str], Field(min_length=1)],
        campaign_id: ID | None,
        ad_group_id: ID | None,
        match_type: str,
        validate_only: bool,
    ):
        if (campaign_id is None) == (ad_group_id is None):
            raise ValueError("Give exactly one of campaign_id and ad_group_id")
        words = unique_keywords([Keyword(text=text, match_type=match_type.upper()) for text in keywords])
        if campaign_id:
            level, parent, kind, path = "campaign", campaign_id, "CampaignCriterion", "campaign"
        else:
            level, parent, kind, path = "ad_group", ad_group_id, "AdGroupCriterion", "adGroup"
        client = self.auth_manager.get_client(customer_id)
        operations = []
        for word in words:
            op = client.get_type(kind + "Operation")
            setattr(op.create, level, f"customers/{customer_id}/{path}s/{parent}")
            op.create.negative = True
            op.create.keyword.text = word.text
            op.create.keyword.match_type = word.match_type
            operations.append(op)

        def details(names):
            added = [
                {
                    "negative_keyword_id": resource_id(name),
                    "text": word.text,
                    "level": level,
                    "resource_name": name,
                }
                for word, name in zip(words, names)
            ]
            return {"negative_keywords": added, "count": len(added), "level": level, f"{level}_id": parent}

        return self.send(
            client,
            customer_id,
            validate_only,
            kind + "Service",
            f"mutate_{level}_criteria",
            operations,
            details=details,
            create_prefix=f"customers/{customer_id}/{path}Criteria/{parent}~",
        )

    @checked
    async def keyword_status(
        self,
        customer_id: ID,
        ad_group_id: ID,
        keyword_id: ID,
        status: Literal["PAUSED", "ENABLED"],
        validate_only: bool,
    ):
        client = self.auth_manager.get_client(customer_id)
        path = f"customers/{customer_id}/adGroupCriteria/{ad_group_id}~{keyword_id}"
        return self.update(
            client,
            customer_id,
            validate_only,
            "AdGroupCriterion",
            "mutate_ad_group_criteria",
            path,
            {"status": status},
            {
                "keyword_id": keyword_id,
                "ad_group_id": ad_group_id,
                "status": status,
                "message": f"Keyword {status.lower()} successfully",
            },
        )
