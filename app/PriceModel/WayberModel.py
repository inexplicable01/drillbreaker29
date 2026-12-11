"""Wayber price model: predicts what a pending home will sell for.

It learns sale price / original list price from recent sales in BriefListing (location, size, type, age,
days from listing to pending), so a guess is ratio x original list price.

It improves along the way:
  - retrain() refits on the latest sales. A new version only goes live if it does at least as well as the
    current one on sales the current one never saw.
  - predict_pending() logs one guess per home the first time it is seen pending, next to Zillow's Zestimate
    at that moment; score_predictions() scores both once the home sells. That live record is the scoreboard.
"""
import json
import os
import time
from datetime import datetime, timedelta

import joblib
import numpy as np
import pandas as pd
from sqlalchemy import text

from app.DBModels.WayberModel import WayberModelVersion, WayberPrediction
from app.extensions import db
from app.useful_func import print_and_log

MODEL_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'models')
HOME_TYPES = ['SINGLE_FAMILY', 'TOWNHOUSE', 'CONDO', 'MULTI_FAMILY', 'MANUFACTURED', 'APARTMENT', 'LOT']
FEATURES = ['log_list', 'log_sqft', 'beds', 'baths', 'home_type_code', 'lat', 'lon', 'year_built', 'lot_sqft',
            'd2p', 'list_ppsf', 'is_new', 'zip_ratio', 'ppsf_vs_zip', 'zip_n']
TRAIN_DAYS = 450  # sales used for training
HOLDOUT_DAYS = 42  # most recent sales held back to measure a candidate
MIN_COMPARE_ROWS = 200  # unseen sales needed before a new version can replace the live one
RATIO_RANGE = (0.6, 1.6)  # sale/list outside this is almost always bad data (partial interest, typo)
PREDICT_RATIO_CLIP = (0.7, 1.4)

# Training rows: one per sold home. listprice = price at the most recent "Listed for sale" event.
SOLD_SQL = text("""
    SELECT zpid, soldtime, soldprice, listprice AS list_price, livingArea AS sqft, bedrooms AS beds,
           bathrooms AS baths, homeType AS home_type, zipcode, latitude + 0.0 AS lat, longitude + 0.0 AS lon,
           yearBuilt AS year_built, lotAreaValue, lotAreaUnit, list2penddays AS d2p, newConstructionType
    FROM BriefListing
    WHERE homeStatus = 'RECENTLY_SOLD' AND soldprice > 0 AND listprice > 0 AND livingArea > 0
      AND soldtime > :since""")

PENDING_SQL = text("""
    SELECT b.zpid, b.price AS current_price, b.listprice AS list_price, b.livingArea AS sqft, b.bedrooms AS beds,
           b.bathrooms AS baths, b.homeType AS home_type, b.zipcode, b.city, b.latitude + 0.0 AS lat,
           b.longitude + 0.0 AS lon, b.yearBuilt AS year_built, b.lotAreaValue, b.lotAreaUnit,
           b.list2penddays AS d2p, b.newConstructionType, b.zestimate
    FROM BriefListing b LEFT JOIN wayber_predictions p ON p.zpid = b.zpid
    WHERE b.homeStatus = 'PENDING' AND p.id IS NULL AND b.livingArea > 0
      AND COALESCE(NULLIF(b.listprice, 0), b.price) > 0""")


# ---------- features ----------

def _lot_sqft(value, unit):
    if value is None or pd.isna(value):
        return np.nan
    return float(value) * 43560 if str(unit or '').lower().startswith('acre') else float(value)


def _prepare(df):
    """Normalise raw columns (from SQL or a single-home dict) into model inputs, without zip features."""
    df = df.copy()
    for col in ('list_price', 'sqft', 'beds', 'baths', 'lat', 'lon', 'year_built', 'd2p'):
        df[col] = pd.to_numeric(df.get(col), errors='coerce')
    if 'lot_sqft' not in df:
        df['lot_sqft'] = [_lot_sqft(v, u) for v, u in zip(df.get('lotAreaValue', [None] * len(df)),
                                                          df.get('lotAreaUnit', [None] * len(df)))]
    df['zipcode'] = df['zipcode'].astype(str).str[:5]
    df['log_list'] = np.log(df.list_price)
    df['log_sqft'] = np.log(df.sqft)
    df['list_ppsf'] = df.list_price / df.sqft
    df['home_type_code'] = [HOME_TYPES.index(t) if t in HOME_TYPES else len(HOME_TYPES) for t in df.home_type]
    df['is_new'] = df.get('newConstructionType', pd.Series([None] * len(df), index=df.index)).notna().astype(int)
    return df


def _zip_table(train):
    z = train.groupby('zipcode').agg(zip_ratio=('y', 'median'), zip_ppsf=('list_ppsf', 'median'), zip_n=('y', 'size'))
    return z.to_dict('index')


