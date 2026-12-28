#!/usr/bin/env python3
"""Barito Prediction Desk live bot for predicted-predictions-week-01.

Conviction desk, not a spreader. The bot watches open Polymarket binary
contracts that predicted.gg lists as tradable, scores repricing momentum
from its own 60 second price polls, and holds at most two contracts at a
time. First tranche is 18 percent of equity, a second 12 percent tranche
is added only after price moves 0.04 in our favour, so one contract caps
at 30 percent of equity and total exposure caps at 45 percent.

Risk gates are hard. Stop at minus 15 percent from entry or minus 0.07
absolute, whichever comes first. Take half off at plus 0.12 absolute and
trail the rest 0.05 below the high. A 3.5 percent loss inside one UTC
day closes the weakest position and bans new entries until the next UTC
split. A 7 percent drawdown from the race equity peak flattens
everything, pauses 12 hours, then halves tranche size for the rest of
the race. Flattening for the deadline starts 6 hours before
2027-01-02T23:47:00Z and must finish 1 hour before it.

Every race order is asset_class prediction and carries client_order_id
mf1.<commit8>.<n> with commit8 read from RACE_COMMIT8, so tagged share
stays at 100 percent of race orders. The planned tranche, pyramid,
partial take profit and exit flow targets 14 to 24 fills over the week,
above the 10 fill floor, without wash trading. Orders go through
the predictions helper wrapper, which holds no key itself. Set
BOT_MODE=dry to run the full loop with no live orders.
"""
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

DEADLINE = datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc)
FLATTEN_START = DEADLINE - timedelta(hours=6)
FLATTEN_DONE = DEADLINE - timedelta(hours=1)
RESOLUTION_FLOOR = DEADLINE + timedelta(days=8)
HELPER = os.path.expanduser(
    "~/workspace/custom-connectors/custom.predicted-predictions/bin/predictions_helper.py"
)
POLL_SEC = int(os.environ.get("POLL_INTERVAL_SEC", "60"))
DRY = os.environ.get("BOT_MODE", "live") != "live"
COMMIT8 = os.environ.get("RACE_COMMIT8", "00000000")

MAX_CONTRACTS = 2
TRANCHE_ONE = 0.18
TRANCHE_TWO = 0.12
CAP_ONE = 0.30
CAP_TOTAL = 0.45
PYRAMID_MOVE = 0.04
STOP_REL = 0.15
STOP_ABS = 0.07
TAKE_HALF_MOVE = 0.12
TRAIL = 0.05
DAILY_LOSS_GATE = 0.035
DRAWDOWN_GATE = 0.07
PRICE_MIN = 0.30
PRICE_MAX = 0.78
SPREAD_ENTRY_MAX = 0.03
SPREAD_HARD_MAX = 0.05
FEED_STALE_SEC = 180


def log(message):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(stamp + " " + message, flush=True)


def fetch_json(url, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data)
    req.add_header("User-Agent", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36")
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode())


def helper(*args):
    proc = subprocess.run(
        [sys.executable, HELPER, *args], capture_output=True, text=True, timeout=60
    )
    if proc.returncode != 0:
        raise RuntimeError("helper failed: " + (proc.stdout + proc.stderr)[:400])
    return json.loads(proc.stdout)


def contract_symbol(slug, side, token):
    name = slug.upper().replace("-", "_")
    symbol = name + "_" + side + ".POLYMARKET"
    if len(symbol) > 64:
        digest = hashlib.sha256((name + ":" + token).encode()).hexdigest()[:8].upper()
        keep = 64 - len(side) - len(".POLYMARKET") - 10
        symbol = name[:keep] + "_" + digest + "_" + side + ".POLYMARKET"
    return symbol


