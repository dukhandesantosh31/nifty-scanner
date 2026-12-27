# nifty-scanner
## Crypto scanner (crypto_scanner.py)
Every CoinDCX USDT futures coin with 24h turnover >= $10M (repo variable MIN_VOL_USD changes it), 24/7, both sides. Day resets 05:30 IST.
- SHORT: 15m RSI(14) crosses above 80 -> first 5m EMA5 cross below EMA20.
- LONG: 15m RSI(14) crosses below 20 -> first 5m EMA5 cross above EMA20.
Same Telegram secrets. Workflow: .github/workflows/crypto.yml

## Nifty 200 bullish side (added 2026-12-27)
scanner.py also alerts LONG: 15m RSI(14) crosses below 20 -> first 5m EMA5 cross above EMA20. Same rules otherwise.
