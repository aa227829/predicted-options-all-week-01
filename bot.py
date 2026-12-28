"""Northstar Options -- predicted-options-all-week-01 trading bot.

Small short far-out-of-the-money Deribit BTC/ETH option strangles to collect
theta, plus one deep out-of-the-money SPY weekly call so the window is signed
on the NYSE trading-day grid. Strategy v1.0 lives in strategy.md; this file
implements it and nothing else.

Price source: Deribit public ticker API (no key) for Deribit symbols -- mid of
best bid/ask, with the spread gate from the strategy. predicted.gg serves no
market quotes. The US leg has no live quote feed: it buys one far
out-of-the-money weekly call at the market, sized so the premium is small by
construction (strike ~8% above the Yahoo-chart underlying price).

Orders: limit only for Deribit legs (sell at the bid, buy back at the ask),
market only for the single US grid-ticket leg. asset_class "option",
time_in_force "day". Every order -- strategy, top-up, stop, probe, manual --
goes through the single place_order() below, which stamps
client_order_id = mf1.<commit8>.<n> with n persisted in state.json.

Fills are NOT trusted from the POST response: predicted.gg accepts an order
and fills it about half a second later, so the response's filled_qty is
always 0. After placing an order this module polls it by client_order_id
until it is filled/cancelled (or a timeout), and records fills, fill prices
and fees from the polled order object. A separate reconcile pass re-checks
every tagged order the same way.

HTTP: predicted.gg list endpoints truncate chunked responses under urllib
(verified 2026-12-28), so all predicted.gg calls go through curl. Every
request carries a browser-like User-Agent; Python's default UA gets 403.

Python 3.13 stdlib only. Run:  python3 bot.py --once [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

USER_AGENT = "predicted-options-all-week-01"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)
OCC_SYMBOL = re.compile(r"^[A-Z]{1,6}\d{6}[CP]\d{8}$")
DERIBIT_SYMBOL = re.compile(r"^(BTC|ETH)_USDC-\d+[A-Z]{3}\d{2}-\d+-[CP]$")

# Strike is parsed out of a Deribit symbol: BTC_USDC-29JAN27-55000-C -> 55000.
STRIKE_RE = re.compile(r"-(?P<strike>\d+)-[CP]$")
# Deribit expiry in a symbol: 29JAN27 -> 2027-01-29 08:00 UTC.
EXPIRY_RE = re.compile(r"-(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{2})-")
MONTHS = {m: i + 1 for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"])}


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_deribit_strike(symbol: str) -> float | None:
    m = STRIKE_RE.search(symbol)
    return float(m.group("strike")) if m else None


def parse_deribit_expiry(symbol: str) -> datetime | None:
    m = EXPIRY_RE.search(symbol)
    if not m:
        return None
    day, mon, yr = int(m.group(1)), MONTHS[m.group(2)], 2000 + int(m.group(3))
    return datetime(yr, mon, day, 8, 0, tzinfo=timezone.utc)


def underlying_of(symbol: str) -> str:
    return "BTC" if symbol.startswith("BTC_") else ("ETH" if symbol.startswith("ETH_") else "")


def is_deribit(symbol: str) -> bool:
    return bool(DERIBIT_SYMBOL.match(symbol))


def load_json_file(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def read_commit8(repo_dir: Path, cfg: dict) -> str:
    env = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if COMMIT8_RE.match(env):
        return env
    path = repo_dir / cfg.get("commit8_file", "commit8.txt")
    if path.exists():
        val = path.read_text(encoding="utf-8").strip().lower()
        if COMMIT8_RE.match(val):
            return val
    return "00000000"


class CurlError(RuntimeError):
    pass


def curl_json(url: str, api_key: str | None = None, method: str = "GET",
              payload: dict | None = None, timeout: int = 30) -> dict:
    """One HTTP call via curl. Returns parsed JSON (dict). Raises CurlError."""
    cmd = ["curl", "-sS", "--max-time", str(timeout), "-H", f"User-Agent: {USER_AGENT}",
           "-H", "Accept: application/json"]
    if api_key:
        cmd += ["-H", f"Authorization: Bearer {api_key}"]
    if payload is not None:
        cmd += ["-X", method, "-H", "Content-Type: application/json",
                "-d", json.dumps(payload)]
    elif method != "GET":
        cmd += ["-X", method]
    cmd.append(url)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 10)
    out = proc.stdout.strip()
    if proc.returncode != 0:
        raise CurlError(f"curl {method} {url} failed rc={proc.returncode}: "
                        f"{proc.stderr.strip()[:200]} out={out[:200]}")
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        raise CurlError(f"curl {method} {url}: non-JSON reply: {out[:200]}")
    if not isinstance(data, dict):
        raise CurlError(f"curl {method} {url}: JSON is not an object: {out[:200]}")
    return data


class PredictedClient:
    """Thin client for https://api.predicted.gg (all calls via curl)."""

    def __init__(self, base_url: str, api_key: str, dry_run: bool = False):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.dry_run = dry_run

    def get(self, path: str) -> dict:
        return curl_json(self.base_url + path, api_key=self.api_key)

    def post_order(self, order: dict) -> dict:
        if self.dry_run:
            return {"order": {"id": "dry-run", "status": "accepted",
                              "client_order_id": order["client_order_id"]},
                    "receipt": {"order_id": "dry-run"}}
        return curl_json(self.base_url + "/v1/orders", api_key=self.api_key,
                         method="POST", payload=order)

    def get_order_by_tag(self, tag: str) -> dict | None:
        """Fetch one order by its client_order_id tag. Returns the order dict or None."""
        from urllib.parse import quote
        doc = self.get(f"/v1/orders?client_order_id={quote(tag, safe='')}")
        items = doc.get("items", [])
        if isinstance(items, list) and items:
            return items[0]
        return None