class Desk:
    def __init__(self):
        self.order_seq = 0
        self.history = {}
        self.tokens = {}
        self.meta = {}
        self.positions = {}
        self.peak_equity = None
        self.day_start_equity = None
        self.day_key = None
        self.no_new_until = None
        self.pause_until = None
        self.size_scale = 1.0
        self.fills_seen = 0
        self.race_start = datetime.now(timezone.utc)

    def next_tag(self):
        self.order_seq += 1
        return "mf1." + COMMIT8 + "." + str(self.order_seq)

    def order(self, symbol, side, notional=None, qty=None):
        tag = self.next_tag()
        if DRY:
            log("DRY order " + side + " " + symbol + " notional=" + str(notional)
                + " qty=" + str(qty) + " tag=" + tag)
            return {"dry": True}
        args = ["order", "--symbol", symbol, "--side", side,
                "--client-order-id", tag, "--asset-class", "prediction",
                "--type", "market", "--time-in-force", "day"]
        if qty is not None:
            args += ["--qty", str(qty)]
        else:
            args += ["--notional", str(round(notional, 2))]
        result = helper(*args)
        log("order " + side + " " + symbol + " tag=" + tag + " -> "
            + json.dumps(result)[:300])
        return result

    def refresh_candidates(self):
        """Open predicted.gg contracts joined with Polymarket gamma data."""
        listed = helper("instruments") if not DRY else {"items": []}
        tradable = {row["symbol"] for row in listed.get("items", [])
                    if row.get("tradable", True) and not row.get("close_only")}
        markets = fetch_json(
            "https://gamma-api.polymarket.com/markets?active=true&closed=false"
            "&limit=60&order=volume24hr&ascending=false"
        )
        found = {}
        for market in markets:
            slug = market.get("slug")
            tokens = market.get("clobTokenIds") or []
            if isinstance(tokens, str):
                try:
                    tokens = json.loads(tokens)
                except ValueError:
                    continue
            if not slug or len(tokens) != 2:
                continue
            ends_raw = market.get("endDate") or ""
            try:
                ends = datetime.fromisoformat(ends_raw.replace("Z", "+00:00"))
            except ValueError:
                continue
            if ends < RESOLUTION_FLOOR:
                continue
            for side, token in zip(("YES", "NO"), tokens):
                symbol = contract_symbol(slug, side, token)
                if DRY or symbol in tradable:
                    found[symbol] = {
                        "token": token,
                        "volume24hr": float(market.get("volume24hr") or 0.0),
                        "ends": ends,
                        "name": market.get("question") or slug,
                    }
        self.meta.update(found)
        self.tokens.update({s: m["token"] for s, m in found.items()})
        return found

    def poll_books(self, symbols):
        tokens = [self.tokens[s] for s in symbols if s in self.tokens]
        if not tokens:
            return {}
        books = {}
        for doc in fetch_json("https://clob.polymarket.com/books",
                              [{"token_id": t} for t in tokens]):
            bids = doc.get("bids") or []
            asks = doc.get("asks") or []
            if not bids or not asks:
                continue
            bid = max(float(b["price"]) for b in bids)
            ask = min(float(a["price"]) for a in asks)
            books[doc.get("asset_id")] = (bid, ask)
        prices = {}
        now = time.time()
        for symbol in symbols:
            book = books.get(self.tokens.get(symbol))
            if not book:
                continue
            bid, ask = book
            mid = (bid + ask) / 2.0
            prices[symbol] = {"mid": mid, "spread": ask - bid, "at": now}
            self.history.setdefault(symbol, []).append((now, mid))
            self.history[symbol] = self.history[symbol][-720:]
        return prices

    def momentum(self, symbol):
        rows = self.history.get(symbol, [])
        if len(rows) < 12:
            return None
        now, last = rows[-1]
        slow = sum(p for _, p in rows[-60:]) / len(rows[-60:])
        hour_ago = [p for t, p in rows if now - t >= 3300]
        drift = last - hour_ago[-1] if hour_ago else 0.0
        return drift + (last - slow)

    def account(self):
        if DRY:
            return {"equity": "100000", "cash": "100000"}
        return helper("account")

    def sync_positions(self):
        if DRY:
            return
        rows = helper("positions").get("items", [])
        live = {}
        for row in rows:
            if row.get("asset_class") != "prediction":
                continue
            qty = float(row.get("qty") or 0)
            if qty <= 0:
                continue
            symbol = row["symbol"]
            old = self.positions.get(symbol, {})
            live[symbol] = {
                "qty": qty,
                "entry": old.get("entry") or float(row.get("avg_cost") or 0),
                "high": old.get("high") or float(row.get("mark_price") or 0),
                "tranches": old.get("tranches", 1),
                "took_half": old.get("took_half", False),
            }
        self.positions = live

    def exposure(self, prices):
        total = 0.0
        for symbol, pos in self.positions.items():
            price = prices.get(symbol, {}).get("mid", pos["entry"])
            total += pos["qty"] * price
        return total

    def flatten(self, reason):
        for symbol, pos in list(self.positions.items()):
            log("flatten " + symbol + " reason=" + reason)
            self.order(symbol, "sell", qty=pos["qty"])
        if DRY:
            self.positions = {}

    def manage_exits(self, prices, equity):
        for symbol, pos in list(self.positions.items()):
            quote = prices.get(symbol)
            if not quote:
                continue
            mid = quote["mid"]
            pos["high"] = max(pos["high"], mid)
            entry = pos["entry"]
            stop = mid <= entry * (1 - STOP_REL) or mid <= entry - STOP_ABS
            if stop:
                log("stop " + symbol + " entry=" + str(entry) + " mid=" + str(mid))
                self.order(symbol, "sell", qty=pos["qty"])
                if DRY:
                    del self.positions[symbol]
                continue
            if not pos["took_half"] and mid >= entry + TAKE_HALF_MOVE:
                half = max(5.0, pos["qty"] / 2.0)
                log("take half " + symbol + " mid=" + str(mid))
                self.order(symbol, "sell", qty=half)
                pos["took_half"] = True
                if DRY:
                    pos["qty"] -= half
                continue
            if pos["took_half"] and mid <= pos["high"] - TRAIL:
                log("trail exit " + symbol + " high=" + str(pos["high"]))
                self.order(symbol, "sell", qty=pos["qty"])
                if DRY:
                    del self.positions[symbol]

    def maybe_pyramid(self, prices, equity):
        for symbol, pos in list(self.positions.items()):
            if pos["tranches"] >= 2:
                continue
            quote = prices.get(symbol)
            if not quote or quote["spread"] > SPREAD_ENTRY_MAX:
                continue
            if quote["mid"] < pos["entry"] + PYRAMID_MOVE:
                continue
            room = CAP_ONE * equity - pos["qty"] * quote["mid"]
            total_room = CAP_TOTAL * equity - self.exposure(prices)
            notional = min(TRANCHE_TWO * equity * self.size_scale, room, total_room)
            if notional < 200:
                continue
            log("pyramid " + symbol + " notional=" + str(round(notional, 2)))
            self.order(symbol, "buy", notional=notional)
            pos["tranches"] = 2
            if DRY:
                pos["qty"] += notional / quote["mid"]

    def maybe_enter(self, prices, equity, now):
        if len(self.positions) >= MAX_CONTRACTS:
            return
        if self.no_new_until and now < self.no_new_until:
            return
        if self.pause_until and now < self.pause_until:
            return
        if now >= FLATTEN_START:
            return
        day_five = self.race_start + timedelta(days=5)
        threshold = 0.02 if now >= day_five and self.fills_seen < 8 else 0.035
        scored = []
        for symbol, quote in prices.items():
            if symbol in self.positions:
                continue
            if not PRICE_MIN <= quote["mid"] <= PRICE_MAX:
                continue
            if quote["spread"] > SPREAD_ENTRY_MAX:
                continue
            if time.time() - quote["at"] > FEED_STALE_SEC:
                continue
            score = self.momentum(symbol)
            if score is None or score < threshold:
                continue
            volume = self.meta.get(symbol, {}).get("volume24hr", 0.0)
            scored.append((score + min(volume, 200000) / 2000000.0, symbol))
        scored.sort(reverse=True)
        for _, symbol in scored:
            if len(self.positions) >= MAX_CONTRACTS:
                break
            quote = prices[symbol]
            total_room = CAP_TOTAL * equity - self.exposure(prices)
            notional = min(TRANCHE_ONE * equity * self.size_scale, total_room)
            if notional < 500:
                continue
            log("enter " + symbol + " mid=" + str(quote["mid"])
                + " notional=" + str(round(notional, 2)))
            self.order(symbol, "buy", notional=notional)
            self.positions[symbol] = {
                "qty": notional / quote["mid"],
                "entry": quote["mid"],
                "high": quote["mid"],
                "tranches": 1,
                "took_half": False,
            }

    def risk_gates(self, equity, now):
        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        day = now.strftime("%Y-%m-%d")
        if self.day_key != day:
            self.day_key = day
            self.day_start_equity = equity
        if self.peak_equity and equity <= self.peak_equity * (1 - DRAWDOWN_GATE):
            log("drawdown gate hit equity=" + str(equity))
            self.flatten("drawdown gate")
            self.pause_until = now + timedelta(hours=12)
            self.size_scale = 0.5
            self.peak_equity = equity
            return False
        if (self.day_start_equity
                and equity <= self.day_start_equity * (1 - DAILY_LOSS_GATE)):
            log("daily loss gate hit equity=" + str(equity))
            if self.positions:
                weakest = min(
                    self.positions,
                    key=lambda s: self.history.get(s, [(0, 0)])[-1][1]
                    - self.positions[s]["entry"],
                )
                self.order(weakest, "sell", qty=self.positions[weakest]["qty"])
                if DRY:
                    del self.positions[weakest]
            tomorrow = (now + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0)
            self.no_new_until = tomorrow
            self.day_start_equity = equity
        return True

    def run(self):
        log("Barito Prediction Desk starting dry=" + str(DRY)
            + " commit8=" + COMMIT8)
        cycle = 0
        while True:
            now = datetime.now(timezone.utc)
            if now >= FLATTEN_DONE:
                self.sync_positions()
                if self.positions:
                    self.flatten("deadline")
                log("flatten window closed, bot stopping")
                return 0
            try:
                if cycle % 30 == 0:
                    self.refresh_candidates()
                symbols = list(self.meta.keys())
                for symbol in self.positions:
                    if symbol not in symbols:
                        symbols.append(symbol)
                prices = self.poll_books(symbols[:160])
                self.sync_positions()
                equity = float(self.account().get("equity") or 100000)
                if not DRY and cycle % 10 == 0:
                    self.fills_seen = len(helper("fills").get("items", []))
                if now >= FLATTEN_START and self.positions:
                    self.flatten("deadline flatten")
                elif self.risk_gates(equity, now):
                    self.manage_exits(prices, equity)
                    self.maybe_pyramid(prices, equity)
                    self.maybe_enter(prices, equity, now)
                if cycle % 10 == 0:
                    log("equity=" + str(equity) + " positions="
                        + str(list(self.positions)) + " fills="
                        + str(self.fills_seen))
            except Exception as err:  # keep the desk alive, never burst retry
                log("cycle error: " + str(err)[:300])
                time.sleep(30)
            cycle += 1
            if DRY and os.environ.get("BOT_DRY_CYCLES"):
                if cycle >= int(os.environ["BOT_DRY_CYCLES"]):
                    log("dry run cycles done")
                    return 0
            time.sleep(POLL_SEC)


if __name__ == "__main__":
    sys.exit(Desk().run())
