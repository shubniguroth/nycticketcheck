"""SODA API client for NYC Open Parking and Camera Violations dataset.

Dataset:
    https://data.cityofnewyork.us/City-Government/Open-Parking-and-Camera-Violations/nc67-uf89

Update cadence (per dataset description):
    * New tickets: weekly on Sundays
    * Satisfied tickets removed: daily, Tue-Sun
    Lag: 1-7 days for newly-issued tickets to appear in the API.

App token (optional):
    Without one, you get a small but generally sufficient rate limit per IP.
    With one, your app gets a much higher limit. Get one at:
        https://data.cityofnewyork.us/profile/edit/developer_settings
    Set as SODA_APP_TOKEN env var; the client picks it up automatically.

Field reference (snake_case'd column names from the CSV export):
    plate, state, license_type, summons_number, issue_date, violation_time,
    violation, judgment_entry_date, fine_amount, penalty_amount,
    interest_amount, reduction_amount, payment_amount, amount_due,
    precinct, county, issuing_agency, violation_status, summons_image
"""

from __future__ import annotations

import os
from typing import List, Optional
from urllib.parse import urlencode

import requests

from models import Ticket

DATASET_ID = "nc67-uf89"
SODA_BASE = f"https://data.cityofnewyork.us/resource/{DATASET_ID}.json"

DEFAULT_TIMEOUT = 15.0
DEFAULT_LIMIT = 500


def _query(
    params: dict,
    *,
    app_token: Optional[str] = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[dict]:
    headers = {}
    token = app_token or os.getenv("SODA_APP_TOKEN")
    if token:
        headers["X-App-Token"] = token
    url = f"{SODA_BASE}?{urlencode(params)}"
    resp = requests.get(url, headers=headers, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def query_outstanding(
    plate: str,
    state: str = "NY",
    *,
    app_token: Optional[str] = None,
) -> List[Ticket]:
    """Tickets with amount_due > 0 for a single plate. Newest first."""
    rows = _query(
        {
            "plate": plate.upper().strip(),
            "state": state.upper().strip(),
            "$where": "amount_due > 0",
            "$limit": str(DEFAULT_LIMIT),
            "$order": "issue_date DESC",
        },
        app_token=app_token,
    )
    return [Ticket.from_soda(r) for r in rows]


def query_history(
    plate: str,
    state: str = "NY",
    *,
    app_token: Optional[str] = None,
) -> List[Ticket]:
    """All tickets (paid and unpaid) for a plate. Useful for cross-checking."""
    rows = _query(
        {
            "plate": plate.upper().strip(),
            "state": state.upper().strip(),
            "$limit": str(DEFAULT_LIMIT),
            "$order": "issue_date DESC",
        },
        app_token=app_token,
    )
    return [Ticket.from_soda(r) for r in rows]


def query_by_summons(
    summons_number: str,
    *,
    app_token: Optional[str] = None,
) -> Optional[Ticket]:
    """Look up a single ticket by 10-digit summons number."""
    rows = _query(
        {
            "summons_number": summons_number.strip(),
            "$limit": "1",
        },
        app_token=app_token,
    )
    if not rows:
        return None
    return Ticket.from_soda(rows[0])
