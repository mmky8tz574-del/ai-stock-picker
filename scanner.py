"""A股主板选股扫描器 V1.2：多行情源、缓存与温和请求。
说明：免费数据源可能变更或限流；备用源可用性取决于 AKShare 版本和上游服务。
"""
import os
import time
import threading
from datetime import datetime, timedelta

import akshare as ak
import numpy as np
import pandas as pd

MAX_MARKET_CAP_YI = 80
MAX_PRICE = 10.0
TURNOVER_MIN = 3.0
TURNOVER_MAX = 8.0
VOLUME_RATIO_MIN = 1.5
LOW_POSITION_MAX = 0.30
REQUEST_GAP_SECONDS = 0.8
CACHE_TTL_SECONDS = 15 * 60

_cache = {}
_cache_lock = threading.Lock()
_request_lock = threading.Lock()
_last_request_at = 0.0


def num(v):
    try:
        if pd.isna(v):
            return np.nan
        return float(str(v).replace(',', '').replace('%', '').strip())
    except Exception:
        return np.nan


def _cached(key, loader, ttl=CACHE_TTL_SECONDS):
    now = time.time()
    with _cache_lock:
        entry = _cache.get(key)
        if entry and now - entry[0] < ttl:
            return entry[1].copy(deep=True)
    value = loader()
    if value is None:
        value = pd.DataFrame()
    with _cache_lock:
        _cache[key] = (time.time(), value.copy(deep=True))
    return value.copy(deep=True)


def _paced_call(fn, *args, **kwargs):
    global _last_request_at
    with _request_lock:
        wait = REQUEST_GAP_SECONDS - (time.time() - _last_request_at)
        if wait > 0:
            time.sleep(wait)
        try:
            return fn(*args, **kwargs)
        finally:
            _last_request_at = time.time()


def _normalize_spot(df, source):
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.copy()
    # Sina spot field names differ from Eastmoney; normalize common aliases.
    aliases = {
        '代码': ['代码', 'code', 'symbol'],
        '名称': ['名称', 'name'],
        '最新价': ['最新价', '最新', 'trade', 'price', '现价'],
        '总市值': ['总市值', '总市值(元)', '市值'],
        '换手率': ['换手率', 'turnover'],
        '量比': ['量比', 'volume_ratio'],
        '市盈率-动态': ['市盈率-动态', '动态市盈率', '市盈率', '市盈率(动)'],
    }
    rename = {}
    cols = set(df.columns)
    for target, choices in aliases.items():
        for choice in choices:
            if choice in cols:
                rename[choice] = target
                break
    df = df.rename(columns=rename)
    if '代码' not in df.columns and 'symbol' in df.columns:
        df['代码'] = df['symbol'].astype(str).str[-6:]
    if '代码' not in df.columns or '最新价' not in df.columns:
        return pd.DataFrame()
    # Some Sina snapshots do not expose market cap / turnover / volume ratio.
    # Do not fabricate these fields: those rows cannot pass the V1.2 filters.
    for col in ['名称', '总市值', '换手率', '量比', '市盈率-动态']:
        if col not in df.columns:
            df[col] = np.nan
    return df


def get_spot():
    def load():
        errors = []
        # Primary: Eastmoney snapshot. Fallback: Sina snapshot.
        for label, fn in [('东方财富', getattr(ak, 'stock_zh_a_spot_em', None)),
                          ('新浪财经', getattr(ak, 'stock_zh_a_spot', None))]:
            if fn is None:
                continue
            try:
                raw = _paced_call(fn)
                normalized = _normalize_spot(raw, label)
                if not normalized.empty:
                    normalized.attrs['source'] = label
                    return normalized
                errors.append(f'{label}行情字段不完整')
            except Exception as exc:
                errors.append(f'{label}:{str(exc)[:160]}')
        raise RuntimeError('所有实时行情源均不可用：' + '；'.join(errors))
    return _cached('spot', load, ttl=90)


def _daily_history(code, start, end):
    errors = []
    # Tencent daily history is tried first; Eastmoney is the fallback.
    tx = getattr(ak, 'stock_zh_a_hist_tx', None)
    em = getattr(ak, 'stock_zh_a_hist', None)
    attempts = []
    if tx is not None:
        attempts.append(('腾讯财经', lambda: _paced_call(tx, symbol=code, start_date=start, end_date=end, adjust='')))
    if em is not None:
        attempts.append(('东方财富', lambda: _paced_call(em, symbol=code, period='daily', start_date=start, end_date=end, adjust='')))
    for label, call in attempts:
        try:
            df = call()
            if df is None or df.empty:
                errors.append(label + '无数据')
                continue
            df = df.rename(columns={'日期':'date','收盘':'close','最高':'high','最低':'low',
                                    '换手率':'turnover','成交量':'volume','涨跌幅':'pct_change',
                                    '涨跌幅(%)':'pct_change','amount':'amount'})
            # Tencent sometimes returns English column names.
            df = df.rename(columns={'date':'date','close':'close','high':'high','low':'low',
                                    'turnover':'turnover','volume':'volume'})
            if 'date' not in df.columns or 'close' not in df.columns:
                errors.append(label + '字段不完整')
                continue
            for col in ['close', 'high', 'low', 'turnover', 'volume', 'pct_change']:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors='coerce')
            if 'pct_change' not in df.columns:
                df['pct_change'] = pd.to_numeric(df['close'], errors='coerce').pct_change() * 100
            if 'turnover' not in df.columns:
                df['turnover'] = np.nan
            if 'high' not in df.columns:
                df['high'] = df['close']
            if 'low' not in df.columns:
                df['low'] = df['close']
            df.attrs['source'] = label
            return df.dropna(subset=['close']).reset_index(drop=True)
        except Exception as exc:
            errors.append(f'{label}:{str(exc)[:120]}')
    raise RuntimeError('日线历史数据源均失败：' + '；'.join(errors))


