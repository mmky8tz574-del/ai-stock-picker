# -*- coding: utf-8 -*-
"""
A股主板选股扫描器 V1.3（稳定性修正版）
保留原有筛选条件；重点改进行情源回退、失败冷却、请求节流、错误诊断和历史数据复用。

说明：
1. 免费行情源可能调整接口、限流或暂时不可用，不能保证任何数据源持续可用。
2. 本版不伪造缺失字段。关键字段无法取得时会明确报错，而不是把 NaN 当作真实数据。
3. 不包含历史 ST/退市风险、解禁、定增公告的完整事件级核验；部署后仍需另接公告数据源。
"""

import logging
import threading
import time
from datetime import datetime, timedelta

import akshare as ak
import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# -------------------- 策略参数（沿用 V1.2） --------------------
MAX_MARKET_CAP_YI = 80.0
MAX_PRICE = 10.0
TURNOVER_MIN = 3.0
TURNOVER_MAX = 8.0
VOLUME_RATIO_MIN = 1.5
LOW_POSITION_MAX = 0.30

# 免费源较容易限流，默认放慢请求；失败后进入冷却期
REQUEST_GAP_SECONDS = 2.5
SOURCE_COOLDOWN_SECONDS = 15 * 60
SPOT_CACHE_SECONDS = 5 * 60
HISTORY_CACHE_SECONDS = 6 * 60 * 60

_request_lock = threading.Lock()
_last_request_at = 0.0
_cache_lock = threading.Lock()
_cache = {}
_source_fail_until = {}
_source_fail_reason = {}


def _cache_get(key):
    with _cache_lock:
        item = _cache.get(key)
        if not item:
            return None
        expires, value = item
        if time.time() >= expires:
            _cache.pop(key, None)
            return None
        return value.copy() if isinstance(value, pd.DataFrame) else value


def _cache_set(key, value, ttl):
    with _cache_lock:
        stored = value.copy() if isinstance(value, pd.DataFrame) else value
        _cache[key] = (time.time() + ttl, stored)


def _paced_call(source, func, *args, **kwargs):
    global _last_request_at
    now = time.time()
    blocked_until = _source_fail_until.get(source, 0)
    if now < blocked_until:
        remaining = int(blocked_until - now)
        reason = _source_fail_reason.get(source, "此前请求失败")
        raise RuntimeError(f"{source} 暂停请求中（约{remaining}秒后恢复）：{reason}")

    with _request_lock:
        wait = REQUEST_GAP_SECONDS - (time.time() - _last_request_at)
        if wait > 0:
            time.sleep(wait)
        try:
            result = func(*args, **kwargs)
            _last_request_at = time.time()
            if result is None or (isinstance(result, pd.DataFrame) and result.empty):
                raise RuntimeError("接口返回空数据")
            return result
        except Exception as exc:
            _last_request_at = time.time()
            _source_fail_until[source] = time.time() + SOURCE_COOLDOWN_SECONDS
            _source_fail_reason[source] = str(exc)[:180]
            logger.warning("行情源 %s 请求失败，进入冷却：%s", source, exc)
            raise


def _first_existing(columns, candidates):
    for name in candidates:
        if name in columns:
            return name
    return None


def _to_number(series):
    return pd.to_numeric(
        series.astype(str).str.replace(",", "", regex=False).str.replace("%", "", regex=False),
        errors="coerce"
    )


def _normalize_spot(raw, source):
    if raw is None or raw.empty:
        raise RuntimeError(f"{source}返回空行情")
    cols = list(raw.columns)

    code_col = _first_existing(cols, ["代码", "股票代码", "证券代码", "symbol", "code"])
    name_col = _first_existing(cols, ["名称", "股票简称", "证券简称", "name"])
    price_col = _first_existing(cols, ["最新价", "最新", "现价", "收盘", "price"])
    cap_col = _first_existing(cols, ["总市值", "总市值(元)", "总市值（元）", "market_cap"])
    turnover_col = _first_existing(cols, ["换手率", "turnover_rate"])
    vr_col = _first_existing(cols, ["量比", "volume_ratio"])
    pe_col = _first_existing(cols, ["市盈率-动态", "市盈率(动)", "动态市盈率", "市盈率", "pe"])

    if not code_col or not price_col:
        raise RuntimeError(f"{source}缺少股票代码或最新价字段，实际字段：{cols[:20]}")

    out = pd.DataFrame()
    out["code"] = raw[code_col].astype(str).str.extract(r"(\d{6})", expand=False)
    out["name"] = raw[name_col].astype(str) if name_col else ""
    out["price"] = _to_number(raw[price_col])
    out["market_cap_yi"] = np.nan
    if cap_col:
        cap = _to_number(raw[cap_col])
        # AKShare东财现货总市值通常为元；明确按元转亿元。
        # 若字段本身明显已经是亿元，则保留。
        out["market_cap_yi"] = np.where(cap > 100000, cap / 1e8, cap)
    out["turnover"] = _to_number(raw[turnover_col]) if turnover_col else np.nan
    out["volume_ratio"] = _to_number(raw[vr_col]) if vr_col else np.nan
    out["pe"] = _to_number(raw[pe_col]) if pe_col else np.nan
    out["spot_source"] = source
    out = out.dropna(subset=["code", "price"])
    out = out[out["code"].str.len() == 6].drop_duplicates("code")
    return out.reset_index(drop=True)


