import html
import urllib.parse
"""
Nifty 200 RSI Alert (both sides)
------------------------
Intraday only. For each Nifty 200 stock, on today's candles:
  1. ARM   : 15-min RSI(14) crosses above 80 (closed candle).
  2. ALERT : after arming, the first closed 5-min candle where EMA5 crosses below EMA20.
             RSI is not checked again after arming.
  3. After an alert the stock needs a FRESH 15-min RSI cross above 80 to arm again.
  Everything resets each day.

Runs once per call (GitHub Actions calls it every 5 min). It recomputes the whole day
each run, so a late run never misses a signal; sent alerts are remembered in state.json.

Env vars: TG_TOKEN (bot token from @BotFather), TG_CHAT_ID (your chat id).
"""
import io, json, os, sys, datetime as dt
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

IST = ZoneInfo("Asia/Kolkata")
RSI_LEN, RSI_LEVEL, RSI_LOW = 14, 80, 20
EMA_FAST, EMA_SLOW = 5, 20
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
LIST_URLS = [
    "https://archives.nseindia.com/content/indices/ind_nifty200list.csv",
    "https://www.niftyindices.com/IndexConstituent/ind_nifty200list.csv",
]
HDRS = {"User-Agent": "Mozilla/5.0"}


def nifty200():
    for u in LIST_URLS:
        try:
            r = requests.get(u, headers=HDRS, timeout=20)
            r.raise_for_status()
            df = pd.read_csv(io.StringIO(r.text))
            return sorted(df["Symbol"].str.strip().tolist())
        except Exception as e:
            print("list fetch failed", u, e)
    sys.exit("Could not load Nifty 200 list")


def rsi(close, n=RSI_LEN):
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn)


def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def download(tickers, interval, period):
    df = yf.download(tickers, interval=interval, period=period, group_by="ticker",
                     auto_adjust=False, progress=False, threads=True)
    # retry tickers that failed (yfinance sometimes hits "database is locked")
    missing = [t for t in tickers if t not in df.columns.get_level_values(0) or df[t]["Close"].dropna().empty]
    if missing:
        df2 = yf.download(missing, interval=interval, period=period, group_by="ticker",
                          auto_adjust=False, progress=False, threads=False)
        if len(missing) == 1:
            df2.columns = pd.MultiIndex.from_product([missing, df2.columns.get_level_values(-1)])
        df = df.drop(columns=[c for c in df.columns if c[0] in missing], errors="ignore").join(df2, how="outer")
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    df.index = df.index.tz_convert(IST)
    return df


def closed_only(s, minutes, now):
    # keep candles whose close time (open + tf) is already past
    return s[s.index + pd.Timedelta(minutes=minutes) <= now]


def send(text):
    tok, chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT_ID")
    if not tok or not chat:
        print("[no telegram creds] " + text)
        return
    r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                      data={"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}, timeout=20)
    print("telegram", r.status_code)


def signals_for(c15, c5, today, side="bear"):
    """Return list of (arm_time, cross_time, price) for today.
    bear: RSI crosses above 80, then EMA5 crosses below EMA20.
    bull: RSI crosses below 20, then EMA5 crosses above EMA20."""
    r = rsi(c15)
    if side == "bear":
        arms = r[(r > RSI_LEVEL) & (r.shift(1) <= RSI_LEVEL)]
    else:
        arms = r[(r < RSI_LOW) & (r.shift(1) >= RSI_LOW)]
    arms = [t for t in arms.index if t.date() == today]
    f, s = ema(c5, EMA_FAST), ema(c5, EMA_SLOW)
    if side == "bear":
        xdn = c5[(f < s) & (f.shift(1) >= s.shift(1))]
    else:
        xdn = c5[(f > s) & (f.shift(1) <= s.shift(1))]
    xdn = xdn[[t.date() == today for t in xdn.index]]
    out, armed_at = [], None
    events = sorted([(t + pd.Timedelta(minutes=15), "arm", t) for t in arms] +
                    [(t + pd.Timedelta(minutes=5), "x", t) for t in xdn.index])
    for close_time, kind, t in events:
        if kind == "arm" and armed_at is None:
            armed_at = t
        elif kind == "x" and armed_at is not None and close_time > armed_at + pd.Timedelta(minutes=15):
            out.append((armed_at, t, float(c5.loc[t])))
            armed_at = None  # needs fresh RSI cross
    return out


def main():
    now = dt.datetime.now(IST)
    if os.environ.get("FORCE_DATE"):  # testing: replay a past day
        today = dt.date.fromisoformat(os.environ["FORCE_DATE"])
        now = dt.datetime.combine(today, dt.time(15, 31), IST)
    else:
        today = now.date()
        if now.weekday() >= 5 or not (dt.time(9, 15) <= now.time() <= dt.time(15, 40)):
            print("market closed"); return

    state = {}
    if os.path.exists(STATE_FILE):
        state = json.load(open(STATE_FILE))
    if state.get("date") != str(today):
        state = {"date": str(today), "sent": []}

    syms = nifty200()
    tick = [s + ".NS" for s in syms]
    d15 = download(tick, "15m", "10d")   # history for RSI warm-up
    d5 = download(tick, "5m", "5d")

    new = 0
    for sym, tk in zip(syms, tick):
        try:
            c15 = closed_only(d15[tk]["Close"].dropna(), 15, now)
            c5 = closed_only(d5[tk]["Close"].dropna(), 5, now)
        except KeyError:
            continue
        if len(c15) < 30 or len(c5) < 30:
            continue
        for side in ("bear", "bull"):
          for arm_t, x_t, px in signals_for(c15, c5, today, side):
            key = f"{sym}|{side}|{x_t:%H:%M}"
            if key in state["sent"]:
                continue
            state["sent"].append(key)
            new += 1
            if side == "bear":
                head, cond, cross = "🔻 SHORT", "RSI>80", "EMA5 crossed below EMA20"
            else:
                head, cond, cross = "🟢 LONG", "RSI<20", "EMA5 crossed above EMA20"
            ac, xc = arm_t + pd.Timedelta(minutes=15), x_t + pd.Timedelta(minutes=5)  # candle close times
            send(f"{head} <code>{html.escape(sym)}</code>  ₹{px:.2f}\n"
                 f"15m {html.escape(cond)} (close {ac:%H:%M}) → 5m {cross} (close {xc:%H:%M})\n"
                 f'<a href="https://dhan.go.link/?adj_t=tunb1sj&amp;adj_deeplink=dhan%3A%2F%2FLogin&amp;adj_fallback=https%3A%2F%2Fweb.dhan.co%2F">📱 Dhan app</a> | '
                 f'<a href="https://tv.dhan.co/?symbol={urllib.parse.quote(sym)}">🌐 Web chart</a>\n'
                 f"(stock naam pe tap = copy, app mein search karo)")

    if not os.environ.get("FORCE_DATE"):
        json.dump(state, open(STATE_FILE, "w"))
    print(f"{now:%H:%M} checked {len(syms)} stocks, {new} new alerts")


if __name__ == "__main__":
    main()