def _add_zip(df, zip_table):
    rows = [zip_table.get(z, {}) for z in df.zipcode]
    df['zip_ratio'] = [r.get('zip_ratio', np.nan) for r in rows]
    df['zip_n'] = [r.get('zip_n', 0) for r in rows]
    df['ppsf_vs_zip'] = df.list_ppsf / pd.Series([r.get('zip_ppsf', np.nan) for r in rows], index=df.index)
    return df


# ---------- training ----------

def load_sales(days=TRAIN_DAYS):
    since = int(time.time() - days * 86400)
    df = pd.read_sql(SOLD_SQL, db.engine, params={'since': since})
    df = _prepare(df)
    ratio = df.soldprice / df.list_price
    df = df[(ratio > RATIO_RANGE[0]) & (ratio < RATIO_RANGE[1])].copy()
    df['y'] = np.log(df.soldprice / df.list_price)
    return df


def _fit(train):
    from sklearn.ensemble import HistGradientBoostingRegressor
    zip_table = _zip_table(train)
    x = _add_zip(train.copy(), zip_table)[FEATURES]
    model = HistGradientBoostingRegressor(max_iter=600, learning_rate=0.04, max_leaf_nodes=31, min_samples_leaf=40,
                                          categorical_features=[FEATURES.index('home_type_code')],
                                          loss='absolute_error', random_state=0)
    model.fit(x, train.y)
    return {'model': model, 'zip_table': zip_table, 'data_end': int(train.soldtime.max())}


def _predict_prices(bundle, df):
    x = _add_zip(df.copy(), bundle['zip_table'])[FEATURES]
    ratio = np.clip(np.exp(bundle['model'].predict(x)), *PREDICT_RATIO_CLIP)
    prices = ratio * df.list_price.values
    # Sold rows don't keep price cuts, so the model only knows the original list price. If the asking price was
    # cut, don't guess above the reduced ask. (Predictions log current_price, so a later version can learn this.)
    if 'current_price' in df:
        current = pd.to_numeric(df.current_price, errors='coerce').values
        was_cut = np.nan_to_num(current, nan=np.inf) < df.list_price.values
        prices = np.where(was_cut, np.minimum(prices, current), prices)
    return np.round(prices / 1000) * 1000


def _median_error(pred, actual):
    return float(np.median(np.abs(np.asarray(pred) - actual.values) / actual.values))


def _model_path(version):
    return os.path.join(MODEL_DIR, f'wayber_price_{version}.joblib')


def retrain():
    """Train a candidate on the latest sales; promote it if it does no worse than the live model.

    Returns the WayberModelVersion row."""
    sales = load_sales()
    version = datetime.utcnow().strftime('v%Y%m%d-%H%M')
    holdout_start = sales.soldtime.max() - HOLDOUT_DAYS * 86400
    before, holdout = sales[sales.soldtime < holdout_start], sales[sales.soldtime >= holdout_start]

    # Report card: candidate trained without the most recent 6 weeks, scored on them
    report = _fit(before)
    row = WayberModelVersion(version=version, train_rows=len(sales), holdout_rows=len(holdout),
                             holdout_error=_median_error(_predict_prices(report, holdout), holdout.soldprice),
                             list_price_error=_median_error(holdout.list_price, holdout.soldprice))

    # Gate: same data cutoff as the live model, scored on the sales it hasn't seen
    live_version, live = load_live()
    promote, notes = True, 'first model'
    if live:
        unseen = sales[sales.soldtime > live['data_end']]
        row.compared_to, row.compared_rows = live_version, len(unseen)
        if len(unseen) < MIN_COMPARE_ROWS:
            promote, notes = False, f'only {len(unseen)} sales since {live_version}; need {MIN_COMPARE_ROWS} to compare'
        else:
            challenger = _fit(sales[sales.soldtime <= live['data_end']])
            row.current_error = _median_error(_predict_prices(live, unseen), unseen.soldprice)
            row.candidate_error = _median_error(_predict_prices(challenger, unseen), unseen.soldprice)
            promote = row.candidate_error <= row.current_error * 1.02
            notes = (f"candidate {row.candidate_error:.2%} vs live {row.current_error:.2%} on {len(unseen)} unseen sales: "
                     + ('promoted (refit on all sales)' if promote else 'kept live model'))

    if promote:
        final = _fit(sales)
        final['version'] = version
        os.makedirs(MODEL_DIR, exist_ok=True)
        joblib.dump(final, _model_path(version))
        _cache.clear()
    row.promoted, row.notes = promote, notes
    db.session.add(row)
    db.session.commit()
    print_and_log(f"[Wayber] trained {version}: holdout {row.holdout_error:.2%} vs list price {row.list_price_error:.2%}; {notes}")
    return row


