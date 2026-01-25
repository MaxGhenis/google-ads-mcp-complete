"""Tests for utility functions."""

import pytest
from datetime import date

from utils import (
    micros_to_currency,
    currency_to_micros,
    format_currency,
    parse_date,
    sanitize_customer_id,
    format_customer_id,
    truncate_text,
    validate_url,
    parse_keyword_match_type,
    format_resource_name,
    parse_resource_name,
    batch_list,
)


class TestMicrosConversion:
    """Tests for micros conversion functions."""

    def test_micros_to_currency(self):
        assert micros_to_currency(1_000_000) == 1.0
        assert micros_to_currency(2_500_000) == 2.5
        assert micros_to_currency(0) == 0.0
        assert micros_to_currency(500_000) == 0.5

    def test_currency_to_micros(self):
        assert currency_to_micros(1.0) == 1_000_000
        assert currency_to_micros(2.5) == 2_500_000
        assert currency_to_micros(0) == 0
        assert currency_to_micros("$10.50") == 10_500_000
        assert currency_to_micros("1,234.56") == 1_234_560_000


class TestFormatCurrency:
    """Tests for currency formatting."""

    def test_format_usd(self):
        assert format_currency(10.5, "USD") == "$10.50"
        assert format_currency(1234.56, "USD") == "$1,234.56"

    def test_format_other_currencies(self):
        assert format_currency(10.5, "EUR") == "€10.50"
        assert format_currency(10.5, "GBP") == "£10.50"
        assert format_currency(1000, "JPY") == "¥1,000"


class TestParseDate:
    """Tests for date parsing."""

    def test_parse_iso_format(self):
        assert parse_date("2024-01-15") == date(2024, 1, 15)

    def test_parse_compact_format(self):
        assert parse_date("20240115") == date(2024, 1, 15)

    def test_parse_us_format(self):
        assert parse_date("01/15/2024") == date(2024, 1, 15)

    def test_invalid_date(self):
        with pytest.raises(ValueError):
            parse_date("not-a-date")


class TestCustomerId:
    """Tests for customer ID functions."""

    def test_sanitize_customer_id(self):
        assert sanitize_customer_id("123-456-7890") == "1234567890"
        assert sanitize_customer_id("1234567890") == "1234567890"

    def test_format_customer_id(self):
        assert format_customer_id("1234567890") == "123-456-7890"
        assert format_customer_id(1234567890) == "123-456-7890"
        assert format_customer_id("123-456-7890") == "123-456-7890"


class TestTruncateText:
    """Tests for text truncation."""

    def test_no_truncation_needed(self):
        assert truncate_text("short", 10) == "short"

    def test_truncation(self):
        assert truncate_text("this is a long string", 10) == "this is..."

    def test_custom_suffix(self):
        assert truncate_text("this is a long string", 10, "~") == "this is a~"


class TestValidateUrl:
    """Tests for URL validation."""

    def test_valid_urls(self):
        assert validate_url("https://example.com") is True
        assert validate_url("http://example.com/path") is True
        assert validate_url("https://sub.example.com:8080/path?q=1") is True

    def test_invalid_urls(self):
        assert validate_url("not-a-url") is False
        assert validate_url("ftp://example.com") is False


class TestKeywordMatchType:
    """Tests for keyword match type parsing."""

    def test_parse_match_types(self):
        assert parse_keyword_match_type("broad") == "BROAD"
        assert parse_keyword_match_type("PHRASE") == "PHRASE"
        assert parse_keyword_match_type("exact") == "EXACT"
        assert parse_keyword_match_type("unknown") == "BROAD"


class TestResourceName:
    """Tests for resource name functions."""

    def test_format_resource_name(self):
        result = format_resource_name("campaigns", "1234567890", "123")
        assert result == "customers/1234567890/campaigns/123"

    def test_parse_resource_name(self):
        result = parse_resource_name("customers/1234567890/campaigns/123")
        assert result == {
            "customer_id": "1234567890",
            "resource_type": "campaigns",
            "resource_id": "123",
        }

    def test_parse_invalid_resource_name(self):
        assert parse_resource_name("invalid") == {}


class TestBatchList:
    """Tests for list batching."""

    def test_batch_list(self):
        items = list(range(10))
        batches = batch_list(items, 3)
        assert len(batches) == 4
        assert batches[0] == [0, 1, 2]
        assert batches[-1] == [9]

    def test_batch_list_exact_fit(self):
        items = list(range(6))
        batches = batch_list(items, 3)
        assert len(batches) == 2
        assert batches[0] == [0, 1, 2]
        assert batches[1] == [3, 4, 5]
