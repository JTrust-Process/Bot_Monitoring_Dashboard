"""
bot-health-monitor / health_check.py

Reads run/error data from both bots' Supabase projects and pings Discord
when a bot is down or degraded. De-duplicates alerts so a stuck bot doesn't
spam every cooldown cycle.

State:
  status_state.json — persisted via GHA cache; remembers last-known status
                      per bot so we only ping on transitions and at most
                      every COOLDOWN_HOURS while still in a bad state.

Run cadence:
  This workflow runs every 15 minutes (cron: 8,23,38,53 * * * *).
  Crypto bot expected cadence: every 15 min, 24/7
  Stock bot  expected cadence: every 1 hour, market hours only (NYSE)

Recovery behaviour:
  Auto-restart and stuck-run cleanup are DISABLED by default. They require
  explicit opt-in via BotConfig.restart_enabled / cleanup_stuck_enabled
  AND the GH_PAT_BOT_RESTART secret (for restart) or service-role write
  access (for stuck-run cleanup). See issues #3 / #10 in the audit.
"""

import json
from pathlib import Path
import os
import sys
from threading import Lock
import time as time_module
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal, Optional, Tuple
from zoneinfo import ZoneInfo

import requests
from supabase import create_client


# ── Config ────────────────────────────────────────────────────────────────────

STATE_FILE     = "status_state.json"
COOLDOWN_HOURS = 6  # max alert frequency while bot stays in same bad state

# Grace after a bot's first scheduled run of the day before we expect a row
# to exist. Covers cron jitter plus the bot's own runtime. See
# BotConfig.active_utc_window_min.
FIRST_RUN_GRACE_MIN = 10

# ── Error / stuck-run thresholds ─────────────────────────────────────────────
# Tuned for current GitHub Actions cron reliability (15–60 min drift is normal).
ERRORS_6H_DEGRADED  = 2
ERRORS_6H_DOWN      = 5
STUCK_RUN_MINUTES   = 60   # was 30 — too tight for hourly stock bot

# ── Recovery rate limits ──────────────────────────────────────────────────────
MIN_MINUTES_BETWEEN_RESTARTS = 60      # min gap between auto-restarts per bot
PANIC_RESTART_THRESHOLD       = 3       # restarts in 24h that triggers panic mode
PANIC_WINDOW_HOURS            = 24

# ── Stock market hours (NYSE) ─────────────────────────────────────────────────
NY               = ZoneInfo("America/New_York")
MARKET_OPEN_NY   = time(9, 30)
MARKET_CLOSE_NY  = time(16, 0)

# NYSE full-day closures. Source: NYSE official holiday schedule.
#
# MAINTENANCE: covers only the years enumerated below. Once the calendar
# passes them the set silently stops matching, holidays get treated as
# ordinary trading days, and this script sends a false "down" alert on
# Christmas. `_warn_if_holidays_stale()` makes that visible instead of
# letting it rot quietly. Keep in sync with
# dashboard/components/HealthDashboard.jsx.
NYSE_HOLIDAYS = {
    date(2026, 1, 1),    # New Year's Day
    date(2026, 1, 19),   # MLK Day
    date(2026, 2, 16),   # Presidents' Day
    date(2026, 4, 3),    # Good Friday
    date(2026, 5, 25),   # Memorial Day
    date(2026, 6, 19),   # Juneteenth
    date(2026, 7, 3),    # Independence Day (observed)
    date(2026, 9, 7),    # Labor Day
    date(2026, 11, 26),  # Thanksgiving
    date(2026, 12, 25),  # Christmas
    date(2027, 1, 1),    # New Year's Day
    date(2027, 1, 18),   # MLK Day
    date(2027, 2, 15),   # Presidents' Day
    date(2027, 3, 26),   # Good Friday
    date(2027, 5, 31),   # Memorial Day
    date(2027, 6, 18),   # Juneteenth (observed)
    date(2027, 7, 5),    # Independence Day (observed)
    date(2027, 9, 6),    # Labor Day
    date(2027, 11, 25),  # Thanksgiving
    date(2027, 12, 24),  # Christmas (observed)
    # New Year's Day 2028 is a Saturday and is not observed on a weekday.
    date(2028, 1, 17),   # MLK Day
    date(2028, 2, 21),   # Presidents' Day
    date(2028, 4, 14),   # Good Friday
    date(2028, 5, 29),   # Memorial Day
    date(2028, 6, 19),   # Juneteenth
    date(2028, 7, 4),    # Independence Day
    date(2028, 9, 4),    # Labor Day
    date(2028, 11, 23),  # Thanksgiving
    date(2028, 12, 25),  # Christmas
}

# NYSE 1:00pm ET early closes. Same maintenance caveat as NYSE_HOLIDAYS —
# _warn_if_holidays_stale() covers both since it derives its year set from
# the union.
#
# Previously unmodelled: both surfaces treated the session as a fixed
# 9:30-16:00 every trading day, so on these afternoons the bot's cron kept
# firing through 20:17 UTC while the exchange was shut, and 13:00-16:00 ET
# was still counted as a live session. Lower frequency than the morning gap,
# but it lands on days you are least likely to be watching.
NYSE_EARLY_CLOSE = {
    date(2026, 11, 27): time(13, 0),  # day after Thanksgiving
    date(2026, 12, 24): time(13, 0),  # Christmas Eve
    date(2027, 11, 26): time(13, 0),  # day after Thanksgiving
    date(2028, 7, 3): time(13, 0),    # day before Independence Day
    date(2028, 11, 24): time(13, 0),  # day after Thanksgiving
}


