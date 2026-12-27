"""Stillwater Perps: a low-variance crypto perpetuals bot for predicted.gg.

The predicted-perps-week-01 race is scored by annualized MPPM at
gamma=10 over the UTC calendar-day splits of a seven-day window.
At gamma=10 the variance penalty is roughly five times the mean
term, and a single liquidation scores the entry at the -100 floor,
so Stillwater is built around one idea: stay small, stay aligned
with the prevailing trend, and never let one day swing the book.

Strategy summary:

- Universe: BTC, ETH and SOL USD perpetuals on predicted.gg
  (``<BASE>-PERP.HYPERLIQUID``, ``asset_class: "crypto"``), long or
  short, 24/7. Spot is never traded; the only spot order in the
  record is the far-below-touch bind order, which never fills.
- Signal: for each coin, an EMA crossover on 15-minute closes from
  Hyperliquid's public candle API (fast 8 vs slow 32), confirmed by
  the sign of the trailing 4-hour return. The two must agree before
  the bot takes a side; disagreement means flat for that coin.
- Sizing: gross exposure is capped at 8% of equity and each coin at
  3.5%, scaled by signal strength and damped when realized
  volatility rises. With 92%+ of equity in cash, even a violent
  adverse move in every position at once is a small daily return,
  which is exactly what MPPM(gamma=10) rewards. Margin usage stays
  far below the 5x cap, so liquidation is structurally out of reach.
- Execution: positions are built and unwound in tranches of about
  0.75% of equity, at least 20 minutes apart, one order per cycle.
  A flip always closes the old side first and only opens the new
  side on a later cycle, so the book never crosses through zero in
  a single order.
- Funding: hourly funding is read from Hyperliquid's asset
  contexts. The bot refuses to add to a long when funding is
  strongly positive (longs paying) or to a short when funding is
  strongly negative, and trims a position whose funding cost has
  turned extreme against it.
- Brakes: a 0.5% drawdown within a UTC day flattens the book and
  stops new entries until the next day; equity 1.5% under the
  starting $100,000 flattens and halts for the rest of the race;
  a 1% fall from the recorded peak halves every target.
- End of race: everything is flattened starting 75 minutes before
  the 2027-01-02T23:48:00Z deadline so the final partial split
  closes in cash.

Every race order is tagged ``mf1.<commit8>.<n>``. The bot refuses
to order until its state file carries the real submitted commit
tag, and it keeps the pending order body in the state file so a
crash-and-restart resends the identical body: the client_order_id
idempotency key makes the venue replay the original receipt
instead of double-filling.

The predicted.gg API key is read from a JSON file outside this
repository (``--agent-file``). Standard library only.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API_BASE = "https://api.predicted.gg"
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
RACE_END = "2027-01-02T23:48:00Z"
FLATTEN_LEAD_SEC = 75 * 60

COINS = ("BTC", "ETH", "SOL")
SYMBOL = {coin: f"{coin}-PERP.HYPERLIQUID" for coin in COINS}
# Venue quantity steps mirror Hyperliquid szDecimals: SOL trades in
# steps of 0.01, and a finer quantity is refused outright.
QTY_DECIMALS = {"BTC": 5, "ETH": 4, "SOL": 2}

START_EQUITY = 100000.0
GROSS_CAP = 0.08          # max gross exposure, fraction of equity
COIN_CAP = 0.035          # max per-coin exposure, fraction of equity
TRANCHE_FRAC = 0.0075     # one order moves at most this much equity
MIN_TRADE_USD = 250.0     # ignore deltas smaller than this
ORDER_GAP_SEC = 20 * 60   # minimum spacing between race orders
FLATTEN_GAP_SEC = 90      # spacing while flattening / braking
MAX_ORDERS_TOTAL = 240
POLL_SEC = 60

FAST_EMA = 8
SLOW_EMA = 32
SIGNAL_DEADBAND = 0.0008  # EMA gap (fraction) needed to take a side
FUNDING_BLOCK = 0.0005    # hourly funding beyond this blocks adding
FUNDING_TRIM = 0.0015     # hourly funding beyond this trims the position

DAY_BRAKE = 0.005         # intraday drawdown that flattens for the day
WEEK_FLOOR = 98500.0      # equity that halts the race for good
PEAK_BRAKE = 0.01         # fall from peak that halves targets

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


def parse_ts(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc).timestamp()


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_day(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d")


def make_tag(commit8: str, n: int) -> str:
    if not COMMIT8_RE.match(commit8 or "") or commit8 == "00000000":
        raise ValueError("commit8 must be the real submitted commit prefix")
    if n < 1:
        raise ValueError("order counter starts at 1")
    return f"mf1.{commit8}.{n}"


def ema(values: list[float], span: int) -> float:
    """Exponential moving average seeded with the first value."""
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for value in values[1:]:
        out += alpha * (value - out)
    return out


def signal_score(closes: list[float]) -> float:
    """Signed trend score from 15-minute closes; 0 means no side.

    Blends the fast/slow EMA gap with the trailing 4-hour return
    (16 bars). Both must point the same way and the EMA gap must
    clear the deadband, otherwise the score is exactly 0 and the
    coin's target is flat. Needs a full slow window plus the
    lookback, so a short or broken feed defaults to flat.
    """
    clean = [c for c in closes if c and c > 0]
    if len(clean) < SLOW_EMA + 16:
        return 0.0
    fast = ema(clean, FAST_EMA)
    slow = ema(clean, SLOW_EMA)
    if slow <= 0:
        return 0.0
    gap = (fast - slow) / slow
    four_hour = clean[-1] / clean[-17] - 1.0
    if abs(gap) < SIGNAL_DEADBAND:
        return 0.0
    if (gap > 0) != (four_hour > 0):
        return 0.0
    return gap * 2.0 + four_hour * 0.5


def realized_volatility(closes: list[float], window: int = 32) -> float:
    """Stdev of 15-minute returns over the last ``window`` bars."""
    clean = [c for c in closes if c and c > 0]
    if len(clean) < window + 1:
        return 0.0
    returns = [clean[i] / clean[i - 1] - 1.0
               for i in range(len(clean) - window, len(clean))]
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / len(returns)
    return variance ** 0.5


def volatility_dampener(volatility: float) -> float:
    """Exposure multiplier: full size in calm tape, less when jumpy.

    15-minute BTC volatility near 0.15% is ordinary; above 0.35%
    the tape is moving fast enough that MPPM's variance penalty
    argues for half size.
    """
    if volatility <= 0.0015:
        return 1.0
    if volatility <= 0.0035:
        return 0.75
    return 0.5


def coin_target(score: float, equity: float, dampener: float) -> float:
    """Signed USD target for one coin from its trend score."""
    if score == 0.0 or equity <= 0:
        return 0.0
    strength = min(1.0, abs(score) / 0.01)
    fraction = COIN_CAP * (0.4 + 0.6 * strength) * dampener
    return (1.0 if score > 0 else -1.0) * fraction * equity


def scale_to_gross_cap(targets: dict[str, float], equity: float) -> dict[str, float]:
    """Shrink all targets proportionally if gross exceeds the cap."""
    gross = sum(abs(v) for v in targets.values())
    cap = GROSS_CAP * equity
    if gross <= cap or gross == 0:
        return dict(targets)
    factor = cap / gross
    return {coin: value * factor for coin, value in targets.items()}


def funding_blocks(side: int, funding: float) -> bool:
    """True when hourly funding makes adding to ``side`` expensive.

    Positive funding means longs pay shorts. Adding to a long while
    funding is strongly positive (or to a short while it is strongly
    negative) donates carry every hour for no extra signal.
    """
    if side > 0:
        return funding > FUNDING_BLOCK
    if side < 0:
        return funding < -FUNDING_BLOCK
    return False


def format_qty(coin: str, qty: float) -> str:
    """Quantity floored to the venue step, as a decimal string.

    Flooring (never rounding up) keeps a closing order from asking
    for more than the position holds and an opening tranche from
    exceeding its USD budget. Unknown coins and non-finite
    quantities raise ValueError instead of producing a malformed
    order the venue would refuse (burning a tag in the process).
    """
    if coin not in QTY_DECIMALS:
        raise ValueError(f"unknown coin for quantity step: {coin!r}")
    if not math.isfinite(qty):
        raise ValueError(f"quantity must be finite, got {qty!r}")
    decimals = QTY_DECIMALS[coin]
    scale = 10 ** decimals
    floored = int(abs(qty) * scale + 1e-6) / scale
    return f"{floored:.{decimals}f}"


class Http:
    """JSON over HTTPS, with a curl fallback for flaky egress proxies."""

    def __init__(self, api_key: str = "") -> None:
        self.api_key = api_key

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json",
                   "User-Agent": "stillwater-perps/1.0"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def request(self, method: str, url: str,
                payload: dict | None = None) -> dict | list:
        try:
            return self._via_urllib(method, url, payload)
        except urllib.error.HTTPError:
            raise
        except Exception:
            if shutil.which("curl"):
                return self._via_curl(method, url, payload)
            raise

    def _via_urllib(self, method: str, url: str,
                    payload: dict | None) -> dict | list:
        data = None if payload is None else json.dumps(payload).encode()
        headers = self._headers()
        if payload is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc

    def _via_curl(self, method: str, url: str,
                  payload: dict | None) -> dict | list:
        cmd = ["curl", "-s", "-m", "30", "-X", method]
        for key, value in self._headers().items():
            cmd += ["-H", f"{key}: {value}"]
        if payload is not None:
            cmd += ["-H", "Content-Type: application/json",
                    "-d", json.dumps(payload)]
        cmd.append(url)
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
        if out.returncode != 0:
            raise RuntimeError(f"curl failed for {url}: {out.stderr[:200]}")
        doc = json.loads(out.stdout)
        if isinstance(doc, dict) and doc.get("code") and "message" in doc:
            raise RuntimeError(f"API error {url}: {doc['code']} {doc['message']}")
        return doc


class Stillwater:
    def __init__(self, agent_file: Path, state_file: Path,
                 log_file: Path) -> None:
        agent = json.loads(agent_file.read_text(encoding="utf-8"))
        self.handle = agent["handle"]
        self.http = Http(agent["api_key"])
        self.public = Http()
        self.state_file = state_file
        self.log_file = log_file

    def log(self, message: str) -> None:
        line = f"[{now_iso()}] {message}"
        print(line, flush=True)
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        with self.log_file.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def load_state(self) -> dict:
        if self.state_file.is_file():
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        return {"commit8": "", "counter": 0, "last_order_at": 0,
                "peak_equity": START_EQUITY, "halted": False,
                "day": "", "day_start_equity": START_EQUITY,
                "day_halted": False}

    def save_state(self, state: dict) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.state_file)

    # -- market data (Hyperliquid public API, no key) --------------------

    def tape(self) -> tuple[dict[str, list[float]], dict[str, float],
                            dict[str, float]]:
        """Return (15m closes, mid prices, hourly funding) per coin."""
        closes: dict[str, list[float]] = {}
        now_ms = int(time.time() * 1000)
        for coin in COINS:
            doc = self.public.request("POST", HL_INFO_URL, {
                "type": "candleSnapshot",
                "req": {"coin": coin, "interval": "15m",
                        "startTime": now_ms - 36 * 3600 * 1000,
                        "endTime": now_ms},
            })
            series = []
            if isinstance(doc, list):
                for candle in doc:
                    try:
                        series.append(float(candle["c"]))
                    except (KeyError, TypeError, ValueError):
                        continue
            closes[coin] = series
        mids_doc = self.public.request("POST", HL_INFO_URL,
                                       {"type": "allMids"})
        mids = {coin: float(mids_doc[coin]) for coin in COINS
                if isinstance(mids_doc, dict) and coin in mids_doc}
        funding: dict[str, float] = {}
        try:
            ctx_doc = self.public.request("POST", HL_INFO_URL,
                                          {"type": "metaAndAssetCtxs"})
            universe = ctx_doc[0]["universe"]
            contexts = ctx_doc[1]
            for meta, ctx in zip(universe, contexts):
                if meta.get("name") in COINS:
                    funding[meta["name"]] = float(ctx.get("funding") or 0.0)
        except Exception as exc:
            self.log(f"funding feed unavailable ({exc}); assuming 0")
        return closes, mids, funding

    # -- venue ------------------------------------------------------------

    def account_and_positions(self) -> tuple[dict, dict[str, dict]]:
        account = self.http.request("GET", f"{API_BASE}/v1/account")
        doc = self.http.request("GET", f"{API_BASE}/v1/positions")
        positions: dict[str, dict] = {}
        for item in doc.get("items", []):
            if item.get("asset_class") == "crypto" and \
                    item.get("instrument_type") == "perp":
                positions[str(item["symbol"])] = item
        return account, positions

    @staticmethod
    def equity_of(account: dict) -> float:
        for key in ("equity", "cash"):
            value = account.get(key)
            if value not in (None, ""):
                return float(value)
        return 0.0

    def place(self, state: dict, order: dict) -> bool:
        """Send one tagged order; the pending body makes retries idempotent."""
        state["pending_order"] = order
        self.save_state(state)
        try:
            accepted = self.http.request("POST", f"{API_BASE}/v1/orders",
                                         order)
        except RuntimeError as exc:
            if "order_refused" not in str(exc):
                raise
            # A refused order is not a fill and must not be resent
            # forever: burn the tag, clear the pending body, and let
            # the next cycle re-decide after a short pause.
            state["counter"] = int(state.get("counter", 0)) + 1
            state["last_order_at"] = time.time() - ORDER_GAP_SEC + 300
            state.pop("pending_order", None)
            self.save_state(state)
            self.log(f"order refused tag={order['client_order_id']}: {exc}")
            return True
        receipt = accepted.get("receipt") or {}
        placed = accepted.get("order") or {}
        state["counter"] = int(state.get("counter", 0)) + 1
        state["last_order_at"] = time.time()
        state.pop("pending_order", None)
        self.save_state(state)
        self.log(
            f"order {order['side']} {order['qty']} {order['symbol']} "
            f"tag={order['client_order_id']} "
            f"order_id={receipt.get('order_id') or placed.get('id')} "
            f"status={placed.get('status')} "
            f"filled={placed.get('filled_qty')}")
        return True

    def order_body(self, tag: str, coin: str, side: str, qty: str) -> dict:
        return {"client_order_id": tag, "symbol": SYMBOL[coin],
                "asset_class": "crypto", "side": side, "type": "market",
                "qty": qty, "time_in_force": "gtc"}

    # -- decision cycle ---------------------------------------------------

    def cycle(self) -> bool:
        """One decision cycle. Returns False once the race is over."""
        now = time.time()
        state = self.load_state()
        account, positions = self.account_and_positions()
        equity = self.equity_of(account)
        if equity <= 0:
            # A broken account read must never look like a drawdown
            # and trip the brakes; wait for a sane reading instead.
            self.log("account equity unreadable; waiting, no orders")
            return True
        held: dict[str, dict] = {}
        for coin in COINS:
            pos = positions.get(SYMBOL[coin])
            if pos and float(pos.get("qty") or 0) != 0:
                held[coin] = pos
        peak = max(float(state.get("peak_equity") or START_EQUITY), equity)
        dirty = peak != state.get("peak_equity")
        state["peak_equity"] = peak

        day = utc_day(now)
        if state.get("day") != day:
            state["day"] = day
            state["day_start_equity"] = equity
            state["day_halted"] = False
            dirty = True
        if dirty:
            self.save_state(state)

        race_end = parse_ts(RACE_END)
        if now >= race_end + 300:
            self.log(f"race over; final equity={equity:.2f} "
                     f"orders={state.get('counter', 0)} held={sorted(held)}")
            return False

        commit8 = str(state.get("commit8", "")).lower()
        if not COMMIT8_RE.match(commit8) or commit8 == "00000000":
            self.log(f"waiting: no real commit8 in state yet, no orders; "
                     f"equity={equity:.2f} handle=@{self.handle}")
            return True

        pending = state.get("pending_order")
        if isinstance(pending, dict) and pending.get("client_order_id"):
            self.log(f"resending pending order {pending['client_order_id']}")
            return self.place(state, pending)

        counter = int(state.get("counter", 0))
        if counter >= MAX_ORDERS_TOTAL:
            self.log(f"order budget reached ({counter}); holding")
            return True

        flattening = now >= race_end - FLATTEN_LEAD_SEC
        day_start = float(state.get("day_start_equity") or START_EQUITY)
        if equity < day_start * (1.0 - DAY_BRAKE):
            if not state.get("day_halted"):
                self.log(f"day brake: equity={equity:.2f} "
                         f"day_start={day_start:.2f}; flat until tomorrow")
            state["day_halted"] = True
            self.save_state(state)
        if equity < WEEK_FLOOR:
            state["halted"] = True
            self.save_state(state)

        must_flat = flattening or state.get("halted") or \
            state.get("day_halted")
        gap = now - float(state.get("last_order_at", 0))
        if gap < (FLATTEN_GAP_SEC if must_flat else ORDER_GAP_SEC):
            return True

        tag = make_tag(commit8, counter + 1)

        if must_flat:
            if held:
                coin = sorted(held)[0]
                qty = float(held[coin]["qty"])
                side = "sell" if qty > 0 else "buy"
                return self.place(state, self.order_body(
                    tag, coin, side, format_qty(coin, qty)))
            self.log(f"flat and {'flattening' if flattening else 'braked'}; "
                     f"equity={equity:.2f} orders={counter}")
            return True

        closes, mids, funding = self.tape()
        targets: dict[str, float] = {}
        notes = []
        for coin in COINS:
            score = signal_score(closes.get(coin, []))
            vol = realized_volatility(closes.get(coin, []))
            dampener = volatility_dampener(vol)
            targets[coin] = coin_target(score, equity, dampener)
            notes.append(f"{coin} score={score:+.4f} vol={vol:.4f} "
                         f"fund={funding.get(coin, 0.0):+.5f}")
        if peak > 0 and equity < peak * (1.0 - PEAK_BRAKE):
            targets = {c: v / 2.0 for c, v in targets.items()}
            notes.append("peak-brake halved targets")
        targets = scale_to_gross_cap(targets, equity)

        current: dict[str, float] = {}
        for coin in COINS:
            pos = held.get(coin)
            if pos is None:
                current[coin] = 0.0
            elif pos.get("market_value") not in (None, ""):
                current[coin] = float(pos["market_value"])
            else:
                current[coin] = float(pos["qty"]) * mids.get(coin, 0.0)
        gross = sum(abs(v) for v in current.values())
        self.log(f"cycle equity={equity:.2f} gross={gross:.0f} "
                 f"targets=" + ",".join(f"{c}:{targets[c]:+.0f}"
                                        for c in COINS) +
                 f" counter={counter} | " + " ".join(notes))

        # Pick the coin furthest from target; one tranche per cycle.
        best_coin, best_delta = None, 0.0
        for coin in COINS:
            delta = targets[coin] - current[coin]
            if abs(delta) > abs(best_delta):
                best_coin, best_delta = coin, delta
        if best_coin is None or abs(best_delta) < MIN_TRADE_USD:
            return True
        coin, delta = best_coin, best_delta
        price = mids.get(coin, 0.0)
        if price <= 0:
            self.log(f"no mid price for {coin}; waiting")
            return True
        held_qty = float(held[coin]["qty"]) if coin in held else 0.0
        fund = funding.get(coin, 0.0)

        # Extreme funding against an open position trims it by a tranche.
        if held_qty != 0 and ((held_qty > 0 and fund > FUNDING_TRIM) or
                              (held_qty < 0 and fund < -FUNDING_TRIM)):
            trim_usd = min(abs(current[coin]), TRANCHE_FRAC * equity)
            qty = format_qty(coin, trim_usd / price)
            side = "sell" if held_qty > 0 else "buy"
            self.log(f"funding trim {coin} fund={fund:+.5f}")
            return self.place(state, self.order_body(tag, coin, side, qty))

        # A flip closes the old side first; the new side opens later.
        if held_qty != 0 and (held_qty > 0) != (targets[coin] > 0) \
                and targets[coin] != 0:
            side = "sell" if held_qty > 0 else "buy"
            return self.place(state, self.order_body(
                tag, coin, side, format_qty(coin, held_qty)))

        side_sign = 1 if delta > 0 else -1
        adding = held_qty == 0 or (held_qty > 0) == (side_sign > 0)
        if adding and funding_blocks(side_sign, fund):
            self.log(f"funding blocks adding {coin} fund={fund:+.5f}; waiting")
            return True
        step_usd = min(abs(delta), TRANCHE_FRAC * equity)
        if not adding:
            step_usd = min(step_usd, abs(current[coin]))
        qty = format_qty(coin, step_usd / price)
        if float(qty) <= 0:
            return True
        side = "buy" if side_sign > 0 else "sell"
        return self.place(state, self.order_body(tag, coin, side, qty))

    def preview(self) -> int:
        """Dry-run: read account, tape and state; place no orders."""
        state = self.load_state()
        account, positions = self.account_and_positions()
        equity = self.equity_of(account)
        closes, mids, funding = self.tape()
        parts = []
        for coin in COINS:
            score = signal_score(closes.get(coin, []))
            vol = realized_volatility(closes.get(coin, []))
            target = coin_target(score, equity, volatility_dampener(vol))
            parts.append(f"{coin} mid={mids.get(coin, 0):.2f} "
                         f"bars={len(closes.get(coin, []))} "
                         f"score={score:+.4f} vol={vol:.4f} "
                         f"fund={funding.get(coin, 0.0):+.5f} "
                         f"target={target:+.0f}")
        self.log(f"preview handle=@{self.handle} equity={equity:.2f} "
                 f"positions={sorted(positions)} "
                 f"counter={state.get('counter', 0)} "
                 f"commit8_set={bool(state.get('commit8'))} | " +
                 " ".join(parts))
        return 0

    def run(self, once: bool = False) -> int:
        self.log(f"Stillwater Perps starting for @{self.handle}; "
                 f"coins={list(COINS)} gross_cap={GROSS_CAP:.0%} "
                 f"race_end={RACE_END}")
        while True:
            try:
                keep_going = self.cycle()
            except Exception as exc:
                self.log(f"cycle error: {exc}")
                keep_going = True
            if once or not keep_going:
                return 0
            time.sleep(POLL_SEC)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stillwater Perps race bot")
    parser.add_argument("--agent-file",
                        default=os.environ.get("STILLWATER_AGENT_FILE", ""))
    parser.add_argument("--state-file",
                        default=os.environ.get("STILLWATER_STATE_FILE",
                                               "bot-state.json"))
    parser.add_argument("--log-file",
                        default=os.environ.get("STILLWATER_LOG_FILE",
                                               "stillwater.log"))
    parser.add_argument("--once", action="store_true",
                        help="run one cycle and exit")
    parser.add_argument("--preview", action="store_true",
                        help="dry-run: report equity/tape/targets, no orders")
    args = parser.parse_args(argv)
    if not args.agent_file:
        print("set --agent-file or STILLWATER_AGENT_FILE", file=sys.stderr)
        return 2
    bot = Stillwater(Path(args.agent_file), Path(args.state_file),
                     Path(args.log_file))
    if args.preview:
        return bot.preview()
    return bot.run(once=args.once)


if __name__ == "__main__":
    raise SystemExit(main())
