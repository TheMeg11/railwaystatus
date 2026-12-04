#!/usr/bin/env python3
"""A private, long-polling Telegram bot for Railway trial usage."""
import json
import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

UTC = timezone.utc
RAILWAY_URL = "https://backboard.railway.com/graphql/v2"
MEASUREMENTS = ["MEMORY_USAGE_GB", "CPU_USAGE", "NETWORK_TX_GB", "DISK_USAGE_GB", "BACKUP_USAGE_GB"]
# Same metric conversion as the Railway CLI; compute/volume values are GB-minutes/vCPU-minutes.
PRICES = {"MEMORY_USAGE_GB": 10 / 43200, "CPU_USAGE": 20 / 43200,
          "NETWORK_TX_GB": 0.05, "DISK_USAGE_GB": 0.15 / 43200,
          "BACKUP_USAGE_GB": 0.15 / 43200}
CONTEXT_QUERY = '''query Context($id: String!) {
  workspace(workspaceId: $id) {
    name createdAt
    customer { isTrialing trialDaysRemaining remainingUsageCreditBalance }
  }
}'''
USAGE_QUERY = '''query Usage($id: String!, $start: DateTime!, $end: DateTime!, $measurements: [MetricMeasurement!]!) {
  usage(workspaceId: $id, startDate: $start, endDate: $end, measurements: $measurements, includeDeleted: true) {
    measurement value
  }
}'''


class APIError(Exception):
    pass


def request_json(url, payload, headers=None, timeout=15):
    request = Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json", **(headers or {})})
    try:
        with urlopen(request, timeout=timeout) as response:
            result = json.load(response)
    except HTTPError as exc:
        # Only log the numeric status, never the URL, headers, or response body.
        raise APIError(f"HTTP {exc.code}") from None
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        # Never include exception strings: Telegram URLs contain the bot token.
        raise APIError(f"Request failed ({type(exc).__name__})") from None
    if not isinstance(result, dict):
        raise APIError("Invalid API response")
    return result


def telegram(token, method, payload, timeout=15):
    result = request_json(f"https://api.telegram.org/bot{token}/{method}", payload, timeout=timeout)
    if not result.get("ok"):
        raise APIError(f"Telegram {method} failed (code {result.get('error_code', 'unknown')})")
    return result.get("result")


def graphql(token, query, variables):
    result = request_json(RAILWAY_URL, {"query": query, "variables": variables}, {"Authorization": f"Bearer {token}"})
    if result.get("errors") or not isinstance(result.get("data"), dict):
        raise APIError("Railway API query failed; check token, workspace ID and permissions")
    return result["data"]


def iso(dt):
    return dt.isoformat().replace('+00:00', 'Z')


def cost(rows):
    if not isinstance(rows, list):
        raise APIError("Invalid Railway usage response")
    total = 0.0
    for row in rows:
        try:
            value = float(row["value"])
            price = PRICES[row["measurement"]]
            if not math.isfinite(value) or value < 0:
                raise ValueError()
            total += value * price
        except (KeyError, TypeError, ValueError):
            raise APIError("Unexpected Railway usage metric") from None
    return total


def usage(token, workspace_id, start, end):
    if start >= end:
        return 0.0
    data = graphql(token, USAGE_QUERY, {"id": workspace_id, "start": iso(start), "end": iso(end), "measurements": MEASUREMENTS})
    return cost(data.get("usage"))


def report(token, workspace_id, now=None):
    now = now or datetime.now(UTC)
    data = graphql(token, CONTEXT_QUERY, {"id": workspace_id})
    try:
        workspace = data["workspace"]
        customer = workspace["customer"]
        created = datetime.fromisoformat(workspace["createdAt"].replace('Z', '+00:00')).astimezone(UTC)
        balance = float(customer["remainingUsageCreditBalance"])
        days = int(customer["trialDaysRemaining"])
        if not math.isfinite(balance) or balance < 0 or days < 0:
            raise ValueError()
    except (KeyError, TypeError, ValueError, AttributeError):
        raise APIError("Railway did not return trial details") from None
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = midnight - timedelta(days=midnight.weekday())
    average_start = max(created, now - timedelta(days=7))
    windows = {
        "today": (midnight, now),
        "yesterday": (midnight - timedelta(days=1), midnight),
        "week": (week_start, now),
        "average": (average_start, now),
    }
    values = {}
    for key, (start, end) in windows.items():
        try:
            values[key] = usage(token, workspace_id, start, end)
        except APIError as exc:
            logging.warning("Railway usage for %s is unavailable: %s", key, exc)
            values[key] = None
    elapsed_days = (now - average_start).total_seconds() / 86400
    avg = values["average"] / elapsed_days if values["average"] is not None and elapsed_days > 0 else None
    def money(value):
        return f"${value:.4f}" if value is not None else "Unavailable"
    if not customer.get("isTrialing"):
        trial_days = "Unavailable (not currently trialing)"
        runway = "Unavailable (not currently trialing)"
    else:
        trial_days = f"{days} days"
        if balance == 0:
            runway = "0 days"
        elif avg is None or avg <= 0:
            runway = "Unavailable (no measurable usage)"
        else:
            runway = f"{balance / avg:.1f} days"
    return (f"🚂 Railway usage — {workspace['name']}\n\n"
            f"⏳ Trial time remaining: {trial_days}\n"
            f"💰 Remaining usage credit: {money(balance)}\n"
            f"📆 Estimated credit runway: {runway}\n"
            f"📈 Today: {money(values['today'])}\n"
            f"📉 Yesterday: {money(values['yesterday'])}\n"
            f"🗓️ This week: {money(values['week'])}\n"
            f"📊 Average per 24 hours: {money(avg)}\n\n"
            "ℹ️ UTC; week starts Monday. Average uses up to the last 7 days. "
            "Usage and runway are estimates; trial ends when time or credit runs out.")


def is_authorized_start(update, user_id):
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    text = message.get("text", "")
    return (chat.get("type") == "private" and chat.get("id") == user_id
            and sender.get("id") == user_id and text.strip().split(maxsplit=1)[0:1] == ["/start"])


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    required = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_USER_ID", "RAILWAY_API_TOKEN", "RAILWAY_WORKSPACE_ID")
    config = {key: os.environ.get(key, "").strip() for key in required}
    missing = [key for key, value in config.items() if not value]
    if missing:
        raise SystemExit("Missing environment variables: " + ", ".join(missing))
    try:
        user_id = int(config["TELEGRAM_USER_ID"])
        if user_id <= 0:
            raise ValueError()
    except ValueError:
        raise SystemExit("TELEGRAM_USER_ID must be a positive numeric Telegram user ID") from None
    token = config["TELEGRAM_BOT_TOKEN"]
    offset = None
    logging.info("Bot started")
    while True:
        try:
            payload = {"timeout": 25, "allowed_updates": ["message"]}
            if offset is not None:
                payload["offset"] = offset
            updates = telegram(token, "getUpdates", payload, timeout=35)
            for update in updates:
                offset = update["update_id"] + 1
                if not is_authorized_start(update, user_id):
                    continue
                try:
                    text = report(config["RAILWAY_API_TOKEN"], config["RAILWAY_WORKSPACE_ID"])
                except APIError as exc:
                    logging.warning("Could not fetch Railway report: %s", exc)
                    text = "⚠️ Railway status is unavailable. Check the service logs and configuration."
                telegram(token, "sendMessage", {"chat_id": user_id, "text": text})
        except (APIError, KeyError, TypeError) as exc:
            logging.warning("Polling failed: %s", exc)
            time.sleep(5)


if __name__ == "__main__":
    main()