@dataclass
class BotConfig:
    name:                  str    # e.g. "Crypto" / "Stock"
    supabase_url_env:      str    # env var holding the URL
    supabase_key_env:      str    # env var holding the anon key
    expected_minutes:      int    # max minutes between runs before "degraded"
    market_hours_only:     bool   # if True, suppress alerts outside market hours
    # (first_run, last_run) as MINUTES past UTC midnight for the bot's own
    # cron. None means 24/7.
    #
    # Checked separately from market_hours_only because the two do not
    # coincide: the NYSE opens 13:30 UTC while the stock bot's first run is
    # 14:17, and that gap fired a false "down" Discord alert every trading
    # morning (market open -> suppression off, newest run ~17h old from
    # yesterday's close, well past expected_minutes * 2).
    #
    # MINUTES, not hours (corrected 2026-07-25). An earlier fix used
    # (14, 21) at hour granularity, so the window opened at 14:00 — before
    # the 14:17 run. This monitor polls at :08/:23/:38/:53, so the 14:08
    # check still alerted "down" and the 14:23 check then sent "Recovered".
    # A red 🚨 followed 15 minutes later by a green ✅, every weekday, eight
    # months a year. That is the alert-fatigue failure mode: the channel
    # trains you to ignore it.
    active_utc_window_min: Optional[Tuple[int, int]] = None
    # Schema differences between bots — column names + table names vary
    runs_table:            str = "bot_runs"
    errors_table:          str = "bot_errors"
    runs_started_col:      str = "started_at"   # bot_runs: when did the run start
    runs_status_col:       str = "status"        # bot_runs: status column
    runs_running_val:      str = "running"       # value indicating in-flight run
    errors_ts_col:         str = "created_at"   # bot_errors: when was error logged
    # ── Recovery configuration (OFF by default; see audit #3 / #10) ──
    bot_repo_owner:        str = ""             # GitHub owner of the bot's repo
    bot_repo_name:         str = ""             # repo name with the workflow
    bot_workflow_file:     str = ""             # workflow filename, e.g. "crypto_bot.yml"
    restart_enabled:       bool = False         # require explicit opt-in
    cleanup_stuck_enabled: bool = False         # require explicit opt-in (does UPDATE)
    # ── Optional: Trade activity tracking ──
    trades_table:          Optional[str] = None # e.g. "crypto_trades", or None to skip
    trades_ts_col:         str = "created_at"
    low_activity_days:     int = 7              # alert if no trades in this window


@dataclass
class BotStatus:
    name:                  str
    status:                str                     # "healthy" | "degraded" | "down" | "muted"
    last_run:              Optional[datetime]
    minutes_since_run:     Optional[float]
    errors_6h:             int
    stuck_runs:            int
    reasons:               list[str] = field(default_factory=list)
    # True when the bot_runs query itself failed, as distinct from the bot
    # having no history. Consumed by should_attempt_restart, which must
    # refuse rather than guess when the monitor cannot see run history.
    runs_query_failed:     bool = False
    in_flight: bool = False
    confirmed_success: bool = False

    @property
    def pending(self) -> bool:
        return self.in_flight and not self.confirmed_success


BOTS = [
    BotConfig(
        name="Crypto",
        supabase_url_env="CRYPTO_SUPABASE_URL",
        supabase_key_env="CRYPTO_SUPABASE_ANON_KEY",
        expected_minutes=45,    # 15-min cadence + buffer
        market_hours_only=False,
        active_utc_window_min=None,  # cron "7,22,37,52 * * * *" — genuinely 24/7
        # Crypto bot uses default schema: started_at / created_at
        bot_repo_owner="JTrust-Process",
        bot_repo_name="Crypto_Trading_Bot",
        bot_workflow_file="crypto_bot.yaml",
        restart_enabled=False,        # OFF until explicitly approved
        cleanup_stuck_enabled=False,  # OFF until anon-key write story is verified
        trades_table="crypto_trades",
        # Corrected 2026-08-03. Was "created_at", which does not exist on this
        # table — the column is `timestamp`. The query had been failing on
        # every run since it was written, silently: check_low_activity caught
        # the exception and returned None, the same value it returns for "no
        # trades table configured", so the caller could not tell the
        # difference. The low-activity alert simply did not exist. Surfaced
        # only once that bare except started logging (audit M15).
        trades_ts_col="timestamp",
    ),
    BotConfig(
        name="Stock",
        supabase_url_env="STOCK_SUPABASE_URL",
        supabase_key_env="STOCK_SUPABASE_ANON_KEY",
        expected_minutes=90,    # hourly cadence + buffer
        market_hours_only=True,
        # cron "17 14-20 * * 1-5" — first run 14:17 UTC, last 20:17 UTC.
        active_utc_window_min=(14 * 60 + 17, 20 * 60 + 17),
        # Stock bot has different column names
        runs_started_col="start_time",
        errors_ts_col="timestamp",
        bot_repo_owner="JTrust-Process",
        bot_repo_name="Trading-Bot-Project",
        bot_workflow_file="trading-bot.yml",
        restart_enabled=False,        # OFF until explicitly approved
        cleanup_stuck_enabled=False,  # OFF until anon-key write story is verified
        trades_table="trades",
        # Corrected 2026-08-03 — same silent failure as the crypto bot above.
        # The stock bot writes `timestamp_utc` (see log_trade in bot.py), not
        # `timestamp`.
        trades_ts_col="timestamp_utc",
    ),
]


# ── Status state persistence ──────────────────────────────────────────────────

def load_status_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_status_state(state: dict) -> None:
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


# ── Market hours check ────────────────────────────────────────────────────────

def ping_deadman() -> None:
    """Signal 'the monitor itself completed a full pass'.

    THE PROBLEM THIS SOLVES (H5, added 2026-07-25). Alerting here is
    entirely push-on-bad: Discord receives a message only when something is
    wrong. That means every failure mode of the MONITOR presents as silence,
    and silence is indistinguishable from all-clear:

      * GitHub disables `schedule:` triggers after 60 days of repository
        inactivity — and a quiet period is exactly when you stop looking.
      * A missing HEALTH_WEBHOOK_URL prevents alert delivery.
      * An uncaught exception red-Xes a job in a tab you are not watching.

    A dead-man's switch inverts the signal: an external service expects a
    ping on a schedule and alerts you when one does NOT arrive. Configure
    HEALTH_DEADMAN_URL with a check URL from healthchecks.io, Better Stack,
    Cronitor, or similar (all have free tiers), set its expected period to
    match this workflow's cron, and you will be told when the monitor stops
    running rather than assuming it still is.

    No-op when unset, so this is opt-in and cannot break the existing flow.
    Deliberately called only at the END of main(), after every check has
    completed — pinging earlier would report success for a run that later
    crashed.
    """
    url = os.getenv("HEALTH_DEADMAN_URL", "").strip()
    if not url:
        print("[deadman] HEALTH_DEADMAN_URL not set — no liveness ping sent. "
              "Without it, a monitor that stops running looks identical to "
              "all-clear.")
        return
    try:
        resp = requests.get(url, timeout=10)
        if 200 <= resp.status_code < 300:
            print("[deadman] liveness ping sent")
        else:
            print(f"[deadman] ping returned {resp.status_code}")
    except Exception as e:  # noqa: BLE001 - never fail the run over this
        print(f"[deadman] ping failed: {e}")


