# Railway Status Telegram Bot

A small private Telegram bot for a **Railway trial workspace**. Send `/start` or `/usage` in a private chat to get an English report of remaining trial days and usage credit, estimated credit runway, today's and yesterday's usage, this week's usage, average usage per 24 hours, and estimated per-service usage in the current billing period. `/help` shows the available commands. No database or paid dependencies are needed.

## Deploy on Railway

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy its bot token.
2. Find your **numeric Telegram user ID**, for example using a Telegram user-info bot. This is not your username. Only that user can request the report, and only in a private chat.
3. In Railway account settings, create an **account API token** with access to the workspace's billing and usage. A project token is not sufficient for workspace billing. Select your workspace, press Ctrl+K (Cmd+K on Mac), and choose **Copy Active Workspace ID**. The token gives access to your account: keep it secret and never commit it.
4. Deploy this repository as a new Railway service. Under the service's **Variables**, set:

   | Variable | Value |
   | --- | --- |
   | `TELEGRAM_BOT_TOKEN` | BotFather token |
   | `TELEGRAM_USER_ID` | Your positive numeric Telegram user ID |
   | `RAILWAY_API_TOKEN` | Railway account API token |
   | `RAILWAY_WORKSPACE_ID` | ID of the trial workspace to monitor |

5. Redeploy if needed and send `/start` to your bot. No public domain, port, or webhook is needed. Run only one instance of this bot; long polling cannot share a bot token with another instance or an existing Telegram webhook. If the token previously used a webhook, remove it via Telegram's `deleteWebhook` API before starting this service.

The bot itself consumes Railway resources and counts towards the monitored workspace's usage. **Limited Trial** accounts may restrict outbound network access, which can prevent Telegram or Railway API access; a Full Trial or another host may be needed. Once trial time or credit runs out, Railway may stop this bot along with your other services.

## How values are calculated

- The workspace customer API supplies `trialDaysRemaining` and `remainingUsageCreditBalance` (in USD). These are Railway's reported values and may be cached. Check them against the Railway dashboard; credit types and API behavior can change. Trial days and estimated runway are shown separately because the trial can end when either runs out. A non-trial workspace is not treated as an active trial.
- Cost estimates are based on Railway's aggregated workspace metrics for CPU, memory, egress, disk and backups, including deleted projects. Conversion follows the [Railway CLI](https://github.com/railwayapp/cli/blob/master/src/commands/usage.rs) rates: $20/vCPU-month, $10/GB-month RAM, $0.05/GB egress, and $0.15/GB-month disk and backups, using a 43,200-minute month. Prices and meters can change; these figures may differ from the dashboard or final invoice and do not cover other charges or special pricing.
- Per-service costs use the same resource rates and are grouped by project and service for the **current billing period**, not the entire lifetime. Deleted resources are included where Railway provides their metrics; costs without a service ID are listed as unattributed. Services without reported usage do not appear. Service names fall back to IDs if they cannot be loaded, and long lists are truncated to fit Telegram.
- Days run midnight-to-midnight UTC; the week starts Monday UTC. Today and this week run up to the report time. Average per 24 hours is the last 7 days of estimated resource cost divided by the elapsed days, or since workspace creation if younger. Estimated credit runway is the remaining credit divided by that average; it is not capped by the time remaining. A zero or unavailable rate does not yield a prediction. Very recent workspaces or usage spikes can make estimates unstable.
- If an individual usage query fails, that value is `Unavailable`, not zero. If trial details cannot be retrieved, the bot returns an error instead of inventing values. Usage reporting can lag.

## Run locally / tests

Requires Python 3.9+. Set the four environment variables shown in `.env.example` in your shell (the bot does not automatically read `.env`), then run:

```sh
python bot.py
# Print a single Railway report without starting Telegram polling:
python bot.py --once
python -m unittest discover -s tests -v
```

`--once` needs only `RAILWAY_API_TOKEN` and `RAILWAY_WORKSPACE_ID`; normal polling requires all four variables. The workspace ID remains explicit to avoid accidentally reporting the wrong workspace.

The bot stores no credentials or state on disk and uses no external Python packages. Logs avoid printing tokens, URLs, and raw API errors. Railway HTTP status codes and selected safe GraphQL error categories are logged for troubleshooting. HTTP 401/403 can indicate authentication, permissions or an edge/network block; HTTP 400 can indicate a query/schema problem; HTTP 429 indicates rate limiting. Check your token and workspace access, service logs, outbound network restrictions and whether a webhook or another running instance is using the bot token. Never share your tokens when sharing logs.
