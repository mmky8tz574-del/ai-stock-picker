import os, time, json
from datetime import datetime, timedelta
import pandas as pd
import numpy as np
import akshare as ak
import baostock as bs
from storage import load_history, save_history, get_meta, set_meta

# V1.3 原策略参数保留
MAX_MARKET_CAP_YI = 80
MAX_PRICE = 10.0
TURNOVER_MIN, TURNOVER_MAX = 3.0, 8.0
VOLUME_RATIO_MIN = 1.5
LOW_POSITION_MAX = 0.30
HISTORY_DAYS = 260
REQUEST_PAUSE = float(os.getenv("BAOSTOCK_PAUSE", "0.25"))
SNAPSHOT_COOLDOWN_MIN = int(os.getenv("SNAPSHOT_COOLDOWN_MIN", "15"))
FIELDS = "date,code,open,high,low,close,preclose,volume,amount,turn,tradestatus,pctChg,peTTM,isST"

def num(v):
    try:
        if pd.isna(v): return np.nan
        return float(str(v).replace(",", "").replace("%", "").strip())
    except Exception:
        return np.nan

def main_board(code):
    return code.startswith(("600","601","603","605","000","001","002","003"))

def macd_turn_up(close):
    s = pd.to_numeric(pd.Series(close), errors="coerce").dropna()
    if len(s) < 35: return False
    dif = s.ewm(span=12, adjust=False).mean() - s.ewm(span=26, adjust=False).mean()
    dea = dif.ewm(span=9, adjust=False).mean()
    hist = 2 * (dif-dea)
    return bool(hist.iloc[-1] > 0 and hist.iloc[-1] > hist.iloc[-2])

def bs_code(code):
    return ("sh." if code.startswith(("600","601","603","605")) else "sz.") + code

def _read_rs(rs):
    if rs.error_code != "0":
        raise RuntimeError(f"BaoStock接口错误 {rs.error_code}: {rs.error_msg}")
    rows = []
    while rs.next():
        rows.append(rs.get_row_data())
    return pd.DataFrame(rows, columns=rs.fields)

def get_baostock_history(code):
    cached = load_history(code)
    end = datetime.now().strftime("%Y-%m-%d")
    start = (datetime.now() - timedelta(days=HISTORY_DAYS*2)).strftime("%Y-%m-%d")
    # Cache is used when it already contains enough recent bars; otherwise refresh full lookback.
    if len(cached) >= 90 and str(cached["date"].max()) >= (datetime.now()-timedelta(days=10)).strftime("%Y-%m-%d"):
        return cached
    rs = bs.query_history_k_data_plus(bs_code(code), FIELDS, start_date=start, end_date=end,
                                      frequency="d", adjustflag="3")
    df = _read_rs(rs)
    if not df.empty:
        for col in ["open","high","low","close","turn","pctChg","volume","amount","peTTM","isST"]:
            if col in df: df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.rename(columns={"turn":"turnover","pctChg":"pct_change","isST":"is_st"})
        save_history(code, df)
    return df

def _snapshot():
    # One market-wide snapshot call per scan; a cooldown prevents repeated rapid calls.
    last = get_meta("snapshot_time")
    if last:
        try:
            if (datetime.now()-datetime.fromisoformat(last)).total_seconds() < SNAPSHOT_COOLDOWN_MIN*60:
                # A cached snapshot is stored in SQLite by storage module.
                from storage import load_snapshot
                cached = load_snapshot()
                if cached is not None and not cached.empty:
                    return cached
        except Exception:
            pass
    spot = ak.stock_zh_a_spot_em()
    if spot is None or spot.empty:
        raise RuntimeError("东方财富免费全市场快照暂不可用；请稍后再试，历史数据不会丢失")
    from storage import save_snapshot
    save_snapshot(spot)
    set_meta("snapshot_time", datetime.now().isoformat(timespec="seconds"))
    return spot

