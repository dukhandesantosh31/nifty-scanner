import html
"""
Crypto RSI Extreme + EMA Cross Alert (CoinDCX USDT futures, every coin)
-----------------------------------------------------------------------
Both sides, per coin, on the current day (day resets 05:30 IST = 00:00 UTC):
  BEARISH: 1-hour RSI(14) crosses ABOVE 80 -> arms short.
           Alert on first closed 15-min candle after that where EMA5 crosses BELOW EMA20.
  BULLISH: 1-hour RSI(14) crosses BELOW 20 -> arms long.
           Alert on first closed 15-min candle after that where EMA5 crosses ABOVE EMA20.
  RSI is not rechecked after arming. After an alert, a fresh RSI cross is needed to re-arm.

Data: CoinDCX public candles (no key needed). Telegram via TG_TOKEN / TG_CHAT_ID.
FORCE_DATE=YYYY-MM-DD replays a past UTC day (no state saved).
"""
import json, os, time, datetime as dt
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

import pandas as pd
import requests

IST = ZoneInfo("Asia/Kolkata")
UTC = dt.timezone.utc
RSI_LEN, RSI_HI, RSI_LO = 14, 80, 20
EMA_FAST, EMA_SLOW = 5, 20
HTF, LTF = 60, 15   # RSI timeframe / EMA timeframe in minutes (backtest 28-Dec: 1h/15m beat 15m/5m)
MIN_VOL_USD = float(os.environ.get("MIN_VOL_USD") or 10_000_000)  # 24h USDT turnover filter
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "crypto_state.json")
INSTR_URL = "https://api.coindcx.com/exchange/v1/derivatives/futures/data/active_instruments"
CANDLE_URL = "https://public.coindcx.com/market_data/candlesticks"
S = requests.Session()
S.headers["User-Agent"] = "Mozilla/5.0"


def instruments():
    r = S.get(INSTR_URL, timeout=30)
    r.raise_for_status()
    skip = {"B-USDC_USDT", "B-FDUSD_USDT", "B-TUSD_USDT", "B-DAI_USDT", "B-USDE_USDT", "B-USD1_USDT"}
    return sorted(p for p in r.json() if p.endswith("_USDT") and p not in skip)


def candles(pair, res, start, end):
    for attempt in range(3):
        try:
            r = S.get(CANDLE_URL, params={"pair": pair, "from": int(start.timestamp()),
                                          "to": int(end.timestamp()), "resolution": res, "pcode": "f"},
                      timeout=20)
            if r.status_code == 429:
                time.sleep(2 + attempt * 3); continue
            r.raise_for_status()
            d = r.json().get("data") or []
            if not d:
                return pd.DataFrame(columns=["close", "volume"], dtype=float)
            df = pd.DataFrame({"close": [float(x["close"]) for x in d],
                               "volume": [float(x["volume"]) for x in d]},
                              index=pd.to_datetime([x["time"] for x in d], unit="ms", utc=True))
            return df.sort_index()
        except Exception as e:
            if attempt == 2:
                print("fail", pair, res, e)
            time.sleep(1 + attempt)
    return None


def rsi(close, n=RSI_LEN):
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn)


def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def closed_only(s, minutes, now):
    return s[s.index + pd.Timedelta(minutes=minutes) <= now]


def signals_for(c15, c5, day_start, side):
    r = rsi(c15)
    if side == "bear":
        arms = r[(r > RSI_HI) & (r.shift(1) <= RSI_HI)]
    else:
        arms = r[(r < RSI_LO) & (r.shift(1) >= RSI_LO)]
    arms = [t for t in arms.index if t >= day_start]
    f, s = ema(c5, EMA_FAST), ema(c5, EMA_SLOW)
    if side == "bear":
        x = c5[(f < s) & (f.shift(1) >= s.shift(1))]
    else:
        x = c5[(f > s) & (f.shift(1) <= s.shift(1))]
    x = [t for t in x.index if t >= day_start]
    events = sorted([(t + pd.Timedelta(minutes=HTF), 0, t) for t in arms] +
                    [(t + pd.Timedelta(minutes=LTF), 1, t) for t in x])
    out, armed = [], None
    for close_t, kind, t in events:
        if kind == 0 and armed is None:
            armed = t
        elif kind == 1 and armed is not None and close_t > armed + pd.Timedelta(minutes=HTF):
            out.append((armed, t, float(c5.loc[t])))
            armed = None
    return out


