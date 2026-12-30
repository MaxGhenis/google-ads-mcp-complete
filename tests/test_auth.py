import json
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from test_fastmcp_tools import CUSTOMER, FakeClient, server

from google_ads_mcp_complete import auth


@pytest.mark.asyncio
@pytest.mark.parametrize("manager, override, expected", [
    ("555-111-2222", None, "5551112222"),
    (None, None, CUSTOMER),
    ("555-111-2222", "555-333-4444", "5553334444"),
])
async def test_config_login_is_separate_from_target(monkeypatch, manager, override, expected):
    config = Path("config.example.json").resolve()
    monkeypatch.setenv("GOOGLE_ADS_CONFIG_PATH", str(config))
    for key in ("LOGIN_CUSTOMER_ID", "SERVICE_ACCOUNT_PATH", "LINKED_CUSTOMER_ID"):
        monkeypatch.delenv("GOOGLE_ADS_" + key, raising=False)
    if override:
        monkeypatch.setenv("GOOGLE_ADS_LOGIN_CUSTOMER_ID", override)
    original = Path.read_text
    def read(path, *args, **kwargs):
        if path == config:
            return json.dumps({"login_customer_id": manager, "developer_token": "x",
                               "linked_customer_id": "123-456"})
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", read)
    client = FakeClient()
    made = []
    def build(**options):
        made.append(options)
        return client
    monkeypatch.setattr(auth, "GoogleAdsClient", build)
    monkeypatch.setattr(auth.GoogleAdsAuthManager, "_get_oauth_credentials", lambda self: None)
    args = {"customer_id": CUSTOMER}
    for direct in [True, False]:
        monkeypatch.setattr(server, "_auth_manager", None)
        if direct:
            assert (await server.list_campaigns(**args))["success"]
        else:
            async with create_connected_server_and_client_session(server.mcp._mcp_server) as session:
                reply = await session.call_tool("list_campaigns", args)
                assert not reply.isError and json.loads(reply.content[0].text)["success"]
        options = made[-1]
        assert options["login_customer_id"] == expected
        assert options["linked_customer_id"] == "123456"
        assert options["version"] == "v26" and options["use_proto_plus"]
        assert client.targets[-1] == CUSTOMER
    assert len(made) == 2


@pytest.mark.parametrize("path", [None, "/made/up/key.json"])
def test_service_account_is_used_only_when_configured(monkeypatch, path):
    for key in ("DEVELOPER_TOKEN", "LOGIN_CUSTOMER_ID", "SERVICE_ACCOUNT_PATH", "LINKED_CUSTOMER_ID"):
        monkeypatch.delenv("GOOGLE_ADS_" + key, raising=False)
    monkeypatch.setenv("GOOGLE_ADS_DEVELOPER_TOKEN", "x")
    if path:
        monkeypatch.setenv("GOOGLE_ADS_SERVICE_ACCOUNT_PATH", path)
    made = []
    monkeypatch.setattr(auth, "GoogleAdsClient", lambda **options: made.append(options))
    monkeypatch.setattr(auth.GoogleAdsAuthManager, "_get_oauth_credentials", lambda self: "oauth")
    monkeypatch.setattr(auth.GoogleAdsAuthManager, "_get_service_account_credentials", lambda self: "service")
    auth.GoogleAdsAuthManager().get_client(CUSTOMER)
    assert [options["credentials"] for options in made] == ["service" if path else "oauth"]