def _warn_if_holidays_stale(now_utc: datetime) -> None:
    """Print a loud warning when NYSE_HOLIDAYS no longer covers the current
    year. Deliberately noisy: the failure mode is a false 'down' alert on a
    market holiday, and there is no other signal that the table expired."""
    covered = {d.year for d in NYSE_HOLIDAYS} | {d.year for d in NYSE_EARLY_CLOSE}
    if not covered:
        return
    year = now_utc.astimezone(NY).year
    if year not in covered:
        print(
            f"[health_check] WARNING: NYSE_HOLIDAYS covers "
            f"{sorted(covered)} but it is now {year}. Market holidays will be "
            f"treated as normal trading days and may trigger false 'down' "
            f"alerts. Update this list AND "
            f"dashboard/components/HealthDashboard.jsx."
        )


def in_market_hours(now_utc: datetime) -> bool:
    """
    NYSE regular session: Mon–Fri 9:30–16:00 America/New_York, honouring
    1:00pm early closes. Excludes weekends and NYSE_HOLIDAYS.
    Uses zoneinfo so DST is handled automatically.
    """
    now_ny = now_utc.astimezone(NY)
    if now_ny.weekday() >= 5:  # 5=Sat, 6=Sun
        return False
    today = now_ny.date()
    if today in NYSE_HOLIDAYS:
        return False
    close_t = NYSE_EARLY_CLOSE.get(today, MARKET_CLOSE_NY)
    t = now_ny.time()
    return MARKET_OPEN_NY <= t <= close_t


# ── Per-bot check ─────────────────────────────────────────────────────────────

RULES = json.loads((Path(__file__).resolve().parents[1] / "dashboard/run-status.json").read_text())


def run_label(value):
    return value.strip().lower() if isinstance(value, str) else ""


# Poll time is captured before sequential reads. Allow small clock skew
# and normal collection latency, without extending stale thresholds.
FUTURE_TOLERANCE_SECONDS = 30


def apply_outcome(status, reasons, name, label, age):
    if status == "muted" and label not in RULES["failure"]:
        return status
    if label in RULES["failure"]:
        reasons.append(f"Last run {label}")
        return "down"
    if label not in RULES["success"][name]:
        reasons.append("Last run warning" if label == "warning" else "No confirmed terminal status")
    elif age is None or age < -FUTURE_TOLERANCE_SECONDS / 60:
        reasons.append("Missing or future timestamp")
    else:
        return status
    return "degraded" if status != "down" else status


def retain_failure(result, previous):
    if result.pending and previous.get("status") == "down":
        result.status = "down"
        result.reasons.append("Awaiting a finished run")


