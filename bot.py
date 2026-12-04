#!/usr/bin/env python3
"""A private, long-polling Telegram bot for Railway trial usage."""
import argparse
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


SERVICE_USAGE_QUERY = '''query ServiceUsage($id: String!, $measurements: [MetricMeasurement!]!) {
  usage(workspaceId: $id, measurements: $measurements, groupBy: [PROJECT_ID, SERVICE_ID], includeDeleted: true) {
    measurement value tags { projectId serviceId }
  }
}'''
PROJECTS_QUERY = '''query ServiceNames($id: String!, $after: String) {
  projects(workspaceId: $id, first: 100, after: $after, includeDeleted: true) {
    edges { node { id name services(first: 100) {
      edges { node { id name deletedAt } } pageInfo { hasNextPage endCursor }
    } } }
    pageInfo { hasNextPage endCursor }
  }
}'''
MORE_SERVICES_QUERY = '''query MoreServiceNames($id: String!, $after: String!) {
  project(id: $id) { services(first: 100, after: $after) {
    edges { node { id name deletedAt } } pageInfo { hasNextPage endCursor }
  } }
}'''


class APIError(Exception):
    pass


# Never display arbitrary server messages, URLs, or request variables in logs.
ERROR_CODES = {"GRAPHQL_PARSE_FAILED", "GRAPHQL_VALIDATION_FAILED", "BAD_USER_INPUT",
               "INTERNAL_SERVER_ERROR", "UNAUTHENTICATED", "FORBIDDEN"}
QUERY_FIELDS = ("createdAt", "customer", "isTrialing", "trialDaysRemaining",
                "remainingUsageCreditBalance", "usage", "includeDeleted", "workspaceId",
                "MetricMeasurement", "BACKUP_USAGE_GB")


def graphql_error_hint(payload):
    """Return only whitelisted diagnostic information; discard raw API errors."""
    if not isinstance(payload, dict) or not isinstance(payload.get("errors"), list):
        return ""
    hints = []
    for item in payload["errors"][:5]:
        if not isinstance(item, dict):
            continue
        extensions = item.get("extensions")
        code = extensions.get("code") if isinstance(extensions, dict) else None
        if isinstance(code, str) and code in ERROR_CODES and code not in hints:
            hints.append(code)
        message = item.get("message")
        if isinstance(message, str):
            if "not authorized" in message.lower() or "unauthorized" in message.lower():
                if "NOT_AUTHORIZED" not in hints:
                    hints.append("NOT_AUTHORIZED")
            for field in QUERY_FIELDS:
                if (f'Cannot query field "{field}"' in message or
                        f'Unknown argument "{field}"' in message or
                        f'Value "{field}" does not exist in' in message or
                        f'Unknown type "{field}"' in message):
                    hint = f"unsupported schema field/type: {field}"
                    if hint not in hints:
                        hints.append(hint)
    return ", ".join(hints)


def request_json(url, payload, headers=None, timeout=15):
    request = Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json", **(headers or {})})
    try:
        with urlopen(request, timeout=timeout) as response:
            result = json.load(response)
    except HTTPError as exc:
        hint = ""
        if url == RAILWAY_URL:
            try:
                hint = graphql_error_hint(json.loads(exc.read(65536)))
            except (ValueError, OSError):
                pass
        raise APIError(f"HTTP {exc.code}" + (f" ({hint})" if hint else "")) from None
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
    result = request_json(RAILWAY_URL, {"query": query, "variables": variables},
                          {"Authorization": f"Bearer {token}", "User-Agent": "railway-status-bot/1.0"})
    if result.get("errors"):
        hint = graphql_error_hint(result)
        raise APIError("Railway GraphQL error" + (f" ({hint})" if hint else ""))
    if not isinstance(result.get("data"), dict):
        raise APIError("Invalid Railway API response")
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


def next_cursor(connection):
    info = connection["pageInfo"]
    if not info["hasNextPage"]:
        return None
    cursor = info["endCursor"]
    if not isinstance(cursor, str) or not cursor:
        raise APIError("Railway pagination cursor is missing")
    return cursor


def service_names(token, workspace_id):
    """Look up service names; never hide costs when names cannot be retrieved."""
    names = {}
    project_cursor = None
    seen_project_cursors = set()
    try:
        while True:
            data = graphql(token, PROJECTS_QUERY, {"id": workspace_id, "after": project_cursor})
            projects = data["projects"]
            for edge in projects["edges"]:
                project = edge["node"]
                services = project["services"]
                seen_service_cursors = set()
                while True:
                    for service_edge in services["edges"]:
                        service = service_edge["node"]
                        names[(project["id"], service["id"])] = (
                            project["name"], service["name"], bool(service.get("deletedAt")))
                    cursor = next_cursor(services)
                    if not cursor:
                        break
                    if cursor in seen_service_cursors:
                        raise APIError("Railway service pagination repeated a cursor")
                    seen_service_cursors.add(cursor)
                    services = graphql(token, MORE_SERVICES_QUERY, {"id": project["id"], "after": cursor})["project"]["services"]
            project_cursor = next_cursor(projects)
            if not project_cursor:
                break
            if project_cursor in seen_project_cursors:
                raise APIError("Railway project pagination repeated a cursor")
            seen_project_cursors.add(project_cursor)
    except (APIError, KeyError, TypeError) as exc:
        # IDs are still displayed for any services that could not be resolved.
        logging.warning("Some Railway service names are unavailable (%s)", type(exc).__name__)
    return names