def scan_market(progress_callback=None):
    spot = _snapshot()
    required = ["代码","名称","最新价","总市值","换手率","量比"]
    missing = [c for c in required if c not in spot.columns]
    if missing:
        raise RuntimeError("快照字段缺失：" + ", ".join(missing))
    candidates = []
    for _, r in spot.iterrows():
        code, name = str(r["代码"]).zfill(6), str(r["名称"])
        if not main_board(code) or "ST" in name.upper() or "退" in name or "*" in name: continue
        price, cap_raw = num(r["最新价"]), num(r["总市值"])
        cap_yi = cap_raw/1e8 if np.isfinite(cap_raw) and cap_raw > 100000 else cap_raw
        turnover, vr = num(r["换手率"]), num(r["量比"])
        if not np.isfinite(price) or not 0 < price <= MAX_PRICE: continue
        if not np.isfinite(cap_yi) or cap_yi >= MAX_MARKET_CAP_YI: continue
        if not np.isfinite(turnover) or not TURNOVER_MIN <= turnover <= TURNOVER_MAX: continue
        if not np.isfinite(vr) or vr < VOLUME_RATIO_MIN: continue
        candidates.append({"code":code,"name":name,"price":price,"cap_yi":cap_yi,
                           "turnover":turnover,"volume_ratio":vr,
                           "pe":num(r.get("市盈率-动态", np.nan))})
    if not candidates:
        return []
    results, errors = [], 0
    lg = bs.login()
    if lg.error_code != "0":
        raise RuntimeError(f"BaoStock登录失败：{lg.error_msg}")
    try:
        for i, item in enumerate(candidates, 1):
            if progress_callback and (i == 1 or i % 10 == 0):
                progress_callback(f"历史指标检查 {i}/{len(candidates)}：{item['code']}")
            try:
                d = get_baostock_history(item["code"])
                if len(d) < 30: continue
                d = d.sort_values("date").reset_index(drop=True)
                close = d["close"]
                ma5 = close.rolling(5).mean().iloc[-1]
                low20, high20 = d["low"].tail(20).min(), d["high"].tail(20).max()
                pos20 = (item["price"]-low20)/(high20-low20) if high20 > low20 else 1
                if not np.isfinite(ma5) or item["price"] <= ma5: continue
                if not np.isfinite(pos20) or pos20 > LOW_POSITION_MAX: continue
                if not (d["pct_change"].tail(20) >= 9.7).any(): continue
                tr = d["turnover"].dropna()
                if len(tr) < 30 or tr.tail(7).mean() <= tr.tail(30).mean(): continue
                # Use native weekly/monthly BaoStock series rather than resampling daily bars.
                w = _read_rs(bs.query_history_k_data_plus(bs_code(item["code"]),
                    "date,code,close", start_date=(datetime.now()-timedelta(days=900)).strftime("%Y-%m-%d"),
                    end_date=datetime.now().strftime("%Y-%m-%d"), frequency="w", adjustflag="3"))
                m = _read_rs(bs.query_history_k_data_plus(bs_code(item["code"]),
                    "date,code,close", start_date=(datetime.now()-timedelta(days=2500)).strftime("%Y-%m-%d"),
                    end_date=datetime.now().strftime("%Y-%m-%d"), frequency="m", adjustflag="3"))
                if not macd_turn_up(pd.to_numeric(w["close"], errors="coerce")): continue
                if not macd_turn_up(pd.to_numeric(m["close"], errors="coerce")): continue
                item.update({"position20":round(pos20*100,1),"ma5":round(float(ma5),2),"score":100,
                             "turnover7":round(float(tr.tail(7).mean()),2),
                             "turnover30":round(float(tr.tail(30).mean()),2),
                             "data_source":"BaoStock历史K线 + 东方财富单次行情快照",
                             "risk_note":"公告级解禁/定增/一年内退市风险未接入，需人工核验"})
                results.append(item)
            except Exception:
                errors += 1
            time.sleep(REQUEST_PAUSE)
    finally:
        bs.logout()
    set_meta("last_history_errors", str(errors))
    return sorted(results, key=lambda x: x["score"], reverse=True)