def get_spot():
    cached = _cache_get("spot")
    if cached is not None:
        return cached

    errors = []
    providers = [
        ("eastmoney_spot", lambda: ak.stock_zh_a_spot_em()),
        ("sina_spot", lambda: ak.stock_zh_a_spot()),
    ]
    for source, call in providers:
        try:
            raw = _paced_call(source, call)
            data = _normalize_spot(raw, source)
            # 必须具备策略硬筛选需要的市值、换手率、量比；不从其他源盲目拼接。
            required = ["market_cap_yi", "turnover", "volume_ratio"]
            missing = [c for c in required if data[c].notna().sum() == 0]
            if missing:
                raise RuntimeError(f"{source}缺少必要字段：{', '.join(missing)}")
            _cache_set("spot", data, SPOT_CACHE_SECONDS)
            return data
        except Exception as exc:
            errors.append(f"{source}: {exc}")
            logger.warning("现货源 %s 不可用：%s", source, exc)

    raise RuntimeError("所有现货行情源均不可用；" + "；".join(errors))


def _history_from_eastmoney(code, start, end):
    return _paced_call(
        "eastmoney_history",
        ak.stock_zh_a_hist,
        symbol=code, period="daily",
        start_date=start, end_date=end,
        adjust=""
    )


def _history_from_tencent(code, start, end):
    # 腾讯接口日期参数通常为 YYYYMMDD
    return _paced_call(
        "tencent_history",
        ak.stock_zh_a_hist_tx,
        symbol=code, start_date=start, end_date=end,
        adjust=""
    )


def _normalize_history(raw):
    if raw is None or raw.empty:
        raise RuntimeError("历史行情为空")
    cols = list(raw.columns)
    date_col = _first_existing(cols, ["日期", "date", "时间"])
    close_col = _first_existing(cols, ["收盘", "收盘价", "close"])
    high_col = _first_existing(cols, ["最高", "最高价", "high"])
    low_col = _first_existing(cols, ["最低", "最低价", "low"])
    pct_col = _first_existing(cols, ["涨跌幅", "涨幅", "涨跌幅(%)", "pct_change"])
    if not date_col or not close_col:
        raise RuntimeError(f"历史数据缺少日期或收盘价字段：{cols}")
    out = pd.DataFrame({
        "date": pd.to_datetime(raw[date_col], errors="coerce"),
        "close": _to_number(raw[close_col]),
        "high": _to_number(raw[high_col]) if high_col else np.nan,
        "low": _to_number(raw[low_col]) if low_col else np.nan,
        "pct_change": _to_number(raw[pct_col]) if pct_col else np.nan,
    })
    out = out.dropna(subset=["date", "close"]).sort_values("date").drop_duplicates("date")
    if out["pct_change"].isna().all():
        out["pct_change"] = out["close"].pct_change() * 100
    return out.reset_index(drop=True)


def get_hist(code, period="daily", count_days=150):
    """返回 daily/weekly/monthly 历史K线；周/月线由日线重采样，避免重复下载。"""
    end = datetime.now().strftime("%Y%m%d")
    start = (datetime.now() - timedelta(days=1500)).strftime("%Y%m%d")
    key = f"hist:{code}:{start}:{end}"
    daily = _cache_get(key)

    if daily is None:
        errors = []
        for source, loader in [
            ("tencent_history", _history_from_tencent),
            ("eastmoney_history", _history_from_eastmoney),
        ]:
            try:
                raw = loader(code, start, end)
                daily = _normalize_history(raw)
                if len(daily) < 30:
                    raise RuntimeError(f"历史K线数量不足：{len(daily)}")
                _cache_set(key, daily, HISTORY_CACHE_SECONDS)
                break
            except Exception as exc:
                errors.append(f"{source}: {exc}")
                logger.warning("%s获取%s历史数据失败：%s", source, code, exc)
        if daily is None:
            raise RuntimeError(f"{code}历史行情获取失败：" + "；".join(errors))

    daily = daily.tail(max(count_days, 150)).copy()
    if period == "daily":
        return daily.tail(count_days).reset_index(drop=True)
    indexed = daily.set_index("date")
    if period == "weekly":
        rule = "W-FRI"
    elif period == "monthly":
        rule = "ME" if pd.__version__ >= "2.2.0" else "M"
    else:
        raise ValueError("period仅支持 daily、weekly、monthly")

    agg = indexed.resample(rule).agg({
        "close": "last", "high": "max", "low": "min", "pct_change": "sum"
    }).dropna(subset=["close"]).reset_index()
    return agg.tail(count_days).reset_index(drop=True)


