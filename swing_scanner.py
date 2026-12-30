"""
Weekly Swing Scanner (from the YouTube video "The Swing Trading Strategy I Actually Use")
------------------------------------------------------------------------------------
Universe : F&O stocks (default, UNIVERSE=fno) or Nifty Total Market (UNIVERSE=all).
Timeframe: WEEKLY candles.

SETUP (checked on the last completed weekly candle, run Friday after close):
  1. EMA8 > EMA20 > EMA50 > EMA200  (EMA200 skipped for new listings with < 200 weeks)
  2. Red candle: weekly close < weekly open
  3. Weekly RSI(14) > RSI_MIN (default 60)
  4. Close > Rs 20, avg daily turnover >= MIN_TURNOVER_CR
  5. Not stretched: close within MAX_DIST_EMA8 % of EMA8 (video: "avoid when far from 8 EMA")
  -> Watchlist: ENTRY = red candle high, STOP = red candle low.

DURING THE WEEK (every 30 min in market hours):
  - price trades above ENTRY        -> "ENTRY TRIGGERED" alert, becomes an open position
  - price breaks STOP before entry  -> setup cancelled (silent)
  - open position breaks STOP       -> "STOP LOSS HIT" alert
FRIDAY:
  - open position with 2 consecutive weekly closes below EMA8 -> "EXIT" alert
  - new watchlist sent; a stock with a fresh red candle gets its entry/stop updated.

Modes: MODE=weekly (Friday watchlist + exits) | MODE=intraday (trigger/stop checks).
Env: TG_TOKEN, TG_CHAT_ID, optional RSI_MIN, MAX_DIST_EMA8, MIN_TURNOVER_CR.
"""
import html, io, json, os, sys, datetime as dt
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

IST = ZoneInfo("Asia/Kolkata")
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "swing_state.json")
RSI_MIN = float(os.environ.get("RSI_MIN") or 60)
MAX_DIST_EMA8 = float(os.environ.get("MAX_DIST_EMA8") or 10)      # %
MIN_TURNOVER_CR = float(os.environ.get("MIN_TURNOVER_CR") or 2)   # avg daily, Rs crore
MIN_PRICE = 20
LIST_URLS = [
    "https://www.niftyindices.com/IndexConstituent/ind_niftytotalmarket_list.csv",
    "https://archives.nseindia.com/content/indices/ind_niftytotalmarket_list.csv",
]
HDRS = {"User-Agent": "Mozilla/5.0"}


FO_URLS = ["https://nsearchives.nseindia.com/content/fo/fo_mktlots.csv",
           "https://archives.nseindia.com/content/fo/fo_mktlots.csv"]


def fno():
    for u in FO_URLS:
        try:
            r = requests.get(u, headers=HDRS, timeout=20); r.raise_for_status()
            rows = [l.split(",") for l in r.text.splitlines()]
            i = next(k for k, x in enumerate(rows) if x[0].strip().startswith("Derivatives on Individual"))
            syms = sorted({x[1].strip() for x in rows[i + 1:] if len(x) > 2 and x[1].strip()})
            if len(syms) > 100: return syms
        except Exception as e:
            print("F&O list fetch failed", u, e)
    return sorted(l.strip() for l in open(os.path.join(HERE, "fo_list.txt")) if l.strip())


def universe():
    if (os.environ.get("UNIVERSE") or "fno") == "fno":
        return fno()
    for u in LIST_URLS:
        try:
            r = requests.get(u, headers=HDRS, timeout=20); r.raise_for_status()
            df = pd.read_csv(io.StringIO(r.text))
            if len(df) > 500:
                return sorted(df["Symbol"].str.strip().tolist())
        except Exception as e:
            print("list fetch failed", u, e)
    df = pd.read_csv(os.path.join(HERE, "totalmarket.csv"))   # bundled fallback
    return sorted(df["Symbol"].str.strip().tolist())


def ema(s, n): return s.ewm(span=n, adjust=False).mean()


def rsi(c, n=14):
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn)


def download(tickers, interval, period):
    out = {}
    for i in range(0, len(tickers), 150):
        chunk = tickers[i:i + 150]
        for attempt in range(2):
            todo = [t for t in chunk if t not in out]
            if not todo: break
            df = yf.download(todo, interval=interval, period=period, group_by="ticker",
                             auto_adjust=False, progress=False, threads=True)
            for t in todo:
                try:
                    sub = df[t] if len(todo) > 1 else df.droplevel(0, axis=1) if isinstance(df.columns, pd.MultiIndex) else df
                    sub = sub.dropna(subset=["Close"])
                    if not sub.empty: out[t] = sub
                except Exception:
                    pass
    return out


def tg(text):
    tok, chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT_ID")
    print(text)
    if not tok or not chat: return
    parts, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) > 3800: parts.append(cur); cur = ""
        cur += line + "\n"
    parts.append(cur)
    for part in parts:
        r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          data={"chat_id": chat, "text": part, "parse_mode": "HTML",
                                "disable_web_page_preview": "true"}, timeout=20)
        print("telegram", r.status_code, r.text[:200] if r.status_code != 200 else "")


def load_state():
    try: return json.load(open(STATE_FILE))
    except Exception: return {"watch": {}, "open": {}}


def save_state(s): json.dump(s, open(STATE_FILE, "w"), indent=1, sort_keys=True)


def tv(sym): return f'<a href="https://www.tradingview.com/chart/?symbol=NSE:{html.escape(sym)}&interval=W">{html.escape(sym)}</a>'


def completed_weeks(w, now):
    # yfinance weekly bars start Monday; drop the current week unless it is Friday after 15:30
    last_start = w.index[-1].date()
    week_end = last_start + dt.timedelta(days=4)
    if now.date() < week_end or (now.date() == week_end and now.time() < dt.time(15, 35)):
        w = w.iloc[:-1]
    return w