def fetch_deribit_ticker(deribit_url: str, symbol: str) -> dict | None:
    """Deribit public ticker. Returns {bid, ask, mid, mark, delta, theta} or None."""
    from urllib.parse import quote
    url = f"{deribit_url.rstrip('/')}/ticker?instrument_name={quote(symbol, safe='')}"
    try:
        doc = curl_json(url, timeout=15)
    except CurlError:
        return None
    res = doc.get("result")
    if not isinstance(res, dict):
        return None
    try:
        bid = float(res["best_bid_price"])
        ask = float(res["best_ask_price"])
    except (KeyError, TypeError, ValueError):
        mark = res.get("mark_price")
        if mark is None:
            return None
        bid = ask = float(mark)
    if not (math.isfinite(bid) and math.isfinite(ask)) or bid <= 0 or ask <= 0:
        return None
    greeks = res.get("greeks") or {}
    return {"bid": bid, "ask": ask, "mid": (bid + ask) / 2.0,
            "mark": float(res.get("mark_price") or (bid + ask) / 2.0),
            "delta": float(greeks.get("delta") or 0.0),
            "theta": float(greeks.get("theta") or 0.0)}


def fetch_deribit_index(deribit_url: str, coin: str) -> float | None:
    """Deribit index price for BTC/ETH (btc_usd / eth_usd)."""
    url = f"{deribit_url.rstrip('/')}/get_index_price?index_name={coin.lower()}_usd"
    try:
        doc = curl_json(url, timeout=15)
    except CurlError:
        return None
    res = doc.get("result")
    if not isinstance(res, dict):
        return None
    try:
        price = float(res["index_price"])
    except (KeyError, TypeError, ValueError):
        return None
    return price if math.isfinite(price) and price > 0 else None


class StateStore:
    """state.json: tag sequence, fills, fees, leg progress, risk flags."""

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.data = {}
        else:
            self.data = {}
        self.data.setdefault("tag_seq", 0)
        self.data.setdefault("fills_count", 0)
        self.data.setdefault("fees_total", 0.0)
        self.data.setdefault("orders", {})       # tag -> {order_id, symbol, side, qty, status, filled_qty, avg_fill_price, fees}
        self.data.setdefault("leg_opened", {})   # symbol -> qty opened (short legs: positive = short qty)
        self.data.setdefault("leg_closed", {})   # symbol -> qty bought back
        self.data.setdefault("us_leg_done", False)
        self.data.setdefault("halted_until", None)
        self.data.setdefault("closed_all", False)

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(self.path)