def macd_turn_up(df):
    if df is None or len(df) < 35:
        return False
    close = pd.to_numeric(df["close"], errors="coerce")
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    dif = ema12 - ema26
    dea = dif.ewm(span=9, adjust=False).mean()
    hist = (dif - dea) * 2
    return bool(hist.iloc[-1] > 0 and hist.iloc[-1] > hist.iloc[-2])


def _is_main_board(code):
    return code.startswith(("600", "601", "603", "605", "000", "001", "002", "003"))


def _score(row):
    # 保留原评分维度，按实际通过项给分，不再把所有入选股票统一写成100分。
    return (
        20 * int(row["monthly_macd"]) +
        20 * int(row["weekly_macd"]) +
        15 * int(row["turnover_strength"]) +
        15 * int(row["volume_ok"]) +
        15 * int(row["limit_up"]) +
        10 * int(row["above_ma5"]) +
        5 * int(row["active"])
    )


def scan_market():
    """扫描并返回DataFrame；字段名兼容常见前端展示方式。"""
    spot = get_spot()
    required = ["market_cap_yi", "turnover", "volume_ratio"]
    if any(spot[c].notna().sum() == 0 for c in required):
        raise RuntimeError("行情数据缺少市值、换手率或量比，已停止扫描，避免错误筛选。")

    candidates = spot[
        spot["code"].map(_is_main_board) &
        ~spot["name"].str.contains(r"ST|退|\\*", case=False, na=False) &
        (spot["price"] > 0) & (spot["price"] <= MAX_PRICE) &
        (spot["market_cap_yi"] > 0) & (spot["market_cap_yi"] < MAX_MARKET_CAP_YI) &
        (spot["turnover"] >= TURNOVER_MIN) & (spot["turnover"] <= TURNOVER_MAX) &
        (spot["volume_ratio"] >= VOLUME_RATIO_MIN)
    ].copy()

    results, errors = [], []
    for _, stock in candidates.iterrows():
        code = stock["code"]
        try:
            daily = get_hist(code, "daily", 60)
            weekly = get_hist(code, "weekly", 80)
            monthly = get_hist(code, "monthly", 60)
            if len(daily) < 30 or len(weekly) < 35 or len(monthly) < 35:
                continue

            close = float(daily["close"].iloc[-1])
            ma5 = float(daily["close"].tail(5).mean())
            above_ma5 = close > ma5

            last20 = daily.tail(20)
            low20, high20 = float(last20["low"].min()), float(last20["high"].max())
            position20 = (close - low20) / (high20 - low20) if high20 > low20 else 1.0
            low_position = position20 <= LOW_POSITION_MAX

            limit_up = bool((daily.tail(20)["pct_change"] >= 9.7).any())
            turnover_strength = False
            # 个股历史换手率不一定由历史接口提供；使用现货快照近似条件无法代替7日/30日均值。
            # 未取得历史换手率时不伪造该条件，故该维度标记为False并在备注说明。
            volume_ok = float(stock["volume_ratio"]) >= VOLUME_RATIO_MIN
            monthly_macd = macd_turn_up(monthly)
            weekly_macd = macd_turn_up(weekly)
            active = float(stock["turnover"]) >= TURNOVER_MIN

            # 保留策略硬条件：低位、日线站上MA5、周/月MACD拐点、近期涨停。
            # 7日均换手率高于30日均换手率需有历史换手率数据；免费K线接口通常不提供，
            # 因此本版不把现货单日换手率冒充历史均值，结果备注会明确提示。
            if not (low_position and above_ma5 and limit_up and monthly_macd and weekly_macd):
                continue

            row = {
                "code": code, "name": stock["name"], "price": round(close, 2),
                "market_cap_yi": round(float(stock["market_cap_yi"]), 2),
                "turnover": round(float(stock["turnover"]), 2),
                "volume_ratio": round(float(stock["volume_ratio"]), 2),
                "pe": None if pd.isna(stock["pe"]) else round(float(stock["pe"]), 2),
                "monthly_macd": monthly_macd, "weekly_macd": weekly_macd,
                "turnover_strength": turnover_strength, "volume_ok": volume_ok,
                "limit_up": limit_up, "above_ma5": above_ma5, "active": active,
                "position20": round(position20, 3),
                "score": 0,
                "data_source": stock["spot_source"] + "+history",
                "remark": "历史7日/30日换手率、解禁/定增及历史ST风险未完成核验",
            }
            row["score"] = _score(row)
            results.append(row)
        except Exception as exc:
            errors.append(f"{code} {stock['name']}: {exc}")
            logger.warning("扫描股票%s失败：%s", code, exc)

    if not results and errors:
        sample = "；".join(errors[:3])
        raise RuntimeError(f"本次没有得到有效结果。候选股历史数据请求失败{len(errors)}只，示例：{sample}")
    if not results:
        return pd.DataFrame(columns=[
            "code", "name", "price", "market_cap_yi", "turnover",
            "volume_ratio", "pe", "score", "data_source", "remark"
        ])
    return pd.DataFrame(results).sort_values(
        ["score", "volume_ratio"], ascending=[False, False]
    ).reset_index(drop=True)
