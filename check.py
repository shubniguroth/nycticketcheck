#!/usr/bin/env python3
"""Check for outstanding NYC parking/camera tickets via SODA API.

No captcha, no Playwright, no headed browser. Just a JSON GET against the
NYC Open Data SODA API. Lag is ~1 week for newly-issued tickets but we
gain reliability and run-anywhere headless deployment.

Reads `PLATES` (comma-separated) and `STATE` from .env. Single-plate
`PLATE` is also accepted for backwards compat.

Usage:
    python check.py                        # check all plates from .env
    python check.py --plate MERLIN         # one-off plate
    python check.py --history              # include paid/dismissed
    python check.py --save state.json      # snapshot for diffing across runs
    python check.py --notify               # email if outstanding > 0
    python check.py --notify-on-change \\
                    --save state.json      # only email when summons set changes
    python check.py --json                 # machine-readable output
    python check.py --debug                # dump raw SODA rows
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Optional

import requests
from dotenv import load_dotenv

import notify
import soda_lookup
from models import Ticket


def _money(d: Decimal) -> str:
    return f"${d:>9,.2f}"


def _format_table(tickets: list[Ticket]) -> list[str]:
    if not tickets:
        return ["  (none)"]
    today = date.today()
    lines = []
    for t in tickets:
        issued = t.issue_date.isoformat() if t.issue_date else "----------"
        age = (
            f"{(today - t.issue_date).days:>4d}d"
            if t.issue_date
            else "   ?d"
        )
        status = "JUDGMENT" if t.is_judgment else (t.violation_status or "")
        viol = (t.violation or "")[:40]
        plate_box = f"{t.plate} {t.state} {(t.license_type or ''):3s}"
        lines.append(
            f"  {t.summons_number:>10s}  {plate_box:<16s}  "
            f"{issued}  {age}  {viol:<40s}  {_money(t.amount_due)}  {status}"
        )
    return lines


def _parse_plates(args, env_plates: str, env_plate: str) -> list[str]:
    if args.plate:
        return [p.upper().strip() for p in args.plate]
    raw = env_plates or env_plate or ""
    return [p.upper().strip() for p in raw.split(",") if p.strip()]


def _load_previous_summons(state_path: Path) -> set[str]:
    """Read summons_numbers from a previously-saved state.json."""
    if not state_path.exists():
        return set()
    try:
        data = json.loads(state_path.read_text())
        return {t.get("summons_number", "") for t in data.get("tickets", []) if t.get("amount_due") and Decimal(t["amount_due"]) > 0}
    except Exception:
        return set()


CITYPAY_URL = "https://a836-citypay.nyc.gov/citypay/Parking#by-plate-form"


def _html_escape(s: str) -> str:
    return (s.replace("&", "&amp;")
             .replace("<", "&lt;")
             .replace(">", "&gt;")
             .replace('"', "&quot;"))


def _build_html_report(
    plates: list[str],
    state: str,
    all_tickets: list[Ticket],
    grand_total: Decimal,
    grand_outstanding: int,
) -> str:
    today = date.today()
    by_plate: dict[str, list[Ticket]] = {p: [] for p in plates}
    for t in all_tickets:
        if t.amount_due > 0 and t.plate in by_plate:
            by_plate[t.plate].append(t)
        elif t.amount_due > 0:
            # Plate normalization mismatch; group under whatever it returned
            by_plate.setdefault(t.plate, []).append(t)

    plate_list = ", ".join(_html_escape(p) for p in plates)
    parts: list[str] = []
    parts.append(
        f'<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;'
        f'color:#222;max-width:720px;margin:0 auto;padding:16px;">'
    )
    parts.append(
        f'<h2 style="color:#b00020;margin:0 0 8px 0;">'
        f'NYC parking tickets outstanding</h2>'
    )
    parts.append(
        f'<p style="margin:0 0 16px 0;font-size:15px;">'
        f'<strong>${grand_total:,.2f}</strong> across '
        f'<strong>{grand_outstanding}</strong> ticket'
        f'{"s" if grand_outstanding != 1 else ""} '
        f'on <strong>{plate_list}</strong> ({_html_escape(state)}).'
        f'</p>'
    )
    parts.append(
        f'<p style="margin:16px 0 24px 0;">'
        f'<a href="{CITYPAY_URL}" '
        f'style="display:inline-block;background:#1976d2;color:#ffffff;'
        f'padding:12px 24px;border-radius:4px;text-decoration:none;'
        f'font-weight:600;font-size:15px;">'
        f'Pay tickets at NYC CityPay &rarr;</a>'
        f'</p>'
        f'<p style="margin:0 0 24px 0;font-size:13px;color:#555;">'
        f'Click the button, type or paste your plate, click Search to see '
        f'live amounts (with current interest) and pay.'
        f'</p>'
    )

    for plate in by_plate:
        tickets = by_plate[plate]
        if not tickets:
            continue
        subtotal = sum((t.amount_due for t in tickets), Decimal("0"))
        parts.append(
            f'<h3 style="margin:24px 0 8px 0;font-size:15px;'
            f'border-bottom:1px solid #ddd;padding-bottom:4px;color:#444;">'
            f'{_html_escape(plate)} ({_html_escape(state)})</h3>'
        )
        parts.append(
            '<table style="width:100%;border-collapse:collapse;font-size:13px;">'
        )
        parts.append(
            '<tr style="background:#f5f5f5;">'
            '<th style="text-align:left;padding:8px;">Summons</th>'
            '<th style="text-align:left;padding:8px;">Issued</th>'
            '<th style="text-align:left;padding:8px;">Violation</th>'
            '<th style="text-align:left;padding:8px;">Status</th>'
            '<th style="text-align:right;padding:8px;font-variant-numeric:tabular-nums;">Due</th>'
            '</tr>'
        )
        for t in tickets:
            issued = t.issue_date.isoformat() if t.issue_date else "—"
            age = (
                f' <span style="color:#888;">({(today - t.issue_date).days}d ago)</span>'
                if t.issue_date else ""
            )
            status_html = (
                '<span style="color:#b00020;font-weight:600;">JUDGMENT</span>'
                if t.is_judgment
                else _html_escape(t.violation_status or "")
            )
            parts.append(
                f'<tr style="border-bottom:1px solid #eee;">'
                f'<td style="padding:8px;font-family:monospace;">{_html_escape(t.summons_number)}</td>'
                f'<td style="padding:8px;">{issued}{age}</td>'
                f'<td style="padding:8px;">{_html_escape(t.violation)}</td>'
                f'<td style="padding:8px;">{status_html}</td>'
                f'<td style="padding:8px;text-align:right;font-variant-numeric:tabular-nums;">'
                f'${t.amount_due:,.2f}</td>'
                f'</tr>'
            )
        parts.append(
            f'<tr style="background:#fff8e1;font-weight:600;">'
            f'<td colspan="4" style="padding:8px;">Subtotal &mdash; {_html_escape(plate)}</td>'
            f'<td style="padding:8px;text-align:right;font-variant-numeric:tabular-nums;">'
            f'${subtotal:,.2f}</td>'
            f'</tr>'
        )
        parts.append('</table>')

    parts.append(
        f'<p style="margin:24px 0 0 0;font-size:12px;color:#999;line-height:1.5;">'
        f'Amounts shown are SODA dataset estimates (~1 week stale). '
        f'The amount on CityPay at payment time will reflect current daily '
        f'interest accrual; expect 5&ndash;25&cent; per ticket more than shown above.'
        f'</p>'
    )
    parts.append('</div>')
    return "".join(parts)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--plate", action="append", default=None,
                        help="Plate to check. Repeat for multiple. Overrides env.")
    parser.add_argument("--state", default=None, help="State code (default NY)")
    parser.add_argument("--history", action="store_true",
                        help="Include paid/dismissed tickets")
    parser.add_argument("--save", type=Path,
                        help="Save full results to this JSON path")
    parser.add_argument("--json", action="store_true",
                        help="Print JSON to stdout instead of human table")
    parser.add_argument("--notify", action="store_true",
                        help="Send email via SMTP if any outstanding tickets")
    parser.add_argument("--notify-on-change", action="store_true",
                        help="Email ONLY if outstanding summons numbers changed "
                             "since the previous --save snapshot")
    parser.add_argument("--debug", action="store_true",
                        help="Dump the raw SODA response for the first plate")
    args = parser.parse_args()

    load_dotenv()

    plates = _parse_plates(args, os.getenv("PLATES", ""), os.getenv("PLATE", ""))
    if not plates:
        sys.exit(
            "ERROR: no plates configured.\n"
            "  Set PLATES=ABC1234,XYZ9999 in .env, or pass --plate ABC1234"
        )
    state = (args.state or os.getenv("STATE", "NY")).upper().strip()

    previous_summons: set[str] = set()
    if args.notify_on_change and args.save:
        previous_summons = _load_previous_summons(args.save)

    lines: list[str] = []
    all_tickets: list[Ticket] = []
    grand_total = Decimal("0")
    grand_outstanding = 0

    for plate in plates:
        lines.append(f"== {plate} ({state}) ==")
        try:
            if args.debug:
                from urllib.parse import urlencode
                params = {"plate": plate, "state": state, "$where": "amount_due > 0", "$limit": "2"}
                url = f"{soda_lookup.SODA_BASE}?{urlencode(params)}"
                headers = {}
                token = os.getenv("SODA_APP_TOKEN")
                if token:
                    headers["X-App-Token"] = token
                raw = requests.get(url, headers=headers, timeout=15).json()
                lines.append("  -- RAW SODA RESPONSE (first 2 rows) --")
                lines.append(json.dumps(raw, indent=2))
                lines.append("  -- END RAW --")
            tickets = (soda_lookup.query_history if args.history else soda_lookup.query_outstanding)(plate, state)
        except requests.exceptions.RequestException as e:
            lines.append(f"  ! SODA query failed: {e}")
            continue
        except Exception as e:
            lines.append(f"  ! unexpected error: {type(e).__name__}: {e}")
            continue

        if not tickets:
            lines.append("  no tickets")
            lines.append("")
            continue

        outstanding = [t for t in tickets if t.amount_due > 0]
        if outstanding:
            lines.extend(_format_table(outstanding))
        if args.history:
            paid = [t for t in tickets if t.amount_due == 0]
            if paid:
                lines.append(f"  -- paid/dismissed ({len(paid)}, showing 5) --")
                lines.extend(_format_table(paid[:5]))

        sub = sum((t.amount_due for t in outstanding), Decimal("0"))
        lines.append(f"  {plate} subtotal: {_money(sub)} across {len(outstanding)} outstanding")
        lines.append("")

        grand_total += sub
        grand_outstanding += len(outstanding)
        all_tickets.extend(tickets)

    if grand_outstanding:
        lines.append(f"GRAND TOTAL: {_money(grand_total)} across {grand_outstanding} outstanding ticket(s)")
        lines.append("")
        lines.append(f"Pay at: {CITYPAY_URL}")
        lines.append("(Click the link, type your plate, hit Search.)")
    else:
        lines.append("ALL CLEAR: no outstanding tickets")

    report = "\n".join(lines)

    if args.json:
        out = {
            "queried_at": date.today().isoformat(),
            "plates": plates,
            "state": state,
            "outstanding_count": grand_outstanding,
            "outstanding_total": str(grand_total),
            "tickets": [t.to_dict() for t in all_tickets],
        }
        print(json.dumps(out, indent=2))
    else:
        print(report)

    if args.save:
        args.save.parent.mkdir(parents=True, exist_ok=True)
        args.save.write_text(json.dumps(
            {
                "queried_at": date.today().isoformat(),
                "plates": plates,
                "state": state,
                "outstanding_count": grand_outstanding,
                "outstanding_total": str(grand_total),
                "tickets": [t.to_dict() for t in all_tickets],
            },
            indent=2,
        ))
        if not args.json:
            print(f"Saved to {args.save}")

    if args.notify or args.notify_on_change:
        current_summons = {t.summons_number for t in all_tickets if t.amount_due > 0}

        should_send = False
        reason = ""
        if grand_outstanding == 0:
            reason = "no outstanding tickets"
        elif args.notify_on_change:
            new_summons = current_summons - previous_summons
            if new_summons:
                should_send = True
                reason = f"new tickets: {sorted(new_summons)}"
            else:
                reason = "no change in outstanding summons set"
        else:  # --notify
            should_send = True
            reason = "outstanding tickets present"

        if should_send:
            subject = (
                f"NYC Tickets: {_money(grand_total).strip()} outstanding "
                f"({grand_outstanding} ticket{'s' if grand_outstanding != 1 else ''})"
            )
            body_html = _build_html_report(
                plates, state, all_tickets, grand_total, grand_outstanding,
            )
            try:
                notify.send_email(subject, report, body_html=body_html)
                if not args.json:
                    print(f"\nEmail sent: {reason}")
            except notify.SMTPConfigError as e:
                print(f"\n!! Email NOT sent: {e}", file=sys.stderr)
                return 2
            except Exception as e:
                print(f"\n!! Email failed: {type(e).__name__}: {e}", file=sys.stderr)
                return 2
        elif not args.json:
            print(f"\n(no email sent: {reason})")

    return 0


if __name__ == "__main__":
    sys.exit(main())
