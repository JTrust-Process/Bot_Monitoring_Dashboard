"""Offline unittest suite. Run from a checkout with monitor/health_check.py."""
import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

NOW = datetime(2026, 12, 16, 16, tzinfo=timezone.utc)
CONFIG = dict(HEALTH_WEBHOOK_URL="mock://alerts", LEAGUE_SUPABASE_URL="mock://db",
              LEAGUE_SUPABASE_ANON_KEY="fixture")


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


def load():
    # No third-party clients are imported. No ambient credentials are used.
    spec = importlib.util.spec_from_file_location("health_check", "monitor/health_check.py")
    mod = importlib.util.module_from_spec(spec)
    requests = Obj(Response=object, post=Mock(), get=Mock(side_effect=AssertionError))
    with patch.dict(sys.modules, requests=requests, supabase=Obj(create_client=Mock()),
                    health_check=mod):
        spec.loader.exec_module(mod)
    return mod


def response(code=204):
    return Obj(status_code=code, text="fixture")


def status(name="demo", state="degraded"):
    return h.BotStatus(name, state, NOW, 0, 0, 0)


def row(name="fund", **kw):
    kw.setdefault("last_run_status","success")
    return dict(bot_id=name, last_heartbeat_at=NOW.isoformat(), **kw)


h = load()
read_state, write_state = h.load_status_state, h.save_status_state


class Offline(unittest.TestCase):
    def setUp(self):
        stack = patch.dict(os.environ, CONFIG, clear=True)
        stack.start()
        self.addCleanup(stack.stop)
        self.state = {}
        self.cfg = h.BotConfig("demo", "URL", "KEY", 15, False)
        self.registry = []
        self.statuses = []
        self.post = Mock(return_value=response())
        self.ping = Mock()
        self.check = Mock(return_value=status())
        self.restart = Mock(side_effect=AssertionError("unexpected recovery action"))
        self.activity = Mock(return_value=None)

        def query(table):
            value = {"bot_registry": self.registry, "bot_status": self.statuses}[table]
            if isinstance(value, Exception):
                raise value
            return Obj(data=value)

        client = Obj(table=lambda table: Obj(select=lambda _: Obj(execute=lambda: query(table))))
        attrs = patch.multiple(
            h, datetime=Clock, BOTS=[self.cfg], create_client=Mock(return_value=client),
            requests=Obj(post=self.post, get=Mock(side_effect=AssertionError)),
            time_module=Obj(sleep=Mock()), check_bot=self.check, ping_deadman=self.ping,
            check_low_activity=self.activity, trigger_workflow_dispatch=self.restart,
            mark_stuck_runs_abandoned=self.restart,
            load_status_state=lambda: json.loads(json.dumps(self.state)),
            save_status_state=self.save)
        attrs.start()
        self.addCleanup(attrs.stop)

    def save(self, value):
        self.state = json.loads(json.dumps(value))

    def tearDown(self):
        self.restart.assert_not_called()
        h.requests.get.assert_not_called()


class Reproduction(Offline):
    def test_rejected_alert_must_retry(self):
        self.post.return_value = response(400)
        h.main()
        stamp = self.state["demo"].get("last_alert_at")
        h.main()
        self.assertEqual((stamp, self.post.call_count), (None, 2))

    def test_registry_failure_must_not_report_complete(self):
        self.check.return_value = status(state="healthy")
        self.registry = RuntimeError("synthetic read failed")
        result = h.main()
        self.assertEqual((result, self.ping.call_count), (1, 0))