def check_bot(cfg: BotConfig, now_utc: datetime) -> BotStatus:
    url = os.getenv(cfg.supabase_url_env)
    key = os.getenv(cfg.supabase_key_env)

    if not url or not key:
        return BotStatus(
            name=cfg.name, status="down",
            last_run=None, minutes_since_run=None,
            errors_6h=0, stuck_runs=0,
            reasons=[f"missing env: {cfg.supabase_url_env} / {cfg.supabase_key_env}"],
        )

    sb = create_client(url, key)

    # Outside the bot's own cron window there is nothing to be late for.
    # Separate from the market-hours check below — see
    # BotConfig.active_utc_window_min for why conflating them produced a
    # daily false alert.
    #
    # Window opens at first_run + grace (nothing can be late before the first
    # run has had a chance to land) and closes at last_run + expected_minutes
    # (after which the bot is legitimately finished for the day).
    if cfg.active_utc_window_min is not None:
        start_m, end_m = cfg.active_utc_window_min
        now_m = now_utc.hour * 60 + now_utc.minute
        open_m = start_m + FIRST_RUN_GRACE_MIN
        close_m = end_m + cfg.expected_minutes
        if not (open_m <= now_m <= close_m):
            def _hhmm(m: int) -> str:
                return f"{(m // 60) % 24:02d}:{m % 60:02d}"
            return BotStatus(
                name=cfg.name, status="muted",
                reasons=[f"outside scheduled window "
                         f"({_hhmm(open_m)}-{_hhmm(close_m)} UTC)"],
                last_run=None, minutes_since_run=None,
                errors_6h=0, stuck_runs=0,
            )

    # If outside market hours and bot is market-hours-only, mute the check
    if cfg.market_hours_only and not in_market_hours(now_utc):
        return BotStatus(
            name=cfg.name, status="muted",
            last_run=None, minutes_since_run=None,
            errors_6h=0, stuck_runs=0,
            reasons=["outside market hours — checks suppressed"],
        )

    reasons: list[str] = []
    runs_query_failed   = False
    errors_query_failed = False
    stuck_query_failed  = False

    # Last started run
    terminal_stamp = None
    latest_status = None
    in_flight = False
    last_run_dt: Optional[datetime] = None
    minutes_since: Optional[float]  = None
    try:
        runs = sb.table(cfg.runs_table).select(
            f"{cfg.runs_started_col}, {cfg.runs_status_col}"
        ).order(cfg.runs_started_col, desc=True).limit(RULES["window"]).execute()
        if runs.data and isinstance(runs.data, list) and isinstance(runs.data[0], dict):
            # Only skip explicit active rows. Unknown outcomes cannot expose older success.
            for row in runs.data:
                latest_status = run_label(row.get(cfg.runs_status_col)) if isinstance(row, dict) else ""
                if latest_status not in RULES["active"]:
                    if isinstance(row, dict):
                        terminal_stamp = row.get(cfg.runs_started_col)
                    break
                in_flight = True
            ts = runs.data[0].get(cfg.runs_started_col)
            if isinstance(ts, str):
                last_run_dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                minutes_since = (now_utc - last_run_dt).total_seconds() / 60.0
    except Exception as e:
        runs_query_failed = True
        reasons.append(f"{cfg.runs_table} query failed: {e}")

    # Stuck runs: status=running for > STUCK_RUN_MINUTES
    stuck_count = 0
    try:
        stuck_threshold = (now_utc - timedelta(minutes=STUCK_RUN_MINUTES)).isoformat()
        stuck = sb.table(cfg.runs_table).select(
            f"id", count="exact"
        ).eq(cfg.runs_status_col, cfg.runs_running_val).lt(
            cfg.runs_started_col, stuck_threshold
        ).execute()
        if type(stuck.count) is not int or stuck.count < 0:
            raise ValueError("missing or invalid exact count")
        stuck_count = stuck.count
    except Exception as e:
        stuck_query_failed = True
        reasons.append(f"stuck-runs query failed: {e}")

    # Errors in last 6h
    errors_6h = 0
    try:
        since = (now_utc - timedelta(hours=6)).isoformat()
        errs = sb.table(cfg.errors_table).select(
            "id", count="exact"
        ).gte(cfg.errors_ts_col, since).execute()
        if type(errs.count) is not int or errs.count < 0:
            raise ValueError("missing or invalid exact count")
        errors_6h = errs.count
    except Exception as e:
        errors_query_failed = True
        reasons.append(f"{cfg.errors_table} query failed: {e}")

    # ── Determine status ──
    status = "healthy"

    if minutes_since is None:
        status = "down"
        reasons.append("no run history found" if not runs_query_failed
                       else "last run unknown (query failed)")
    elif minutes_since > cfg.expected_minutes * 2:
        status = "down"
        reasons.append(f"last run {minutes_since:.0f} min ago (expected ≤{cfg.expected_minutes})")
    elif minutes_since > cfg.expected_minutes:
        status = "degraded"
        reasons.append(f"last run {minutes_since:.0f} min ago (expected ≤{cfg.expected_minutes})")

    if errors_6h >= ERRORS_6H_DOWN:
        status = "down"
        reasons.append(f"{errors_6h} errors in last 6h (≥{ERRORS_6H_DOWN})")
    elif errors_6h >= ERRORS_6H_DEGRADED and status == "healthy":
        status = "degraded"
        reasons.append(f"{errors_6h} errors in last 6h (≥{ERRORS_6H_DEGRADED})")

    if stuck_count > 0:
        status = "down"
        reasons.append(f"{stuck_count} stuck run(s) > {STUCK_RUN_MINUTES} min old")

    # Dedicated runs tables use different terminal labels. Keep age and
    # stuck-run severity, including the existing policy for in-flight runs.
    if cfg.name in ("Stock", "Crypto") and last_run_dt is not None:
        status = apply_outcome(status, reasons, cfg.name, latest_status, minutes_since)

        if in_flight and status == "healthy":
            # The first non-active row is a success. Validate its own start
            # time so a new start cannot refresh stale or malformed evidence.
            try:
                finished_start = datetime.fromisoformat(terminal_stamp.replace("Z", "+00:00"))
                age = (now_utc - finished_start).total_seconds() / 60
                if finished_start > last_run_dt or age > cfg.expected_minutes:
                    raise ValueError
            except (AttributeError, TypeError, ValueError, OverflowError):
                status = "degraded"
                reasons.append("Missing, unordered or stale completed run timestamp")

    # Fail closed on query errors: if a sub-query failed silently, don't claim healthy.
    if (errors_query_failed or stuck_query_failed) and status == "healthy":
        status = "degraded"
        reasons.append("downgraded to degraded: one or more sub-queries failed")

    return BotStatus(
        name=cfg.name, status=status,
        last_run=last_run_dt, minutes_since_run=minutes_since,
        errors_6h=errors_6h, stuck_runs=stuck_count,
        reasons=reasons,
        runs_query_failed=runs_query_failed, in_flight=in_flight,
        confirmed_success=status == "healthy" and latest_status in RULES["success"].get(cfg.name, ()),
    )


# ── Discord ───────────────────────────────────────────────────────────────────

STATUS_EMOJI = {
    "healthy":  "🟢",
    "degraded": "🟡",
    "down":     "🔴",
    "muted":    "⚪",
}
STATUS_COLOR = {
    "healthy":   0x1a6b3c,
    "degraded":  0x92600a,
    "down":      0xc8391a,
    "muted":     0x7a7670,
    "recovered": 0x1a6b3c,
}


def _post_with_retry(url: str, payload: dict, max_attempts: int = 3) -> Optional[requests.Response]:
    """POST a JSON payload with exponential backoff on 5xx / network errors."""
    last_exc: Optional[Exception] = None
    for attempt in range(1, max_attempts + 1):
        try:
            resp = requests.post(url, json=payload, timeout=10, allow_redirects=False)
            # Only the original endpoint can acknowledge this batch.
            if 200 <= resp.status_code < 300:
                return resp
            if 300 <= resp.status_code < 500:
                print(f"[discord] {resp.status_code} (no retry): {resp.text[:200]}")
                return resp
            print(f"[discord] {resp.status_code} on attempt {attempt}: {resp.text[:200]}")
        except Exception as e:
            last_exc = e
            print(f"[discord] attempt {attempt} failed: {e}")
        if attempt < max_attempts:
            time_module.sleep(3 ** (attempt - 1))  # 1s, 3s, 9s
    if last_exc is not None:
        print(f"[discord] giving up after {max_attempts} attempts: {last_exc}")
    return None


def send_discord_alert(webhook: str, statuses: list[BotStatus], event: str) -> bool:
    """True only for an acknowledged alert or recovery batch."""
    if not webhook or not webhook.strip():
        print("[discord] No webhook configured — skipping send")
        return False

    title = "🚨 Bot Health Alert" if event == "alert" else "✅ Bot Recovered"
    color = STATUS_COLOR["down"] if event == "alert" else STATUS_COLOR["recovered"]

    fields = []
    for s in statuses:
        emoji  = STATUS_EMOJI.get(s.status, "❓")
        if s.last_run:
            run_str = s.last_run.strftime("%b %d %H:%M UTC")
            ago     = f"{s.minutes_since_run:.0f}m ago"
        else:
            run_str = "never"
            ago     = "—"
        value = (
            f"**Status:** {emoji} {s.status.upper()}\n"
            f"**Last run:** {run_str} ({ago})\n"
            f"**Errors (6h):** {s.errors_6h}\n"
            f"**Stuck runs:** {s.stuck_runs}\n"
            f"**Notes:** {' · '.join(s.reasons) if s.reasons else 'none'}"
        )
        fields.append({"name": s.name + " Bot", "value": value, "inline": False})

    embed = {
        "title": title,
        "color": color,
        "fields": fields,
        "footer": {"text": f"Bot Health Monitor · {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}"},
    }

    resp = _post_with_retry(webhook, {"embeds": [embed]})
    if resp is not None and 200 <= resp.status_code < 300:
        print(f"[discord] {event} alert sent")
        return True
    return False


