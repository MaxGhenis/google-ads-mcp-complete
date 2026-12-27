# Google Ads MCP for API v26

A stdio FastMCP server for an agent that reads and changes Google Ads accounts.
The agent supplies a target customer ID on each call.

## Setup

Use Python 3.10 through 3.14. From this checkout, create a virtual environment
and install the package. The development extra includes the test runner.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install '.[dev]'
cp config.example.json config.json
chmod 600 config.json
```

Fill in `config.json` with your developer token, OAuth client ID, client secret
and refresh token. For manager access, set `login_customer_id` to the manager
account. For direct access, remove that key and the server uses the target ID.
For a service account, supply `service_account_path` in place of the three OAuth
fields. The optional `impersonated_email` and `linked_customer_id` keys are
also supported. A matching environment variable such as
`GOOGLE_ADS_LOGIN_CUSTOMER_ID` overrides a file value.

```sh
export GOOGLE_ADS_CONFIG_PATH="$PWD/config.json"
python -m google_ads_mcp_complete.fastmcp_server
```

The installed command is `google-ads-mcp-fastmcp`. Configure your MCP client
to start either command with the absolute config path in its environment.
Keep credentials outside version control.

## Tools

Use IDs as strings of digits without dashes. One currency unit is 1,000,000
micros. Budget and bid inputs are positive integers in micros.

| Tool | Purpose |
| --- | --- |
| `get_account_overview` | Show account totals for a date range. |
| `execute_gaql` | Run a Google Ads Query Language SELECT query. |
| `list_campaigns` | List campaign IDs, names, statuses and channel types. |
| `get_campaign_performance` | Show campaign metrics and totals, optionally for one campaign. |
| `create_search_campaign` | Create a budget, campaign, targets, ad groups, keywords and ads together. |
| `update_campaign` | Set at least one of name, start date or end date. Use YYYY-MM-DD. |
| `set_campaign_budget` | Replace an unshared daily budget and return the old and new amounts. |
| `pause_campaign` | Pause a campaign. |
| `enable_campaign` | Enable a campaign. |
| `list_ad_groups` | List ad groups, optionally within one campaign. |
| `create_ad_group` | Create an enabled search ad group. The default bid is 1,000,000 micros. |
| `pause_ad_group` | Pause an ad group. |
| `enable_ad_group` | Enable an ad group. |
| `list_keywords` | List keywords and negative keywords, without metrics. |
| `get_keyword_performance` | Show keyword performance and quality scores. |
| `add_keywords` | Add enabled keywords with optional match types and bids. |
| `add_negative_keywords` | Block words in one campaign or one ad group. |
| `pause_keyword` | Pause a criterion by ad group and keyword ID. |
| `enable_keyword` | Enable a criterion by ad group and keyword ID. |
| `list_ads` | Find ads by campaign, ad group or status. |
| `create_responsive_search_ad` | Create an ad, paused by default. |
| `update_ad` | Change ad content, URLs, display paths or status in one request. |
| `pause_asset_link` | Pause one asset link at customer, campaign or ad group level. |

## Changing an account safely

Every write accepts `validate_only`, which defaults to `false`. Set it to the
JSON boolean `true` to ask Google to check the request without applying it.
Validation still contacts Google. A rejected check never triggers a live write.

- The server refuses unknown arguments and optional values that FastMCP would
  silently turn into null. It checks IDs, amounts and content locally.
- Search campaigns default to paused, US and English. Empty target lists are
  refused. Child groups, positive keywords and ads start enabled.
- Budget changes read the current budget first and refuse shared budgets,
  listing the campaigns found. The read and update are separate calls.
- Editing ad text checks the ad group, keeps pins on retained text and reports
  dropped pins. Content and status changes go together.
- Each write uses a single mutation request with partial failure and retries
  disabled. The server checks the returned IDs before reporting success.
- If a reply says `may_have_been_created` or `may_have_been_applied`, inspect
  the account before trying again. A lost reply can hide a successful write.
  `is_retryable` is advice about a transient error, never an automatic retry.

## Tests

```sh
python -m pytest -q
```

The tests call Python functions and use an in-memory MCP session. A stand-in
records requests built with Google's v26 classes. The tests block real Google
services and credential refresh. They cannot check live account permissions,
ad policy decisions or whether Google accepts a particular query.

## Credit

Based on [Grant Weston's original server](https://github.com/grantweston/google-ads-mcp-complete).
The [MIT license](LICENSE) retains the original DigitalRocket-biz copyright.