class Controls(Offline):
    def test_successful_alert_muted_cooldown_then_recovery(self):
        h.main()
        h.main()
        self.assertEqual(self.post.call_count, 1)
        self.check.return_value = status(state="muted")
        h.main()
        self.assertEqual(self.state["demo"]["status"], "degraded")
        self.check.return_value = status(state="healthy")
        h.main()
        h.main()
        self.assertEqual(self.post.call_count, 2)
        self.assertIsNone(self.state["demo"]["last_alert_at"])

    def test_exact_boundary_and_legacy_cache(self):
        for minutes, expected in [(359, False), (360, True)]:
            old = dict(status="down", last_alert_at=(NOW-timedelta(minutes=minutes)).isoformat())
            self.assertEqual(h.should_alert(old, status(), NOW)[0], expected)
        self.assertTrue(h.should_alert(dict(status="down", last_alert_at="bad"), status(), NOW)[0])

    def test_normal_empty_registry(self):
        self.check.return_value = status(state="healthy")
        self.assertEqual(h.main(), 0)
        self.ping.assert_called_once()
        self.post.assert_not_called()

    def test_down_is_still_nonzero_after_full_pass(self):
        self.check.return_value = status(state="down")
        self.assertEqual(h.main(), 1)
        self.ping.assert_called_once()

    def test_optional_league_disabled(self):
        os.environ.clear()
        self.check.return_value = status(state="healthy")
        self.assertEqual(h.main(), 0)
        h.create_client.assert_not_called()

    def test_registry_exclusions_and_market_mute(self):
        self.registry = [dict(bot_id="fund"), dict(bot_id="old", status="disabled"),
                         dict(bot_id="k", status="killed"), dict(bot_id="stock_momentum_v1"),
                         dict(bot_id="crypto_ema_atr_v1")]
        self.statuses = [row(last_run_status="failed")]
        self.check.return_value = status(state="healthy")
        with patch.object(h, "in_market_hours", return_value=False):
            self.assertEqual(h.main(), 0)
            self.post.assert_not_called()
        self.assertEqual(h.main(), 1)
        self.assertEqual(set(self.state), {"demo", "League/fund"})

    def test_retry_budget_then_success(self):
        self.post.side_effect = [response(503), TimeoutError(), response(200)]
        h.main()
        h.main()
        self.assertEqual(self.post.call_count, 3)
        self.assertEqual(h.time_module.sleep.call_count, 2)

    def test_restart_refuses_incomplete_history(self):
        self.cfg.restart_enabled = True
        current = status(state="down")
        current.runs_query_failed = True
        current.minutes_since_run = None
        self.assertFalse(h.should_attempt_restart({}, current, NOW, self.cfg)[0])


class Delivery(Offline):
    def test_exhausted_then_recovered_transport(self):
        for error in (TimeoutError(), response(503)):
            with self.subTest(error=type(error).__name__):
                self.post.reset_mock()
                self.state = {}
                self.post.side_effect = [error] * 6 + [response()]
                self.assertEqual([h.main() for _ in range(4)], [1, 1, 0, 0])
                self.assertEqual(self.post.call_count, 7)
                self.assertEqual(self.state["demo"]["last_alert_at"], NOW.isoformat())

    def test_missing_webhook_no_cooldown_or_phantom_recovery(self):
        os.environ.pop("HEALTH_WEBHOOK_URL")
        self.assertEqual(h.main(), 1)
        self.assertEqual(self.state["demo"]["status"], "degraded")
        self.assertIsNone(self.state["demo"].get("last_alert_at"))
        self.ping.assert_not_called()
        os.environ.update(CONFIG)
        self.check.return_value = status(state="healthy")
        self.assertEqual(h.main(), 0)
        self.post.assert_not_called()

    def test_recovery_failure_retries_without_repeating_success(self):
        self.post.side_effect = [response(), response(429), response(403), response(202)]
        h.main()
        self.check.return_value = status(state="healthy")
        for _ in range(2):
            self.assertEqual(h.main(), 1)
            self.assertEqual(self.state["demo"]["status"], "healthy")
            self.assertEqual(self.state["demo"]["last_alert_at"], NOW.isoformat())
        self.assertEqual(h.main(), 0)
        self.assertIsNone(self.state["demo"]["last_alert_at"])
        h.main()
        self.assertEqual(self.post.call_count, 4)
        for call in self.post.call_args_list[1:]:
            self.assertIn("Recovered", call.kwargs["json"]["embeds"][0]["title"])

    def test_mixed_batch_preserves_prior_receipts_and_recovery_metadata(self):
        old = (NOW-timedelta(hours=8)).isoformat()
        self.state = {"demo": dict(status="down", last_alert_at=old, panic_mode=True),
                      "League/fund": dict(status="down", last_alert_at=old)}
        self.registry, self.statuses = [dict(bot_id="fund")], [row()]
        self.post.side_effect = [response(400), response(), response()]
        self.assertEqual(h.main(), 1)
        self.assertTrue(self.state["demo"]["panic_mode"])
        self.assertEqual(self.state["demo"]["last_alert_at"], old)
        self.assertIsNone(self.state["League/fund"]["last_alert_at"])
        self.assertEqual(h.main(), 0)
        self.assertEqual(self.post.call_count, 3)

    def test_redirect_does_not_acknowledge_batch(self):
        self.post.return_value = response(302)
        self.assertEqual(h.main(), 1)
        self.assertFalse(self.post.call_args.kwargs["allow_redirects"])
        self.assertIsNone(self.state["demo"].get("last_alert_at"))

    def test_same_batch_two_members_retry_together(self):
        self.registry, self.statuses = [dict(bot_id="fund")], [row(last_run_status="warning")]
        self.post.side_effect = [response(400), response()]
        self.assertEqual(h.main(), 1)
        self.assertTrue(all(not v.get("last_alert_at") for v in self.state.values()))
        self.assertEqual(h.main(), 0)
        self.assertEqual(len(self.post.call_args.kwargs["json"]["embeds"][0]["fields"]), 2)
        self.assertEqual(self.post.call_count, 2)
        self.assertTrue(all(v["last_alert_at"] for v in self.state.values()))

    def test_low_activity_delivery_has_own_cooldown(self):
        self.activity.return_value = 10
        self.check.return_value = status(state="healthy")
        self.post.side_effect = [response(400), response()]
        self.assertEqual(h.main(), 1)
        self.assertNotIn("last_low_activity_alert", self.state["demo"])
        self.assertEqual(h.main(), 0)
        self.assertEqual(h.main(), 0)
        self.assertEqual(self.post.call_count, 2)



    def test_timestamp_reflects_acknowledgment_not_pass_start(self):
        class SlowClock(Clock):
            @classmethod
            def now(cls, tz=None):
                return NOW + timedelta(seconds=20 if self.post.called else 0)
        with patch.object(h, "datetime", SlowClock):
            h.main()
        self.assertEqual(self.state["demo"]["last_alert_at"], (NOW + timedelta(seconds=20)).isoformat())

    def test_real_json_cache_round_trip_in_private_directory(self):
        with tempfile.TemporaryDirectory() as folder, patch.multiple(
                h, STATE_FILE=str(Path(folder) / "state.json"),
                            load_status_state=read_state, save_status_state=write_state):
            self.post.side_effect = [response(400), response()]
            self.assertEqual(h.main(), 1)
            self.assertIsNone(read_state()["demo"].get("last_alert_at"))
            self.assertEqual(h.main(), 0)
            self.assertEqual(h.main(), 0)
            self.assertEqual(self.post.call_count, 2)
            self.assertEqual(read_state()["demo"]["notified_status"], "degraded")


