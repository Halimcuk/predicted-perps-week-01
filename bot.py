#!/usr/bin/env python3
"""Barito Perps Desk - live bot for make.fun predicted-perps-week-01.

The helmsman (juru mudi) rule, in one line: pick the fastest current on
the river, add sail only after the boat is already moving, and pull to
the bank when the current turns past the stop.

Race shape (from the brief):
  * 7 day live crypto perpetuals race on predicted.gg, scored MPPM
    gamma10; paid places only for scores above 0, so a flat book that
    earns nothing is a losing book. The discarded draft (long-flat,
    three symbols at 15% each) scored near zero; this bot instead
    concentrates on one, at most two, perpetuals with real size.
  * Orders are asset_class crypto, window instrument_type perp, and
    only <BASE>-PERP.HYPERLIQUID for BTC, ETH, SOL. One spot fill
    breaks purity, so this bot can never emit a spot order: the only
    symbols it knows are the three perp symbols below.
  * Shorts allowed, venue leverage cap 5x (this bot self-caps far
    lower, see below), hourly funding, liquidation scores -100.
  * At least 10 fills needed, at least 80% of orders tagged
    mf1.<commit8>.<n>. Every order this bot sends carries that tag,
    so its own tagging rate is 100%. Target 16 to 30 fills.

Strategy (volatility-first, one to two perpetuals):
  * Score BTC/ETH/SOL on multi-hour trend, realised volatility,
    acceleration and the latest funding rate. Take the strongest
    trend direction, long or short, on one primary symbol, plus at
    most one companion in the same direction.
  * First tranche 80% of equity notional. Add 70% only after price
    has moved at least 0.8% in favour of the position and volatility
    is not exploding. Per-symbol cap 150% of equity, total cap 220%,
    effective leverage cap 2.2x. Never average down: an add is only
    ever into a winning move (tambah layar sesudah perahu melaju).
  * Hard stop: 1.4% adverse move in the underlying, or a 2.2% of
    equity loss on the trade, whichever comes first - flatten that
    symbol (menepi saat arus berbalik melewati stop).
  * Take half off at a 2.2% favourable move; the remainder trails
    with a 0.9% stop from the extreme.
  * Before any add, account and positions are re-read from the
    helper; an add is forbidden when buying power cannot be read or
    the price feed is stale by more than 180 seconds.
  * UTC day-split loss of 4%: flatten everything, no new entries
    until the next UTC split. Peak drawdown of 8%: flatten, pause
    12 hours, and halve all caps from then on.
  * Estimated funding paid above 0.15% of equity per day: cut the
    position in half (or exit if it is already a remainder).
  * No spot, no symbol outside BTC/ETH/SOL perps, no new entry in
    the last 2 hours. Flattening starts 2 hours before the deadline
    (2027-01-02T23:48:00Z) and aims to finish 30 minutes before it.
  * On day five, if fills are still below 8, the trend threshold is
    loosened one level so the 10-fill minimum stays reachable.

Plumbing:
  * Public Hyperliquid feed: POST https://api.hyperliquid.xyz/info
    {"type": "allMids"} for mids, {"type": "metaAndAssetCtxs"} for
    funding. A funding failure never kills the bot.
  * Orders go through the predicted-perps helper subprocess
    (me/account/positions/fills/order). Shorts open with sell, longs
    close with sell, shorts close with buy, always by notional.
  * BOT_MODE=dry: no live orders, simulated equity 100000, feed is
    still read and every cycle is logged. BOT_MODE=live: account,
    positions and fills are read from the helper. A 429 from the
    helper means log and back off 900 seconds, never hammer.
  * Persistent state in bot_state.json beside this file: peak
    equity, UTC day-split start equity, initial fills count, order
    counter, open bot positions, pause-until, cap factor, and the
    recent price history so a restart keeps its trend window.

Standard library only. Poll interval 60s (POLL_INTERVAL_SEC).
"""

import json
import math
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone

# ---------------------------------------------------------------- constants

BASES = ("BTC", "ETH", "SOL")
SYMBOLS = {b: f"{b}-PERP.HYPERLIQUID" for b in BASES}
DEADLINE_TS = datetime(2027, 1, 2, 23, 48, 0, tzinfo=timezone.utc).timestamp()
RACE_START_TS = DEADLINE_TS - 7 * 86400  # 7 day race