def send(text):
    tok, chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT_ID")
    if not tok or not chat:
        print("[no telegram creds] " + text.replace("\n", " | ")); return
    r = S.post(f"https://api.telegram.org/bot{tok}/sendMessage",
               data={"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}, timeout=20)
    print("telegram", r.status_code)
    time.sleep(0.05)


def fmt_px(p):
    return f"{p:,.2f}" if p >= 100 else (f"{p:.4f}" if p >= 1 else f"{p:.8g}")


def main():
    if os.environ.get("FORCE_DATE"):
        day = dt.date.fromisoformat(os.environ["FORCE_DATE"])
        day_start = dt.datetime.combine(day, dt.time(0, 0), UTC)
        now = day_start + dt.timedelta(days=1)
    else:
        now = dt.datetime.now(UTC)
        day_start = dt.datetime.combine(now.date(), dt.time(0, 0), UTC)
    ds = pd.Timestamp(day_start)
    nowt = pd.Timestamp(now)

    state = {}
    if os.path.exists(STATE_FILE):
        state = json.load(open(STATE_FILE))
    if state.get("date") != str(day_start.date()):
        state = {"date": str(day_start.date()), "sent": []}

    pairs = instruments()

    def work(pair):
        c15 = candles(pair, str(HTF), day_start - dt.timedelta(days=6), now)
        c5 = candles(pair, str(LTF), day_start - dt.timedelta(days=2), now)
        if c15 is None or c5 is None:
            return pair, None
        return pair, (closed_only(c15, HTF, nowt), closed_only(c5, LTF, nowt))

    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(work, pairs))

    new = ok = 0
    for pair, data in results:
        if data is None:
            continue
        c15, c5 = data
        if len(c15) < 40 or len(c5) < 30:
            continue
        last = c15.iloc[-(24 * 60 // HTF):]
        if (last["volume"] * last["close"]).sum() < MIN_VOL_USD:
            continue
        c15, c5 = c15["close"], c5["close"]
        ok += 1
        coin = pair[2:].replace("_USDT", "")
        for side in ("bear", "bull"):
            for arm_t, x_t, px in signals_for(c15, c5, ds, side):
                key = f"{pair}|{side}|{x_t:%H:%M}"
                if key in state["sent"]:
                    continue
                state["sent"].append(key)
                # live: skip stale signals (first run / long gaps) so Telegram isn't flooded
                if not os.environ.get("FORCE_DATE") and x_t + pd.Timedelta(minutes=LTF) < nowt - pd.Timedelta(minutes=20):
                    continue
                new += 1
                # show candle CLOSE times (when the condition was confirmed)
                a = (arm_t + pd.Timedelta(minutes=HTF)).tz_convert(IST)
                xx = (x_t + pd.Timedelta(minutes=LTF)).tz_convert(IST)
                if side == "bear":
                    head, cond, cross = "🔻 SHORT", "RSI>80", "EMA5 crossed below EMA20"
                else:
                    head, cond, cross = "🟢 LONG", "RSI<20", "EMA5 crossed above EMA20"
                send(f"{head} <code>{coin}USDT</code>  {fmt_px(px)}\n"
                     f"1h {html.escape(cond)} (close {a:%H:%M}) → 15m {cross} (close {xx:%H:%M} IST)\n"
                     f'<a href="https://go.coindcx.com/futures/B-{coin}_USDT">📱 CoinDCX app</a> | '
                     f'<a href="https://coindcx.com/futures/B-{coin}_USDT">🌐 Web chart</a>\n'
                     f"(coin naam pe tap = copy, app mein search karo)")

    if not os.environ.get("FORCE_DATE"):
        json.dump(state, open(STATE_FILE, "w"))
    print(f"{now.astimezone(IST):%d-%b %H:%M} IST: checked {ok}/{len(pairs)} coins (24h vol >= ${MIN_VOL_USD/1e6:g}M), {new} new alerts")


if __name__ == "__main__":
    main()