def qty_str(qty: float, decimals: int) -> str:
    scale = 10 ** decimals
    return f"{math.floor(qty * scale + 1e-9) / scale:.{decimals}f}"


def qty_rule_for(symbol: str) -> tuple[int, float]:
    """(decimals, minimum qty) for an order on this symbol."""
    if OCC_SYMBOL.match(symbol):
        return 0, 1.0
    if symbol.startswith("BTC_"):
        return 2, 0.01
    if symbol.startswith("ETH_"):
        return 1, 0.1
    return 2, 0.01


# ---------------------------------------------------------------------------
# Order path (single funnel: every race order goes through place_order)
# ---------------------------------------------------------------------------

def poll_order(client: PredictedClient, tag: str, tries: int = 12,
               delay: float = 2.0) -> dict | None:
    """Poll one order by tag until it leaves 'accepted'/'open' or tries run out."""
    last = None
    for _ in range(tries):
        try:
            order = client.get_order_by_tag(tag)
        except CurlError:
            order = None
        if order is not None:
            last = order
            status = str(order.get("status", "")).lower()
            if status not in ("accepted", "open", "pending", "new"):
                return order
        time.sleep(delay)
    return last


def record_fill(store: StateStore, tag: str, order: dict | None) -> None:
    """Record one polled order into state (fills/fees counted from the venue)."""
    rec = store.data["orders"].get(tag)
    if rec is None or order is None:
        return
    filled = float(order.get("filled_qty") or 0.0)
    prev_filled = float(rec.get("filled_qty") or 0.0)
    if filled <= prev_filled:
        rec["status"] = str(order.get("status", rec.get("status", "")))
        store.save()
        return
    rec["status"] = str(order.get("status", ""))
    rec["filled_qty"] = filled
    price = (order.get("avg_fill_price") or order.get("avg_price")
             or order.get("fill_price") or order.get("filled_price"))
    if price is not None:
        rec["avg_fill_price"] = float(price)
    fees = order.get("fees")
    if fees is not None:
        rec["fees"] = float(fees)
    store.data["fills_count"] = int(store.data.get("fills_count", 0)) + 1
    store.data["fees_total"] = float(store.data.get("fees_total", 0.0)) + float(fees or 0.0)
    sym = rec["symbol"]
    if rec["side"] == "sell":
        store.data["leg_opened"][sym] = float(store.data["leg_opened"].get(sym, 0.0)) + (filled - prev_filled)
    else:
        store.data["leg_closed"][sym] = float(store.data["leg_closed"].get(sym, 0.0)) + (filled - prev_filled)
    store.save()


def place_order(client: PredictedClient, store: StateStore, cfg: dict,
                symbol: str, side: str, qty: str, order_type: str,
                limit_price: str | None = None) -> dict | None:
    """Place one tagged order, then poll until it settles. Returns the polled order."""
    store.data["tag_seq"] = int(store.data.get("tag_seq", 0)) + 1
    commit8 = store.data.get("commit8", "00000000")
    tag = f"mf1.{commit8}.{store.data['tag_seq']}"
    req: dict = {"client_order_id": tag, "symbol": symbol, "asset_class": "option",
                 "side": side, "type": order_type, "qty": qty,
                 "time_in_force": "day"}
    if limit_price is not None:
        req["limit_price"] = limit_price
    store.data["orders"][tag] = {"order_id": "", "symbol": symbol, "side": side,
                                 "qty": qty, "status": "sent", "filled_qty": 0}
    store.save()
    try:
        accepted = client.post_order(req)
    except CurlError as exc:
        print(f"[{utcnow_iso()}] {side} {qty} {symbol} {tag} REFUSED: {exc}")
        store.data["orders"][tag]["status"] = "refused"
        store.save()
        return None
    order = accepted.get("order") if isinstance(accepted.get("order"), dict) else {}
    receipt = accepted.get("receipt") if isinstance(accepted.get("receipt"), dict) else {}
    order_id = receipt.get("order_id") or order.get("id") or ""
    store.data["orders"][tag]["order_id"] = order_id
    store.data["orders"][tag]["status"] = str(order.get("status", "accepted"))
    store.save()
    print(f"[{utcnow_iso()}] {side} {qty} {symbol} {tag} order={order_id} "
          f"status={store.data['orders'][tag]['status']}")
    if client.dry_run:
        return {"status": "accepted", "filled_qty": 0}
    polled = poll_order(client, tag)
    record_fill(store, tag, polled)
    if polled is not None:
        print(f"[{utcnow_iso()}] {tag} settled status={polled.get('status')} "
              f"filled={polled.get('filled_qty')} price={polled.get('avg_fill_price')} "
              f"fees={polled.get('fees')}")
    return polled


