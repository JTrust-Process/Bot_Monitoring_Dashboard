"""Synthetic poll sequences. The harness replaces all clients, storage and actions."""
import os
import runpy
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

suite = runpy.run_path(str(Path(__file__).with_name("round.py")))
h, now, fixtures, configs = (suite[k] for k in ("h", "N", "d", "cfgs"))
cleanup = h.mark_stuck_runs_abandoned


class Sequences(fixtures["Offline"]):
    read = suite["Cases"].read

    def league(self, label, seconds=0, health="healthy"):
        self.check.return_value = fixtures["status"](state="healthy")
        self.registry = [dict(bot_id="fund", expected_cadence_minutes=60)]
        row = fixtures["row"](last_run_status=label, health=health)
        row["last_heartbeat_at"] = (now + timedelta(seconds=seconds)).isoformat()
        self.statuses = [row]
        return h.check_league_bots(now).bots[0]

    def test_normal_cycle(self):
        for label in ("success", "running", "started", "running", "success"):
            self.league(label)
            h.main()
        self.assertEqual(self.post.call_count, 0)
        self.assertEqual(self.state["League/fund"]["status"], "healthy")

    def test_league_pending_preserves_down(self):
        for label, expected, calls in [
            ("failed", "down", 1), ("running", "down", 1),
            ("started", "down", 1), ("success", "healthy", 2),
            ("running", "healthy", 2), ("success", "healthy", 2)
        ]:
            self.league(label)
            h.main()
            self.assertEqual(self.state["League/fund"]["status"], expected)
            self.assertEqual(self.post.call_count, calls)

    def test_active_negative_controls(self):
        self.assertEqual(self.league("running", -86400).status, "down")
        self.assertEqual(self.league("running", health="down").status, "down")
        self.assertEqual(self.league("running", health="degraded").status, "degraded")
        self.assertEqual(self.league("running", 31).status, "degraded")
        self.assertEqual(self.league("bogus").status, "degraded")

    def test_completed_behind_running(self):
        with patch.object(h, "check_league_bots", return_value=h.LeagueResult("success", [])):
            for i, cfg in enumerate(configs[:2]):
                with self.subTest(bot=cfg.name):
                    self.post.reset_mock()
                    h.BOTS = [cfg]
                    good = "completed" if cfg.name == "Crypto" else "success"
                    for rows, age, code, calls, acknowledged in [
                        (["failed"], 6, 204, 1, "down"),
                        (["started"], 5, 204, 1, "down"),
                        (["running", "failed", good], 4, 204, 1, "down"),
                        (["running", "running", good, "failed"], 1, 400, 2, "down"),
                        (["running", good, "failed"], 1, 204, 3, "healthy"),
                        (["running", good], 1, 204, 3, "healthy"),
                        ([good], 0, 204, 3, "healthy")
                    ]:
                        self.check.return_value = self.read(rows, age, idx=i)
                        self.post.return_value = fixtures["response"](code)
                        h.main()
                        self.assertEqual(self.post.call_count, calls)
                        self.assertEqual(self.state[cfg.name]["notified_status"], acknowledged)

    def test_repeated_active_polls(self):
        cfg = configs[0]
        h.BOTS = [cfg]
        with patch.object(h, "check_league_bots", return_value=h.LeagueResult("success", [])), \
                patch.object(fixtures["Clock"], "now") as clock:
            clock.return_value = now
            self.check.return_value = self.read(["failed"])
            h.main()
            for cycle in range(1, 28):
                poll = now + timedelta(minutes=15 * cycle)
                clock.return_value = poll
                with patch.dict(self.read.__globals__, N=poll):
                    self.check.return_value = self.read(["running", "completed"], age=0)
                self.assertEqual(h.main(), 0)
                self.assertEqual(self.state[cfg.name]["status"], "healthy")
                self.assertEqual(self.post.call_count, 2)

    def test_active_cannot_refresh_stale_success(self):
        cfg = configs[0]
        for rows, age, count in [
            (["running", "success"], cfg.expected_minutes, 0),
            (["running", "unknown", "success"], 1, 0),
            (["running", "success"], 1, None),
            (["running", "success"], -1, 0),
            (["running"] * 50, 0, 0),
        ]:
            with self.subTest(age=age, count=count):
                result = self.read(rows, age, count)
                h.retain_failure(result, {"status": "down"})
                self.assertEqual(result.status, "down")

    def test_clock(self):
        for offset, expected in [(0, "healthy"), (1, "healthy"), (30, "healthy"),
                                 (30.001, "degraded"), (300, "degraded")]:
            with self.subTest(seconds=offset):
                league = self.league("success", offset).status
                # read() replaces the mock client, so restore it between iterations.
                with patch.object(h, "create_client", Mock()):
                    dedicated = self.read(["success"], -offset / 60).status
                    self.assertEqual(self.read(["failed"], -offset / 60).status, "down")
                self.assertEqual((league, dedicated), (expected, expected))

    def test_cleanup(self):
        os.environ.update(URL="mock://local", KEY="mock")
        for count in ("absent", None, False, True, -1, "1", 1.5, 0, 2):
            with self.subTest(count=count):
                q = Mock()
                q.select.return_value = q.eq.return_value = q.lt.return_value = q.update.return_value = q
                q.execute.return_value = (SimpleNamespace() if count == "absent"
                                          else SimpleNamespace(count=count))
                h.create_client.return_value = SimpleNamespace(table=lambda name: q)
                result, _ = cleanup(self.cfg)
                self.assertEqual(q.update.call_count, int(count == 2))
                self.assertEqual(result, 2 if count == 2 else 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
