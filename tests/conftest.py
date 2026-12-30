"""Tests may construct local v26 messages, but never a real service."""

import pytest
from google.ads.googleads.client import GoogleAdsClient
from google.auth.transport.requests import Request
from test_fastmcp_tools import google as google


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("A test tried to open a Google service or authenticate")

    monkeypatch.setattr(GoogleAdsClient, "get_service", blocked)
    monkeypatch.setattr(Request, "__call__", blocked)