class Collection(Offline):
    def setUp(self):
        super().setUp()
        self.check.return_value = status(state="healthy")

    def test_optional_and_incomplete_configuration(self):
        os.environ.clear()
        self.assertEqual(h.check_league_bots(NOW).outcome, "unavailable")
        os.environ["LEAGUE_SUPABASE_URL"] = "mock://db"
        self.assertEqual(h.check_league_bots(NOW).outcome, "failed")
        self.assertEqual(h.main(), 1)
        self.ping.assert_not_called()
        h.create_client.assert_not_called()

    def test_registry_vs_empty_vs_failure(self):
        self.assertEqual(h.check_league_bots(NOW).outcome, "success")
        for value in (None, {}, [None], RuntimeError("fixture")):
            with self.subTest(value=value):
                self.registry = value
                self.assertEqual(h.check_league_bots(NOW).outcome, "failed")
        h.create_client.side_effect = OSError()
        self.assertEqual(h.main(), 1)
        self.post.assert_not_called()

    def test_repeated_status_failure_then_genuine_recovery(self):
        old = dict(status="down", last_alert_at=NOW.isoformat())
        self.state = {"League/fund": old.copy()}
        self.registry = [dict(bot_id="fund")]
        for bad in (TimeoutError(), None, [], [row(), row()], [dict(bot_id="fund", last_heartbeat_at="invalid")]):
            self.statuses = bad
            self.assertEqual(h.check_league_bots(NOW).outcome, "partial")
            self.assertEqual(h.main(), 1)
            self.assertEqual(self.state["League/fund"], old)
        self.ping.assert_not_called()
        self.post.assert_not_called()
        self.statuses = [row()]
        self.assertEqual(h.main(), 0)
        self.ping.assert_called_once()
        self.post.assert_called_once()
        self.assertIn("Recovered", self.post.call_args.kwargs["json"]["embeds"][0]["title"])

    def test_valid_sibling_survives_invalid_row(self):
        self.registry = [dict(bot_id="fund"), dict(bot_id="missing"), None]
        self.statuses = [row(last_run_status="warning")]
        result = h.check_league_bots(NOW)
        self.assertEqual(result.outcome, "partial")
        self.assertEqual([s.name for s in result.bots], ["League/fund"])
        self.assertEqual(h.main(), 1)
        self.post.assert_called_once()
        self.assertNotIn("League/missing", self.state)
        self.assertEqual(self.state["League/fund"]["status"], "degraded")
        self.ping.assert_not_called()

    def test_other_checks_continue_during_outage(self):
        self.registry = TimeoutError()
        self.check.return_value = status()
        self.assertEqual(h.main(), 1)
        self.post.assert_called_once()
        self.assertEqual(self.state["demo"]["last_alert_at"], NOW.isoformat())
        self.registry = []
        self.assertEqual(h.main(), 0)
        self.post.assert_called_once()

    def test_explicit_null_heartbeat_is_muted(self):
        self.registry = [dict(bot_id="fund")]
        self.statuses = [dict(bot_id="fund", last_heartbeat_at=None)]
        result = h.check_league_bots(NOW)
        self.assertEqual((result.outcome, result.bots[0].status), ("success", "muted"))
        self.assertEqual(h.main(), 0)
        self.post.assert_not_called()

    def test_cadence_thresholds(self):
        self.registry = [dict(bot_id="fund", expected_cadence_minutes=15)]
        for age, expected in [(35, "healthy"), (36, "degraded"), (50, "degraded"), (51, "down")]:
            stamp = (NOW-timedelta(minutes=age)).isoformat()
            self.statuses = [dict(bot_id="fund", last_heartbeat_at=stamp,last_run_status="success")]
            self.assertEqual(h.check_league_bots(NOW).bots[0].status, expected)



    def test_missing_heartbeat_column_is_not_an_explicit_null(self):
        self.registry = [dict(bot_id="fund")]
        self.statuses = [dict(bot_id="fund")]
        self.assertEqual(h.check_league_bots(NOW).outcome, "partial")
        self.assertEqual(h.main(), 1)
        self.post.assert_not_called()

    def test_error_response_cannot_become_empty_success(self):
        bad_result = Obj(data=[], error="synthetic")
        h.create_client.return_value.table = lambda _: Obj(select=lambda _: Obj(execute=lambda: bad_result))
        self.assertEqual(h.check_league_bots(NOW).outcome, "failed")

    def test_reads_after_failed_recovery_do_not_erase_pending_transition(self):
        self.registry = [dict(bot_id="fund")]
        self.statuses = [row(last_run_status="warning")]
        self.post.side_effect = [response(), response(400), response()]
        self.assertEqual(h.main(), 0)
        self.statuses = [row()]
        self.assertEqual(h.main(), 1)
        self.statuses = TimeoutError()
        self.assertEqual(h.main(), 1)
        self.assertEqual(self.post.call_count, 2)
        self.statuses = [row()]
        self.assertEqual(h.main(), 0)
        self.assertEqual(self.post.call_count, 3)
        self.assertIsNone(self.state["League/fund"]["last_alert_at"])


