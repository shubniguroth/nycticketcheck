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
from dataclasses import dataclass, field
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


def _load_previous_state(
    state_path: Optional[Path],
) -> tuple[dict[str, Decimal], Optional[str], bool]:
    """Read the previous snapshot.

    Returns (outstanding {summons_number: amount_due}, queried_at, have_previous).
    have_previous is False when there is no readable snapshot, which lets the
    caller avoid announcing "NEW" for every ticket on a first or corrupted run.
    """
    if state_path is None or not state_path.exists():
        return {}, None, False
    try:
        data = json.loads(state_path.read_text())
    except Exception:
        return {}, None, False
    prev: dict[str, Decimal] = {}
    for t in data.get("tickets", []):
        summons = t.get("summons_number") or ""
        try:
            amt = Decimal(str(t.get("amount_due", "0")))
        except Exception:
            continue
        if summons and amt > 0:
            prev[summons] = amt
    return prev, data.get("queried_at"), True


@dataclass
class Changes:
    """Diff between the previous snapshot and this run."""

    new: list[Ticket] = field(default_factory=list)
    increased: list[tuple[Ticket, Decimal]] = field(default_factory=list)
    decreased: list[tuple[Ticket, Decimal]] = field(default_factory=list)
    resolved: list[tuple[str, Decimal]] = field(default_factory=list)
    previous_date: Optional[str] = None
    have_previous: bool = False

    @property
    def has_any(self) -> bool:
        return bool(self.new or self.increased or self.decreased or self.resolved)

    @property
    def net_delta(self) -> Decimal:
        total = Decimal("0")
        for t in self.new:
            total += t.amount_due
        for _, d in self.increased:
            total += d
        for _, d in self.decreased:
            total += d
        for _, amt in self.resolved:
            total -= amt
        return total


def _diff_tickets(
    outstanding: list[Ticket],
    previous: dict[str, Decimal],
    previous_date: Optional[str],
    have_previous: bool,
) -> Changes:
    """Compare current outstanding tickets against the previous snapshot.

    Amount-aware: a ticket whose penalty or interest moved is reported even
    though its summons number was already known.
    """
    ch = Changes(previous_date=previous_date, have_previous=have_previous)
    if not have_previous:
        return ch
    seen: set[str] = set()
    for t in outstanding:
        seen.add(t.summons_number)
        if t.summons_number not in previous:
            ch.new.append(t)
            continue
        delta = t.amount_due - previous[t.summons_number]
        if delta > 0:
            ch.increased.append((t, delta))
        elif delta < 0:
            ch.decreased.append((t, delta))
    for summons, amt in previous.items():
        if summons not in seen:
            ch.resolved.append((summons, amt))
    return ch


def _format_changes(ch: Changes) -> list[str]:
    """Plain-text change block for stdout and the text half of the email."""
    if not ch.has_any:
        return []
    since = f" since {ch.previous_date}" if ch.previous_date else ""
    lines = [f"-- CHANGES{since} --"]
    for t in ch.new:
        lines.append(
            f"  NEW        {t.summons_number:>10s}  {_money(t.amount_due).strip():>10s}  "
            f"{(t.violation or '')[:40]}"
        )
    for t, d in ch.increased:
        was = t.amount_due - d
        lines.append(
            f"  INCREASED  {t.summons_number:>10s}  "
            f"${was:,.2f} -> ${t.amount_due:,.2f}  (+${d:,.2f})"
        )
    for t, d in ch.decreased:
        was = t.amount_due - d
        lines.append(
            f"  DECREASED  {t.summons_number:>10s}  "
            f"${was:,.2f} -> ${t.amount_due:,.2f}  (-${abs(d):,.2f})"
        )
    for summons, amt in ch.resolved:
        lines.append(
            f"  RESOLVED   {summons:>10s}  was ${amt:,.2f} (paid or dismissed)"
        )
    lines.append("")
    return lines


