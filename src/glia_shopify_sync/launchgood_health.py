"""`glia-sync-launchgood-health` — is the LaunchGood import actually running?

The LaunchGood -> ERPNext import runs as a systemd user timer on `courage`
(07:15 UTC daily), NOT in the Kubernetes cluster (LaunchGood's Cloudflare edge
403s the cluster's egress), and it writes its Donation records as
`tarek@tarek.org`.  Nothing inside ERPNext knows it is supposed to run, so when
the timer stops firing (a reboot that drops the user-session timer, a host
offline, an expired browser token -> 401, an XX crash) the failure is
completely silent: **no error log, no failed job, no missing record** — just
donations that quietly stop arriving.

This module is the missing alarm.  It answers one question from data ERPNext
already has:

    "How old is the newest LaunchGood Donation *creation*?"

A healthy daily run leaves that timestamp within ~24-26 h of now.  The probe
exits non-zero when the newest LaunchGood Donation is older than `--max-age-hours`
(default 36 h), which is the signal an operator (and Uptime Kuma) can act for.

Two layers of protection, because a stalled import also loses its own catch-up:

  * `--since-days` on the scheduled run is a **fixed window**.  If the timer is
    down for longer than the window (the Dec 2026 incident: timer dead from the
    Dec 15 reboot, re-armed Dec 31 = 16 days), the next run would only look
    back 14 days and silently drop the older donations.  `health` reports the
    *gap start* (newest creation + 1 day) so the recovery run can be pointed at
    it with `--since YYYY-MM-DD`.

Exit codes: 0 = fresh (ok), 1 = stale (alert), 2 = could not check.
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
from dataclasses import dataclass, field
from typing import Any

import structlog

from .config import AppConfig, load_config, setup_logging
from .frappe_client import FrappeClient, FrappeError

log = structlog.get_logger()

SOURCE = "LaunchGood"
# A daily run at 07:15 UTC + a slow run (report generation can take minutes) +
# tolerance for one missed run -> 36 h.  Anything older than this means at
# least one scheduled run did NOT import anything.
DEFAULT_MAX_AGE_HOURS = 36.0
# Lookback for the "last imported donation_date" (diagnostic only).
RECENT_DAYS = 14


@dataclass
class LaunchGoodHealth:
    """Result of the LaunchGood staleness check."""

    ok: bool
    newest_creation: str | None = None
    newest_donation_date: str | None = None
    age_hours: float | None = None
    threshold_hours: float = DEFAULT_MAX_AGE_HOURS
    recovered_since: str | None = None
    recent_count: int = 0
    message: str = ""
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "newest_creation": self.newest_creation,
            "newest_donation_date": self.newest_donation_date,
            "age_hours": self.age_hours,
            "threshold_hours": self.threshold_hours,
            "recovered_since": self.recovered_since,
            "recent_count": self.recent_count,
            "message": self.message,
            "errors": self.errors,
        }


def check_launchgood_health(
    frappe: FrappeClient,
    *,
    now: datetime.datetime | None = None,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
) -> LaunchGoodHealth:
    """Check that LaunchGood donations are still being imported.

    Reads the newest LaunchGood Donation row (by `creation`) from ERPNext and
    compares its age to `max_age_hours`.  Never writes.  Returns a
    `LaunchGoodHealth`; a Frappe failure becomes ``ok=False`` with the error
    recorded (so the probe alerts rather than crashing silently).
    """
    if now is None:
        now = datetime.datetime.now(datetime.UTC)
    if now.tzinfo is None:  # treat naive as UTC for callers in tests
        now = now.replace(tzinfo=datetime.UTC)

    health = LaunchGoodHealth(ok=False, threshold_hours=max_age_hours)
    try:
        rows = frappe.get_list(
            "Donation",
            fields=["name", "creation", "donation_date", "source"],
            filters=[["Donation", "source", "=", SOURCE]],
            order_by="creation desc",
            page_length=1,
        )
    except FrappeError as e:
        health.errors.append(f"frappe: {e}")
        health.message = f"could not read Donation from ERPNext: {e}"
        return health

    if not rows:
        health.message = f"no {SOURCE} Donations in ERPNext at all (import never ran?)"
        return health

    row = rows[0]
    creation = _parse_ts(row.get("creation"))
    if creation is None:
        health.errors.append(f"unparseable creation on {row.get('name')}: {row.get('creation')!r}")
        health.message = "newest LaunchGood Donation has no usable creation timestamp"
        return health

    health.newest_creation = creation.isoformat()
    health.newest_donation_date = _as_date(row.get("donation_date"))
    age = now - creation
    health.age_hours = round(age.total_seconds() / 3600.0, 2)

    # The recovery window: everything after the newest creation day is missing.
    # The sync filters on donation DATE, so point --since at the day AFTER the
    # newest imported creation (conservative: re-scanning is idempotent).
    health.recovered_since = (creation.date() + datetime.timedelta(days=1)).isoformat()

    health.recent_count = _count_recent(frappe, now, health)

    if health.age_hours <= max_age_hours:
        health.ok = True
        health.message = (
            f"fresh: newest {SOURCE} Donation created {health.newest_creation} "
            f"({health.age_hours:.1f} h ago, threshold {max_age_hours:.0f} h)"
        )
    else:
        health.ok = False
        health.message = (
            f"STALE: newest {SOURCE} Donation created {health.newest_creation} "
            f"({health.age_hours:.1f} h ago > threshold {max_age_hours:.0f} h). "
            f"Recover with: glia-sync-launchgood sync --since {health.recovered_since}"
        )
    return health


def _count_recent(frappe: FrappeClient, now: datetime.datetime, health: LaunchGoodHealth) -> int:
    """Best-effort count of LaunchGood Donations created in the last RECENT_DAYS."""
    since = (now.date() - datetime.timedelta(days=RECENT_DAYS)).isoformat()
    try:
        rows = frappe.get_list(
            "Donation",
            fields=["name"],
            filters=[
                ["Donation", "source", "=", SOURCE],
                ["Donation", "creation", ">=", f"{since} 00:00:00"],
            ],
        )
    except FrappeError:
        return 0  # diagnostic only; never fails the check
    return len(rows)


def _parse_ts(value: Any) -> datetime.datetime | None:
    """Frappe returns creation as 'YYYY-MM-DD HH:MM:SS[.ffffff]' (naive, UTC)."""
    if not value:
        return None
    if isinstance(value, datetime.datetime):
        dt = value
    else:
        text = str(value).strip().replace("T", " ")
        try:
            dt = datetime.datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.UTC)
    return dt


def _as_date(value: Any) -> str | None:
    if not value:
        return None
    return str(value)[:10]


# --- CLI ---------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="glia-sync-launchgood-health")
    parser.add_argument(
        "--max-age-hours",
        type=float,
        default=DEFAULT_MAX_AGE_HOURS,
        help=f"alert when the newest LaunchGood Donation is older than this (default {DEFAULT_MAX_AGE_HOURS:.0f})",
    )
    parser.add_argument("--json", action="store_true", help="emit JSON instead of text")
    args = parser.parse_args(argv)

    cfg: AppConfig = load_config()
    setup_logging(cfg)
    s = cfg.settings
    frappe = FrappeClient(
        base_url=s.erpnext_base_url,
        api_key=s.erpnext_api_key,
        api_secret=s.erpnext_api_secret.get_secret_value(),
        max_attempts=2,
    )

    health = check_launchgood_health(frappe, max_age_hours=args.max_age_hours)
    if args.json:
        print(json.dumps(health.as_dict(), default=str))
    else:
        print(health.message)
        if health.recovered_since:
            print(f"  recovery window starts: {health.recovered_since}")
        for err in health.errors:
            print(f"  error: {err}", file=sys.stderr)

    if health.errors and health.age_hours is None:
        return 2  # could not check -> treat as unknown, still alerts upstream
    return 0 if health.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