class Concurrent(Offline):
    def overlap(self, code):
        entered, started, release = (threading.Event() for _ in range(3))

        def send(*args, **kwargs):
            if not entered.is_set():
                entered.set()
                if not release.wait(5):
                    raise AssertionError("blocked fixture")
                return response(code)
            return response()

        def second():
            started.set()
            return h.main()

        self.post.side_effect = send
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(h.main)
            self.assertTrue(entered.wait(5))
            other = pool.submit(second)
            self.assertTrue(started.wait(5))
            try:
                self.assertFalse(other.done())
            finally:
                release.set()
            return first.result(5), other.result(5)

    def test_overlap_acknowledged_once(self):
        self.assertEqual(self.overlap(204), (0, 0))
        self.assertEqual(self.post.call_count, 1)

    def test_overlap_retry_after_rejection(self):
        self.assertEqual(self.overlap(400), (1, 0))
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(self.state["demo"]["last_alert_at"], NOW.isoformat())

    def test_concurrent_reads_isolate_results(self):
        barrier = threading.Barrier(2)

        def client(*args):
            index = barrier.wait(5)
            if index:
                raise RuntimeError("synthetic outage")
            return Obj(table=lambda _: Obj(select=lambda _: Obj(execute=lambda: Obj(data=[]))))

        h.create_client.side_effect = client
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(h.check_league_bots, [NOW, NOW]))
        self.assertCountEqual([r.outcome for r in results], ["success", "failed"])


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