def get_hist(code, period, count_days=150):
    # Weekly/monthly MACD needs at least 35 completed bars. Fetch four years
    # of daily data so monthly resampling has enough history; use a range-aware
    # cache key so a short first request cannot poison later weekly/monthly data.
    end_dt = datetime.now()
    history_days = max(count_days * 2, 4 * 366)
    start_dt = end_dt - timedelta(days=history_days)
    start, end = start_dt.strftime('%Y%m%d'), end_dt.strftime('%Y%m%d')
    daily = _cached(f'hist:{code}:{start}:{end}', lambda: _daily_history(code, start, end), ttl=6 * 60 * 60)
    if period == 'daily':
        return daily
    date_col = pd.to_datetime(daily['date'], errors='coerce')
    work = daily.copy()
    work['_date'] = date_col
    work = work.dropna(subset=['_date']).set_index('_date').sort_index()
    rule = 'W-FRI' if period == 'weekly' else 'M'
    agg = {'close':'last', 'high':'max', 'low':'min', 'volume':'sum', 'turnover':'mean', 'pct_change':'sum'}
    agg = {k:v for k,v in agg.items() if k in work.columns}
    result = work.resample(rule).agg(agg).dropna(subset=['close']).reset_index()
    result['date'] = result['_date'].dt.strftime('%Y-%m-%d')
    return result


def macd_turn_up(close):
    close = pd.Series(close, dtype='float64').dropna()
    if len(close) < 35:
        return False
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    dif = ema12 - ema26
    dea = dif.ewm(span=9, adjust=False).mean()
    hist = 2 * (dif - dea)
    return bool(hist.iloc[-1] > 0 and hist.iloc[-1] > hist.iloc[-2])


def scan_market():
    spot = get_spot()
    required = ['代码','名称','最新价','总市值','换手率','量比','市盈率-动态']
    missing = [c for c in required if c not in spot.columns]
    if missing:
        raise RuntimeError('行情接口字段变化，缺少: ' + ', '.join(missing))

    candidates = []
    for _, r in spot.iterrows():
        code, name = str(r['代码']).zfill(6), str(r['名称'])
        if not code.startswith(('600','601','603','605','000','001','002','003')):
            continue
        if 'ST' in name.upper() or '退' in name or '*' in name:
            continue
        price = num(r['最新价'])
        raw_cap = num(r['总市值'])
        cap_yi = raw_cap / 1e8 if np.isfinite(raw_cap) and raw_cap > 100000 else raw_cap
        turnover, volume_ratio, pe = num(r['换手率']), num(r['量比']), num(r['市盈率-动态'])
        if not np.isfinite(price) or price <= 0 or price > MAX_PRICE:
            continue
        if not np.isfinite(cap_yi) or cap_yi >= MAX_MARKET_CAP_YI:
            continue
        if not np.isfinite(turnover) or not (TURNOVER_MIN <= turnover <= TURNOVER_MAX):
            continue
        if not np.isfinite(volume_ratio) or volume_ratio < VOLUME_RATIO_MIN:
            continue
        candidates.append({'code':code,'name':name,'price':price,'cap_yi':cap_yi,
                           'turnover':turnover,'volume_ratio':volume_ratio,'pe':pe})

    out = []
    errors = 0
    for item in candidates:
        try:
            d = get_hist(item['code'], 'daily', 45)
            w = get_hist(item['code'], 'weekly', 100)
            m = get_hist(item['code'], 'monthly', 180)
            # Require enough bars for stable MACD calculations on each timeframe.
            if len(d) < 30 or len(w) < 35 or len(m) < 35:
                continue
            close_d = d['close']
            ma5 = close_d.rolling(5).mean().iloc[-1]
            if close_d.iloc[-1] <= ma5:
                continue
            low20, high20 = d['low'].tail(20).min(), d['high'].tail(20).max()
            pos20 = (item['price'] - low20) / (high20 - low20) if high20 > low20 else 1
            if pos20 > LOW_POSITION_MAX:
                continue
            pct = pd.to_numeric(d.get('pct_change', pd.Series(dtype=float)), errors='coerce')
            if not (pct.tail(20) >= 9.7).any():
                continue
            tr = pd.to_numeric(d.get('turnover', pd.Series(dtype=float)), errors='coerce')
            if len(tr) < 30 or not np.isfinite(tr.tail(30).mean()) or tr.tail(7).mean() <= tr.tail(30).mean():
                continue
            if not macd_turn_up(w['close']) or not macd_turn_up(m['close']):
                continue
            score = 20 + 20 + 15 + 15 + 15 + 10 + 5
            item.update({'position20':round(pos20 * 100, 1), 'ma5':round(float(ma5), 2), 'score':score})
            out.append(item)
        except Exception:
            errors += 1
            continue
    if not out and errors:
        raise RuntimeError(f'候选股技术指标获取失败 {errors} 次。免费数据源可能限流或字段变化，请稍后再试。')
    return sorted(out, key=lambda x:x['score'], reverse=True)
