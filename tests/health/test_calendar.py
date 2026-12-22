"""Market calendar tests. Offline, with fixed times. Run from the repository root."""
import importlib.util
import json
import os
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

CAL = json.loads(Path(__file__).with_name("market_calendar.json").read_text())


def load():
    # No third-party clients are imported. No ambient credentials are used.
    spec = importlib.util.spec_from_file_location("health_check", "monitor/health_check.py")
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, requests=Obj(Response=object),
                    supabase=Obj(create_client=Mock()), health_check=mod):
        spec.loader.exec_module(mod)
    return mod


h = load()


def utc(day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc)


def weekdays():
    day = date(CAL["years"][0], 1, 1)
    while day.year <= CAL["years"][-1]:
        if day.weekday() < 5:
            yield day
        day += timedelta(days=1)


class Calendar(unittest.TestCase):
    def test_every_weekday(self):
        # 16:30 UTC is 11:30 or 12:30 in New York; 19:00 UTC is 14:00 or 15:00.
        for day in weekdays():
            iso = day.isoformat()
            open_day = iso not in CAL["holidays"]
            with self.subTest(iso):
                self.assertEqual(h.in_market_hours(utc(day, 16, 30)), open_day)
                self.assertEqual(h.in_market_hours(utc(day, 19)),
                                 open_day and iso not in CAL["early_closes"])

    def test_session_edges(self):
        for stamp, expected, why in CAL["moments"]:
            with self.subTest(why):
                now = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                self.assertEqual(h.in_market_hours(now), expected)

    def test_coverage_warning(self):
        for year, warns in ((2027, False), (2028, False), (2029, True)):
            with self.subTest(year), patch("builtins.print") as out:
                h._warn_if_holidays_stale(utc(date(year, 6, 1), 16))
                self.assertEqual(out.called, warns)


class Alerts(unittest.TestCase):
    """Stale bots stay quiet on holidays and are still reported on trading days."""

    def setUp(self):
        self.stock = next(c for c in h.BOTS if c.name == "Stock")
        env = {self.stock.supabase_url_env: "mock://db", self.stock.supabase_key_env: "fixture",
               "LEAGUE_SUPABASE_URL": "mock://db", "LEAGUE_SUPABASE_ANON_KEY": "fixture"}
        stack = patch.dict(os.environ, env, clear=True)
        stack.start()
        self.addCleanup(stack.stop)

    def statuses(self, now):
        old = (now - timedelta(days=3)).isoformat()
        rows = {
            "bot_registry": [dict(bot_id="fund", status="active", expected_cadence_minutes=60)],
            "bot_status": [dict(bot_id="fund", last_heartbeat_at=old, last_run_status="success",
                                health="healthy")],
            "bot_runs": [{self.stock.runs_started_col: old, "status": "success"}],
            "bot_errors": [],
        }

        def table(name):
            query = Mock()
            for step in ("select", "order", "limit", "eq", "lt", "gte"):
                getattr(query, step).return_value = query
            query.execute.return_value = Obj(data=rows[name], count=0, error=None)
            return query

        with patch.object(h, "create_client", return_value=Obj(table=table)):
            league = h.check_league_bots(now)
            league = getattr(league, "bots", league)
            return h.check_bot(self.stock, now).status, [bot.status for bot in league]

    def test_holidays_are_quiet(self):
        for iso in CAL["holidays"]:
            with self.subTest(iso):
                self.assertEqual(self.statuses(utc(date.fromisoformat(iso), 16, 30)),
                                 ("muted", ["muted"]))

    def test_trading_days_still_alert(self):
        for iso in ("2027-01-04", "2027-03-25", "2027-07-06", "2027-12-31", "2028-01-03"):
            with self.subTest(iso):
                self.assertEqual(self.statuses(utc(date.fromisoformat(iso), 16, 30)),
                                 ("down", ["down"]))


if __name__ == "__main__":
    unittest.main()
