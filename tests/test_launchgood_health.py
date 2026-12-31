"""Regression tests for the LaunchGood staleness guard.

Background (WP #1579 / Dec 2026): the LaunchGood -> ERPNext import is a systemd
user timer on `courage`, not a k8s CronJob.  On 2026-12-15 the host rebooted and
the timer came back DISABLED (inactive) — nothing imported from Dec 15 to
Dec 31 and there was **no error anywhere**: no failed job, no Error Log row,
no missing record.  A second trap was latent: the scheduled run uses
`--since-days 14`, so once re-armed it would have only looked back two weeks
and silently missed the older gifts.

These tests pin the guard that makes the stall loud:
  * `check_launchgood_health` flags STALE when the newest LaunchGood Donation
    `creation` is older than the threshold;
  * it is OK when fresh;
  * it reports the recovery `--since` date so the missed window can be caught;
  * an API failure alerts rather than reporting healthy.
"""

from __future__ import annotations

import datetime
import json

from glia_shopify_sync import launchgood_health
from glia_shopify_sync.frappe_client import FrappeError
from glia_shopify_sync.launchgood_health import (
    DEFAULT_MAX_AGE_HOURS,
    check_launchgood_health,
)

NOW = datetime.datetime(2026, 12, 31, 6, 0, 0, tzinfo=datetime.UTC)


class DonationListFrappe:
    """Minimal FrappeClient stand-in for Donation list reads.

    Honors the exact call `check_launchgood_health` makes: get_list with a
    `source` equality filter and `order_by="creation desc"`, plus the recent
    `creation >= ...` diagnostic query.
    """

    def __init__(self, rows: list[dict]):
        self.rows = rows
        self.fail = False

    def get_list(
        self,
        doctype: str,
        *,
        fields=None,
        filters=None,
        order_by=None,
        page_length: int = 100_000,
    ):
        if self.fail:
            raise FrappeError("Frappe 500: boom")
        assert doctype == "Donation"
        rows = list(self.rows)
        for f in filters or []:
            # filters are ["Donation", field, op, value]
            _, field, op, value = f
            if op == "=":
                rows = [r for r in rows if str(r.get(field)) == str(value)]
            elif op == ">=":
                rows = [r for r in rows if str(r.get(field)) >= str(value)]
        if order_by and order_by.startswith("creation desc"):
            rows.sort(key=lambda r: str(r.get("creation")), reverse=True)
        rows = rows[:page_length]
        return [{k: r.get(k) for k in (fields or ["name"])} for r in rows]


def _donation(name: str, creation: str, donation_date: str) -> dict:
    return {
        "name": name,
        "source": "LaunchGood",
        "creation": creation,
        "donation_date": donation_date,
    }


def test_fresh_import_is_ok():
    """A daily run leaves creation within ~26h -> healthy."""
    frappe = DonationListFrappe(
        [_donation("d1", "2026-12-30 07:18:00", "2026-12-29")]
    )
    health = check_launchgood_health(frappe, now=NOW)
    assert health.ok
    assert health.age_hours is not None and health.age_hours < DEFAULT_MAX_AGE_HOURS


def test_stall_is_flagged_stale_with_recovery_window():
    """The Dec 2026 incident: newest creation Dec 14, probe on Dec 31 -> STALE.

    It must also name the date the recovery sync should start from (the day
    after the newest imported creation), so `--since-days 14` cannot silently
    drop the older part of the gap.
    """
    frappe = DonationListFrappe(
        [_donation("d1", "2026-12-14 02:18:00", "2026-12-13")]
    )
    health = check_launchgood_health(frappe, now=NOW)
    assert not health.ok
    assert health.age_hours > DEFAULT_MAX_AGE_HOURS
    assert health.recovered_since == "2026-12-15"
    assert "STALE" in health.message
    assert "--since 2026-12-15" in health.message


def test_newest_creation_wins_over_newest_donation_date():
    """A backfilled old gift created today must not mask a stall.

    The guard measures `creation` (when the row entered ERPNext), not the
    donation date — a late-imported historical donation would otherwise make
    the import look alive while the daily run is dead.
    """
    frappe = DonationListFrappe(
        [
            _donation("old", "2026-12-14 02:18:00", "2026-12-13"),
            _donation("backfilled", "2026-12-15 02:18:00", "2025-01-01"),
        ]
    )
    health = check_launchgood_health(frappe, now=NOW)
    # creation is 16 days old -> stale (a 2025 donation_date must not count as fresh)
    assert not health.ok
    assert health.newest_creation.startswith("2026-12-15")


def test_no_launchgood_rows_at_all_is_not_ok():
    health = check_launchgood_health(DonationListFrappe([]), now=NOW)
    assert not health.ok
    assert "never ran" in health.message


def test_api_failure_alerts_instead_of_reporting_healthy():
    frappe = DonationListFrappe([_donation("d1", "2026-12-30 07:18:00", "2026-12-29")])
    frappe.fail = True
    health = check_launchgood_health(frappe, now=NOW)
    assert not health.ok
    assert health.errors
    assert health.age_hours is None


def test_json_output_is_machine_readable():
    frappe = DonationListFrappe([_donation("d1", "2026-12-14 02:18:00", "2026-12-13")])
    health = check_launchgood_health(frappe, now=NOW)
    payload = json.loads(json.dumps(health.as_dict()))
    assert payload["ok"] is False
    assert payload["recovered_since"] == "2026-12-15"
    assert payload["threshold_hours"] == DEFAULT_MAX_AGE_HOURS


def test_threshold_is_configurable():
    """A 3-hour-old row is fresh at the default threshold but stale at 1 hour."""
    frappe = DonationListFrappe(
        [_donation("d1", "2026-12-31 03:00:00", "2026-12-30")]
    )
    assert check_launchgood_health(frappe, now=NOW, max_age_hours=36).ok
    assert not check_launchgood_health(frappe, now=NOW, max_age_hours=1).ok


def test_module_exports():
    assert launchgood_health.DEFAULT_MAX_AGE_HOURS == DEFAULT_MAX_AGE_HOURS
