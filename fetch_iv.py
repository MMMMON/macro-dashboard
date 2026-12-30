#!/usr/bin/env python3
"""Watchlist ATM implied-volatility snapshot, accumulated daily.

Symbols mirror WATCHLIST_SYMBOLS in the pmrd repo (lib/config/symbols.ts)
plus IV-only extras NVDA, TSLA (added 2026-12-29 at user request for the
IV panel; not part of the watchlist proper):
OXY, MCD, TLT, NEM, SPCX, SOXX, NVDA, TSLA.

Method (fixed definition, do not change silently):
- Yahoo Finance option chain via yfinance. Yahoo's own impliedVolatility
  field is unusable outside market hours (quantized placeholder values,
  verified 2026-12-29), so IV is inverted here with Black-Scholes.
- Expiry: nearest to 30 calendar days, at least 7 days out.
- Contracts: 3 strikes nearest spot on each side (calls + puts, <=6).
- Price: mid when bid > 0 and ask > bid, otherwise lastPrice.
- Filters: price above intrinsic value, inverted IV within (3%, 300%).
- Reported IV: median of the surviving contracts (robust to stale prints).
- Risk-free rate fixed at 4% (immaterial at ~30d tenor).
- Observation date = SPY's latest trading day. A fetch before 15:00 ET only
  fills a missing prior trading day and never overwrites; a fetch at/after
  15:00 ET (the post-close pipeline run) may overwrite the same date.
History lives in data/iv-history.json, append-only by date.
"""
import datetime as dt
import json
import math
import os
import statistics
import sys
from zoneinfo import ZoneInfo

import yfinance as yf

SYMBOLS = [
    ("OXY", "西方石油"),
    ("MCD", "麦当劳"),
    ("TLT", "20年以上美国国债 ETF"),
    ("NEM", "纽蒙特矿业"),
    ("SPCX", "SpaceX"),
    ("SOXX", "iShares 半导体 ETF"),
    ("NVDA", "英伟达"),
    ("TSLA", "特斯拉"),
]
RISK_FREE = 0.04
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "iv-history.json")
ET = ZoneInfo("America/New_York")


def _ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _bs_price(spot, strike, years, vol, is_call):
    d1 = (math.log(spot / strike) + (RISK_FREE + vol * vol / 2) * years) / (vol * math.sqrt(years))
    d2 = d1 - vol * math.sqrt(years)
    if is_call:
        return spot * _ncdf(d1) - strike * math.exp(-RISK_FREE * years) * _ncdf(d2)
    return strike * math.exp(-RISK_FREE * years) * _ncdf(-d2) - spot * _ncdf(-d1)


def invert_iv(price, spot, strike, years, is_call):
    intrinsic = max(spot - strike, 0.0) if is_call else max(strike - spot, 0.0)
    if not (price > intrinsic + 1e-6) or years <= 0:
        return None
    lo, hi = 1e-4, 5.0
    if _bs_price(spot, strike, years, hi, is_call) < price:
        return None
    for _ in range(100):
        mid = (lo + hi) / 2
        if _bs_price(spot, strike, years, mid, is_call) < price:
            lo = mid
        else:
            hi = mid
    vol = (lo + hi) / 2
    return vol if 0.03 < vol < 3.0 else None


def atm_iv(symbol: str, obs_date: dt.date):
    ticker = yf.Ticker(symbol)
    spot = float(ticker.fast_info.last_price)
    expiries = [e for e in ticker.options if (dt.date.fromisoformat(e) - obs_date).days >= 7]
    if not expiries:
        raise ValueError("no expiry >= 7d")
    expiry = min(expiries, key=lambda e: abs((dt.date.fromisoformat(e) - obs_date).days - 30))
    years = (dt.date.fromisoformat(expiry) - obs_date).days / 365.0
    chain = ticker.option_chain(expiry)
    ivs = []
    for frame, is_call in ((chain.calls, True), (chain.puts, False)):
        frame = frame.assign(dist=(frame.strike - spot).abs()).nsmallest(3, "dist")
        for _, row in frame.iterrows():
            bid, ask, last = float(row.bid or 0), float(row.ask or 0), float(row.lastPrice or 0)
            price = (bid + ask) / 2 if bid > 0 and ask > bid else last
            vol = invert_iv(price, spot, float(row.strike), years, is_call)
            if vol is not None:
                ivs.append(round(vol, 6))
    if not ivs:
        raise ValueError("no contract passed IV filters")
    return {
        "iv": round(statistics.median(ivs), 6),
        "expiry": expiry,
        "spot": round(spot, 4),
        "contracts": len(ivs),
        "contractIvs": ivs,
    }


def latest_trading_day() -> dt.date:
    hist = yf.Ticker("SPY").history(period="10d", auto_adjust=False)
    if hist.empty:
        raise ValueError("SPY history empty")
    return hist.index[-1].date()


def main() -> int:
    now_et = dt.datetime.now(ET)
    obs_date = latest_trading_day()
    post_close = now_et.time() >= dt.time(15, 0)
    # Before 15:00 ET on a trading day, the chain still reflects the prior
    # close; obs_date from SPY bars is that prior day until today's bar
    # exists, which is exactly the date we may fill.
    history = {"symbols": [s for s, _ in SYMBOLS], "names": dict(SYMBOLS), "days": {}}
    if os.path.exists(OUT):
        with open(OUT, encoding="utf-8") as fh:
            history = json.load(fh)
    key = obs_date.isoformat()
    existing = history["days"].get(key)
    if existing and not post_close:
        print(f"iv: {key} already recorded and fetch is pre-15:00 ET; no-op")
        return 0
    if existing and existing.get("postClose"):
        print(f"iv: {key} already recorded post-close; no-op")
        return 0
    entry = {"fetchedAt": now_et.astimezone(dt.timezone.utc).isoformat(), "postClose": post_close, "values": {}}
    failures = []
    for symbol, _name in SYMBOLS:
        try:
            entry["values"][symbol] = atm_iv(symbol, obs_date)
            print(f"iv: {symbol} {key} {entry['values'][symbol]['iv']:.4f} exp {entry['values'][symbol]['expiry']}")
        except Exception as exc:  # keep other symbols; surface the failure
            failures.append(f"{symbol}: {exc}")
            print(f"iv: {symbol} FAILED {exc}", file=sys.stderr)
    if not entry["values"]:
        print("iv: all symbols failed; history untouched", file=sys.stderr)
        return 1
    if existing:
        # Post-close overwrite keeps any symbol that failed this round.
        merged = dict(existing.get("values", {}))
        merged.update(entry["values"])
        entry["values"] = merged
    history["days"][key] = entry
    history["updatedAt"] = entry["fetchedAt"]
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(history, fh, ensure_ascii=False, indent=1, sort_keys=True)
        fh.write("\n")
    if failures:
        print("iv: partial failures: " + "; ".join(failures), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
