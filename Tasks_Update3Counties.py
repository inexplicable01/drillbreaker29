"""Daily market update for King, Snohomish, Skagit and Pierce: sold, for-sale and pending listings, then the email.

Default (--mode county): searches Zillow a whole county at a time, in-process. This catches homes outside
city limits that use a city's mailing address and towns that aren't on the city list. It needs the app's
virtualenv and database, so run it on the server (it switches to the virtualenv itself):
    python3 ~/drillbreaker29/Tasks_Update3Counties.py --base prod
--mode city keeps the old city-by-city HTTP calls to the maintenance endpoints.
--base only picks where the zone stats, market trends and email requests go.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

# The server's default Pythons can't load the app, so switch to its virtualenv whatever the scheduled task uses
VENV = os.path.expanduser('~/.virtualenvs/breakervenv')
VENV_PYTHON = os.path.join(VENV, 'bin', 'python')
if os.path.exists(VENV_PYTHON) and os.path.realpath(sys.prefix) != os.path.realpath(VENV):
    print(f"Relaunching with {VENV_PYTHON}", flush=True)
    os.execv(VENV_PYTHON, [VENV_PYTHON, os.path.abspath(__file__)] + sys.argv[1:])

import argparse
from datetime import datetime

import requests

parser = argparse.ArgumentParser()
parser.add_argument(
    "--base",
    choices=["local", "prod"],
    default="local",
    help="Which base URL to use: 'local' or 'prod' (default: local)",
)
parser.add_argument(
    "--county",
    action="append",
    help="Only update these counties (repeatable); default is all four",
)
parser.add_argument(
    "--mode",
    choices=["county", "city"],
    default="county",
    help="county: whole-county searches in-process (default); city: the old per-city HTTP calls",
)
parser.add_argument(
    "--max-rechecks",
    type=int,
    default=600,
    help="County mode: most stale for-sale listings to re-check one by one in a run (default 600)",
)

args = parser.parse_args()

if args.base == "local":
    base = "http://127.0.0.1:5000/"
else:  # "prod"
    base = "https://www.drillbreaker29.com/"


getcitylisturl = base + "maintanance/getCityList"
getsoldlistingsurl = base + "maintanance/maintainSoldListings"
getforsalelistingsurl = base + "maintanance/maintainFORSALEListings"
getpendinglistingsurl = base + "maintanance/maintainPendingListings"
markettrendsurl = base + "maintanance/marketTrends"

# Pierce added 2026-11: wayber_erp seller leads in Puyallup/Graham had no
# recent comps on the weekly cadence
COUNTIES = args.county or ["King", "Snohomish", "Skagit", "Pierce"]


def call(url, city, doz):
    """One maintenance step for a city: its stats, or an error string."""
    try:
        res = requests.request("PATCH", url, data={'doz': str(doz), 'city': city}, timeout=3600)
        body = res.json() if res.headers.get('content-type', '').startswith('application/json') else {}
        if res.status_code != 200 or body.get('status') == 'failure':
            return None, f"HTTP {res.status_code} {body.get('message', '')}".strip()
        return body.get('stats', {}), None
    except Exception as e:
        return None, str(e)[:200]


# What the email needs from the run, per county
run = {}
failures = []           # "Puyallup sold: HTTP 500 ..."
price_cuts = []         # biggest price drops among active listings today
back_on_market = []     # pending -> for sale
stale_line = None       # county mode: how the stale re-check went


def new_totals(areas):
    return {'cities': areas, 'new_sold': 0, 'new_listings': 0, 'price_changes': 0,
            'back_on_market': 0, 'active_listings': 0, 'record_errors': 0}


def add_sold(totals, sold):
    totals['new_sold'] += sold.get('new_sold', 0) + sold.get('pending_to_sold', 0) + sold.get('forsale_to_sold', 0)
    totals['record_errors'] += sold.get('errors', 0)


def add_for_sale(totals, forsale, county):
    totals['active_listings'] += forsale.get('active_homes', 0)  # houses, townhomes, condos
    totals['new_listings'] += forsale.get('new_for_sale', 0)
    totals['price_changes'] += forsale.get('price_changes', 0)
    totals['record_errors'] += forsale.get('errors', 0)
    for p in forsale.get('price_changes_list', []):
        if p.get('is_land'):
            continue
        if p.get('old_price') and p.get('new_price') and p['new_price'] < p['old_price']:
            price_cuts.append(dict(p, county=county, drop=p['old_price'] - p['new_price']))


def add_pending(totals, pending, county):
    totals['back_on_market'] += pending.get('pending_to_forsale', 0)
    totals['record_errors'] += pending.get('errors', 0)
    for p in pending.get('pending_to_forsale_list', []):
        back_on_market.append(dict(p, county=county))


if args.mode == "county":
    os.chdir(HERE)  # the app reads .env from the working folder
    sys.path.insert(0, HERE)
    from app import create_app
    from app.RouteModel.ListingSync import county_listing_sync

    app, _tunnel = create_app()
    with app.app_context():
        result = county_listing_sync(COUNTIES, max_rechecks=args.max_rechecks)
    failures += result['_failures']
    for county in COUNTIES:
        r = result[county]
        totals = new_totals(None)
        add_sold(totals, r.get('sold', {}))
        add_for_sale(totals, r.get('for_sale', {}), county)
        add_pending(totals, r.get('pending', {}), county)
        run[county] = totals
    s = result['_stale']
    stale_line = (f"Stale re-check: {s['rechecked']} for-sale listings no longer in the search re-checked"
                  + (f", {s['recheck_deferred']} left for later runs" if s['recheck_deferred'] else ""))
else:
    for county in COUNTIES:
        cities = requests.get(getcitylisturl, params=[("county", county)]).json()["cities"]
        totals = new_totals(len(cities))
        for city in cities:
            print(f"\n{'=' * 60}\nProcessing {county}: {city}\n{'=' * 60}")

            sold, err = call(getsoldlistingsurl, city, 90)
            if err:
                failures.append(f"{city} sold: {err}")
            else:
                add_sold(totals, sold)

            forsale, err = call(getforsalelistingsurl, city, 180)
            if err:
                failures.append(f"{city} for sale: {err}")
            else:
                add_for_sale(totals, forsale, county)

            pending, err = call(getpendinglistingsurl, city, 60)
            if err:
                failures.append(f"{city} pending: {err}")
            else:
                add_pending(totals, pending, county)
        run[county] = totals

requests.request("POST", base + "zonestats/update")

# Trends and the market read (the endpoint adds months of supply from active_listings)
trends, narrative = None, None
try:
    res = requests.post(markettrendsurl, params=[("county", c) for c in COUNTIES], json={'run_summary': run}, timeout=600)
    data = res.json()
    trends, narrative = data.get('trends'), data.get('narrative')
except Exception as e:
    failures.append(f"market trends: {str(e)[:200]}")


# ---------------------------------------------------------------- the email

def money(n):
    if n is None:
        return "n/a"
    return f"${n / 1e6:.2f}M" if n >= 1e6 else f"${round(n / 1000)}k"


def pct(x, digits=0):
    return "n/a" if x is None else f"{x * 100:.{digits}f}%"


def days(x):
    return "n/a" if x is None else f"{x:.0f}"


def change(cur, prev):
    if not cur or not prev:
        return ""
    d = (cur - prev) / prev
    return f" ({'+' if d >= 0 else ''}{d * 100:.0f}%)"


now = datetime.now()
today = f"{now:%b} {now.day}"
total_sold = sum(t['new_sold'] for t in run.values())
total_new = sum(t['new_listings'] for t in run.values())
total_changes = sum(t['price_changes'] for t in run.values())
subject = f"Market update {today}: {total_sold} sold, {total_new} new, {total_changes} price changes"
if failures:
    subject = f"[{len(failures)} failed] " + subject

lines = [subject]

if failures:
    lines += ["", "PROBLEMS"] + [f"• {f}" for f in failures]

if narrative:
    lines += ["", "MARKET READ"] + narrative.splitlines()

if trends:
    end = datetime.strptime(trends['window_end'], '%Y-%m-%d')
    lines += ["", f"30 DAYS TO {end:%b} {end.day} VS THE 30 BEFORE (houses, townhomes, condos; the last week is left out, sales post late)"]
    for county in COUNTIES:
        c = trends['counties'].get(county)
        if not c:
            continue
        cur, prev = c['last_30d'], c['prior_30d']
        t = run.get(county, {})
        mos = (t.get('active_listings', 0) / cur['sold']) if cur['sold'] else None
        lines.append(
            f"{county}: {cur['sold']:,} sold{change(cur['sold'], prev['sold'])} · median {money(cur['median_price'])}{change(cur['median_price'], prev['median_price'])}"
            f" · {pct(cur['sale_to_list'], 1)} of list (was {pct(prev['sale_to_list'], 1)}) · {pct(cur['pct_over_asking'])} over asking"
            f" · {days(cur['days_to_pending'])} days to pending (was {days(prev['days_to_pending'])})"
        )
        lines.append(
            f"    Now: {t.get('active_listings', 0):,} active homes · {mos:.1f} months of supply" if mos is not None
            else f"    Now: {t.get('active_listings', 0):,} active homes"
        )

    cities = [c for c in trends['cities'] if c['sale_to_list']]
    if len(cities) >= 6:
        hot = sorted(cities, key=lambda c: -c['sale_to_list'])[:3]
        cool = sorted(cities, key=lambda c: c['sale_to_list'])[:3]
        fmt = lambda c: f"{c['city']} {pct(c['sale_to_list'], 1)} of list, {days(c['days_to_pending'])} days ({c['sold']} sales)"
        lines += ["", "HOTTEST: " + "; ".join(fmt(c) for c in hot), "COOLEST: " + "; ".join(fmt(c) for c in cool)]

lines += ["", "TODAY'S RUN"]
for county in COUNTIES:
    t = run[county]
    area = "" if t['cities'] is None else f" ({t['cities']} {'city' if t['cities'] == 1 else 'cities'})"
    lines.append(f"{county}{area}: {t['new_sold']} sold · {t['new_listings']} new listings · "
                 f"{t['price_changes']} price changes · {t['back_on_market']} back on market"
                 + (f" · {t['record_errors']} records skipped" if t['record_errors'] else ""))

if stale_line:
    lines.append(stale_line)

if price_cuts:
    top = sorted(price_cuts, key=lambda p: -p['drop'] / p['old_price'])[:5]
    lines += ["", "BIGGEST PRICE CUTS"] + [
        f"• {p['address']}: {money(p['old_price'])} → {money(p['new_price'])} (-{p['drop'] / p['old_price'] * 100:.0f}%)" for p in top]

if back_on_market:
    lines += ["", "BACK ON THE MARKET"] + [f"• {p['address']} ({money(p.get('price'))})" for p in back_on_market[:8]]
    if len(back_on_market) > 8:
        lines.append(f"  and {len(back_on_market) - 8} more")

email_message = "\n".join(lines)
url_health = f"{base}email/email_healthcheck"
response = requests.post(url_health, json={'message': email_message})
print(f"\nEmail sent: {response.status_code}")
print(email_message)