def service_usage_lines(token, workspace_id):
    data = graphql(token, SERVICE_USAGE_QUERY, {"id": workspace_id, "measurements": MEASUREMENTS})
    rows = data.get("usage")
    if not isinstance(rows, list):
        raise APIError("Invalid Railway service usage response")
    totals = {}
    for row in rows:
        try:
            tags = row["tags"]
            key = (tags.get("projectId"), tags.get("serviceId"))
            if any(value is not None and not isinstance(value, str) for value in key):
                raise TypeError()
            totals[key] = totals.get(key, 0.0) + cost([row])
        except (KeyError, TypeError, AttributeError):
            raise APIError("Invalid Railway service usage tags") from None
    names = service_names(token, workspace_id) if totals else {}
    lines = []
    for (project_id, service_id), amount in sorted(totals.items(), key=lambda item: -item[1]):
        if not service_id:
            label = "Other / unattributed usage"
        else:
            project_name, service_name, deleted = names.get((project_id, service_id),
                (f"Project {project_id or 'unknown'}", f"Service {service_id}", False))
            # Avoid line breaks/control characters in external names, and limit message size.
            project_name = " ".join(str(project_name).split())[:60]
            service_name = " ".join(str(service_name).split())[:60]
            label = f"{project_name} / {service_name}" + (" (deleted)" if deleted else "")
        lines.append(f"• {label}: ${amount:.4f}")
    return lines


def service_section(token, workspace_id):
    try:
        lines = service_usage_lines(token, workspace_id)
    except APIError as exc:
        logging.warning("Railway service usage is unavailable: %s", exc)
        return "\n\n🧩 Services (current billing period): Unavailable"
    if not lines:
        return "\n\n🧩 Services (current billing period): No metered usage yet"
    # Leave room for the rest of the report and Telegram's 4096-character limit.
    selected = []
    length = 0
    for line in lines:
        # Telegram measures text in UTF-16 code units.
        line_length = len((line + "\n").encode("utf-16-le")) // 2
        if length + line_length > 2400:
            break
        selected.append(line)
        length += line_length
    remaining = len(lines) - len(selected)
    if remaining:
        selected.append(f"… and {remaining} more (not shown)")
    return "\n\n🧩 Services (current billing period, estimated):\n" + "\n".join(selected)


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
            f"📊 Average per 24 hours: {money(avg)}"
            + service_section(token, workspace_id) + "\n\n"
            "ℹ️ UTC; week starts Monday. Average uses up to the last 7 days. "
            "Usage and runway are estimates; trial ends when time or credit runs out.")


def authorized_command(update, user_id):
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    text = message.get("text") or ""
    if chat.get("type") != "private" or chat.get("id") != user_id or sender.get("id") != user_id:
        return None
    command = text.strip().split(maxsplit=1)[0:1]
    if command and command[0] in ("/start", "/usage", "/help"):
        return command[0]
    return None


def configuration(once=False):
    required = ["RAILWAY_API_TOKEN", "RAILWAY_WORKSPACE_ID"]
    if not once:
        required += ["TELEGRAM_BOT_TOKEN", "TELEGRAM_USER_ID"]
    config = {key: os.environ.get(key, "").strip() for key in required}
    missing = [key for key, value in config.items() if not value]
    if missing:
        raise SystemExit("Missing environment variables: " + ", ".join(missing))
    if not once:
        try:
            config["TELEGRAM_USER_ID"] = int(config["TELEGRAM_USER_ID"])
            if config["TELEGRAM_USER_ID"] <= 0:
                raise ValueError()
        except ValueError:
            raise SystemExit("TELEGRAM_USER_ID must be a positive numeric Telegram user ID") from None
    return config


def main():
    parser = argparse.ArgumentParser(description="Private Railway usage Telegram bot")
    parser.add_argument("--once", action="store_true", help="print one report without Telegram")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = configuration(once=args.once)
    if args.once:
        try:
            print(report(config["RAILWAY_API_TOKEN"], config["RAILWAY_WORKSPACE_ID"]))
        except APIError as exc:
            raise SystemExit(f"Could not fetch Railway report: {exc}") from None
        return
    user_id = config["TELEGRAM_USER_ID"]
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
                command = authorized_command(update, user_id)
                if not command:
                    continue
                if command == "/help":
                    text = "🚂 /start or /usage — Railway usage report\n❓ /help — show this message"
                else:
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
