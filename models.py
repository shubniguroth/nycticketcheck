"""Data models for NYTicketPayer.

Ticket is the canonical representation of a single violation from the NYC
Open Parking and Camera Violations dataset. It parses string fields from
SODA into the right Python types (Decimal for money, date for dates) and
provides serialization back to JSON-friendly dicts.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional


def _parse_date(s: Optional[str]) -> Optional[date]:
    """Parse a SODA date field. Handles ISO 8601, MM/DD/YYYY, YYYY-MM-DD."""
    if not s:
        return None
    s = s.strip()
    # ISO 8601 with optional time: "2025-04-18T00:00:00.000"
    try:
        return datetime.fromisoformat(s.split(".")[0].replace("Z", "")).date()
    except (ValueError, AttributeError):
        pass
    # Other common formats SODA may return verbatim from source CSVs
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m-%d-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _parse_decimal(s: Any) -> Decimal:
    if s is None or s == "":
        return Decimal("0")
    try:
        return Decimal(str(s).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return Decimal("0")


@dataclass
class Ticket:
    """A single NYC parking or camera violation."""

    summons_number: str
    plate: str
    state: str
    license_type: Optional[str]
    issue_date: Optional[date]
    violation_time: Optional[str]
    violation: str
    fine_amount: Decimal
    penalty_amount: Decimal
    interest_amount: Decimal
    reduction_amount: Decimal
    payment_amount: Decimal
    amount_due: Decimal
    judgment_entry_date: Optional[date] = None
    violation_status: Optional[str] = None
    precinct: Optional[str] = None
    county: Optional[str] = None
    issuing_agency: Optional[str] = None
    summons_image: Optional[str] = None

    @classmethod
    def from_soda(cls, row: dict) -> "Ticket":
        """Build a Ticket from a SODA API row dict."""
        return cls(
            summons_number=row.get("summons_number", ""),
            plate=row.get("plate", ""),
            state=row.get("state", ""),
            license_type=row.get("license_type"),
            issue_date=_parse_date(row.get("issue_date")),
            violation_time=row.get("violation_time"),
            violation=row.get("violation", ""),
            fine_amount=_parse_decimal(row.get("fine_amount")),
            penalty_amount=_parse_decimal(row.get("penalty_amount")),
            interest_amount=_parse_decimal(row.get("interest_amount")),
            reduction_amount=_parse_decimal(row.get("reduction_amount")),
            payment_amount=_parse_decimal(row.get("payment_amount")),
            amount_due=_parse_decimal(row.get("amount_due")),
            judgment_entry_date=_parse_date(row.get("judgment_entry_date")),
            violation_status=(row.get("violation_status") or None),
            precinct=row.get("precinct"),
            county=row.get("county"),
            issuing_agency=row.get("issuing_agency"),
            summons_image=row.get("summons_image"),
        )

    def to_dict(self) -> dict:
        """JSON-friendly dict (Decimal -> str, date -> isoformat string)."""
        d = asdict(self)
        for k, v in list(d.items()):
            if isinstance(v, Decimal):
                d[k] = str(v)
            elif isinstance(v, date):
                d[k] = v.isoformat()
        return d

    @property
    def is_judgment(self) -> bool:
        """True if the ticket has moved to judgment status (past 75-day window).

        Three signals (any of these is sufficient):
          * judgment_entry_date is set
          * violation_status explicitly says JUDGMENT
          * interest has been accruing (interest_amount > 0), which only
            happens after a ticket goes to judgment
        """
        if self.judgment_entry_date is not None:
            return True
        if (self.violation_status or "").upper() == "JUDGMENT":
            return True
        if self.interest_amount > 0:
            return True
        return False

    @property
    def days_since_issued(self) -> Optional[int]:
        if self.issue_date is None:
            return None
        return (date.today() - self.issue_date).days