def _build_subject(
    grand_total: Decimal,
    grand_outstanding: int,
    ch: Changes,
) -> str:
    """Lead with what changed; fall back to the plain weekly standing balance."""
    plural = "s" if grand_outstanding != 1 else ""
    if ch.new:
        n = len(ch.new)
        return (
            f"NYC Tickets: {n} NEW ticket{'s' if n != 1 else ''}, "
            f"${grand_total:,.2f} outstanding ({grand_outstanding} ticket{plural})"
        )
    if ch.increased:
        up = sum((d for _, d in ch.increased), Decimal("0"))
        return (
            f"NYC Tickets: amount UP ${up:,.2f} to ${grand_total:,.2f} "
            f"({grand_outstanding} ticket{plural})"
        )
    if grand_outstanding == 0 and ch.resolved:
        n = len(ch.resolved)
        return f"NYC Tickets: ALL CLEAR ({n} ticket{'s' if n != 1 else ''} resolved)"
    if ch.decreased or ch.resolved:
        return (
            f"NYC Tickets: payment posted, ${grand_total:,.2f} still outstanding "
            f"({grand_outstanding} ticket{plural})"
        )
    return (
        f"NYC Tickets: ${grand_total:,.2f} outstanding "
        f"({grand_outstanding} ticket{plural}) - weekly reminder"
    )


CITYPAY_URL = "https://a836-citypay.nyc.gov/citypay/Parking#by-plate-form"


def _html_escape(s: str) -> str:
    return (s.replace("&", "&amp;")
             .replace("<", "&lt;")
             .replace(">", "&gt;")
             .replace('"', "&quot;"))


def _delta_badge(
    t: Ticket,
    deltas: dict[str, Decimal],
    new_summons: set[str],
) -> str:
    """Small inline marker on the Due cell: NEW, or the change since last run."""
    if t.summons_number in new_summons:
        return ('<br><span style="font-size:11px;color:#b00020;font-weight:700;">'
                'NEW</span>')
    d = deltas.get(t.summons_number)
    if d is None or d == 0:
        return ""
    color = "#b00020" if d > 0 else "#1b7f3b"
    sign = "+" if d > 0 else "-"
    return (f'<br><span style="font-size:11px;color:{color};font-weight:700;">'
            f'{sign}${abs(d):,.2f}</span>')


