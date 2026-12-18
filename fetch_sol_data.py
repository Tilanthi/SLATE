"""Fetch the SOLUSDT perpetual candles SLATE expects, from Binance's public API (no key).

Writes into the data cache (slate_core/data_cache, or $SLATE_DATA_CACHE):
  SOLUSDT_perpetual_1d_36m.csv   about 1,080 daily bars (the default evolution source)
  SOLUSDT_perpetual_1h_6m.csv    about 4,180 hourly bars (used by older tests)
Both are JSON arrays of {timestamp, open, high, low, close, volume} despite the .csv extension.
"""
import json, os, time
from datetime import datetime, timedelta, timezone
import requests
from slate_core.config.paths import DATA_CACHE_DIR

URL = "https://fapi.binance.com/fapi/v1/klines"
STEP_MS = {"1d": 86_400_000, "1h": 3_600_000}


def fetch(interval, days):
    end = int(datetime.now(timezone.utc).timestamp() * 1000)
    start = end - days * 86_400_000
    rows, cur = [], start
    while cur < end:
        for attempt in range(6):
            r = requests.get(URL, params={"symbol": "SOLUSDT", "interval": interval,
                                          "startTime": cur, "limit": 1500}, timeout=20)
            if r.status_code == 200:
                break
            time.sleep(3 * (attempt + 1))
        else:
            raise RuntimeError(f"Binance returned {r.status_code}: {r.text[:200]}")
        batch = r.json()
        if not batch:
            break
        rows += batch
        cur = batch[-1][0] + STEP_MS[interval]
        time.sleep(0.2)
    out = {}
    for k in rows:
        ts = datetime.fromtimestamp(k[0] / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        out[ts] = {"timestamp": ts, "open": float(k[1]), "high": float(k[2]),
                   "low": float(k[3]), "close": float(k[4]), "volume": float(k[5])}
    return list(out.values())


if __name__ == "__main__":
    os.makedirs(DATA_CACHE_DIR, exist_ok=True)
    for interval, days, name in (("1d", 1095, "SOLUSDT_perpetual_1d_36m.csv"),
                                 ("1h", 175, "SOLUSDT_perpetual_1h_6m.csv")):
        bars = fetch(interval, days)
        with open(f"{DATA_CACHE_DIR}/{name}", "w") as f:
            json.dump(bars, f)
        print(f"{name}: {len(bars)} bars, {bars[0]['timestamp']} -> {bars[-1]['timestamp']}")
