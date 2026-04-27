# NYCTicketCheck

[![Docker](https://github.com/shubniguroth/nycticketcheck/actions/workflows/docker.yml/badge.svg)](https://github.com/shubniguroth/nycticketcheck/actions/workflows/docker.yml)
[![Tests](https://github.com/shubniguroth/nycticketcheck/actions/workflows/tests.yml/badge.svg)](https://github.com/shubniguroth/nycticketcheck/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Periodically checks for outstanding NYC parking and camera tickets. Queries the
[NYC Open Parking and Camera Violations](https://data.cityofnewyork.us/City-Government/Open-Parking-and-Camera-Violations/nc67-uf89)
SODA dataset, prints a summary, optionally emails when new tickets appear.
The email contains a one-click link to NYC CityPay; payment itself is manual.

```
== MERLIN (NY) ==
  4008566004  MERLIN NY SRF     2018-04-17  2931d  BUS LANE VIOLATION                       $   236.56  JUDGMENT
  MERLIN subtotal: $   236.56 across 1 outstanding

== LGM2998 (NY) ==
  5606391600  LGM2998 NY PAS    2025-04-18   373d  MOBILE BUS LANE VIOLATION                $    80.24  JUDGMENT
  5703919216  LGM2998 NY PAS    2025-04-11   380d  MTA CAMERA VIOLATION - DOUBLE PARKING    $    80.24  JUDGMENT
  LGM2998 subtotal: $   160.48 across 2 outstanding

GRAND TOTAL: $   397.04 across 3 outstanding ticket(s)

Pay at: https://a836-citypay.nyc.gov/citypay/Parking#by-plate-form
```

## Why this exists

NYC's official ticket lookup site sits behind reCAPTCHA Enterprise, which rules out clean automation. The same data flows into NYC Open Data on a weekly Sunday cadence, captcha-free. Trade-off: amounts shown are roughly 1 week stale (typically 5 to 25 cents per ticket less than the live balance, due to daily 9% APR interest accrual on judgment violations). Good enough for "do I have outstanding tickets"; not authoritative for payment.

## Quick start (Docker)

```bash
mkdir nycticketcheck && cd nycticketcheck
curl -O https://raw.githubusercontent.com/shubniguroth/nycticketcheck/main/.env.example
mv .env.example .env
$EDITOR .env       # set PLATES, STATE, and SMTP_*

mkdir -p data
docker run --rm \
    --env-file .env \
    -v $(pwd)/data:/data \
    ghcr.io/shubniguroth/nycticketcheck:latest
```

Or with `docker compose`:

```bash
curl -O https://raw.githubusercontent.com/shubniguroth/nycticketcheck/main/docker-compose.yml
docker compose run --rm check
```

The container is published for `linux/amd64` and `linux/arm64`, so it runs on Intel/AMD servers, Apple Silicon Macs, Synology NAS, Raspberry Pi, etc.

## Quick start (local Python)

```bash
git clone https://github.com/shubniguroth/nycticketcheck && cd nycticketcheck
make setup       # creates .venv, installs requests + python-dotenv, copies .env
$EDITOR .env
make check       # smoke test
make check-cron  # the cron-friendly variant: save snapshot + email on change
```

Two dependencies: `requests` and `python-dotenv`. Email uses stdlib `smtplib`.

## Configuration

All configuration is via environment variables (or `.env` file). Required:

```
PLATES=MERLIN,LGM2998      # comma-separated; include predecessor plates
STATE=NY
```

Why comma-separated plates? NYC's live site links predecessor plates to your current registration automatically. The SODA API does not. List every plate you've held under the same registration to get full coverage.

Optional rate-limit upgrade:

```
SODA_APP_TOKEN=...         # https://data.cityofnewyork.us/profile/edit/developer_settings
```

For email notifications:

```
SMTP_HOST=email-smtp.us-east-1.amazonaws.com
SMTP_PORT=587
SMTP_USER=AKIA...
SMTP_PASSWORD=BX...
SMTP_FROM=tickets@your-verified-domain.com
SMTP_TO=jim@yourdomain.com
SMTP_TLS_MODE=starttls
```

`.env.example` has worked examples for SES, Gmail (app password), and Postmark.

## Deployment patterns

The container is one-shot by design: it runs the check, persists state,
and exits. Recurring execution is delegated to whatever scheduler you
prefer.

### Synology Task Scheduler (or similar; recommended for most homelabs)

Control Panel -> Task Scheduler -> Create -> Scheduled Task -> User-defined script

```
cd /volume2/docker/nycticketcheck && docker compose run --rm check
```

Schedule: Weekly, Monday 08:00. Run as root (Synology Docker requires it).

Pros: integrates with Synology's existing notification/audit infrastructure; restarts cleanly after Synology updates; state.json lives on RAID storage.

Cons: Synology Task Scheduler logs are scattered across DSM; debugging failures requires SSH'ing in to read `docker compose logs`.

### GitHub Actions cron (no homelab required)

Rename `.github/workflows/check.yml.disabled` to `check.yml`, then set repo
variables and secrets per the file's header comment.

Pros: zero local infrastructure; runs even when home machines are off;
secrets centralized in GitHub.

Cons: SMTP creds live in GitHub's secret store rather than your homelab;
GHA cron has up to 15 min jitter; actions/cache occasionally evicts
state.json after long inactivity, which can produce one spurious "all old
tickets are new" email.

## Usage

```bash
make check               # print to stdout, no email
make check-history       # include paid/dismissed
make check-save          # print + save state.json
make check-notify        # print + email if any outstanding (noisy: weekly emails)
make check-cron          # print + save + email ONLY when summons set changes
```

`make check-cron` is what you want for scheduled runs. It compares the
current outstanding summons numbers against the previous `state.json`
snapshot; you only get email when a new ticket appears (or an existing
one gets paid). The same three judgment tickets won't email you every week.

Direct CLI:

```bash
python check.py --plate MERLIN --plate LGM2998 --json
python check.py --debug                          # dump raw SODA response
python check.py --notify-on-change --save state.json
```

## Email format

When `--notify` (or `--notify-on-change` with a diff) fires, the email
contains:

* subject: `NYC Tickets: $397.04 outstanding (3 tickets)`
* a prominent button linking to CityPay's plate-search tab
* an HTML table of outstanding tickets grouped by plate, with judgment status flagged
* footer noting the SODA data lag

A plain-text alternative is included for terminal mail clients.

The CityPay link drops you on the search form with the plate-search tab
pre-activated via URL fragment (`#by-plate-form`). You type or paste the
plate from the email subject, click Search, and the live amounts show up.
That's where you actually pay. There is no way to deep-link past the
search submit because that's a POST behind reCAPTCHA Enterprise; the
plate-tab link is the closest you can get.

## Data freshness

The SODA dataset updates new tickets weekly on Sundays and removes
satisfied tickets daily Tue through Sun. Comparing observed deltas against
NYC's 9% APR on judgment violations:

| Ticket type   | Live amount | SODA amount | Implied lag |
|---------------|-------------|-------------|-------------|
| ~$80 (recent) | $80.37      | $80.24      | ~6.6 days   |
| ~$237 (2018)  | $236.80     | $236.56     | ~4.1 days   |

Treat the SODA balance as a ~1-week-stale lower bound. The live site
recomputes on view.

## Files

```
check.py            CLI entrypoint
soda_lookup.py      SODA API client
models.py           Ticket dataclass
notify.py           SMTP email sender (stdlib smtplib)
Dockerfile          python:3.13-slim, non-root, ~95 MB
docker-compose.yml  One-shot run pattern for homelab
.github/workflows/  Docker build + tests; optional GHA cron
.github/dependabot.yml  Weekly auto-PRs for python/docker/actions updates
tests/              pytest tests
```

## License

MIT. See [LICENSE](LICENSE).