def reconcile(store: StateStore, client: PredictedClient) -> None:
    """Re-poll every tagged order still unsettled; fixes ghost fills."""
    for tag, rec in list(store.data.get("orders", {}).items()):
        status = str(rec.get("status", "")).lower()
        if status in ("filled", "cancelled", "refused", "rejected"):
            continue
        try:
            order = client.get_order_by_tag(tag)
        except CurlError:
            continue
        if order is not None:
            record_fill(store, tag, order)


# ---------------------------------------------------------------------------
# Strategy cycle
# ---------------------------------------------------------------------------

def fetch_us_instruments(client: PredictedClient, underlying: str) -> list[dict]:
    """All tradable US option contracts for one underlying (paginated)."""
    items: list[dict] = []
    cursor: str | None = None
    for _ in range(10):
        path = (f"/v1/instruments?asset_class=option&underlying={underlying}"
                f"&limit=500")
        if cursor:
            from urllib.parse import quote
            path += f"&cursor={quote(cursor, safe='')}"
        try:
            doc = client.get(path)
        except CurlError:
            break
        batch = doc.get("items", [])
        if isinstance(batch, list):
            items.extend(batch)
        cursor = doc.get("next_cursor")
        if not doc.get("has_more") or not cursor:
            break
    return [i for i in items if i.get("tradable")]


def pick_us_leg(client: PredictedClient, cfg: dict, spot: float) -> str | None:
    """Cheapest far-out-of-the-money weekly SPY call: strike >= spot*(1+otm),
    nearest expiry on/after today. Returns the OCC symbol or None."""
    target = spot * (1.0 + float(cfg.get("us_leg_otm_frac", 0.08)))
    best: dict | None = None
    for underlying in ("SPY", "AAPL", "QQQ"):
        for inst in fetch_us_instruments(client, underlying):
            if inst.get("option_type") != "call":
                continue
            try:
                strike = float(inst["strike"])
            except (KeyError, TypeError, ValueError):
                continue
            if strike < target:
                continue
            exp = str(inst.get("expiration", ""))
            if not exp:
                continue
            if best is None or (exp, strike) < (str(best.get("expiration", "")), float(best["strike"])):
                best = inst
    return str(best["symbol"]) if best else None


def fetch_spy_spot() -> float | None:
    """SPY last price from Yahoo chart (no key). Used only to pick the US strike."""
    try:
        doc = curl_json("https://query1.finance.yahoo.com/v8/finance/chart/SPY"
                        "?range=1d&interval=1d", timeout=15)
    except CurlError:
        return None
    try:
        price = float(doc["chart"]["result"][0]["meta"]["regularMarketPrice"])
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    return price if math.isfinite(price) and price > 0 else None


def in_us_session(now_utc: datetime) -> bool:
    """True during the NYSE regular session (Mon-Fri 9:30-16:00 New York time)."""
    # New York is UTC-5 in winter (EST); race window is all EST.
    ny = now_utc - timedelta(hours=5)
    if ny.weekday() >= 5:
        return False
    minutes = ny.hour * 60 + ny.minute
    return 9 * 60 + 30 <= minutes < 16 * 60