# ---------- live model ----------

_cache = {}


def load_live():
    """(version, bundle) of the newest promoted model whose file is on this machine, else (None, None)."""
    for row in WayberModelVersion.query.filter_by(promoted=True).order_by(WayberModelVersion.trained_at.desc()).limit(5):
        path = _model_path(row.version)
        if os.path.exists(path):
            if row.version not in _cache:
                _cache.clear()
                _cache[row.version] = joblib.load(path)
            return row.version, _cache[row.version]
    return None, None


def predict_home(home):
    """Wayber's guess for one home. home: dict with list_price (original), current_price (asking now), sqft, beds,
    baths, home_type, zipcode, lat, lon, year_built, lot_sqft, d2p, newConstructionType.
    Returns (price, version) or (None, None)."""
    version, bundle = load_live()
    if not bundle or not home.get('list_price') or not home.get('sqft'):
        return None, None
    df = _prepare(pd.DataFrame([home]))
    return int(_predict_prices(bundle, df)[0]), version


def predict_pending(limit=5000):
    """Log a guess for every pending home that doesn't have one yet. Returns how many were added."""
    version, bundle = load_live()
    if not bundle:
        return 0
    df = pd.read_sql(PENDING_SQL, db.engine)
    if df.empty:
        return 0
    df = df.head(limit)
    df['list_price'] = df.list_price.where(df.list_price > 0, df.current_price)
    df = _prepare(df)
    prices = _predict_prices(bundle, df)
    now = datetime.utcnow()
    db.session.bulk_save_objects([
        WayberPrediction(zpid=int(r.zpid), model_version=version, predicted_price=int(p), list_price=int(r.list_price),
                         current_price=int(r.current_price) if r.current_price else None,
                         zestimate=int(r.zestimate) if r.zestimate and r.zestimate > 0 else None,
                         home_type=r.home_type, city=r.city, source='pending', predicted_at=now)
        for r, p in zip(df.itertuples(), prices)])
    db.session.commit()
    return len(df)


def record_game_prediction(zpid, price, version, list_price, current_price, zestimate, home_type, city):
    """Game homes get their guess from fresh Zillow data; keep it as the home's prediction (replacing a sweep guess)."""
    pred = WayberPrediction.query.filter_by(zpid=zpid).first() or WayberPrediction(zpid=zpid)
    pred.model_version, pred.predicted_price, pred.list_price = version, price, list_price
    pred.current_price, pred.zestimate, pred.home_type, pred.city = current_price, zestimate, home_type, city
    pred.source, pred.predicted_at = 'game', datetime.utcnow()
    db.session.add(pred)


def score_predictions():
    """Fill in sale prices for predicted homes that have sold (from BriefListing, no API calls)."""
    rows = db.session.execute(text("""
        SELECT p.id, b.soldprice, b.soldtime FROM wayber_predictions p JOIN BriefListing b ON b.zpid = p.zpid
        WHERE p.scored_at IS NULL AND b.homeStatus = 'RECENTLY_SOLD' AND b.soldprice > 0
          AND (b.soldtime IS NULL OR b.soldtime >= UNIX_TIMESTAMP(p.predicted_at) - 86400)""")).fetchall()
    now = datetime.utcnow()
    for pred_id, sold_price, sold_time in rows:
        pred = db.session.get(WayberPrediction, pred_id)
        pred.sold_price = int(sold_price)
        pred.sold_at = datetime.utcfromtimestamp(sold_time).date() if sold_time else None
        pred.scored_at = now
    db.session.commit()
    return len(rows)


def scoreboard(days=None):
    """Wayber vs Zillow vs list price on every scored prediction (optionally only the last N days)."""
    query = WayberPrediction.query.filter(WayberPrediction.scored_at.isnot(None))
    if days:
        query = query.filter(WayberPrediction.scored_at >= datetime.utcnow() - timedelta(days=days))
    preds = query.all()
    both = [p for p in preds if p.zestimate]
    def med(values):
        values = [v for v in values if v is not None]
        return float(np.median(values)) if values else None
    return {
        'scored': len(preds),
        'wayber_error': med(p.error_pct(p.predicted_price) for p in preds),
        'asking_error': med(p.error_pct(p.current_price or p.list_price) for p in preds),
        'with_zestimate': len(both),
        'wayber_error_vs_z': med(p.error_pct(p.predicted_price) for p in both),
        'zillow_error': med(p.error_pct(p.zestimate) for p in both),
        'wayber_wins': sum(1 for p in both if p.error_pct(p.predicted_price) < p.error_pct(p.zestimate)),
        'pending_open': WayberPrediction.query.filter(WayberPrediction.scored_at.is_(None)).count(),
    }
