"""Read the existing JSON config, with GOOGLE_ADS_* overrides."""

import json
import os
from pathlib import Path

from google.ads.googleads.client import GoogleAdsClient
from google.auth import impersonated_credentials
from google.auth.transport.requests import Request
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials

SCOPES = ["https://www.googleapis.com/auth/adwords"]


class AuthenticationError(Exception):
    """Missing Google Ads configuration."""


class GoogleAdsAuthManager:
    def __init__(self, config_path: Path | None = None):
        self.config = json.loads(config_path.read_text()) if config_path and config_path.exists() else {}
        for key in (
            "client_id",
            "client_secret",
            "refresh_token",
            "developer_token",
            "login_customer_id",
            "linked_customer_id",
            "service_account_path",
            "impersonated_email",
        ):
            if value := os.getenv("GOOGLE_ADS_" + key.upper()):
                self.config[key] = value
        if not self.config.get("developer_token"):
            raise AuthenticationError("Developer token is required")
        self._client_cache = {}

    def _get_oauth_credentials(self):
        keys = ("client_id", "client_secret", "refresh_token")
        missing = [key for key in keys if not self.config.get(key)]
        if missing:
            raise AuthenticationError(f"Missing OAuth credentials: {missing}")
        credentials = Credentials(
            token=None,
            token_uri="https://oauth2.googleapis.com/token",
            **{key: self.config[key] for key in keys},
        )
        credentials.refresh(Request())
        return credentials

    def _get_service_account_credentials(self):
        credentials = service_account.Credentials.from_service_account_file(
            self.config["service_account_path"],
            scopes=SCOPES,
        )
        if email := self.config.get("impersonated_email"):
            return impersonated_credentials.Credentials(
                source_credentials=credentials,
                target_principal=email,
                target_scopes=SCOPES,
            )
        return credentials

    def get_client(self, customer_id: str) -> GoogleAdsClient:
        login = str(self.config.get("login_customer_id") or customer_id).replace("-", "")
        if login not in self._client_cache:
            linked = self.config.get("linked_customer_id")
            self._client_cache[login] = GoogleAdsClient(
                credentials=self._get_service_account_credentials()
                if self.config.get("service_account_path")
                else self._get_oauth_credentials(),
                developer_token=self.config["developer_token"],
                login_customer_id=login,
                linked_customer_id=str(linked).replace("-", "") if linked else None,
                use_proto_plus=True,
                version="v26",
            )
        return self._client_cache[login]
