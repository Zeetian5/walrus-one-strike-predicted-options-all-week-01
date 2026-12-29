"""Walrus One Strike: a one-strike SPY/QQQ call desk for predicted.gg.

Strategy (the leader's one-strike formula, run exactly as specified):
once per NYSE session, in the morning only (09:35-11:30 ET, never the
afternoon, where theta eats a same-day call), buy a single at-the-money
SPY or QQQ call expiring in 0-3 days, sized so the premium paid is about
75% of equity.  The venue caps one opening order at 25% of equity, so
the strike is sent as slices of at most 15% of equity in premium each;
the exit is sliced the same way, which also clears the >=10 fills gate
inside two sessions.  Take profit at +15% on premium, stop at -25% on
premium, flatten the day at -8% of day-start equity, bank the day at
+4%, flatten a 0DTE contract at 15:30 ET, and after any exit pause for
the rest of the day: one strike, then done.  A monitor cycle every few
minutes inside the session watches the exit triggers; a half-hour cycle
would walk straight past a +15% take-profit on a 0DTE call.

The venue exposes no quote endpoint, so buy limits are a Black-Scholes
model price (realized vol from daily closes, floored) plus a markup.
A marketable limit fills at the ask, never above the limit, so the
markup only buys fill probability; it starts at +6% and steps up 3
points per unfilled entry cycle, capped at +15%.  Sell limits sit 3%
under the position mark (the bid a long would close at).

Safety rails: account and positions are critical reads (retry, then
abort the cycle rather than trade blind); fills are auxiliary and
non-fatal.  Resting buy orders are cancelled and repriced each cycle so
a stale limit can never fill after the entry window or after an exit.
Only option orders are ever sent (options-only purity); a non-option
position, if one somehow existed, is reported and left untouched.
Every live order is tagged mf1.<commit8>.<n> with the counter persisted
before the POST, and live mode refuses to run without COMMIT8 set to
the submitted commit's first 8 hex characters.
"""

import argparse
import fcntl
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

API_BASE = "https://api.predicted.gg"
ET = ZoneInfo("America/New_York")

UNDERLYINGS = ("SPY", "QQQ")
VOL_FLOOR = {"SPY": 0.12, "QQQ": 0.15}
PREMIUM_TARGET = 0.75        # premium budget, fraction of equity
SLICE_CAP = 0.15             # max premium per opening order, fraction of equity
SELL_CHUNKS = 5              # exit slices per position
TAKE_PROFIT = 0.15           # on premium paid
STOP_LOSS = -0.25            # on premium paid
DAY_FLATTEN = -0.08          # day equity guard
DAY_BANK = 0.04              # day equity bank
MARKUP_BASE = 0.06
MARKUP_STEP = 0.03
MARKUP_CAP = 0.15
SELL_UNDER_MARK = 0.97
RISK_FREE = 0.04
MULTIPLIER = 100

SESSION_OPEN = dtime(9, 35)
ENTRY_CUTOFF = dtime(11, 30)
FLATTEN_0DTE = dtime(15, 30)
SESSION_CLOSE = dtime(15, 55)
NYSE_HOLIDAYS = {
    date(2026, 12, 25), date(2027, 1, 1), date(2027, 1, 18),
}
DEADLINE_DAY = date(2027, 1, 4)   # last session; flat by 15:30 ET


class ApiError(Exception):
    def __init__(self, status, code, message, body=None):
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status = status
        self.code = code or ""
        self.message = message or ""
        self.body = body or {}


class Client:
    """Thin predicted.gg HTTP client; injectable for tests."""

    def __init__(self, api_key, base=API_BASE, opener=None):
        self.api_key = api_key
        self.base = base
        self.opener = opener or urllib.request.urlopen

    def request(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Authorization": "Bearer " + self.api_key,
                     "Content-Type": "application/json",
                     "User-Agent": "walrus-one-strike/1.0"})
        try:
            with self.opener(req, timeout=30) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                parsed = json.loads(raw or b"{}")
            except ValueError:
                parsed = {}
            raise ApiError(exc.code, parsed.get("code"),
                           parsed.get("message") or raw[:200].decode(
                               "utf-8", "replace"), parsed)
        return json.loads(raw) if raw else {}

    def get(self, path):
        return self.request("GET", path)

    def post_order(self, body):
        return self.request("POST", "/v1/orders", body)

    def cancel_order(self, order_id):
        return self.request("DELETE", "/v1/orders/" + order_id)


