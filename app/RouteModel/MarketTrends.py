# Market trends for the daily county update email: each county's last 30
# days of sales against the 30 before, and a short read on what it means
# written by Claude. Sold dates come from soldtime (unix seconds); dateSold
# stopped being written in late 2025. Inventory isn't computed here: stale
# FOR_SALE rows linger and listtime/lpctime are sparse, so the email takes
# active listings, new listings and price changes from the day's for-sale
# run instead (Tasks_Update3Counties.py).
import json
import os
import time
from statistics import median

from sqlalchemy import text

from app.extensions import db

HOME_TYPES = ('SINGLE_FAMILY', 'TOWNHOUSE', 'CONDO')
DAY = 86400
# Below this many sales a median moves too much to call a trend
MIN_SALES = 10
# Sales post late: the most recent week is only about half recorded, so the
# windows end a week ago (30 days to then vs the 30 before)
LAG_DAYS = 7


def _med(values):
    values = [v for v in values if v is not None]
    return median(values) if values else None


def _sold_stats(rows):
    prices = [r['soldprice'] or r['price'] for r in rows if (r['soldprice'] or r['price'])]
    ppsf = [p / r['livingArea'] for r, p in ((r, r['soldprice'] or r['price']) for r in rows)
            if p and r['livingArea'] and r['livingArea'] > 100]
    ratios = []
    for r in rows:
        sold, listed = r['soldprice'] or r['price'], r['listprice']
        if sold and listed and listed > 0 and 0.5 < sold / listed < 1.5:
            ratios.append(sold / listed)
    return {
        'sold': len(rows),
        'median_price': _med(prices),
        'median_ppsf': _med(ppsf),
        'sale_to_list': _med(ratios),
        'pct_over_asking': (sum(1 for x in ratios if x > 1.0) / len(ratios)) if ratios else None,
        'days_to_pending': _med([r['list2penddays'] for r in rows if r['list2penddays'] is not None and r['list2penddays'] >= 0]),
    }


def compute_market_trends(counties, now=None):
    now = int(now or time.time())
    end = now - LAG_DAYS * DAY
    params = {'counties': tuple(counties), 'types': HOME_TYPES, 'since': end - 60 * DAY}
    sold = db.session.execute(text(
        "SELECT w.county, b.city, b.soldtime, b.soldprice, b.price, b.listprice, b.livingArea, b.list2penddays "
        "FROM BriefListing b JOIN WashingtonCities w ON w.City = b.city "
        "WHERE w.county IN :counties AND b.homeType IN :types AND b.homeStatus = 'RECENTLY_SOLD' "
        "AND b.soldtime >= :since AND b.soldtime <= :now"
    ), {**params, 'now': end}).mappings().all()
    cutoff = end - 30 * DAY
    result = {'window_end': time.strftime('%Y-%m-%d', time.localtime(end)), 'counties': {}, 'cities': []}
    for county in counties:
        last = [r for r in sold if r['county'] == county and r['soldtime'] >= cutoff]
        prior = [r for r in sold if r['county'] == county and r['soldtime'] < cutoff]
        result['counties'][county] = {'last_30d': _sold_stats(last), 'prior_30d': _sold_stats(prior)}

    # Cities with enough sales to say something about
    for (county, city) in sorted({(r['county'], r['city']) for r in sold}):
        last = [r for r in sold if r['city'] == city and r['soldtime'] >= cutoff]
        if len(last) < MIN_SALES:
            continue
        stats = _sold_stats(last)
        stats.update({'city': city, 'county': county})
        result['cities'].append(stats)
    return result


def _claude_text(prompt):
    if not os.getenv('ANTHROPIC_API_KEY'):
        return None
    import anthropic
    client = anthropic.Anthropic()
    resp = client.messages.create(
        model='claude-opus-5-5',
        max_tokens=16000,
        messages=[{'role': 'user', 'content': prompt}],
        # SDK 0.72 (last release for Python 3.8) has no output_config/fallbacks params, so send them raw
        extra_headers={'anthropic-beta': 'server-side-fallback-2026-07-01'},
        extra_body={'output_config': {'effort': 'medium'}, 'fallbacks': 'default'},
    )
    if resp.stop_reason == 'refusal':
        return None
    return ''.join(b.text for b in resp.content if getattr(b, 'type', None) == 'text').strip()


def market_read(trends, run_summary=None):
    """4-6 plain-text bullets on what the numbers mean, or None without a key."""
    prompt = (
        "You write the market read at the top of a daily email to a Seattle-area listing agent. "
        "Below are home sales stats (houses, townhomes, condos) for the counties they track: each county's last 30 days "
        "vs the 30 days before, and cities with at least 10 sales in the last 30 days"
        + (", plus today's data run per county: active listings on the market now, new listings and price changes since "
           "the last run, homes back on the market, and months of supply (active listings / sales in the last 30 days)"
           if run_summary else "") + ".\n\n"
        "Write 4 to 6 bullets, each starting with '• ', at most 2 short sentences each, plain text, no headings or markdown. "
        "Say which way each market is moving and what it means for pricing and timing a listing: "
        "heating or cooling, buyers' or sellers' leverage, where homes go over asking or sit, where price cuts are spreading. "
        "Use the numbers (rounded: $850k, 99%, 9 days). Name the hottest and coolest cities. "
        "When a county's prior-30-day sample is under 10 sales or looks thin next to its last 30 days, its data history is incomplete: "
        "don't call that a trend, say comparisons start once there's a full 60 days. "
        "Don't speculate about causes (rates, seasons, news) that aren't in the data.\n\n"
        "Stats:\n" + json.dumps(trends, default=str)
        + ("\n\nToday's run:\n" + json.dumps(run_summary, default=str) if run_summary else "")
    )
    try:
        return _claude_text(prompt)
    except Exception as e:
        print('market_read failed', e)
        return None