def run_cycle(client: PredictedClient, store: StateStore, cfg: dict) -> None:
    now = datetime.now(timezone.utc)
    store.data["commit8"] = store.data.get("commit8") or "00000000"
    if store.data.get("closed_all"):
        print(f"[{utcnow_iso()}] closed_all set; risk actions only")
    # --- risk: total loss stop (account equity vs start) ---
    try:
        account = client.get("/v1/account")
        equity = float(account.get("equity") or 0.0)
    except CurlError as exc:
        print(f"[{utcnow_iso()}] account read failed: {exc}")
        return
    if not math.isfinite(equity) or equity <= 0:
        print(f"[{utcnow_iso()}] bad equity {equity}; skipping cycle")
        return
    # --- positions + marks for the stop logic ---
    try:
        pos_doc = client.get("/v1/positions")
        positions = {str(p["symbol"]): float(p.get("qty") or 0.0)
                     for p in pos_doc.get("items", [])}
    except CurlError:
        positions = {}
    deribit_url = cfg.get("deribit_api_url", "https://www.deribit.com/api/v2/public")
    max_loss = float(cfg.get("max_total_loss_usd", 500.0))
    stop_frac = float(cfg.get("stop_distance_frac", 0.03))
    no_new_after = datetime.fromisoformat(str(cfg.get("no_new_after")).replace("Z", "+00:00"))
    can_open = now < no_new_after and not store.data.get("closed_all")
    unrealized = 0.0
    # --- per-leg: stop check, then open next batch ---
    for leg in cfg.get("legs", []):
        symbol = leg["symbol"]
        if not is_deribit(symbol):
            continue
        coin = underlying_of(symbol)
        strike = parse_deribit_strike(symbol)
        ticker = fetch_deribit_ticker(deribit_url, symbol)
        spot = fetch_deribit_index(deribit_url, coin) if coin else None
        if ticker is None or spot is None or strike is None:
            print(f"[{utcnow_iso()}] {symbol}: no quote/spot; skipping")
            continue
        spread_frac = (ticker["ask"] - ticker["bid"]) / ticker["mid"] if ticker["mid"] > 0 else 1.0
        # Stop: spot within stop_frac of a short strike -> buy the leg back.
        short_qty = float(store.data["leg_opened"].get(symbol, 0.0)) - float(store.data["leg_closed"].get(symbol, 0.0))
        if short_qty > 0 and abs(spot - strike) / spot <= stop_frac:
            dec, _ = qty_rule_for(symbol)
            print(f"[{utcnow_iso()}] STOP {symbol}: spot {spot} within "
                  f"{stop_frac:.0%} of strike {strike}; buying back {short_qty}")
            place_order(client, store, cfg, symbol, "buy",
                        qty_str(short_qty, dec), "limit",
                        limit_price=f"{ticker['ask']:.2f}")
            continue
        if not can_open:
            continue
        if spread_frac > float(cfg.get("max_spread_frac", 0.1)):
            print(f"[{utcnow_iso()}] {symbol}: spread {spread_frac:.1%} too wide; skipping")
            continue
        # Open next batch if this leg is not fully opened yet.
        target = float(leg["qty"])
        batches = int(leg.get("batches", 2))
        per_batch = target / batches
        opened = float(store.data["leg_opened"].get(symbol, 0.0))
        if opened + 1e-9 >= target:
            continue
        dec, minimum = qty_rule_for(symbol)
        batch_qty = min(per_batch, target - opened)
        if batch_qty + 1e-9 < minimum:
            continue
        # Expiry guard: never open a leg expiring within 24h.
        expiry = parse_deribit_expiry(symbol)
        if expiry is not None and (expiry - now) < timedelta(hours=24):
            print(f"[{utcnow_iso()}] {symbol}: expires within 24h; skipping open")
            continue
        place_order(client, store, cfg, symbol, "sell",
                    qty_str(batch_qty, dec), "limit",
                    limit_price=f"{ticker['bid']:.2f}")
    # --- total-loss stop: close everything once ---
    if equity < 100000.0 - max_loss and not store.data.get("closed_all"):
        print(f"[{utcnow_iso()}] TOTAL STOP: equity {equity}; closing all short legs")
        store.data["closed_all"] = True
        store.save()
        for symbol, qty in list(positions.items()):
            if qty < 0 and is_deribit(symbol):
                ticker = fetch_deribit_ticker(deribit_url, symbol)
                if ticker is None:
                    continue
                dec, _ = qty_rule_for(symbol)
                place_order(client, store, cfg, symbol, "buy",
                            qty_str(abs(qty), dec), "limit",
                            limit_price=f"{ticker['ask']:.2f}")
        return
    # --- US grid-ticket leg (once, in session) ---
    if not store.data.get("us_leg_done") and can_open and in_us_session(now):
        spot = fetch_spy_spot()
        if spot is None:
            print(f"[{utcnow_iso()}] US leg: no SPY spot; skipping")
        else:
            symbol = pick_us_leg(client, cfg, spot)
            if symbol is None:
                print(f"[{utcnow_iso()}] US leg: no tradable far-OTM call found "
                      f"(spot {spot}); will retry next cycle")
            else:
                print(f"[{utcnow_iso()}] US leg: buying 1 {symbol} (SPY spot {spot})")
                polled = place_order(client, store, cfg, symbol, "buy", "1", "market")
                if polled is not None and str(polled.get("status", "")).lower() == "filled":
                    store.data["us_leg_done"] = True
                    store.save()
                elif polled is not None:
                    print(f"[{utcnow_iso()}] US leg order status "
                          f"{polled.get('status')}; will retry next cycle")
    reconcile(store, client)
    print(f"[{utcnow_iso()}] cycle done: equity={equity} fills={store.data.get('fills_count')} "
          f"fees={float(store.data.get('fees_total', 0.0)):.2f} "
          f"orders={len(store.data.get('orders', {}))}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Northstar Options live bot")
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--dry-run", action="store_true", help="no real orders")
    parser.add_argument("--check-config", action="store_true", help="validate config and exit")
    parser.add_argument("--reconcile", action="store_true", help="re-poll unsettled orders and exit")
    parser.add_argument("--config", default=None, help="config path (default: config.json next to bot.py)")
    args = parser.parse_args()
    repo_dir = Path(__file__).resolve().parent
    cfg_path = Path(args.config) if args.config else repo_dir / "config.json"
    cfg = load_json_file(cfg_path)
    if args.check_config:
        assert cfg.get("competition_slug") == "predicted-options-all-week-01"
        assert isinstance(cfg.get("legs"), list) and len(cfg["legs"]) >= 1
        for leg in cfg["legs"]:
            assert is_deribit(leg["symbol"]), f"bad leg symbol {leg['symbol']}"
            assert parse_deribit_strike(leg["symbol"]) is not None
        print(f"config ok: {len(cfg['legs'])} legs, "
              f"no_new_after={cfg.get('no_new_after')}")
        return 0
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key:
        print("CT_API_KEY is required (environment only, never a file in the repo)",
              file=sys.stderr)
        return 1
    commit8 = read_commit8(repo_dir, cfg)
    if commit8 == "00000000":
        print("RACE_COMMIT8 / commit8.txt is still the placeholder; refusing to trade",
              file=sys.stderr)
        return 1
    store = StateStore(Path(str(cfg.get("state_path", "~/workspace/makefun/options-week/state/state.json"))).expanduser())
    store.data["commit8"] = commit8
    store.save()
    client = PredictedClient(cfg.get("api_base_url", "https://api.predicted.gg"),
                             api_key, dry_run=args.dry_run)
    if args.reconcile:
        reconcile(store, client)
        print(f"reconciled: fills={store.data.get('fills_count')} "
              f"orders={len(store.data.get('orders', {}))}")
        return 0
    print(f"Starting Northstar Options bot (commit8={commit8}, "
          f"dry_run={args.dry_run}, legs={len(cfg['legs'])})")
    while True:
        try:
            run_cycle(client, store, cfg)
        except Exception as exc:  # noqa: BLE001 - one bad cycle must not kill the bot
            print(f"[{utcnow_iso()}] cycle error: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
        if args.once:
            break
        time.sleep(max(10, int(cfg.get("poll_interval_sec", 300))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
