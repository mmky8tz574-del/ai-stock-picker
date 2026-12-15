import akshare as ak
import pandas as pd
import numpy as np
import time
from datetime import datetime, timedelta

# 策略参数 V1.1 (市值单位: 亿元)
MAX_MARKET_CAP_YI = 80
MAX_PRICE = 10.0
TURNOVER_MIN = 3.0
TURNOVER_MAX = 8.0
VOLUME_RATIO_MIN = 1.5
LOW_POSITION_MAX = 0.30
SLEEP_SECONDS = 0.15

def num(v):
    try:
        if pd.isna(v): return np.nan
        return float(str(v).replace(",", "").replace("%",""))
    except Exception:
        return np.nan

def macd_turn_up(close):
    """MACD histogram currently positive and previous histogram <= current; proxy for turning upward."""
    close = pd.Series(close, dtype="float64").dropna()
    if len(close) < 35: return False
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    dif = ema12 - ema26
    dea = dif.ewm(span=9, adjust=False).mean()
    hist = 2*(dif-dea)
    return bool(hist.iloc[-1] > 0 and hist.iloc[-1] > hist.iloc[-2])

def get_hist(code, period, count_days=150):
    end = datetime.now().strftime("%Y%m%d")
    start = (datetime.now()-timedelta(days=count_days*2)).strftime("%Y%m%d")
    df = ak.stock_zh_a_hist(symbol=code, period=period, start_date=start, end_date=end, adjust="")
    if df is None or df.empty: return pd.DataFrame()
    df = df.rename(columns={"日期":"date","收盘":"close","最高":"high","最低":"low","换手率":"turnover","成交量":"volume"})
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    df["high"] = pd.to_numeric(df["high"], errors="coerce")
    df["low"] = pd.to_numeric(df["low"], errors="coerce")
    return df.dropna(subset=["close"]).reset_index(drop=True)

def scan_market():
    spot = ak.stock_zh_a_spot_em()
    if spot is None or spot.empty:
        raise RuntimeError("免费行情源未返回数据")
    # normalize the fields commonly returned by AKShare
    required = ["代码","名称","最新价","总市值","换手率","量比","市盈率-动态"]
    missing = [c for c in required if c not in spot.columns]
    if missing:
        raise RuntimeError("行情接口字段变化，缺少: " + ", ".join(missing))
    candidates = []
    for _, r in spot.iterrows():
        code, name = str(r["代码"]).zfill(6), str(r["名称"])
        # Mainland Main Board only: Shanghai 600/601/603/605; Shenzhen 000/001/002/003
        if not (code.startswith(("600","601","603","605","000","001","002","003"))):
            continue
        if "ST" in name.upper() or "退" in name or "*" in name:
            continue
        price = num(r["最新价"])
        cap_yi = num(r["总市值"]) / 1e8 if num(r["总市值"]) > 100000 else num(r["总市值"])
        turnover = num(r["换手率"])
        volume_ratio = num(r["量比"])
        pe = num(r["市盈率-动态"])
        if not np.isfinite(price) or price <= 0 or price > MAX_PRICE: continue
        if not np.isfinite(cap_yi) or cap_yi >= MAX_MARKET_CAP_YI: continue
        if not np.isfinite(turnover) or not (TURNOVER_MIN <= turnover <= TURNOVER_MAX): continue
        if not np.isfinite(volume_ratio) or volume_ratio < VOLUME_RATIO_MIN: continue
        # PE may be negative; this is intentionally not a rejection criterion.
        candidates.append({"code":code,"name":name,"price":price,"cap_yi":cap_yi,
                           "turnover":turnover,"volume_ratio":volume_ratio,"pe":pe})
    out = []
    # Technical checks on the pre-filtered subset. AKShare public-source calls may be slow/rate-limited.
    for item in candidates:
        try:
            d = get_hist(item["code"], "daily", 45)
            w = get_hist(item["code"], "weekly", 100)
            m = get_hist(item["code"], "monthly", 180)
            if len(d) < 20 or len(w) < 35 or len(m) < 35: continue
            close_d = d["close"]
            ma5 = close_d.rolling(5).mean().iloc[-1]
            if close_d.iloc[-1] <= ma5: continue
            low20, high20 = d["low"].tail(20).min(), d["high"].tail(20).max()
            pos20 = (item["price"]-low20)/(high20-low20) if high20 > low20 else 1
            if pos20 > LOW_POSITION_MAX: continue
            # recent limit-up proxy: daily return >= 9.7% for main-board stocks
            pct = pd.to_numeric(d.get("涨跌幅", pd.Series(dtype=float)), errors="coerce")
            if not (pct.tail(20) >= 9.7).any(): continue
            # turnover enhancement: last 7-day mean > 30-day mean
            tr = pd.to_numeric(d.get("turnover", pd.Series(dtype=float)), errors="coerce")
            if len(tr) < 30 or tr.tail(7).mean() <= tr.tail(30).mean(): continue
            if not macd_turn_up(w["close"]) or not macd_turn_up(m["close"]): continue
            score = 0
            score += 20 # monthly MACD pass
            score += 20 # weekly MACD pass
            score += 15 # turnover enhancement pass
            score += 15 # volume ratio threshold pass
            score += 15 # recent limit-up pass
            score += 10 # close above MA5
            score += 5  # liquidity activity band pass
            item.update({"position20":round(pos20*100,1),"ma5":round(float(ma5),2),"score":score})
            out.append(item)
        except Exception:
            # One stock's missing/blocked data should not stop the market scan.
            continue
        time.sleep(SLEEP_SECONDS)
    return sorted(out, key=lambda x: x["score"], reverse=True)