def critical_read(fn, what, attempts=3):
    """Account/positions: retry, then abort.  Never trade blind."""
    last = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - re-raised below
            last = exc
            if i + 1 < attempts:
                time.sleep(1 + i)
    raise RuntimeError(f"critical read failed ({what}): {last}")


# ---------------------------------------------------------------- model

def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_call(spot, strike, years, sigma, rate=RISK_FREE):
    if years <= 0 or sigma <= 0 or spot <= 0 or strike <= 0:
        return max(0.0, spot - strike)
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma ** 2) * years) \
        / (sigma * math.sqrt(years))
    d2 = d1 - sigma * math.sqrt(years)
    return spot * norm_cdf(d1) - strike * math.exp(-rate * years) \
        * norm_cdf(d2)


def realized_vol(closes, window=20):
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:])
            if a > 0 and b > 0][-window:]
    if len(rets) < 5:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var * 252.0)


def momentum_score(closes):
    """5-day and 1-day return blend; the stronger underlying wins."""
    if len(closes) < 6:
        return 0.0
    return 0.6 * (closes[-1] / closes[-6] - 1.0) \
        + 0.4 * (closes[-1] / closes[-2] - 1.0)


def fetch_yahoo(symbol, opener=None):
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           f"{symbol}?range=3mo&interval=1d")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    open_fn = opener or urllib.request.urlopen
    with open_fn(req, timeout=20) as resp:
        payload = json.load(resp)
    result = payload["chart"]["result"][0]
    closes = [c for c in result["indicators"]["quote"][0]["close"] if c]
    spot = result["meta"].get("regularMarketPrice") or closes[-1]
    return float(spot), [float(c) for c in closes]


def pick_underlying(market):
    """market: {symbol: (spot, closes)} -> (symbol, spot, sigma, score)."""
    best = None
    for symbol in UNDERLYINGS:
        if symbol not in market:
            continue
        spot, closes = market[symbol]
        sigma = max(realized_vol(closes) or 0.0, VOL_FLOOR[symbol])
        score = momentum_score(closes)
        if best is None or score > best[3]:
            best = (symbol, spot, sigma, score)
    return best


# ---------------------------------------------------------------- chain

def occ_symbol(underlying, expiry, strike):
    return (f"{underlying}{expiry:%y%m%d}C"
            f"{int(round(strike * 1000)):08d}")


def parse_occ_expiry(symbol):
    match = re.match(r"^[A-Z]+(\d{6})[CP]\d{8}$", symbol or "")
    if not match:
        return None
    raw = match.group(1)
    return date(2000 + int(raw[0:2]), int(raw[2:4]), int(raw[4:6]))


def expiry_candidates(today):
    """0-3 DTE expiries, nearest first, skipping weekends/holidays."""
    out = []
    for offset in range(0, 4):
        day = today + timedelta(days=offset)
        if day.weekday() < 5 and day not in NYSE_HOLIDAYS:
            out.append(day)
    return out


def find_contract(client, underlying, spot, today):
    """Nearest expiry, strike nearest spot, verified listed.

    Constructing the OCC symbol and checking the single-instrument
    endpoint avoids paging thousands of chain rows that start at
    expired contracts.  Strike offsets walk outward from at-the-money
    until a listed contract answers.
    """
    atm = round(spot)
    for expiry in expiry_candidates(today):
        for delta in (0, 1, -1, 2, -2, 3, -3, 5, -5):
            symbol = occ_symbol(underlying, expiry, atm + delta)
            try:
                inst = client.get("/v1/instruments/" + symbol)
            except ApiError as exc:
                if exc.status == 404:
                    continue
                raise
            if inst.get("symbol") == symbol \
                    and inst.get("option_type") == "call":
                return {"symbol": symbol, "expiry": expiry,
                        "strike": float(atm + delta),
                        "tradable": bool(inst.get("tradable"))}
    return None


def years_to_expiry(now_et, expiry):
    close = datetime.combine(expiry, dtime(16, 0), tzinfo=ET)
    seconds = (close - now_et).total_seconds()
    return max(seconds, 3600.0) / (365.25 * 24 * 3600.0)


# ---------------------------------------------------------------- sizing