# ── De-dup decision logic ─────────────────────────────────────────────────────

def should_alert(prev: dict, current: BotStatus, now_utc: datetime) -> tuple[bool, str]:
    """
    Returns (should_send, event_type).
    event_type: "alert" | "recovered" | ""

    Delivery transitions follow the last acknowledged event, even when a
    newer observation was recorded. Old cache entries use status as before.
    """
    prev_status = prev.get("notified_status", prev.get("status", "healthy"))
    prev_last_alert_iso = prev.get("last_alert_at")

    # Treat unexpected stored values as "healthy" so a bad cache state can't
    # silently swallow a real alert.
    if prev_status not in ("healthy", "degraded", "down"):
        prev_status = "healthy"

    # Never alert on muted state itself
    if current.status == "muted":
        return False, ""

    if current.pending and current.status == "healthy":
        return False, ""
    if prev_status == "degraded" and current.status == "down":
        return True, "alert"

    # Recovery: was bad, now healthy
    if prev_status in ("degraded", "down") and current.status == "healthy":
        return True, "recovered"

    # New bad state: was healthy, now bad
    if prev_status == "healthy" and current.status in ("degraded", "down"):
        return True, "alert"

    # Stayed bad: only alert again if cooldown has passed
    if current.status in ("degraded", "down") and prev_status in ("degraded", "down"):
        if not prev_last_alert_iso:
            return True, "alert"
        try:
            last_alert = datetime.fromisoformat(prev_last_alert_iso)
            hours_since = (now_utc - last_alert).total_seconds() / 3600
            if hours_since >= COOLDOWN_HOURS:
                return True, "alert"
        except Exception:
            return True, "alert"

    return False, ""


# ── Recovery actions ──────────────────────────────────────────────────────────

def trigger_workflow_dispatch(cfg: BotConfig, pat: str) -> tuple[bool, str]:
    """
    Triggers a manual workflow run via GitHub API.
    Returns (success, message).
    """
    if not (cfg.bot_repo_owner and cfg.bot_repo_name and cfg.bot_workflow_file):
        return False, "missing repo/workflow configuration"

    url = (
        f"https://api.github.com/repos/{cfg.bot_repo_owner}/{cfg.bot_repo_name}"
        f"/actions/workflows/{cfg.bot_workflow_file}/dispatches"
    )
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {pat}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    body = {"ref": "main"}

    try:
        resp = requests.post(url, json=body, headers=headers, timeout=15)
        if resp.status_code == 204:
            return True, "workflow_dispatch accepted"
        return False, f"GitHub API returned {resp.status_code}: {resp.text[:200]}"
    except Exception as e:
        return False, f"API request failed: {e}"


def mark_stuck_runs_abandoned(cfg: BotConfig) -> tuple[int, str]:
    """
    Updates stuck `running` rows older than STUCK_RUN_MINUTES to `error` status.
    Requires write access (typically a service-role key, NOT the anon key the
    monitor uses for reads). DISABLED by default; set cfg.cleanup_stuck_enabled
    to opt in, and supply credentials with write permission.
    """
    url = os.getenv(cfg.supabase_url_env)
    key = os.getenv(cfg.supabase_key_env)
    if not url or not key:
        return 0, "no supabase creds"

    sb = create_client(url, key)
    threshold = (datetime.now(timezone.utc) - timedelta(minutes=STUCK_RUN_MINUTES)).isoformat()

    try:
        # Find stuck runs first (so we can count them and log)
        stuck = sb.table(cfg.runs_table).select(
            "id", count="exact"
        ).eq(cfg.runs_status_col, cfg.runs_running_val).lt(
            cfg.runs_started_col, threshold
        ).execute()
        count = getattr(stuck, "count", None)
        if type(count) is not int or count < 0:
            return 0, "cleanup skipped: missing or invalid exact count"
        if count == 0:
            return 0, "no stuck runs to clean"

        # Mark them abandoned. Note: we deliberately do NOT touch a `notes`
        # column — schemas vary and an unknown column would fail the whole UPDATE.
        sb.table(cfg.runs_table).update({
            cfg.runs_status_col: "error",
        }).eq(
            cfg.runs_status_col, cfg.runs_running_val
        ).lt(cfg.runs_started_col, threshold).execute()

        return count, f"marked {count} stuck run(s) as abandoned"
    except Exception as e:
        return 0, f"cleanup failed: {e}"


def check_low_activity(cfg: BotConfig, now_utc: datetime) -> Optional[int]:
    """
    Returns days since last trade, or None when the check could not be made.

    FAILURES ARE NOW LOGGED (2026-07-25). This used to end in a bare
    `except Exception: return None` — the same value it returns for "no
    trades table configured" — so callers could not tell the two apart. If
    the query started failing (table renamed, RLS tightened, column
    dropped) the low-activity alert would silently cease to exist, and you
    would never learn a strategy had gone quiet because the check that
    would have told you was itself quietly dead.

    None still means "no answer"; the difference is that a genuine failure
    now prints. Kept as None rather than a sentinel so the caller's
    threshold comparison stays simple.
    """
    if not cfg.trades_table:
        return None
    url = os.getenv(cfg.supabase_url_env)
    key = os.getenv(cfg.supabase_key_env)
    if not url or not key:
        print(f"[low-activity] {cfg.name}: skipped — {cfg.supabase_url_env}/"
              f"{cfg.supabase_key_env} not set")
        return None

    sb = create_client(url, key)
    try:
        resp = sb.table(cfg.trades_table).select(cfg.trades_ts_col).order(
            cfg.trades_ts_col, desc=True
        ).limit(1).execute()
        if not (resp.data and isinstance(resp.data, list) and isinstance(resp.data[0], dict)):
            return None
        ts = resp.data[0].get(cfg.trades_ts_col)
        if not isinstance(ts, str):
            return None
        last_trade = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return int((now_utc - last_trade).total_seconds() / 86400)
    except Exception as e:
        # Loud, because the failure mode is this check disappearing unnoticed.
        print(f"[low-activity] {cfg.name}: query on {cfg.trades_table} failed: {e}")
        return None


