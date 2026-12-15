import os, sqlite3, json
import pandas as pd
DB_PATH = os.getenv("DB_PATH", "/var/data/ai_stock_picker.db" if os.path.isdir("/var/data") else "ai_stock_picker.db")

def conn():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.execute("PRAGMA journal_mode=WAL")
    return c

def init():
    with conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS daily_bars (
          code TEXT NOT NULL, date TEXT NOT NULL, open REAL, high REAL, low REAL, close REAL,
          preclose REAL, volume REAL, amount REAL, turnover REAL, pct_change REAL, pe_ttm REAL,
          is_st REAL, PRIMARY KEY(code,date))""")
        c.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS snapshot (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT)")
init()

def save_history(code, df):
    if df is None or df.empty: return
    cols = ["date","open","high","low","close","preclose","volume","amount","turnover","pct_change","peTTM","is_st"]
    x = df.copy()
    x["code"] = code
    x = x.rename(columns={"peTTM":"pe_ttm"})
    for col in cols:
        if col not in x: x[col] = None
    records = []
    for _, r in x.iterrows():
        records.append((code,str(r["date"]),*[_val(r[k]) for k in cols[1:]]))
    with conn() as c:
        c.executemany("""INSERT OR REPLACE INTO daily_bars
          (code,date,open,high,low,close,preclose,volume,amount,turnover,pct_change,pe_ttm,is_st)
          VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""", records)

def _val(v):
    try:
        return None if pd.isna(v) else float(v)
    except Exception: return None

def load_history(code):
    with conn() as c:
        return pd.read_sql_query("SELECT date,open,high,low,close,preclose,volume,amount,turnover,pct_change,pe_ttm,is_st FROM daily_bars WHERE code=? ORDER BY date", c, params=(code,))

def get_meta(key):
    with conn() as c:
        row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

def set_meta(key, value):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key,str(value)))

def save_snapshot(df):
    payload = df.to_json(orient="records", force_ascii=False)
    with conn() as c: c.execute("INSERT OR REPLACE INTO snapshot(id,payload) VALUES(1,?)",(payload,))

def load_snapshot():
    with conn() as c: row = c.execute("SELECT payload FROM snapshot WHERE id=1").fetchone()
    if not row: return None
    return pd.DataFrame(json.loads(row[0]))