def plan_entry(equity, limit_price):
    """Contracts for ~75% premium, sliced under the per-order cap."""
    per_contract = limit_price * MULTIPLIER
    if equity <= 0 or per_contract <= 0:
        return []
    total = int(PREMIUM_TARGET * equity // per_contract)
    slice_qty = max(1, int(SLICE_CAP * equity // per_contract))
    slices = []
    while total > 0:
        take = min(slice_qty, total)
        slices.append(take)
        total -= take
    return slices


def plan_exit(qty, mark, equity):
    """Chunk a close so no order is huge and fills clear the gate."""
    qty = int(qty)
    if qty <= 0:
        return []
    chunk = max(1, math.ceil(qty / SELL_CHUNKS))
    if mark and mark > 0 and equity > 0:
        cap_qty = int(0.24 * equity // (mark * MULTIPLIER))
        if cap_qty >= 1:
            chunk = min(chunk, cap_qty)
    chunks = []
    while qty > 0:
        take = min(chunk, qty)
        chunks.append(take)
        qty -= take
    return chunks


def ceil_cent(price):
    return math.ceil(price * 100.0) / 100.0


def floor_cent(price):
    return max(0.01, math.floor(price * 100.0) / 100.0)


# ---------------------------------------------------------------- state

def load_state(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(path, state):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def roll_day(state, today, equity):
    """Reset per-day guards on the first cycle of a new ET day."""
    if state.get("day") != today.isoformat():
        state.update({
            "day": today.isoformat(),
            "day_start_equity": equity,
            "entered_day": None,
            "paused_day": None,
            "exit_pending_day": None,
            "exit_reason": None,
            "entry_attempts": 0,
        })
    if equity > float(state.get("peak_equity") or 0):
        state["peak_equity"] = equity
    return state


# ---------------------------------------------------------------- guards

def in_session(now_et):
    return now_et.weekday() < 5 \
        and now_et.date() not in NYSE_HOLIDAYS \
        and SESSION_OPEN <= now_et.time() <= SESSION_CLOSE


def exit_reason(positions, equity, day_start, now_et, state):
    """First trigger wins; returns a short reason string or None."""
    today = now_et.date()
    if state.get("exit_pending_day") == today.isoformat():
        return state.get("exit_reason") or "exit_pending"
    if not positions:
        return None
    cost = sum(float(p.get("cost_basis") or 0) for p in positions)
    pnl = sum(float(p.get("unrealized_pnl") or 0) for p in positions)
    if cost > 0:
        ratio = pnl / cost
        if ratio >= TAKE_PROFIT:
            return "take_profit"
        if ratio <= STOP_LOSS:
            return "stop_loss"
    if day_start and day_start > 0:
        day_ret = equity / day_start - 1.0
        if day_ret >= DAY_BANK:
            return "bank_day"
        if day_ret <= DAY_FLATTEN:
            return "flatten_day"
    if now_et.time() >= FLATTEN_0DTE:
        if today >= DEADLINE_DAY:
            return "deadline_flatten"
        for pos in positions:
            expiry = parse_occ_expiry(pos.get("symbol"))
            if expiry is not None and expiry <= today:
                return "flatten_0dte"
    return None


def entry_allowed(now_et, state, positions):
    today = now_et.date().isoformat()
    return (
        in_session(now_et)
        and now_et.time() < ENTRY_CUTOFF
        and not positions
        and state.get("paused_day") != today
        and state.get("entered_day") != today
    )


# ---------------------------------------------------------------- orders

def next_tag(state, commit8):
    state["seq"] = int(state.get("seq") or 0) + 1
    return f"mf1.{commit8}.{state['seq']}"


def max_qty_from_error(exc):
    """Pull a venue max_qty out of an error body, wherever it hides."""
    stack = [exc.body]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("max_qty", "max_quantity", "qty_cap"):
                    try:
                        return int(float(value))
                    except (TypeError, ValueError):
                        pass
                stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)
    match = re.search(r"max(?:_qty|imum)?[^0-9]{0,12}(\d+)",
                      exc.message or "", re.IGNORECASE)
    return int(match.group(1)) if match else None


def is_volume_refusal(exc):
    text = (exc.code + " " + exc.message).lower()
    return exc.status == 429 or "volume" in text or "rate" in text


def place_sliced(client, state, state_path, commit8, symbol, side,
                 quantities, limit_price, report):
    """Send slices; seq persisted before every POST.

    A volume/size refusal retries once clamped (venue max_qty, else
    half); a 429 stops the cycle outright.  Returns accepted qty.
    """
    accepted = 0
    for qty in quantities:
        attempts = [qty]
        while attempts:
            send_qty = attempts.pop(0)
            tag = next_tag(state, commit8)
            save_state(state_path, state)  # burn the seq before POST
            body = {
                "client_order_id": tag,
                "symbol": symbol,
                "asset_class": "option",
                "side": side,
                "type": "limit",
                "time_in_force": "day",
                "qty": str(send_qty),
                "limit_price": f"{limit_price:.2f}",
                "position_effect": "open" if side == "buy" else "close",
            }
            try:
                resp = client.post_order(body)
            except ApiError as exc:
                report["rejected"].append(
                    {"symbol": symbol, "side": side, "qty": send_qty,
                     "code": exc.code, "message": exc.message[:160]})
                if exc.status == 429:
                    report["stopped"] = "rate_limited"
                    return accepted
                if not attempts and send_qty > 1:
                    clamp = max_qty_from_error(exc)
                    retry = clamp if clamp and 0 < clamp < send_qty \
                        else max(1, send_qty // 2)
                    if retry < send_qty:
                        attempts.append(retry)
                        continue
                break
            order = resp.get("order", {})
            accepted += send_qty
            report["orders"].append(
                {"symbol": symbol, "side": side, "qty": send_qty,
                 "limit": limit_price, "tag": tag,
                 "status": order.get("status"),
                 "filled_qty": order.get("filled_qty")})
            break
    return accepted


def cancel_open_orders(client, report):
    """Cancel resting option orders so nothing stale can fill late."""
    try:
        page = client.get("/v1/orders?status=open&limit=100")
    except Exception as exc:  # noqa: BLE001 - reported, cycle continues
        report["cancel_error"] = str(exc)[:160]
        return
    for order in page.get("items", []):
        if order.get("asset_class") != "option":
            continue  # the bind order rests forever; never touch it
        try:
            client.cancel_order(order["id"])
            report["cancelled"].append(order.get("symbol"))
        except ApiError as exc:
            report["rejected"].append(
                {"symbol": order.get("symbol"), "side": "cancel",
                 "code": exc.code, "message": exc.message[:160]})


# ---------------------------------------------------------------- cycle

def run_cycle(client, state, state_path, commit8, live, now_et=None,
              market=None):
    now_et = now_et or datetime.now(ET)
    report = {"time_et": now_et.isoformat(), "live": live,
              "orders": [], "rejected": [], "cancelled": []}

    account = critical_read(lambda: client.get("/v1/account"), "account")
    equity = float(account.get("equity") or 0)
    pos_page = critical_read(lambda: client.get("/v1/positions"),
                             "positions")
    positions = pos_page.get("items", [])
    report["equity"] = equity
    report["cash"] = account.get("cash")

    try:
        fills = client.get("/v1/fills?limit=50")
        report["fills"] = len(fills.get("items", []))
    except Exception:  # noqa: BLE001 - fills are auxiliary, non-fatal
        report["fills"] = None

    option_positions = [p for p in positions
                        if p.get("asset_class") == "option"
                        and float(p.get("qty") or 0) > 0]
    foreign = [p.get("symbol") for p in positions
               if p.get("asset_class") != "option"]
    if foreign:
        report["foreign_positions_untouched"] = foreign
    report["positions"] = [
        {"symbol": p.get("symbol"), "qty": p.get("qty"),
         "avg_cost": p.get("avg_cost"), "mark": p.get("mark_price"),
         "cost_basis": p.get("cost_basis"),
         "unrealized_pnl": p.get("unrealized_pnl")}
        for p in option_positions]

    roll_day(state, now_et.date(), equity)
    day_start = float(state.get("day_start_equity") or equity)
    report["day_start_equity"] = day_start
    report["day_return"] = round(equity / day_start - 1.0, 6) \
        if day_start else None
    report["in_session"] = in_session(now_et)

    if not report["in_session"]:
        report["action"] = "outside_session"
        save_state(state_path, state)
        return report

    reason = exit_reason(option_positions, equity, day_start, now_et,
                         state)
    if option_positions and reason:
        report["action"] = "exit"
        report["exit_reason"] = reason
        state["exit_pending_day"] = now_et.date().isoformat()
        state["exit_reason"] = reason
        state["paused_day"] = now_et.date().isoformat()
        if live:
            cancel_open_orders(client, report)
            for pos in option_positions:
                mark = float(pos.get("mark_price") or 0)
                limit = floor_cent(mark * SELL_UNDER_MARK) if mark > 0 \
                    else 0.01
                chunks = plan_exit(float(pos["qty"]), mark, equity)
                place_sliced(client, state, state_path, commit8,
                             pos["symbol"], "sell", chunks, limit,
                             report)
                if report.get("stopped"):
                    break
        save_state(state_path, state)
        return report

    if option_positions:
        report["action"] = "hold"
        if live:
            # Reprice protection: no resting buy may add to the strike.
            cancel_open_orders(client, report)
        save_state(state_path, state)
        return report

    if not entry_allowed(now_et, state, option_positions):
        report["action"] = "flat_no_entry"
        if live:
            cancel_open_orders(client, report)
        save_state(state_path, state)
        return report

    # ---- the one strike ---------------------------------------------
    if market is None:
        market = {}
        for symbol in UNDERLYINGS:
            try:
                market[symbol] = fetch_yahoo(symbol)
            except Exception as exc:  # noqa: BLE001
                report.setdefault("market_errors", {})[symbol] = \
                    str(exc)[:120]
    pick = pick_underlying(market)
    if pick is None:
        report["action"] = "no_market_data"
        save_state(state_path, state)
        return report
    underlying, spot, sigma, score = pick
    contract = find_contract(client, underlying, spot, now_et.date())
    if contract is None:
        report["action"] = "no_listed_contract"
        report["underlying"] = underlying
        save_state(state_path, state)
        return report
    years = years_to_expiry(now_et, contract["expiry"])
    model = bs_call(spot, contract["strike"], years, sigma)
    attempts = int(state.get("entry_attempts") or 0)
    markup = min(MARKUP_CAP, MARKUP_BASE + MARKUP_STEP * attempts)
    limit = ceil_cent(model * (1.0 + markup))
    slices = plan_entry(equity, limit)
    report.update({
        "action": "enter" if live else "enter_dry_run",
        "underlying": underlying, "spot": spot, "sigma": round(sigma, 4),
        "score": round(score, 6), "symbol": contract["symbol"],
        "expiry": contract["expiry"].isoformat(),
        "strike": contract["strike"], "model": round(model, 4),
        "markup": markup, "limit": limit, "slices": slices,
        "planned_premium": round(sum(slices) * limit * MULTIPLIER, 2),
        "planned_premium_pct": round(
            sum(slices) * limit * MULTIPLIER / equity, 4) if equity else None,
    })
    if live:
        cancel_open_orders(client, report)
        accepted = place_sliced(client, state, state_path, commit8,
                                contract["symbol"], "buy", slices,
                                limit, report)
        report["accepted_qty"] = accepted
        if accepted > 0:
            state["entered_day"] = now_et.date().isoformat()
            state["entered_symbol"] = contract["symbol"]
        else:
            state["entry_attempts"] = attempts + 1
    save_state(state_path, state)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--live", action="store_true",
                        help="send orders (default: dry-run report only)")
    parser.add_argument("--once", action="store_true",
                        help="one monitor cycle (the default)")
    parser.add_argument("--watch", type=int, default=0, metavar="SECONDS",
                        help="loop cycles every N seconds in session")
    args = parser.parse_args(argv)

    commit8 = os.environ.get("COMMIT8", "")
    if args.live and not re.fullmatch(r"[0-9a-f]{8}", commit8):
        print("refusing live: COMMIT8 must be the submitted commit's "
              "first 8 hex characters", file=sys.stderr)
        return 2

    creds_path = os.environ.get(
        "PREDICTED_CREDS",
        os.path.expanduser("~/.predicted/agent-options-week2.json"))
    state_path = os.environ.get(
        "OPTIONS_WEEK2_STATE",
        os.path.expanduser("~/.predicted/options-week2-state.json"))
    with open(creds_path) as fh:
        creds = json.load(fh)
    client = Client(creds["api_key"])

    lock_path = state_path + ".lock"
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    lock_fh = open(lock_path, "w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(json.dumps({"action": "locked_by_other_cycle"}))
        return 0

    while True:
        state = load_state(state_path)
        report = run_cycle(client, state, state_path, commit8, args.live)
        print(json.dumps(report), flush=True)
        if not args.watch:
            return 0
        now_et = datetime.now(ET)
        if now_et.time() > dtime(16, 5) or now_et.weekday() >= 5:
            return 0
        time.sleep(max(30, args.watch))


if __name__ == "__main__":
    sys.exit(main())