def should_attempt_restart(prev: dict, current: BotStatus, now_utc: datetime, cfg: BotConfig) -> tuple[bool, str]:
    """
    Decides whether the monitor should auto-restart this bot right now.
    Returns (should_restart, reason).
    """
    if not cfg.restart_enabled:
        return False, "restart not enabled for this bot"

    # Only restart for "down" — never for degraded or muted
    if current.status != "down":
        return False, f"status is {current.status}, not 'down'"

    # REFUSE on incomplete information (hardened 2026-07-25).
    #
    # `minutes_since_run is None` conflates two very different situations:
    # the bot genuinely has no run history, AND the bot_runs query threw
    # (check_bot sets runs_query_failed but leaves minutes_since as None).
    # The old guard below was skipped entirely in both cases, so a transient
    # Supabase outage on the MONITOR's side could reach the restart path and
    # bounce a live trading bot mid-incident.
    #
    # Latent today because both bots have restart_enabled=False, but this is
    # the guess-on-failure pattern with real money on the other end.
    if current.runs_query_failed:
        return False, "run history unknown (query failed) — refusing to restart on incomplete data"
    if current.minutes_since_run is None:
        return False, "no run history at all — needs manual investigation, not a restart"

    # Don't restart if it's the "no trades for a week" reason — that's not a restart problem
    if current.minutes_since_run < cfg.expected_minutes * 2:
        return False, "down due to errors, not stale runs — restart won't help"

    # Panic mode check
    if prev.get("panic_mode"):
        return False, "PANIC MODE: too many recent restarts, manual intervention required"

    # Rate limit
    last_restart_iso = prev.get("last_restart_at")
    if last_restart_iso:
        try:
            last_restart = datetime.fromisoformat(last_restart_iso)
            mins_since = (now_utc - last_restart).total_seconds() / 60
            if mins_since < MIN_MINUTES_BETWEEN_RESTARTS:
                return False, f"last restart was {mins_since:.0f} min ago (min gap {MIN_MINUTES_BETWEEN_RESTARTS})"
        except Exception:
            pass  # if parse fails, allow restart

    return True, "down + outside cooldown"


def record_restart(state_entry: dict, now_utc: datetime) -> dict:
    """
    Updates state to record that we just attempted a restart.
    Trims old restart timestamps to keep only the panic window worth.
    """
    history = state_entry.get("restart_history", [])
    history.append(now_utc.isoformat())

    # Keep only restarts within panic window
    cutoff = now_utc - timedelta(hours=PANIC_WINDOW_HOURS)
    history = [t for t in history if datetime.fromisoformat(t) >= cutoff]

    state_entry["last_restart_at"] = now_utc.isoformat()
    state_entry["restart_history"] = history
    state_entry["restart_count_24h"] = len(history)

    # Engage panic mode if we hit threshold
    if len(history) >= PANIC_RESTART_THRESHOLD:
        state_entry["panic_mode"] = True

    return state_entry


def send_recovery_notice(webhook: str, bot_name: str, action: str, detail: str) -> bool:
    """One-line Discord notice for recovery actions."""
    if not webhook or not webhook.strip():
        return False
    embed = {
        "title": f"🔧 Recovery Action: {bot_name}",
        "description": f"**{action}**\n{detail}",
        "color": 0x4f46e5,  # indigo to distinguish from alerts
        "footer": {"text": f"Bot Health Monitor · {datetime.now(timezone.utc).strftime('%H:%M UTC')}"},
    }
    resp = _post_with_retry(webhook, {"embeds": [embed]})
    return resp is not None and 200 <= resp.status_code < 300


# ── Trading Bot League bots ───────────────────────────────────────────────────
#
# The League bots (etf_rotation_v1, short_watchlist_v1, bond_research_v1,
# agent_research_v1, ...) had NO Discord alerting at all until 2026-07-25.
# The BOTS list above covers only Stock and Crypto, so five bots — including
# etf_rotation_v1, which is in mode='live' and is the first paper-to-live
# promotion target — could fail silently forever.
#
# They do not fit BotConfig: their health lives in the League's `bot_status`
# table (one row per bot, `last_heartbeat_at`) rather than in a per-project
# `bot_runs` table with bespoke column names. So rather than contort
# BotConfig, this builds BotStatus objects directly and hands them to the
# same alerting/dedup machinery.
#
# Cadence: read from bot_registry.expected_cadence_minutes when present
# (add that column and this gets sharper automatically), else fall back to a
# generous default so an infrequent research bot is not perpetually "down" —
# the same trap the dashboard fell into with flat thresholds.

LEAGUE_DEFAULT_CADENCE_MIN = 24 * 60   # assume daily unless told otherwise
LEAGUE_GRACE_MIN           = 20        # matches the dashboard's additive grace

# League bot_ids ALREADY covered by an entry in BOTS above. Checking them
# twice produced two contradictory verdicts for the same bot in one run:
#
#   ⚪ Stock: muted · outside scheduled window (14:27-21:47 UTC)
#   🔴 League/stock_momentum_v1: down · last heartbeat 3134m ago
#
# The BotConfig path knows about market hours and cron windows; the League
# path only compares heartbeat age. Defer to the richer check.
LEAGUE_COVERED_ELSEWHERE = {
    "stock_momentum_v1",
    "crypto_ema_atr_v1",
}

# Every remaining League bot (etf_rotation_v1, short_watchlist_v1,
# bond_research_v1, agent_research_v1) runs weekday market hours only. Their
# heartbeats are therefore EXPECTED to be many hours stale overnight and all
# weekend — 3,100+ minutes by Monday morning, which a flat cadence check
# reads as "dead" when the bot is simply not scheduled.
#
# Mute them outside market hours, mirroring BotConfig.market_hours_only.
LEAGUE_MARKET_HOURS_ONLY = True


@dataclass
class LeagueResult:
    outcome: Literal["success", "failed", "unavailable", "partial"]
    bots: list[BotStatus] = field(default_factory=list)
    detail: str = ""