HELPER = os.path.expanduser(
    "~/workspace/custom-connectors/custom.predicted-perps/bin/perps_helper.py"
)
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(HERE, "bot_state.json")

MODE = os.environ.get("BOT_MODE", "dry").strip().lower()
POLL_SEC = float(os.environ.get("POLL_INTERVAL_SEC", "60"))
MAX_CYCLES = int(os.environ.get("BOT_MAX_CYCLES", "0") or 0)
COMMIT8 = os.environ.get("RACE_COMMIT8", "").strip()

DRY_EQUITY = 100000.0
MIN_PRICES = 12            # prices per symbol before the first signal
FEED_STALE_SEC = 180.0     # adds/entries forbidden past this feed age
FIRST_TRANCHE = 0.80       # of equity
ADD_TRANCHE = 0.70         # of equity, only into a winning move
ADD_TRIGGER = 0.008        # +0.8% favourable before adding
SYMBOL_CAP = 1.50          # per-symbol notional / equity
TOTAL_CAP = 2.20           # total notional / equity == max effective leverage
STOP_UNDERLYING = 0.014    # 1.4% adverse underlying move
STOP_EQUITY_LOSS = 0.022   # 2.2% of equity lost on one trade
TAKE_HALF_AT = 0.022       # +2.2% favourable: take half off
TRAIL = 0.009              # 0.9% trailing stop on the remainder
DAY_SPLIT_LOSS = 0.04      # 4% UTC day-split loss: flatten, stop entries
PEAK_DRAWDOWN = 0.08       # 8% from peak: flatten, pause 12h, halve caps
FUNDING_DAY_LIMIT = 0.0015  # est. funding paid > 0.15% equity/day: cut half
TREND_THRESHOLD = 0.006    # |score| needed to enter (0.6% trend units)
TREND_THRESHOLD_LOOSE = 0.0035  # one level looser on day five if fills < 8
COMPANION_THRESHOLD_MULT = 1.25  # companion must clear a higher bar
VOL_EXPLOSION_MULT = 2.5   # recent vol vs baseline: no add above this
MIN_ORDER_USD = 25.0       # never send dust
TARGET_FILLS_MAX = 30      # stop opening new primaries at/after this
FLATTEN_START_SEC = 2 * 3600   # flatten from T-2h, done by T-30min
NO_ENTRY_SEC = 2 * 3600        # no new entry in the last 2 hours
BACKOFF_429_SEC = 900.0


def log(msg):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] [{MODE}] {msg}", flush=True)


# ---------------------------------------------------------------- state

def default_state():
    return {
        "peak_equity": None,
        "day_split_date": None,
        "day_split_start_equity": None,
        "fills_count_initial": None,
        "fills_count_last": None,
        "order_counter": 0,
        "positions": {},          # base -> position dict (bot's own book)
        "pause_until_ts": 0.0,
        "cap_factor": 1.0,
        "dry_equity": DRY_EQUITY,
        "price_history": {b: [] for b in BASES},  # [[ts, price], ...]
        "day_halt_date": None,    # UTC date entries are halted for
    }


def load_state():
    state = default_state()
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        if isinstance(saved, dict):
            state.update(saved)
    except (OSError, ValueError):
        pass
    for base in BASES:
        state["price_history"].setdefault(base, [])
    return state


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, STATE_PATH)


# ---------------------------------------------------------------- feed

