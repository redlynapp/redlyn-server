"""The IRS business standard mileage rates Redlyn knows, built in.

This table is the one place to add a rate. When the IRS announces a new one (usually in
December for the next year, sometimes mid-year when fuel prices jump, as on July 1, 2026):

1. add a line below with the dates it applies to and the rate in mills (thousandths of a dollar
   per mile: 72.5 cents = 725), and a comment citing the IRS notice or news release;
2. keep each year covered from January 1 to December 31 with no gaps or overlaps (a mid-year
   change ends the old line the day before the new one starts); tests/test_irs_rates.py checks;
3. ship the server. Phones pick the table up from GET /api/settings/irs-rates (`defaults`).

A user's own rate for a tax year (an `irsRate` record) replaces these for that whole year;
"Use IRS rates" in the app deletes it. Only business rates are here: Redlyn's deduction is
business miles (Schedule C line 44a) times the rate in force on each drive's local date.

Source for every line: https://www.irs.gov/tax-professionals/standard-mileage-rates
(checked 2026-10-29), plus the notice or announcement named on each line.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class IrsPeriod:
    """One IRS business rate and the dates it applies to (both inclusive)."""

    start: date
    end: date
    mills: int
    source: str  # the IRS document that set it, for people and for the app's "from IRS.gov"


IRS_BUSINESS_RATES: tuple[IrsPeriod, ...] = (
    # 2024: 67 cents a mile. IRS news release IR-2023-239;
    # https://www.irs.gov/tax-professionals/standard-mileage-rates
    IrsPeriod(date(2024, 1, 1), date(2024, 12, 31), 670, "IR-2023-239"),
    # 2025: 70 cents a mile. IR-2024-312 and Notice 2025-5;
    # https://www.irs.gov/pub/irs-drop/n-25-05.pdf
    IrsPeriod(date(2025, 1, 1), date(2025, 12, 31), 700, "Notice 2025-5"),
    # 2026, January 1 to June 30: 72.5 cents a mile. IR-2025-128 and Notice 2026-10
    # (2026-4 I.R.B. 378); https://www.irs.gov/pub/irs-drop/n-26-10.pdf
    IrsPeriod(date(2026, 1, 1), date(2026, 6, 30), 725, "Notice 2026-10"),
    # 2026, July 1 to December 31: 76 cents a mile, for business miles on or after July 1, 2026.
    # Announcement 2026-11 (2026-29 I.R.B. 49, July 13, 2026), modifying Notice 2026-10;
    # https://www.irs.gov/irb/2026-29_irb
    IrsPeriod(date(2026, 7, 1), date(2026, 12, 31), 760, "Announcement 2026-11"),
)
"""Oldest first."""


def irs_periods(year: int) -> list[IrsPeriod]:
    """The built-in IRS periods for one tax year, oldest first (empty if Redlyn has none)."""
    return [period for period in IRS_BUSINESS_RATES if period.start.year == year]