def _league_rows(client, table: str) -> list:
    result = client.table(table).select("*").execute()
    if getattr(result, "error", None) or not isinstance(result.data, list):
        raise ValueError("invalid League result")
    return result.data


def _index_bots(rows: list) -> tuple[dict, bool]:
    # Conflicting rows cannot safely establish a transition for that bot.
    indexed = {}
    rejected = set()
    invalid = False
    for row in rows:
        key = row.get("bot_id") if isinstance(row, dict) else None
        if not isinstance(key, str) or not key.strip():
            invalid = True
        elif key in indexed or key in rejected:
            indexed.pop(key, None)
            rejected.add(key)
        else:
            indexed[key] = row
    return indexed, invalid or bool(rejected)


def check_league_bots(now_utc: datetime) -> LeagueResult:
    """Keep collection quality independent of each observed bot's health."""
    url = os.getenv("LEAGUE_SUPABASE_URL", "").strip()
    key = os.getenv("LEAGUE_SUPABASE_ANON_KEY", "").strip()
    if not url and not key:
        return LeagueResult("unavailable", detail="optional League monitoring disabled")
    if not url or not key:
        return LeagueResult("failed", detail="incomplete League configuration")

    try:
        sb = create_client(url, key)
        registry, partial = _index_bots(_league_rows(sb, "bot_registry"))
    except Exception:  # client errors may include sensitive connection details
        return LeagueResult("failed", detail="registry read failed")
    if not registry:
        if partial:
            return LeagueResult("failed", detail="no valid registry rows")
        return LeagueResult("success", detail="empty registry")
    try:
        status_by_bot, invalid = _index_bots(_league_rows(sb, "bot_status"))
        partial |= invalid
    except Exception:
        return LeagueResult("partial", detail="registry available, status read failed")

    out: list[BotStatus] = []
    for bot_id, r in registry.items():
        # Retired bots are not failures. Skip entirely rather than alerting
        # forever on something deliberately switched off.
        if r.get("status") in ("killed", "disabled"):
            continue

        # Skip bots that have a full BotConfig entry — that path understands
        # market hours and cron windows, this one does not. Two checks on one
        # bot produced two contradictory verdicts in the same run.
        if bot_id in LEAGUE_COVERED_ELSEWHERE:
            continue

        # Outside market hours these bots are not scheduled, so heartbeat age
        # says nothing about health. Mute rather than alert.
        if LEAGUE_MARKET_HOURS_ONLY and not in_market_hours(now_utc):
            out.append(BotStatus(
                name=f"League/{bot_id}", status="muted",
                last_run=None, minutes_since_run=None,
                errors_6h=0, stuck_runs=0,
                reasons=["market closed — weekday bots not scheduled"],
            ))
            continue

        name = f"League/{bot_id}"
        if bot_id not in status_by_bot:
            partial = True
            continue
        st = status_by_bot[bot_id]
        reasons: list[str] = []

        if "last_heartbeat_at" not in st:
            partial = True
            continue
        hb_raw = st["last_heartbeat_at"]
        hb_dt = None
        minutes_since = None
        if hb_raw is not None:
            try:
                hb_dt = datetime.fromisoformat(hb_raw.replace("Z", "+00:00"))
                minutes_since = (now_utc - hb_dt).total_seconds() / 60.0
            except (AttributeError, TypeError, ValueError, OverflowError):
                partial = True
                continue

        cadence = r.get("expected_cadence_minutes") or LEAGUE_DEFAULT_CADENCE_MIN
        try:
            cadence = float(cadence)
        except (TypeError, ValueError):
            cadence = LEAGUE_DEFAULT_CADENCE_MIN

        degraded_after = cadence + LEAGUE_GRACE_MIN
        down_after     = cadence * 2 + LEAGUE_GRACE_MIN

        if minutes_since is None:
            status = "muted"
            reasons.append("no heartbeat recorded yet")
        elif minutes_since > down_after:
            status = "down"
            reasons.append(f"last heartbeat {minutes_since:.0f} min ago "
                           f"(expected every ~{cadence:.0f})")
        elif minutes_since > degraded_after:
            status = "degraded"
            reasons.append(f"last heartbeat {minutes_since:.0f} min ago "
                           f"(expected every ~{cadence:.0f})")
        else:
            status = "healthy"

        label = run_label(st.get("last_run_status"))
        # A fresh start is neutral. Preserve stored health and notification
        # history until a terminal observation arrives. Staleness still wins.
        if (label in RULES["active"] and status == "healthy"
                and minutes_since >= -FUTURE_TOLERANCE_SECONDS / 60
                and st.get("health") in (None, "healthy")):
            status = "muted"
            reasons.append("Awaiting completed League run")
        else:
            status = apply_outcome(status, reasons, "League", label, minutes_since)
        if st.get("health") == "down":
            status = "down"
            reasons.append("Explicit down heartbeat")
        elif status == "healthy" and st.get("health") in ("degraded", "unknown"):
            status = "degraded"
            reasons.append("Heartbeat health unavailable or degraded")

        out.append(BotStatus(
            name=name, status=status,
            last_run=hb_dt, minutes_since_run=minutes_since,
            in_flight=label in RULES["active"],
            errors_6h=0, stuck_runs=0,
            reasons=reasons,
        ))

    if partial:
        return LeagueResult("partial", out, "missing or invalid League rows")
    return LeagueResult("success", out)


# ── Main ──────────────────────────────────────────────────────────────────────

# Actions serializes workflow runs. Also serialize callers sharing this
# process so a second pass reads the first pass's delivery receipts.
_pass_lock = Lock()


def main() -> int:
    with _pass_lock:
        return _monitor_pass()