def _build_html_report(
    plates: list[str],
    state: str,
    all_tickets: list[Ticket],
    grand_total: Decimal,
    grand_outstanding: int,
    changes: Optional["Changes"] = None,
) -> str:
    today = date.today()
    changes = changes or Changes()
    delta_by_summons: dict[str, Decimal] = {
        t.summons_number: d for t, d in changes.increased
    }
    delta_by_summons.update({t.summons_number: d for t, d in changes.decreased})
    new_summons: set[str] = {t.summons_number for t in changes.new}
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
    headline = (
        "NYC parking tickets: all clear"
        if grand_outstanding == 0
        else "NYC parking tickets outstanding"
    )
    parts.append(
        f'<h2 style="color:{"#1b7f3b" if grand_outstanding == 0 else "#b00020"};'
        f'margin:0 0 8px 0;">{headline}</h2>'
    )
    if grand_outstanding == 0:
        parts.append(
            f'<p style="margin:0 0 16px 0;font-size:15px;">'
            f'Nothing outstanding on <strong>{plate_list}</strong> '
            f'({_html_escape(state)}) as of today.</p>'
        )
    else:
        parts.append(
            f'<p style="margin:0 0 16px 0;font-size:15px;">'
            f'<strong>${grand_total:,.2f}</strong> across '
            f'<strong>{grand_outstanding}</strong> ticket'
            f'{"s" if grand_outstanding != 1 else ""} '
            f'on <strong>{plate_list}</strong> ({_html_escape(state)}).'
            f'</p>'
        )

    # --- what changed since the last snapshot -------------------------------
    if changes.has_any:
        since = (
            f' since {_html_escape(changes.previous_date)}'
            if changes.previous_date else ''
        )
        rows: list[str] = []
        for t in changes.new:
            rows.append(
                f'<li style="margin:4px 0;"><strong style="color:#b00020;">NEW</strong> '
                f'{_html_escape(t.summons_number)} &middot; '
                f'{_html_escape(t.violation)} &middot; '
                f'<strong>${t.amount_due:,.2f}</strong></li>'
            )
        for t, d in changes.increased:
            rows.append(
                f'<li style="margin:4px 0;"><strong style="color:#b00020;">UP '
                f'${d:,.2f}</strong> {_html_escape(t.summons_number)} &middot; '
                f'${t.amount_due - d:,.2f} &rarr; <strong>${t.amount_due:,.2f}</strong></li>'
            )
        for t, d in changes.decreased:
            rows.append(
                f'<li style="margin:4px 0;"><strong style="color:#1b7f3b;">DOWN '
                f'${abs(d):,.2f}</strong> {_html_escape(t.summons_number)} &middot; '
                f'${t.amount_due - d:,.2f} &rarr; <strong>${t.amount_due:,.2f}</strong></li>'
            )
        for summons, amt in changes.resolved:
            rows.append(
                f'<li style="margin:4px 0;"><strong style="color:#1b7f3b;">RESOLVED</strong> '
                f'{_html_escape(summons)} &middot; was ${amt:,.2f} '
                f'(paid or dismissed)</li>'
            )
        parts.append(
            f'<div style="background:#fffbe6;border-left:4px solid #f0ad4e;'
            f'padding:12px 16px;margin:0 0 20px 0;border-radius:0 4px 4px 0;">'
            f'<div style="font-weight:700;font-size:14px;margin-bottom:6px;">'
            f'What changed{since}</div>'
            f'<ul style="margin:0;padding-left:20px;font-size:14px;">'
            f'{"".join(rows)}</ul></div>'
        )
    elif changes.have_previous and grand_outstanding:
        parts.append(
            f'<p style="margin:0 0 20px 0;font-size:13px;color:#555;">'
            f'No change since the last check'
            f'{" (" + _html_escape(changes.previous_date) + ")" if changes.previous_date else ""}.'
            f'</p>'
        )
    if grand_outstanding:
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
                f'${t.amount_due:,.2f}{_delta_badge(t, delta_by_summons, new_summons)}</td>'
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

    # Load the prior snapshot whenever we might email, so that even the plain
    # weekly reminder can say what moved since last week.
    previous: dict[str, Decimal] = {}
    previous_date: Optional[str] = None
    have_previous = False
    if (args.notify or args.notify_on_change) and args.save:
        previous, previous_date, have_previous = _load_previous_state(args.save)

    lines: list[str] = []
    all_tickets: list[Ticket] = []
    grand_total = Decimal("0")
    grand_outstanding = 0
    failures = 0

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
            failures += 1
            continue
        except Exception as e:
            lines.append(f"  ! unexpected error: {type(e).__name__}: {e}")
            failures += 1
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

    outstanding_now = [t for t in all_tickets if t.amount_due > 0]
    # A failed query returns nothing, which is indistinguishable from "paid".
    # Never diff against a partial result.
    changes = (
        Changes()
        if failures
        else _diff_tickets(outstanding_now, previous, previous_date, have_previous)
    )

    change_lines = _format_changes(changes)
    if change_lines:
        lines.extend(change_lines)

    if failures:
        lines.append(
            f"INCOMPLETE: {failures} plate query(ies) failed; "
            f"this run says nothing about your actual balance."
        )
    elif grand_outstanding:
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

    if args.save and failures:
        print(
            f"\n!! NOT saving state: {failures} plate query(ies) failed. "
            f"Keeping the previous snapshot so next run's diff stays honest.",
            file=sys.stderr,
        )
    elif args.save:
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
        should_send = False
        reason = ""

        if failures:
            reason = "query failures this run; not emailing a possibly bogus picture"
        elif args.notify_on_change:
            # Change-only mode, now amount-aware and resolution-aware.
            if changes.new:
                should_send = True
                reason = f"new tickets: {sorted(t.summons_number for t in changes.new)}"
            elif changes.increased:
                should_send = True
                reason = (
                    "amount increased: "
                    f"{sorted(t.summons_number for t, _ in changes.increased)}"
                )
            elif changes.decreased or changes.resolved:
                should_send = True
                reason = "tickets resolved or amounts decreased"
            elif not have_previous and grand_outstanding:
                should_send = True
                reason = "no previous snapshot; sending baseline"
            else:
                reason = "no change in tickets or amounts"
        else:
            # --notify: standing weekly reminder whenever anything is owed,
            # plus a one-off all-clear when the last ticket drops off.
            if grand_outstanding:
                should_send = True
                reason = (
                    f"outstanding tickets present"
                    + (f"; {len(changes.new)} new" if changes.new else "")
                    + (f"; {len(changes.increased)} increased" if changes.increased else "")
                )
            elif changes.resolved:
                should_send = True
                reason = "all tickets resolved since last check"
            else:
                reason = "no outstanding tickets"

        if should_send:
            subject = _build_subject(grand_total, grand_outstanding, changes)
            body_html = _build_html_report(
                plates, state, all_tickets, grand_total, grand_outstanding,
                changes=changes,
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

    return 3 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