def hl_post(payload, timeout=15, retries=3):
    """POST to Hyperliquid info. The allMids payload is large and the
    connection can be cut mid-read, so ask for gzip and retry a cut
    read a few times. A 429 is never retried inside the cycle: the
    next poll is the backoff."""
    import gzip
    import http.client
    import urllib.error

    body = json.dumps(payload).encode("utf-8")
    last_exc = None
    for attempt in range(retries):
        req = urllib.request.Request(
            HL_INFO_URL,
            data=body,
            headers={"Content-Type": "application/json",
                     "Accept-Encoding": "gzip"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise
            last_exc = exc
        except (http.client.IncompleteRead, ConnectionError,
                TimeoutError, OSError) as exc:
            last_exc = exc
        if attempt + 1 < retries:
            time.sleep(2.0 * (attempt + 1))
    raise last_exc


def fetch_mids():
    """Return {base: mid} for BTC/ETH/SOL, or {} on failure.

    Primary source is allMids as briefed. That payload is large and
    some networks cut it mid-read (observed IncompleteRead at roughly
    16-22 KB on every attempt from the build VM), which would leave
    the bot blind for the whole race, so on failure it falls back to
    a per-coin l2Book request and takes the mid of best bid/ask.
    """
    try:
        data = hl_post({"type": "allMids"}, retries=1)
    except Exception as exc:  # feed failure: log, then try the fallback
        log(f"feed allMids failed: {exc}; trying l2Book fallback")
        data = None
    out = {}
    if isinstance(data, dict):
        for base in BASES:
            try:
                price = float(data[base])
            except (KeyError, TypeError, ValueError):
                continue
            if price > 0:
                out[base] = price
    if len(out) == len(BASES):
        return out
    for base in BASES:
        if base in out:
            continue
        try:
            book = hl_post({"type": "l2Book", "coin": base}, retries=1)
            bids, asks = book["levels"][0], book["levels"][1]
            mid = (float(bids[0]["px"]) + float(asks[0]["px"])) / 2.0
            if mid > 0:
                out[base] = mid
        except Exception as exc:
            log(f"feed l2Book {base} failed: {exc}")
    if out:
        log(f"feed fallback l2Book mids: {out}")
    return out


def fetch_funding():
    """Return {base: hourly funding rate}; {} on any failure (never fatal)."""
    try:
        data = hl_post({"type": "metaAndAssetCtxs"}, retries=1)
        meta, ctxs = data[0], data[1]
        universe = meta.get("universe", [])
        out = {}
        for i, asset in enumerate(universe):
            name = asset.get("name")
            if name in BASES and i < len(ctxs):
                try:
                    out[name] = float(ctxs[i].get("funding"))
                except (TypeError, ValueError):
                    pass
        return out
    except Exception as exc:
        log(f"funding fetch failed (ignored): {exc}")
        return {}


# ---------------------------------------------------------------- helper

class HelperRateLimited(Exception):
    pass


def run_helper(args, timeout=60):
    """Run the predicted-perps helper; return parsed JSON or raw text.

    Raises HelperRateLimited on a 429 so the caller can back off 900s.
    """
    cmd = [sys.executable, HELPER] + args
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    text = (proc.stdout or "") + (proc.stderr or "")
    if "429" in text:
        raise HelperRateLimited(text.strip()[:300])
    if proc.returncode != 0:
        raise RuntimeError(f"helper {' '.join(args)} rc={proc.returncode}: "
                           f"{text.strip()[:300]}")
    try:
        return json.loads(proc.stdout)
    except ValueError:
        return proc.stdout.strip()


def find_number(obj, keys):
    """Depth-first search for the first numeric value under any of keys."""
    if isinstance(obj, dict):
        for key in keys:
            val = obj.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
            if isinstance(val, str):
                try:
                    return float(val)
                except ValueError:
                    pass
        for val in obj.values():
            found = find_number(val, keys)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for val in obj:
            found = find_number(val, keys)
            if found is not None:
                return found
    return None


def count_fills(obj):
    if isinstance(obj, list):
        return len(obj)
    if isinstance(obj, dict):
        for key in ("fills", "data", "items", "results", "trades"):
            if isinstance(obj.get(key), list):
                return len(obj[key])
        n = find_number(obj, ("count", "total", "fills_count"))
        if n is not None:
            return int(n)
    return None


def live_account():
    """Return (equity, buying_power, positions_obj, fills_count).

    Any piece that cannot be read comes back as None; gates treat an
    unreadable buying power as a hard no for adds.
    """
    account = run_helper(["account"])
    equity = find_number(account, ("equity", "account_value", "accountValue",
                                   "net_liquidation", "balance", "cash",
                                   "margin_balance", "total_value"))
    buying_power = find_number(account, ("buying_power", "buyingPower",
                                         "available", "available_balance",
                                         "withdrawable", "free_margin"))
    positions = run_helper(["positions"])
    fills = count_fills(run_helper(["fills"]))
    return equity, buying_power, positions, fills


# ---------------------------------------------------------------- scoring

def pct_change(prices, back):
    """Fractional change from `back` samples ago (or oldest) to latest."""
    if len(prices) < 2:
        return 0.0
    ref = prices[max(0, len(prices) - 1 - back)]
    if ref <= 0:
        return 0.0
    return prices[-1] / ref - 1.0


def realised_vol(prices, window=60):
    """Stdev of per-sample log returns over the recent window."""
    seg = prices[-window:]
    if len(seg) < 3:
        return 0.0
    rets = [math.log(seg[i] / seg[i - 1]) for i in range(1, len(seg))
            if seg[i] > 0 and seg[i - 1] > 0]
    if len(rets) < 2:
        return 0.0
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var)


def score_symbol(prices, funding):
    """Volatility-first trend score for one symbol.

    Trend is read over several hours (samples are one poll apart, so
    with the default 60s poll: 30 samples ~ 30min, 120 ~ 2h, 360 ~ 6h;
    shorter histories simply use what exists). Acceleration rewards a
    move that is speeding up. Realised volatility scales the score up
    for lively currents but a volatility explosion is penalised.
    Funding the position would pay is a drag; funding it would earn
    is a small tailwind. Sign of the score is the trade direction.
    """
    if len(prices) < 3:
        return 0.0, {}
    trend_fast = pct_change(prices, 30)
    trend_mid = pct_change(prices, 120)
    trend_slow = pct_change(prices, 360)
    trend = 0.45 * trend_fast + 0.35 * trend_mid + 0.20 * trend_slow
    # Acceleration: recent half of the mid window vs the earlier half.
    half = max(2, min(60, len(prices) // 2))
    recent = pct_change(prices, half)
    earlier_ref = prices[max(0, len(prices) - 1 - 2 * half)]
    earlier = (prices[-1 - half] / earlier_ref - 1.0) if earlier_ref > 0 else 0.0
    accel = recent - earlier
    vol_recent = realised_vol(prices, 30)
    vol_base = realised_vol(prices, 240)
    vol_ratio = (vol_recent / vol_base) if vol_base > 0 else 1.0
    # Lively but not exploding: boost up to +30%, penalise explosions.
    if vol_ratio <= 1.0:
        vol_factor = 0.85 + 0.15 * vol_ratio
    elif vol_ratio <= VOL_EXPLOSION_MULT:
        vol_factor = 1.0 + 0.3 * (vol_ratio - 1.0) / (VOL_EXPLOSION_MULT - 1.0)
    else:
        vol_factor = max(0.3, 1.3 - 0.25 * (vol_ratio - VOL_EXPLOSION_MULT))
    direction = 1.0 if trend >= 0 else -1.0
    # Hourly funding: longs pay when funding > 0, shorts pay when < 0.
    funding_drag = direction * (funding or 0.0) * 24.0  # per day, signed cost
    score = (trend + 0.35 * accel) * vol_factor - 0.5 * funding_drag
    detail = {
        "trend": trend, "accel": accel, "vol_ratio": vol_ratio,
        "funding": funding, "funding_drag_day": funding_drag,
    }
    return score, detail


# ---------------------------------------------------------------- orders

class Bot:
    def __init__(self):
        self.state = load_state()
        self.last_feed_ts = 0.0
        self.last_funding_ts = 0.0
        self.prices = {}
        self.funding = {}

    # -- bookkeeping -------------------------------------------------
    def equity_now(self, live_equity):
        if MODE == "live":
            return live_equity
        return float(self.state.get("dry_equity", DRY_EQUITY))

    def total_notional(self):
        return sum(p["notional"] for p in self.state["positions"].values())

    def caps(self, equity):
        factor = float(self.state.get("cap_factor", 1.0))
        return SYMBOL_CAP * factor * equity, TOTAL_CAP * factor * equity

    def next_client_order_id(self):
        self.state["order_counter"] = int(self.state.get("order_counter", 0)) + 1
        commit8 = COMMIT8 if len(COMMIT8) == 8 else "dryrun00"
        return f"mf1.{commit8}.{self.state['order_counter']}"

    def send_order(self, base, side, notional, reason):
        """Send (or simulate) one tagged market order. Returns True if sent."""
        if base not in SYMBOLS:
            log(f"REFUSED order: {base} is not a BTC/ETH/SOL perp")
            return False
        if notional < MIN_ORDER_USD:
            log(f"skip {reason}: notional {notional:.2f} below dust floor")
            return False
        if MODE == "live" and len(COMMIT8) != 8:
            log("REFUSED live order: RACE_COMMIT8 env is not 8 chars, "
                "cannot tag mf1.<commit8>.<n>")
            return False
        client_id = self.next_client_order_id()
        save_state(self.state)  # counter persisted before sending: no reuse
        symbol = SYMBOLS[base]
        log(f"ORDER {reason}: {side} {symbol} notional={notional:.2f} "
            f"asset_class=crypto type=market tif=gtc id={client_id}")
        if MODE != "live":
            log("  dry mode: simulated, no live order sent")
            return True
        try:
            result = run_helper([
                "order", "--symbol", symbol, "--side", side,
                "--notional", f"{notional:.2f}",
                "--client-order-id", client_id,
                "--asset-class", "crypto",
                "--type", "market", "--time-in-force", "gtc",
            ])
        except HelperRateLimited:
            raise
        except Exception as exc:
            log(f"  order failed: {exc}")
            return False
        log(f"  helper reply: {str(result)[:300]}")
        return True

    # -- position actions --------------------------------------------
    def open_position(self, base, direction, notional, price, reason):
        side = "buy" if direction > 0 else "sell"  # short opens with sell
        if not self.send_order(base, side, notional, reason):
            return False
        self.state["positions"][base] = {
            "direction": direction,
            "entry_price": price,
            "notional": notional,
            "tranche": 1,
            "extreme": price,
            "partial_done": False,
            "opened_ts": time.time(),
            "funding_cut_ts": 0.0,
        }
        save_state(self.state)
        log(f"opened {'long' if direction > 0 else 'short'} {base} "
            f"notional={notional:.2f} @ {price}")
        return True

    def reduce_position(self, base, fraction, price, reason):
        pos = self.state["positions"].get(base)
        if not pos:
            return False
        closing = pos["notional"] * fraction
        # Long closes with sell, short closes with buy.
        side = "sell" if pos["direction"] > 0 else "buy"
        if not self.send_order(base, side, closing, reason):
            return False
        pnl = pos["direction"] * (price / pos["entry_price"] - 1.0) * closing
        if MODE != "live":
            self.state["dry_equity"] = float(self.state["dry_equity"]) + pnl
        pos["notional"] -= closing
        log(f"reduced {base} by {fraction:.0%} ({closing:.2f}) @ {price}, "
            f"realised pnl ~{pnl:.2f}, remaining notional {pos['notional']:.2f}")
        if pos["notional"] < MIN_ORDER_USD:
            del self.state["positions"][base]
            log(f"position {base} fully closed")
        save_state(self.state)
        return True

    def flatten_all(self, reason):
        for base in list(self.state["positions"]):
            price = self.prices.get(base)
            if price:
                self.reduce_position(base, 1.0, price, reason)
            else:
                log(f"flatten {base}: no price available, will retry")

    # -- risk gates ----------------------------------------------------
    def check_equity_gates(self, equity, now):
        """Day-split and peak-drawdown gates. Returns True if entries halted."""
        today = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d")
        if self.state.get("day_split_date") != today:
            self.state["day_split_date"] = today
            self.state["day_split_start_equity"] = equity
            log(f"UTC day split {today}: start equity {equity:.2f}")
        peak = self.state.get("peak_equity")
        if peak is None or equity > peak:
            self.state["peak_equity"] = equity
            peak = equity
        halted = self.state.get("day_halt_date") == today
        day_start = self.state.get("day_split_start_equity") or equity
        if not halted and day_start > 0 and equity <= day_start * (1 - DAY_SPLIT_LOSS):
            log(f"GATE day-split loss: equity {equity:.2f} is >=4% below "
                f"day start {day_start:.2f}; flattening, no entries until "
                f"next UTC split")
            self.flatten_all("day-split stop")
            self.state["day_halt_date"] = today
            halted = True
        if peak > 0 and equity <= peak * (1 - PEAK_DRAWDOWN):
            log(f"GATE peak drawdown: equity {equity:.2f} is >=8% below peak "
                f"{peak:.2f}; flattening, pausing 12h, caps halved")
            self.flatten_all("peak drawdown stop")
            self.state["pause_until_ts"] = now + 12 * 3600
            self.state["cap_factor"] = float(self.state.get("cap_factor", 1.0)) * 0.5
            self.state["peak_equity"] = equity  # rebase: one trigger per fall
        save_state(self.state)
        return halted or now < float(self.state.get("pause_until_ts", 0.0))

    def manage_positions(self, equity, now, feed_age, buying_power,
                         live_positions_known):
        """Stops, take-half, trailing, funding cuts and adds, per position."""
        symbol_cap, total_cap = self.caps(equity)
        for base in list(self.state["positions"]):
            pos = self.state["positions"].get(base)
            price = self.prices.get(base)
            if not pos or not price:
                continue
            direction = pos["direction"]
            move = direction * (price / pos["entry_price"] - 1.0)
            if direction > 0:
                pos["extreme"] = max(pos["extreme"], price)
            else:
                pos["extreme"] = min(pos["extreme"], price)
            unrealised = move * pos["notional"]
            log(f"pos {base} {'long' if direction > 0 else 'short'} "
                f"notional={pos['notional']:.2f} entry={pos['entry_price']} "
                f"now={price} move={move:+.2%} unrealised~{unrealised:.2f} "
                f"tranche={pos['tranche']} partial={pos['partial_done']}")

            # Hard stop: 1.4% underlying against, or 2.2% equity trade loss.
            if move <= -STOP_UNDERLYING or unrealised <= -STOP_EQUITY_LOSS * equity:
                log(f"STOP {base}: move {move:+.2%}, unrealised {unrealised:.2f} "
                    f"(limits -1.40% underlying / -2.20% equity); flattening")
                self.reduce_position(base, 1.0, price, "hard stop")
                continue

            # Funding drag: est. paid per day above 0.15% of equity.
            funding = self.funding.get(base)
            if funding is not None:
                paid_day = direction * funding * 24.0 * pos["notional"]
                if (paid_day > FUNDING_DAY_LIMIT * equity
                        and now - float(pos.get("funding_cut_ts", 0.0)) > 6 * 3600):
                    log(f"FUNDING {base}: est. paid {paid_day:.2f}/day exceeds "
                        f"0.15% of equity ({FUNDING_DAY_LIMIT * equity:.2f}); "
                        f"cutting position in half")
                    pos["funding_cut_ts"] = now
                    self.reduce_position(base, 0.5, price, "funding cut")
                    continue

            # Take half at +2.2%, then trail the remainder by 0.9%.
            if not pos["partial_done"] and move >= TAKE_HALF_AT:
                log(f"TAKE HALF {base}: move {move:+.2%} reached +2.20%")
                if self.reduce_position(base, 0.5, price, "take half"):
                    if base in self.state["positions"]:
                        self.state["positions"][base]["partial_done"] = True
                        save_state(self.state)
                continue
            if pos["partial_done"]:
                # Long: fall from the high. Short: rise from the low.
                if direction > 0:
                    retrace = (pos["extreme"] - price) / pos["extreme"]
                else:
                    retrace = (price - pos["extreme"]) / pos["extreme"]
                if retrace >= TRAIL:
                    log(f"TRAILING STOP {base}: retraced {retrace:.2%} from "
                        f"extreme {pos['extreme']} (limit 0.90%); exiting")
                    self.reduce_position(base, 1.0, price, "trailing stop")
                    continue

            # Add tranche: only into a >=0.8% winning move, vol calm,
            # feed fresh, buying power readable, caps respected.
            # Never average down.
            if pos["tranche"] == 1 and not pos["partial_done"]:
                history = [p for _, p in self.state["price_history"][base]]
                vol_recent = realised_vol(history, 30)
                vol_base = realised_vol(history, 240)
                vol_ratio = (vol_recent / vol_base) if vol_base > 0 else 1.0
                if move < ADD_TRIGGER:
                    log(f"add {base}: waiting, move {move:+.2%} < +0.80% trigger")
                elif vol_ratio > VOL_EXPLOSION_MULT:
                    log(f"add {base}: BLOCKED, volatility exploding "
                        f"(ratio {vol_ratio:.2f} > {VOL_EXPLOSION_MULT})")
                elif feed_age > FEED_STALE_SEC:
                    log(f"add {base}: BLOCKED, feed stale {feed_age:.0f}s "
                        f"> {FEED_STALE_SEC:.0f}s")
                elif MODE == "live" and (buying_power is None
                                         or not live_positions_known):
                    log(f"add {base}: BLOCKED, buying power/positions "
                        f"unreadable from helper")
                elif now >= DEADLINE_TS - NO_ENTRY_SEC:
                    log(f"add {base}: BLOCKED, inside last 2h before deadline")
                else:
                    room = min(symbol_cap - pos["notional"],
                               total_cap - self.total_notional())
                    add_notional = min(ADD_TRANCHE * equity, room)
                    if add_notional < MIN_ORDER_USD:
                        log(f"add {base}: BLOCKED, caps leave only "
                            f"{room:.2f} room (symbol cap {symbol_cap:.2f}, "
                            f"total cap {total_cap:.2f})")
                    else:
                        side = "buy" if direction > 0 else "sell"
                        if self.send_order(base, side, add_notional,
                                           "add tranche"):
                            # Blend entry price by notional weight.
                            old = pos["notional"]
                            pos["entry_price"] = (
                                (pos["entry_price"] * old + price * add_notional)
                                / (old + add_notional))
                            pos["notional"] = old + add_notional
                            pos["tranche"] = 2
                            save_state(self.state)
                            log(f"added {base}: notional now "
                                f"{pos['notional']:.2f}, blended entry "
                                f"{pos['entry_price']:.4f}")
        save_state(self.state)

    # -- entries -------------------------------------------------------
    def maybe_enter(self, equity, now, feed_age, halted, fills_count):
        if halted:
            log("entries halted (day-split stop or drawdown pause)")
            return
        if now >= DEADLINE_TS - NO_ENTRY_SEC:
            log("no new entry: inside last 2h before deadline")
            return
        if feed_age > FEED_STALE_SEC:
            log(f"no entry: feed stale {feed_age:.0f}s > {FEED_STALE_SEC:.0f}s")
            return
        open_bases = set(self.state["positions"])
        if len(open_bases) >= 2:
            log("book full: primary plus one companion already open")
            return
        # Day five loosening: fills below 8 -> threshold one level lower.
        threshold = TREND_THRESHOLD
        race_day = int((now - RACE_START_TS) // 86400) + 1
        if race_day >= 5 and fills_count is not None and fills_count < 8:
            threshold = TREND_THRESHOLD_LOOSE
            log(f"day {race_day} and fills {fills_count} < 8: trend "
                f"threshold loosened to {threshold:.2%}")
        if fills_count is not None and fills_count >= TARGET_FILLS_MAX \
                and not open_bases:
            log(f"fills {fills_count} reached target ceiling "
                f"{TARGET_FILLS_MAX}; no new primary")
            return

        min_prices = MIN_PRICES
        if MODE != "live" and MAX_CYCLES and MAX_CYCLES <= 5:
            min_prices = 3  # short dry run may signal early
        scored = []
        for base in BASES:
            raw_history = self.state["price_history"][base]
            history = [p for _, p in raw_history]
            if raw_history and now - raw_history[-1][0] > FEED_STALE_SEC:
                log(f"score {base}: last price is "
                    f"{now - raw_history[-1][0]:.0f}s old, skipped")
                continue
            if len(history) < min_prices:
                log(f"score {base}: waiting for prices "
                    f"({len(history)}/{min_prices})")
                continue
            score, detail = score_symbol(history, self.funding.get(base))
            scored.append((abs(score), score, base, detail))
            log(f"score {base}: score={score:+.4f} trend={detail['trend']:+.2%} "
                f"accel={detail['accel']:+.2%} vol_ratio={detail['vol_ratio']:.2f} "
                f"funding={detail['funding']}")
        if not scored:
            return
        scored.sort(reverse=True)

        symbol_cap, total_cap = self.caps(equity)
        if not open_bases:
            _, score, base, _ = scored[0]
            if abs(score) < threshold:
                log(f"no entry: strongest {base} score {score:+.4f} below "
                    f"threshold {threshold:.2%} (fastest current still slow)")
                return
            direction = 1 if score > 0 else -1
            notional = min(FIRST_TRANCHE * equity, symbol_cap, total_cap)
            log(f"primary signal: {'long' if direction > 0 else 'short'} "
                f"{base} score {score:+.4f}, first tranche "
                f"{notional:.2f} (80% equity, caps applied)")
            self.open_position(base, direction, notional,
                               self.prices[base], "primary entry")
        else:
            primary_base = next(iter(open_bases))
            primary_dir = self.state["positions"][primary_base]["direction"]
            for _, score, base, _ in scored:
                if base in open_bases:
                    continue
                direction = 1 if score > 0 else -1
                if direction != primary_dir:
                    log(f"companion {base}: direction opposes primary, skipped")
                    continue
                if abs(score) < threshold * COMPANION_THRESHOLD_MULT:
                    log(f"companion {base}: score {score:+.4f} below companion "
                        f"bar {threshold * COMPANION_THRESHOLD_MULT:.2%}")
                    continue
                room = min(symbol_cap, total_cap - self.total_notional())
                notional = min(FIRST_TRANCHE * equity, room)
                if notional < MIN_ORDER_USD:
                    log(f"companion {base}: caps leave only {room:.2f} room")
                    return
                log(f"companion signal: {'long' if direction > 0 else 'short'} "
                    f"{base} score {score:+.4f}, notional {notional:.2f}")
                self.open_position(base, direction, notional,
                                   self.prices[base], "companion entry")
                return

    # -- main loop -------------------------------------------------------
    def cycle(self):
        now = time.time()
        mids = fetch_mids()
        if mids:
            self.prices.update(mids)
            self.last_feed_ts = now
            for base, price in mids.items():
                hist = self.state["price_history"][base]
                hist.append([now, price])
                del hist[:-720]  # keep ~12h at 60s polls
            # Funding is hourly and its payload is huge; fetching it
            # every cycle only invites rate limits. Twice an hour max.
            if now - self.last_funding_ts >= 1800:
                self.last_funding_ts = now
                self.funding = fetch_funding() or self.funding
        feed_age = now - self.last_feed_ts if self.last_feed_ts else 1e9
        log(f"prices {self.prices} feed_age={feed_age:.0f}s "
            f"funding={self.funding}")

        live_equity = buying_power = fills_count = None
        live_positions_known = False
        if MODE == "live":
            live_equity, buying_power, positions_obj, fills_count = \
                live_account()
            live_positions_known = positions_obj is not None
            log(f"live account: equity={live_equity} "
                f"buying_power={buying_power} fills={fills_count} "
                f"positions={str(positions_obj)[:200]}")
            if self.state.get("fills_count_initial") is None \
                    and fills_count is not None:
                self.state["fills_count_initial"] = fills_count
                log(f"initial fills count recorded: {fills_count}")
            if fills_count is not None:
                self.state["fills_count_last"] = fills_count
        else:
            fills_count = int(self.state.get("order_counter", 0))
        equity = self.equity_now(live_equity)
        if equity is None or equity <= 0:
            log("equity unreadable or non-positive; skipping cycle safely")
            save_state(self.state)
            return
        log(f"equity={equity:.2f} peak={self.state.get('peak_equity')} "
            f"cap_factor={self.state.get('cap_factor')} "
            f"open={list(self.state['positions'])} "
            f"total_notional={self.total_notional():.2f} "
            f"({self.total_notional() / equity:.2%} of equity, cap 220%)")

        # Deadline flatten window: start T-2h, aim done by T-30min.
        if now >= DEADLINE_TS - FLATTEN_START_SEC:
            if self.state["positions"]:
                urgency = "URGENT, past T-30min" \
                    if now >= DEADLINE_TS - 1800 else "flatten window"
                log(f"deadline {urgency}: flattening all positions")
                self.flatten_all("deadline flatten")
            else:
                log("deadline flatten window: book already flat")
            save_state(self.state)
            return

        halted = self.check_equity_gates(equity, now)
        self.manage_positions(equity, now, feed_age, buying_power,
                              live_positions_known)
        self.maybe_enter(equity, now, feed_age, halted, fills_count)
        save_state(self.state)

    def run(self):
        log(f"Barito Perps Desk starting: mode={MODE} poll={POLL_SEC}s "
            f"max_cycles={MAX_CYCLES or 'unlimited'} symbols="
            f"{[SYMBOLS[b] for b in BASES]} deadline=2027-01-02T23:48:00Z")
        if MODE == "live" and len(COMMIT8) != 8:
            log("WARNING: RACE_COMMIT8 is not 8 chars; live orders will be "
                "refused until it is set")
        cycle_no = 0
        while True:
            cycle_no += 1
            log(f"--- cycle {cycle_no} ---")
            try:
                self.cycle()
            except HelperRateLimited as exc:
                log(f"helper 429: {exc}; backing off {BACKOFF_429_SEC:.0f}s, "
                    f"no retry loop")
                if MAX_CYCLES and cycle_no >= MAX_CYCLES:
                    break
                time.sleep(BACKOFF_429_SEC)
                continue
            except Exception as exc:  # one bad cycle must not kill the bot
                log(f"cycle error (continuing): {exc!r}")
            if MAX_CYCLES and cycle_no >= MAX_CYCLES:
                log(f"reached BOT_MAX_CYCLES={MAX_CYCLES}, exiting")
                break
            time.sleep(POLL_SEC)


if __name__ == "__main__":
    Bot().run()