def _monitor_pass() -> int:
    now_utc = datetime.now(timezone.utc)
    _warn_if_holidays_stale(now_utc)
    webhook = os.getenv("HEALTH_WEBHOOK_URL", "")
    pat     = os.getenv("GH_PAT_BOT_RESTART", "")

    state    = load_status_state()
    statuses = []
    bot_cfgs = {}  # name -> cfg, for recovery lookup

    for cfg in BOTS:
        bot_cfgs[cfg.name] = cfg
        s = check_bot(cfg, now_utc)
        retain_failure(s, state.get(s.name, {}))
        statuses.append(s)
        emoji = STATUS_EMOJI.get(s.status, "❓")
        ms = f"{s.minutes_since_run:.0f}m" if s.minutes_since_run is not None else "—"
        print(f"{emoji} {s.name}: {s.status} · last run {ms} ago · errors_6h={s.errors_6h} · stuck={s.stuck_runs}")
        if s.reasons:
            for r in s.reasons:
                print(f"    └── {r}")

    # League bots — same alerting path, no recovery actions (they have no
    # workflow_dispatch target and are not in bot_cfgs, so
    # should_attempt_restart is never reached for them).
    league = check_league_bots(now_utc)
    print(f"[league] {league.outcome}: {len(league.bots)} checked. {league.detail}")
    for s in league.bots:
        retain_failure(s, state.get(s.name, {}))
        statuses.append(s)
        emoji = STATUS_EMOJI.get(s.status, "❓")
        ms = f"{s.minutes_since_run:.0f}m" if s.minutes_since_run is not None else "—"
        print(f"{emoji} {s.name}: {s.status} · last heartbeat {ms} ago")
        for r in s.reasons:
            print(f"    └── {r}")

    # Decide alerts and recoveries
    alerts:     list[BotStatus] = []
    recoveries: list[BotStatus] = []
    new_state = dict(state)

    for s in statuses:
        prev = state.get(s.name, {})
        should_send, event = should_alert(prev, s, now_utc)

        # Preserve recovery state (last_restart_at, restart_history, panic_mode)
        # Don't blow these away — they need to persist across runs.
        new_state[s.name] = dict(prev)

        # A muted observation provides no change in observed health.
        if s.status != "muted":
            new_state[s.name]["status"] = s.status

        if should_send:
            (alerts if event == "alert" else recoveries).append(s)

    # Each Discord request acknowledges one whole batch. A failed recovery
    # is still owed even after the observed status changes to healthy.
    delivery_failed = False
    for event, batch in (("alert", alerts), ("recovered", recoveries)):
        if not batch:
            continue
        delivered = send_discord_alert(webhook, batch, event)
        if not delivered:
            delivery_failed = True
        acknowledged = datetime.now(timezone.utc).isoformat() if delivered else None
        for s in batch:
            entry = new_state[s.name]
            if delivered:
                entry["notified_status"] = s.status
                entry["last_alert_at"] = acknowledged if event == "alert" else None
            else:
                entry.setdefault("notified_status", state.get(s.name, {}).get("status", "healthy"))

    # ── RECOVERY ACTIONS ────────────────────────────────────────────────
    # Both auto-restart and stuck-run cleanup are gated behind explicit
    # per-bot flags AND default to disabled. See audit notes.
    for s in statuses:
        # League bots have no BotConfig — no workflow to dispatch, no
        # per-project tables to clean up. They are alert-only, so skip the
        # recovery block entirely rather than KeyError-ing the whole run.
        cfg = bot_cfgs.get(s.name)
        if cfg is None:
            continue
        prev = new_state.get(s.name, {})

        # ─── 1. Mark stuck runs as abandoned (requires WRITE access) ──────
        if s.stuck_runs > 0 and cfg.cleanup_stuck_enabled:
            count, msg = mark_stuck_runs_abandoned(cfg)
            print(f"[recovery] {s.name}: {msg}")
            if count > 0:
                send_recovery_notice(webhook, s.name, "Stuck runs abandoned", msg)
        elif s.stuck_runs > 0:
            print(f"[recovery] {s.name}: {s.stuck_runs} stuck run(s) detected — cleanup disabled (cleanup_stuck_enabled=False)")

        # ─── 2. Auto-restart (DISABLED by default) ─────────────────────────
        should_restart, restart_reason = should_attempt_restart(prev, s, now_utc, cfg)

        if should_restart:
            if not pat:
                print(f"[recovery] {s.name}: would restart but GH_PAT_BOT_RESTART not set")
                send_recovery_notice(webhook, s.name, "Restart skipped",
                                     "PAT not configured — set GH_PAT_BOT_RESTART secret to enable")
            else:
                print(f"[recovery] {s.name}: triggering workflow_dispatch ({restart_reason})")
                ok, msg = trigger_workflow_dispatch(cfg, pat)
                if ok:
                    new_state[s.name] = record_restart(new_state[s.name], now_utc)
                    panic = new_state[s.name].get("panic_mode", False)
                    detail = f"Restart #{new_state[s.name]['restart_count_24h']} in last 24h"
                    if panic:
                        detail += " · ⚠ PANIC MODE engaged — auto-restart now disabled until manual reset"
                    send_recovery_notice(webhook, s.name, "Auto-restart triggered", detail)
                else:
                    print(f"[recovery] {s.name}: restart FAILED — {msg}")
                    send_recovery_notice(webhook, s.name, "Restart failed", msg)
        else:
            if cfg.restart_enabled and s.status == "down":
                print(f"[recovery] {s.name}: not restarting — {restart_reason}")

        # ─── 3. Low-activity check (alert only, no auto-action) ───────────
        days_since = check_low_activity(cfg, now_utc)
        if days_since is not None and days_since >= cfg.low_activity_days:
            # Dedup: only fire this once per low-activity episode
            last_low = prev.get("last_low_activity_alert")
            already_alerted = False
            if last_low:
                try:
                    last_dt = datetime.fromisoformat(last_low)
                    already_alerted = (now_utc - last_dt).total_seconds() / 86400 < cfg.low_activity_days
                except Exception:
                    pass
            if not already_alerted:
                delivered = send_recovery_notice(
                    webhook, s.name, "Low trade activity",
                    f"No trades in {days_since} days. Strategy filters may be suppressing signals — "
                    f"this is informational, no auto-action taken."
                )
                if delivered:
                    new_state[s.name]["last_low_activity_alert"] = datetime.now(timezone.utc).isoformat()
                else:
                    delivery_failed = True

    save_status_state(new_state)

    # ─── 4. Dead-man's switch ────────────────────────────────────────────
    # An incomplete pass is not an all-clear. Keep valid observations above.
    if league.outcome in ("failed", "partial") or delivery_failed:
        print("[monitor] incomplete collection or notification delivery")
        return 1
    ping_deadman()

    # Exit non-zero if any bot is down — useful for visible GHA red-X status
    if any(s.status == "down" for s in statuses):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
