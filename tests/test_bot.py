import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import bot

UTC = timezone.utc
NOW = datetime(2026, 12, 2, 12, tzinfo=UTC)  # Wednesday


def context(created=None, credit=2, days=10, trial=True):
    return {"workspace": {"name": "Home", "createdAt": bot.iso(created or NOW - timedelta(days=20)),
                          "customer": {"isTrialing": trial, "trialDaysRemaining": days,
                                       "remainingUsageCreditBalance": credit}}}


class Tests(unittest.TestCase):
    def test_private_user_only_and_command(self):
        update = {"message": {"chat": {"type": "private", "id": 42}, "from": {"id": 42}, "text": "/start"}}
        self.assertTrue(bot.authorized_command(update, 42))
        self.assertFalse(bot.authorized_command(update, 43))
        update["message"]["chat"]["type"] = "group"
        self.assertFalse(bot.authorized_command(update, 42))
        update["message"]["chat"]["type"] = "private"
        update["message"]["from"]["id"] = 43
        self.assertFalse(bot.authorized_command(update, 42))
        update["message"]["text"] = ""
        self.assertFalse(bot.authorized_command(update, 42))

    def test_commands_remain_private(self):
        update = {"message": {"chat": {"type": "private", "id": 42}, "from": {"id": 42}, "text": "/usage"}}
        self.assertEqual(bot.authorized_command(update, 42), "/usage")
        update["message"]["text"] = "/help"
        self.assertEqual(bot.authorized_command(update, 42), "/help")
        update["message"]["chat"]["type"] = "group"
        self.assertIsNone(bot.authorized_command(update, 42))
        update["message"]["chat"]["type"] = "private"
        update["message"]["from"]["id"] = 10
        self.assertIsNone(bot.authorized_command(update, 42))

    def test_once_requires_only_railway_configuration(self):
        with patch.dict("os.environ", {"RAILWAY_API_TOKEN": "secret", "RAILWAY_WORKSPACE_ID": "workspace"}, clear=True):
            self.assertEqual(bot.configuration(once=True)["RAILWAY_WORKSPACE_ID"], "workspace")
            with self.assertRaises(SystemExit):
                bot.configuration(once=False)

    def test_main_once_prints_report_without_telegram(self):
        with patch.dict("os.environ", {"RAILWAY_API_TOKEN": "secret", "RAILWAY_WORKSPACE_ID": "workspace"}, clear=True), \
             patch("sys.argv", ["bot.py", "--once"]), patch.object(bot, "report", return_value="report") as report, \
             patch.object(bot, "telegram") as telegram, patch("builtins.print") as output:
            bot.main()
        report.assert_called_once_with("secret", "workspace")
        telegram.assert_not_called()
        output.assert_called_once_with("report")

    def test_graphql_error_hints_are_whitelisted(self):
        payload = {"errors": [{"message": 'Cannot query field "trialDaysRemaining" on type Customer. secret-token',
                               "extensions": {"code": "GRAPHQL_VALIDATION_FAILED"}}]}
        hint = bot.graphql_error_hint(payload)
        self.assertEqual(hint, "GRAPHQL_VALIDATION_FAILED, unsupported schema field/type: trialDaysRemaining")
        self.assertNotIn("secret-token", hint)
        self.assertEqual(bot.graphql_error_hint({"errors": [{"message": "Not Authorized secret-token", "extensions": {"code": "secret-token"}}]}), "NOT_AUTHORIZED")

    def test_railway_http_graphql_validation_diagnostic(self):
        import io
        import json
        from urllib.error import HTTPError
        body = json.dumps({"errors": [{"message": 'Cannot query field "createdAt" on type X', "extensions": {"code": "GRAPHQL_VALIDATION_FAILED"}}]}).encode()
        error = HTTPError(bot.RAILWAY_URL, 400, "secret-token", {}, io.BytesIO(body))
        with patch.object(bot, "urlopen", side_effect=error):
            with self.assertRaises(bot.APIError) as raised:
                bot.graphql("secret-token", "query", {})
        self.assertIn("HTTP 400", str(raised.exception))
        self.assertIn("GRAPHQL_VALIDATION_FAILED", str(raised.exception))
        self.assertNotIn("secret-token", str(raised.exception))

    def test_cost_metric_conversion(self):
        self.assertAlmostEqual(bot.cost([{"measurement": "CPU_USAGE", "value": 43200},
                                         {"measurement": "NETWORK_TX_GB", "value": 2}]), 20.1)
        self.assertEqual(bot.cost([]), 0)
        with self.assertRaises(bot.APIError):
            bot.cost([{"measurement": "CPU_USAGE", "value": float("nan")}])

    def test_windows_average_and_runway(self):
        calls = []
        def usage(token, workspace, start, end):
            calls.append((start, end))
            return [1, 2, 3, 7][len(calls) - 1]
        with patch.object(bot, "graphql", return_value=context()), patch.object(bot, "usage", side_effect=usage):
            result = bot.report("token", "id", NOW)
        self.assertEqual(calls, [(NOW.replace(hour=0), NOW),
                                 (NOW.replace(hour=0) - timedelta(days=1), NOW.replace(hour=0)),
                                 (NOW.replace(hour=0) - timedelta(days=2), NOW),
                                 (NOW - timedelta(days=7), NOW)])
        self.assertIn("🚂 Railway usage — Home", result)
        self.assertIn("💰 Remaining usage credit: $2.0000", result)
        self.assertIn("📊 Average per 24 hours: $1.0000", result)
        self.assertIn("Estimated credit runway: 2.0 days", result)
        self.assertIn("Trial time remaining: 10 days", result)

    def test_new_workspace_and_partial_failure(self):
        with patch.object(bot, "graphql", return_value=context(created=NOW - timedelta(days=2))), \
             patch.object(bot, "usage", side_effect=[1, bot.APIError(), 2, 1]) as usage:
            result = bot.report("token", "id", NOW)
        self.assertEqual(usage.call_args_list[-1].args[2], NOW - timedelta(days=2))
        self.assertIn("Yesterday: Unavailable", result)
        self.assertIn("Average per 24 hours: $0.5000", result)
        self.assertIn("Estimated credit runway: 4.0 days", result)

    def test_no_usage_and_inactive_trial(self):
        with patch.object(bot, "graphql", return_value=context(trial=False)), patch.object(bot, "usage", return_value=0):
            self.assertIn("not currently trialing", bot.report("token", "id", NOW))
        with patch.object(bot, "graphql", return_value=context()), patch.object(bot, "usage", return_value=0):
            self.assertIn("no measurable usage", bot.report("token", "id", NOW))

    def test_http_errors_do_not_expose_token(self):
        from urllib.error import URLError
        with patch.object(bot, "urlopen", side_effect=URLError("secret-token")):
            with self.assertRaises(bot.APIError) as error:
                bot.telegram("secret-token", "getUpdates", {})
            self.assertNotIn("secret-token", str(error.exception))

    def test_http_status_is_reported_without_url_or_response(self):
        from urllib.error import HTTPError
        error = HTTPError("https://api.telegram.org/botsecret-token/getUpdates", 401,
                          "secret-token", {}, None)
        with patch.object(bot, "urlopen", side_effect=error):
            with self.assertRaises(bot.APIError) as raised:
                bot.telegram("secret-token", "getUpdates", {})
        self.assertEqual(str(raised.exception), "HTTP 401")
        self.assertNotIn("secret-token", str(raised.exception))

    def test_graphql_errors_are_not_zero_usage(self):
        with patch.object(bot, "request_json", return_value={"errors": [{"message": "no access"}], "data": {}}):
            with self.assertRaises(bot.APIError):
                bot.graphql("token", "query", {})


if __name__ == "__main__":
    unittest.main()