def weekly(state, now):
    syms = universe()
    data = download([s + ".NS" for s in syms], "1wk", "6y")
    hits = []
    for t, w in data.items():
        sym = t[:-3]
        wfull = w
        w = completed_weeks(w, now)
        live = wfull.iloc[-1] if len(wfull) > len(w) else None   # current, unfinished week
        if len(w) < 30: continue
        c = w["Close"]
        e8, e20, e50, e200 = ema(c, 8), ema(c, 20), ema(c, 50), ema(c, 200)
        r = rsi(c)
        o, h, l, cl, v = w["Open"].iloc[-1], w["High"].iloc[-1], w["Low"].iloc[-1], c.iloc[-1], w["Volume"].iloc[-1]

        # exit rule for open positions: 2 weekly closes below EMA8
        if sym in state["open"] and len(c) >= 2 and c.iloc[-1] < e8.iloc[-1] and c.iloc[-2] < e8.iloc[-2]:
            p = state["open"].pop(sym)
            pnl = (cl / p["entry"] - 1) * 100
            tg(f"🔴 <b>EXIT</b> {tv(sym)}\n2 weekly closes below 8 EMA\nClose ₹{cl:.2f} | Entry ₹{p['entry']:.2f} | P/L {pnl:+.1f}%")

        trend = e8.iloc[-1] > e20.iloc[-1] > e50.iloc[-1]
        if len(c) >= 200: trend = trend and e50.iloc[-1] > e200.iloc[-1]
        if not (trend and cl < o and r.iloc[-1] > RSI_MIN and cl > MIN_PRICE): continue
        turnover_cr = (w["Close"] * w["Volume"]).iloc[-4:].mean() / 5 / 1e7
        if turnover_cr < MIN_TURNOVER_CR: continue
        dist = (cl / e8.iloc[-1] - 1) * 100
        if dist > MAX_DIST_EMA8: continue
        risk = (h / l - 1) * 100
        # mid-week run: skip setups this week's price already broke (SL) or already triggered
        if live is not None and (live["Low"] < l or live["High"] >= h * 1.001):
            continue
        hits.append(dict(sym=sym, entry=round(h * 1.001, 2), stop=round(l, 2), close=round(cl, 2),
                         rsi=round(r.iloc[-1], 1), dist=round(dist, 1), risk=round(risk, 1),
                         to=round(turnover_cr, 1), week=str(w.index[-1].date())))

    hits.sort(key=lambda x: x["dist"])
    # each Friday's list replaces the old watchlist
    state["watch"] = {x["sym"]: x for x in hits if x["sym"] not in state["open"]}

    head = (f"📊 <b>Weekly Swing Watchlist</b> — week of {hits[0]['week'] if hits else ''}\n"
            f"EMA 8 &gt; 20 &gt; 50 &gt; 200 (weekly) + red candle + RSI &gt; {RSI_MIN:g}\n"
            f"{len(hits)} F&amp;O stocks (scanned {len(data)}). Entry = red candle high, SL = its low.\n"
            f"Exit: 2 weekly closes below 8 EMA. Main entry trigger pe alert bhejunga.\n")
    lines = [f"{i}. {tv(x['sym'])}  Entry ₹{x['entry']}  SL ₹{x['stop']}  (risk {x['risk']}%, "
             f"{x['dist']:+}% vs 8EMA, RSI {x['rsi']})" for i, x in enumerate(hits, 1)]
    tg(head + "\n" + ("\n".join(lines) if lines else "Is hafte koi setup nahi mila."))


def intraday(state, now):
    syms = sorted(set(state["watch"]) | set(state["open"]))
    if not syms: print("nothing to watch"); return
    data = download([s + ".NS" for s in syms], "1d", "5d")
    for sym in syms:
        d = data.get(sym + ".NS")
        if d is None or d.empty: continue
        bar = d.iloc[-1]
        if pd.Timestamp(d.index[-1]).date() != now.date(): continue
        hi, lo, px = bar["High"], bar["Low"], bar["Close"]
        if sym in state["open"]:
            p = state["open"][sym]
            if lo <= p["stop"]:
                state["open"].pop(sym)
                tg(f"⛔ <b>STOP LOSS HIT</b> {tv(sym)}\nSL ₹{p['stop']} | Entry ₹{p['entry']} | LTP ₹{px:.2f}")
            continue
        w = state["watch"][sym]
        if lo < w["stop"] and hi < w["entry"]:
            state["watch"].pop(sym); print("cancelled", sym); continue
        if hi >= w["entry"]:
            state["watch"].pop(sym)
            state["open"][sym] = {"entry": w["entry"], "stop": w["stop"], "date": str(now.date())}
            t1 = w["entry"] + 4 * (w["entry"] - w["stop"])
            tg(f"🟢 <b>ENTRY TRIGGERED</b> {tv(sym)}\nBroke weekly red-candle high ₹{w['entry']}\n"
               f"LTP ₹{px:.2f} | SL ₹{w['stop']} (risk {w['risk']}%)\n"
               f"1:4 target ₹{t1:.2f} (half book, rest trail with 8 EMA)")


def main():
    now = dt.datetime.now(IST)
    if os.environ.get("FORCE_NOW"):
        now = dt.datetime.fromisoformat(os.environ["FORCE_NOW"]).replace(tzinfo=IST)
    state = load_state()
    mode = os.environ.get("MODE") or ("weekly" if now.weekday() == 4 and now.time() >= dt.time(15, 45) else "intraday")
    weekly(state, now) if mode == "weekly" else intraday(state, now)
    save_state(state)


if __name__ == "__main__":
    main()
