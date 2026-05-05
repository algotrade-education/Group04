"""
Bidirectional fee-aware auto position manager for the Momentum Microstructure VN30F paper-trading project.

Purpose
-------
This replaces the old flat-fix/proof-order runner with a real trade cycle:

    FLAT -> open LONG or SHORT -> hold/close/reverse -> FLAT or opposite position

Default quantity is 6 contracts. It will not keep buying again while already long, and it can reverse from profitable long to short or profitable short to long.

Fee-aware profit guard
----------------------
The runner will not take a normal profitable exit or reversal just because PnL is barely positive.
It calculates the minimum number of ticks needed to beat the round-trip derivative fee, then adds a safety buffer. Stop-loss and end-of-day flatten can still close positions even when not profitable.

It also tries to sync the real broker position on every loop. If your paperbroker
package does not expose a positions API, pass --start-position and --entry-price
for the current running state.

Examples
--------
Start normally with 6 contracts per new trade:
    python live_strategy_runner_bidirectional_fee_guard.py

Manage an existing +5 long if the broker position API is unavailable:
    python live_strategy_runner_bidirectional_fee_guard.py --start-position 5 --entry-price 2018.3

Manage an existing -5 short if the broker position API is unavailable:
    python live_strategy_runner_bidirectional_fee_guard.py --start-position -5 --entry-price 2018.3

Important
---------
This is for paper trading / project demonstration. It is mechanical code, not a
profit guarantee. Always check the website Orders and Positions tabs.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import math
import os
import time as time_module
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import yaml
from dotenv import load_dotenv

from paperbroker.client import PaperBrokerClient
from paperbroker.market_data import RedisMarketDataClient
from src.data.process_intraday import FeatureConfig, build_intraday_features
from src.strategy.microstructure_momentum import StrategyParams
from src.strategy.regime_adaptive import RegimeAdaptiveParams, latest_entry_decision

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


@dataclass
class PositionView:
    qty: int = 0                  # signed: +long, -short, 0 flat
    avg_price: float | None = None
    source: str = "fallback"


@dataclass
class LocalTradeState:
    qty: int = 0                  # signed
    entry_price: float | None = None
    bars_in_trade: int = 0
    best_price: float | None = None   # highest for long, lowest for short
    last_order_id: str = ""
    pending_order_side: str = ""
    pending_order_qty: int = 0
    pending_order_time: float = 0.0
    desired_reverse_side: str = ""
    desired_reverse_reason: str = ""


# ---------- small utilities ----------


def now_vn() -> datetime:
    return datetime.now(VN_TZ)


def floor_minute(dt: datetime) -> datetime:
    return dt.replace(second=0, microsecond=0)


def tick_round(price: float, tick_size: float) -> float:
    return round(round(price / tick_size) * tick_size, 1)


def as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        v = float(value)
        if math.isnan(v):
            return default
        return v
    except Exception:
        return default


def as_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(float(value))
    except Exception:
        return default


def symbol_matches(value: Any, symbol: str) -> bool:
    if value is None:
        return False
    a = str(value).strip().upper()
    b = symbol.strip().upper()
    return a == b or a == b.split(":")[-1] or a.split(":")[-1] == b.split(":")[-1]


def in_vn30_session(dt_vn: datetime) -> bool:
    if dt_vn.weekday() >= 5:
        return False
    t = dt_vn.time()
    morning = time(8, 45) <= t <= time(11, 30)
    afternoon = time(13, 0) <= t <= time(14, 45)
    return morning or afternoon


def vn30_session_label(dt_vn: datetime) -> str:
    if dt_vn.weekday() >= 5:
        return "weekend"
    t = dt_vn.time()
    if t < time(8, 45):
        return "pre_open"
    if time(8, 45) <= t <= time(11, 30):
        return "morning_open"
    if time(11, 30) < t < time(13, 0):
        return "lunch_break"
    if time(13, 0) <= t <= time(14, 45):
        return "afternoon_open"
    return "closed_after_1445"


def is_after_time(dt_vn: datetime, hhmmss: str) -> bool:
    hh, mm, ss = [int(x) for x in hhmmss.split(":")]
    return dt_vn.time() >= time(hh, mm, ss)


def load_project_config() -> dict[str, Any]:
    with open("config/config.yaml", "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def make_feature_cfg(cfg: dict[str, Any]) -> FeatureConfig:
    fc = cfg["features"]
    return FeatureConfig(
        bar_minutes=int(fc["bar_minutes"]),
        fast_ema=int(fc["fast_ema"]),
        slow_ema=int(fc["slow_ema"]),
        trend_ema=int(fc["trend_ema"]),
        atr_window=int(fc["atr_window"]),
        imbalance_levels=int(fc["imbalance_levels"]),
        breakout_lookback=int(fc["breakout_lookback"]),
    )


def make_strategy_params(cfg: dict[str, Any]) -> StrategyParams:
    fc = cfg["features"]
    rc = cfg["risk"]
    mc = cfg["market"]
    return StrategyParams(
        imbalance_threshold=float(fc["imbalance_threshold"]),
        min_spread_ticks=int(fc["min_spread_ticks"]),
        max_spread_ticks=int(fc["max_spread_ticks"]),
        breakout_lookback=int(fc["breakout_lookback"]),
        cooldown_bars=int(fc["cooldown_bars"]),
        stop_atr=float(rc["stop_atr"]),
        take_profit_atr=float(rc["take_profit_atr"]),
        trailing_atr=float(rc["trailing_atr"]),
        max_holding_bars=int(rc["max_holding_bars"]),
        tick_size=float(mc["tick_size"]),
    )


def make_regime_params(cfg: dict[str, Any]) -> RegimeAdaptiveParams:
    rcfg = cfg.get("regime_adaptive", {})
    return RegimeAdaptiveParams(
        tick_size=float(cfg["market"]["tick_size"]),
        min_spread_ticks=int(cfg["features"]["min_spread_ticks"]),
        max_spread_ticks=int(rcfg.get("max_spread_ticks", cfg["features"]["max_spread_ticks"])),
        breakout_lookback=int(cfg["features"]["breakout_lookback"]),
        imbalance_threshold=float(rcfg.get("imbalance_threshold", cfg["features"]["imbalance_threshold"])),
        imbalance_persistence_bars=int(rcfg.get("imbalance_persistence_bars", 3)),
        volume_z_threshold=float(rcfg.get("volume_z_threshold", 0.25)),
        min_trend_strength=float(rcfg.get("min_trend_strength", 0.35)),
        max_dead_atr_ticks=float(rcfg.get("max_dead_atr_ticks", 2.0)),
        high_vol_atr_ticks=float(rcfg.get("high_vol_atr_ticks", 18.0)),
        range_zscore_entry=float(rcfg.get("range_zscore_entry", 1.35)),
        range_zscore_exit=float(rcfg.get("range_zscore_exit", 0.25)),
        stop_atr=float(rcfg.get("stop_atr", cfg["risk"]["stop_atr"])),
        take_profit_atr=float(rcfg.get("take_profit_atr", cfg["risk"]["take_profit_atr"])),
        trailing_atr=float(rcfg.get("trailing_atr", cfg["risk"]["trailing_atr"])),
        max_holding_bars=int(rcfg.get("max_holding_bars", cfg["risk"]["max_holding_bars"])),
        cooldown_bars=int(rcfg.get("cooldown_bars", cfg["features"]["cooldown_bars"])),
        allow_mean_reversion=bool(rcfg.get("allow_mean_reversion", True)),
    )


def append_log(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "ts", "event", "symbol", "side", "qty", "price", "cl_ord_id",
        "real_pos", "local_pos", "entry_price", "last_price", "note",
    ]
    write_header = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if write_header:
            writer.writeheader()
        writer.writerow({k: row.get(k, "") for k in fields})


# ---------- broker position sync ----------


def _extract_position_from_obj(obj: Any, symbol: str) -> PositionView | None:
    """Best-effort parser for different possible broker REST payload shapes."""
    if obj is None:
        return None

    if isinstance(obj, str):
        try:
            return _extract_position_from_obj(json.loads(obj), symbol)
        except Exception:
            return None

    if isinstance(obj, list):
        for item in obj:
            found = _extract_position_from_obj(item, symbol)
            if found is not None:
                return found
        return None

    if not isinstance(obj, dict):
        return None

    # If this dict looks like a position row, parse it directly.
    symbol_keys = [
        "symbol", "fullSymbol", "full_symbol", "instrument", "instrumentId",
        "instrument_id", "ticker", "secCode", "security", "code",
    ]
    qty_keys = [
        "qty", "quantity", "position", "netQty", "net_qty", "netPosition",
        "net_position", "volume", "openQty", "open_qty", "currentQty",
        "current_qty", "longQty", "shortQty",
    ]
    avg_keys = [
        "avgPrice", "avg_price", "averagePrice", "average_price", "avgCost",
        "costPrice", "entryPrice", "entry_price",
    ]

    row_symbol = None
    for k in symbol_keys:
        if k in obj:
            row_symbol = obj.get(k)
            break

    if row_symbol is not None and symbol_matches(row_symbol, symbol):
        qty: int | None = None
        for k in qty_keys:
            if k in obj:
                # Some APIs report both longQty and shortQty separately.
                if k == "shortQty":
                    qty = -abs(as_int(obj.get(k)))
                else:
                    qty = as_int(obj.get(k))
                break

        # Separate long/short keys if available.
        if "longQty" in obj or "shortQty" in obj:
            long_qty = as_int(obj.get("longQty"))
            short_qty = as_int(obj.get("shortQty"))
            qty = long_qty - short_qty

        if qty is not None:
            avg = None
            for k in avg_keys:
                if k in obj:
                    avg = as_float(obj.get(k), default=0.0)
                    if avg == 0.0:
                        avg = None
                    break
            return PositionView(qty=qty, avg_price=avg, source="broker")

    # Otherwise recursively search common containers and any nested dict/list.
    for value in obj.values():
        if isinstance(value, (dict, list)):
            found = _extract_position_from_obj(value, symbol)
            if found is not None:
                return found

    return None


def try_get_broker_position(broker: PaperBrokerClient, symbol: str) -> PositionView | None:
    """Try many common method names without assuming this package version."""
    candidate_methods = [
        "get_positions",
        "get_open_positions",
        "get_portfolio",
        "get_portfolio_positions",
        "get_account_portfolio",
        "get_account",
        "get_account_info",
        "get_account_summary",
        "get_holdings",
        "positions",
        "portfolio",
    ]
    for name in candidate_methods:
        fn = getattr(broker, name, None)
        if not callable(fn):
            continue
        try:
            payload = fn()
            found = _extract_position_from_obj(payload, symbol)
            if found is not None:
                found.source = name
                return found
        except TypeError:
            # Some methods may require args; ignore.
            continue
        except Exception:
            continue
    return None


# ---------- strategy decision layer ----------


def price_for_side(side: str, quote: Any, tick_size: float, aggressive_ticks: int) -> float:
    last = as_float(getattr(quote, "latest_matched_price", None))
    bid = getattr(quote, "bid_price_1", None)
    ask = getattr(quote, "ask_price_1", None)
    if side == "BUY":
        base = as_float(ask, last)
        return tick_round(base + aggressive_ticks * tick_size, tick_size)
    base = as_float(bid, last)
    return tick_round(base - aggressive_ticks * tick_size, tick_size)


def decide_entry(latest: pd.Series, params: StrategyParams, entry_mode: str) -> tuple[str | None, str]:
    """Return side BUY/SELL for a new position, or None to stay flat."""
    px = as_float(latest.get("last_price"))
    trend_ema = as_float(latest.get("trend_ema"), px)
    gap = as_float(latest.get("momentum_gap"))
    slope = as_float(latest.get("momentum_slope"))
    imbalance = as_float(latest.get("order_imbalance"))
    spread_ticks = as_float(latest.get("spread")) / params.tick_size
    long_breakout = bool(latest.get("long_breakout", False))
    short_breakout = bool(latest.get("short_breakout", False))
    spread_ok = params.min_spread_ticks <= spread_ticks <= params.max_spread_ticks

    # Strict = original hypothesis style. Lenient = still momentum + book + spread,
    # but does not require breakout, so it can trade more often during demos.
    if entry_mode == "strict":
        long_ok = long_breakout and gap > 0 and slope > 0 and px > trend_ema and imbalance >= params.imbalance_threshold and spread_ok
        short_ok = short_breakout and gap < 0 and slope < 0 and px < trend_ema and imbalance <= -params.imbalance_threshold and spread_ok
    else:
        threshold = max(params.imbalance_threshold * 0.5, 0.005)
        long_ok = gap > 0 and slope >= 0 and px >= trend_ema and imbalance >= threshold and spread_ok
        short_ok = gap < 0 and slope <= 0 and px <= trend_ema and imbalance <= -threshold and spread_ok

    if long_ok:
        return "BUY", f"entry_long_{entry_mode}: gap={gap:.4f}, slope={slope:.4f}, imb={imbalance:.4f}, spread_ticks={spread_ticks:.1f}"
    if short_ok:
        return "SELL", f"entry_short_{entry_mode}: gap={gap:.4f}, slope={slope:.4f}, imb={imbalance:.4f}, spread_ticks={spread_ticks:.1f}"
    return None, f"stay_flat: gap={gap:.4f}, slope={slope:.4f}, imb={imbalance:.4f}, spread_ticks={spread_ticks:.1f}"


def decide_exit(
    latest: pd.Series,
    state: LocalTradeState,
    params: StrategyParams,
    tick_size: float,
    take_profit_ticks: int,
    min_profit_ticks: int,
    stop_loss_ticks: int,
    trailing_ticks: int,
    max_hold_bars: int,
    eod_flatten: bool,
) -> tuple[bool, str]:
    """Decide whether to close an existing long/short position."""
    if state.qty == 0 or state.entry_price is None:
        return False, "no_position_or_unknown_entry"

    px = as_float(latest.get("last_price"))
    atr = as_float(latest.get("atr"), 0.0)
    gap = as_float(latest.get("momentum_gap"))
    slope = as_float(latest.get("momentum_slope"))

    # Use ATR if valid, but always keep a tick-based fallback.
    atr_tp = params.take_profit_atr * atr if atr > 0 else 0.0
    atr_sl = params.stop_atr * atr if atr > 0 else 0.0
    atr_trail = params.trailing_atr * atr if atr > 0 else 0.0

    tp_dist = max(take_profit_ticks * tick_size, atr_tp)
    sl_dist = max(stop_loss_ticks * tick_size, atr_sl)
    trail_dist = max(trailing_ticks * tick_size, atr_trail)
    min_profit_dist = min_profit_ticks * tick_size

    if state.qty > 0:
        state.best_price = max(state.best_price if state.best_price is not None else px, px)
        unrealized = px - state.entry_price
        take_profit = unrealized >= tp_dist
        stop_loss = unrealized <= -sl_dist
        trailing_stop = state.best_price is not None and px <= state.best_price - trail_dist and unrealized > 0
        profit_momentum_weak = unrealized >= min_profit_dist and (gap <= 0 or slope < 0)
        trend_reversal = gap < 0 and slope < 0
    else:
        state.best_price = min(state.best_price if state.best_price is not None else px, px)
        unrealized = state.entry_price - px
        take_profit = unrealized >= tp_dist
        stop_loss = unrealized <= -sl_dist
        trailing_stop = state.best_price is not None and px >= state.best_price + trail_dist and unrealized > 0
        profit_momentum_weak = unrealized >= min_profit_dist and (gap >= 0 or slope > 0)
        trend_reversal = gap > 0 and slope > 0

    timeout = state.bars_in_trade >= max_hold_bars

    if eod_flatten:
        return True, "eod_flatten"
    if take_profit:
        return True, f"take_profit: unrealized_points={unrealized:.2f}"
    if trailing_stop:
        return True, f"trailing_profit_stop: unrealized_points={unrealized:.2f}, best={state.best_price:.2f}"
    if profit_momentum_weak:
        return True, f"profit_protect_momentum_weak_fee_guard_ok: unrealized_points={unrealized:.2f}, min_profit_points={min_profit_dist:.2f}, gap={gap:.4f}, slope={slope:.4f}"
    if stop_loss:
        return True, f"stop_loss: unrealized_points={unrealized:.2f}"
    if trend_reversal:
        return True, f"trend_reversal: gap={gap:.4f}, slope={slope:.4f}"
    if timeout:
        return True, f"timeout: bars_in_trade={state.bars_in_trade}"

    return False, f"hold: unrealized_points={unrealized:.2f}, bars={state.bars_in_trade}, gap={gap:.4f}, slope={slope:.4f}"


def unrealized_points(latest: pd.Series, state: LocalTradeState) -> float:
    """Positive means the current open position is profitable in index points."""
    if state.qty == 0 or state.entry_price is None:
        return 0.0
    px = as_float(latest.get("last_price"))
    if state.qty > 0:
        return px - state.entry_price
    return state.entry_price - px


def decide_reversal(
    features: pd.DataFrame,
    latest: pd.Series,
    state: LocalTradeState,
    params: StrategyParams,
    regime_params: RegimeAdaptiveParams,
    entry_mode: str,
    tick_size: float,
    reverse_min_profit_ticks: int,
) -> tuple[bool, str | None, str]:
    """Decide whether to close the current position and prepare to open the opposite side.

    This uses a safer two-step reversal by default:
    1) close current position first,
    2) after broker/position sync confirms flat, open the opposite position.
    """
    if state.qty == 0 or state.entry_price is None:
        return False, None, "no_position_for_reversal"

    if entry_mode == "regime_adaptive":
        candidate_side, entry_reason = latest_entry_decision(features, regime_params)
    else:
        candidate_side, entry_reason = decide_entry(latest, params, entry_mode)
    if candidate_side is None:
        return False, None, f"no_opposite_signal: {entry_reason}"

    # Long -> short requires SELL. Short -> long requires BUY.
    if state.qty > 0 and candidate_side != "SELL":
        return False, None, f"no_short_signal_while_long: {entry_reason}"
    if state.qty < 0 and candidate_side != "BUY":
        return False, None, f"no_long_signal_while_short: {entry_reason}"

    profit_pts = unrealized_points(latest, state)
    min_profit_pts = reverse_min_profit_ticks * tick_size
    if profit_pts < min_profit_pts:
        return False, None, (
            f"opposite_signal_but_profit_too_small_after_fee_guard: profit_points={profit_pts:.2f}, "
            f"need>={min_profit_pts:.2f}; {entry_reason}"
        )

    if state.qty > 0:
        return True, "SELL", f"reverse_long_to_short: profit_points={profit_pts:.2f}; {entry_reason}"
    return True, "BUY", f"reverse_short_to_long: profit_points={profit_pts:.2f}; {entry_reason}"



# ---------- broker/order layer ----------


def make_broker() -> PaperBrokerClient:
    return PaperBrokerClient(
        default_sub_account=os.getenv("PAPER_ACCOUNT_ID_D1", "main"),
        username=os.getenv("PAPER_USERNAME"),
        password=os.getenv("PAPER_PASSWORD"),
        rest_base_url=os.getenv("PAPER_REST_BASE_URL"),
        socket_connect_host=os.getenv("SOCKET_HOST"),
        socket_connect_port=int(os.getenv("SOCKET_PORT", "5001")),
        sender_comp_id=os.getenv("SENDER_COMP_ID"),
        target_comp_id=os.getenv("TARGET_COMP_ID", "SERVER"),
        console=False,
        order_store_path="orders.db",
    )


def place_limit_order(
    broker: PaperBrokerClient,
    symbol: str,
    side: str,
    qty: int,
    price: float,
    is_closing: bool,
) -> str:
    # For opening trades, respect broker capacity. For closing trades, do not block
    # with max-placeable because closing reduces exposure.
    if not is_closing:
        check = broker.get_max_placeable(symbol, price, side)
        max_qty = as_int(check.get("maxQty", 0)) if check.get("success") else 0
        if max_qty <= 0:
            raise RuntimeError(f"No capacity to open {side} {qty}. check={check}")
        if max_qty < qty:
            print(f"CAPACITY REDUCE: requested {qty}, broker max_placeable={max_qty}; sending {max_qty}.")
        qty = min(qty, max_qty)

    return broker.place_order(
        full_symbol=symbol,
        side=side,
        qty=qty,
        price=price,
        ord_type="LIMIT",
    )


# ---------- main loop ----------


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--symbol", default=None)
    parser.add_argument("--start-position", type=int, default=None, help="Fallback signed position if broker position sync is unavailable. Example +5 or -5.")
    parser.add_argument("--entry-price", type=float, default=None, help="Fallback entry/average price for the current position.")
    parser.add_argument("--qty", type=int, default=None, help="Contracts per new position. Default env STRATEGY_QTY or 6.")
    args = parser.parse_args()

    load_dotenv()
    cfg = load_project_config()
    feature_cfg = make_feature_cfg(cfg)
    params = make_strategy_params(cfg)
    regime_params = make_regime_params(cfg)

    symbol = args.symbol or os.getenv("VN30F1M", "HNXDS:VN30F2605")
    trade_qty = int(args.qty or os.getenv("STRATEGY_QTY") or os.getenv("STRATEGY_TRADE_QTY", "6"))
    poll_seconds = float(os.getenv("STRATEGY_POLL_SECONDS", "3"))
    max_bars = int(os.getenv("STRATEGY_MAX_BARS", "600"))
    tick_size = float(cfg["market"]["tick_size"])
    contract_multiplier = float(cfg["market"].get("contract_multiplier", 100000))

    entry_mode = os.getenv("STRATEGY_ENTRY_MODE", "regime_adaptive").lower().strip()
    if entry_mode not in {"regime_adaptive", "lenient", "strict"}:
        entry_mode = "regime_adaptive"

    check_session = os.getenv("STRATEGY_CHECK_SESSION", "1") == "1"
    aggressive_ticks_open = int(os.getenv("STRATEGY_OPEN_AGGRESSIVE_TICKS", "2"))
    aggressive_ticks_close = int(os.getenv("STRATEGY_CLOSE_AGGRESSIVE_TICKS", "3"))
    take_profit_ticks = int(os.getenv("STRATEGY_TAKE_PROFIT_TICKS", "8"))
    configured_min_profit_ticks = int(os.getenv("STRATEGY_MIN_PROFIT_TICKS", "3"))
    stop_loss_ticks = int(os.getenv("STRATEGY_STOP_LOSS_TICKS", "6"))
    trailing_ticks = int(os.getenv("STRATEGY_TRAILING_TICKS", "4"))

    # Fee guard: from your Arena26 derivative config, fee/qty = 20,000 VND.
    # VN30F tick value = tick_size * contract_multiplier = 0.1 * 100,000 = 10,000 VND/tick/contract.
    # Round-trip fee = open fee + close fee, so default fee-only break-even = 4 ticks.
    # Add a buffer so the bot avoids tiny churn trades where fees/slippage eat the profit.
    fee_per_qty = float(os.getenv("STRATEGY_DERIVATIVE_FEE_PER_QTY", "20000"))
    fee_sides = int(os.getenv("STRATEGY_FEE_SIDES", "2"))
    fee_buffer_ticks = int(os.getenv("STRATEGY_FEE_BUFFER_TICKS", "2"))
    tick_value_per_contract = tick_size * contract_multiplier
    fee_break_even_ticks = math.ceil((fee_per_qty * fee_sides) / tick_value_per_contract) if tick_value_per_contract > 0 else 0
    fee_guard_ticks = fee_break_even_ticks + fee_buffer_ticks

    # This is the minimum profitable threshold used by profit-protect exits and reversals.
    min_profit_ticks = max(configured_min_profit_ticks, fee_guard_ticks)
    take_profit_ticks = max(take_profit_ticks, min_profit_ticks)

    max_hold_bars = int(os.getenv("STRATEGY_MAX_HOLD_BARS", str(params.max_holding_bars)))
    allow_reversal = os.getenv("STRATEGY_ALLOW_REVERSAL", "1") == "1"
    reverse_min_profit_ticks = int(os.getenv("STRATEGY_REVERSE_MIN_PROFIT_TICKS", str(min_profit_ticks)))
    reverse_min_profit_ticks = max(reverse_min_profit_ticks, fee_guard_ticks)
    force_reverse_after_close = os.getenv("STRATEGY_FORCE_REVERSE_AFTER_CLOSE", "0") == "1"
    eod_flatten_time = os.getenv("STRATEGY_EOD_FLATTEN_TIME", "14:40:00")
    pending_timeout_sec = float(os.getenv("STRATEGY_PENDING_TIMEOUT_SECONDS", "20"))
    out_log = Path("data/live_trade_log.csv")

    # Fallback position state for packages that cannot expose the account position.
    fallback_start_pos = args.start_position
    if fallback_start_pos is None:
        fallback_start_pos = as_int(os.getenv("STRATEGY_START_POSITION"), 0)
    fallback_entry_price = args.entry_price
    if fallback_entry_price is None:
        env_entry = os.getenv("STRATEGY_START_ENTRY_PRICE")
        fallback_entry_price = as_float(env_entry, 0.0) or None

    # Warmup: use enough bars to make features meaningful but not too slow for live demo.
    warmup_bars = int(os.getenv("STRATEGY_WARMUP_BARS", "8"))

    redis_client = RedisMarketDataClient(
        host=os.getenv("MARKET_REDIS_HOST"),
        port=int(os.getenv("MARKET_REDIS_PORT", "6379")),
        password=os.getenv("MARKET_REDIS_PASSWORD"),
        merge_updates=True,
    )

    broker = make_broker()

    state = LocalTradeState(qty=fallback_start_pos, entry_price=fallback_entry_price)
    if state.qty != 0 and state.entry_price is not None:
        state.best_price = state.entry_price

    waiting_for_order_response = False

    def on_order_accepted(**kw: Any) -> None:
        nonlocal waiting_for_order_response
        waiting_for_order_response = False
        print("ORDER ACCEPTED:", kw)
        append_log(out_log, {
            "ts": now_vn().isoformat(timespec="seconds"),
            "event": "order_accepted",
            "symbol": symbol,
            "side": kw.get("side", ""),
            "qty": kw.get("qty", ""),
            "price": kw.get("price", ""),
            "cl_ord_id": kw.get("cl_ord_id", ""),
            "real_pos": "",
            "local_pos": state.qty,
            "entry_price": state.entry_price or "",
            "last_price": "",
            "note": str(kw),
        })

    def on_order_rejected(**kw: Any) -> None:
        nonlocal waiting_for_order_response
        waiting_for_order_response = False
        state.pending_order_side = ""
        state.pending_order_qty = 0
        state.pending_order_time = 0.0
        state.desired_reverse_side = ""
        state.desired_reverse_reason = ""
        print("ORDER REJECTED:", kw)
        append_log(out_log, {
            "ts": now_vn().isoformat(timespec="seconds"),
            "event": "order_rejected",
            "symbol": symbol,
            "side": kw.get("side", ""),
            "qty": kw.get("qty", ""),
            "price": kw.get("price", ""),
            "cl_ord_id": kw.get("cl_ord_id", ""),
            "real_pos": "",
            "local_pos": state.qty,
            "entry_price": state.entry_price or "",
            "last_price": "",
            "note": str(kw),
        })

    # Register common names in case the package emits fill/update events.
    def on_possible_fill(**kw: Any) -> None:
        print("ORDER/FILL UPDATE:", kw)

    broker.on("fix:order:accepted", on_order_accepted)
    broker.on("fix:order:rejected", on_order_rejected)
    for event_name in [
        "fix:order:filled", "fix:order:partially_filled", "fix:execution:trade",
        "fix:execution:fill", "fix:order:update", "fix:order:done",
    ]:
        try:
            broker.on(event_name, on_possible_fill)
        except Exception:
            pass

    print("Connecting broker...")
    broker.connect()
    if not broker.wait_until_logged_on(timeout=10):
        raise RuntimeError(f"FIX logon failed: {broker.last_logon_error()}")

    cash = broker.get_cash_balance()
    print("Connected. Remain cash:", cash.get("remainCash"))
    print(
        f"Running BIDIRECTIONAL AUTO MANAGER {symbol} | trade_qty={trade_qty} | entry_mode={entry_mode} | "
        f"take_profit_ticks={take_profit_ticks} | stop_loss_ticks={stop_loss_ticks} | trailing_ticks={trailing_ticks} | "
        f"allow_reversal={allow_reversal} | reverse_min_profit_ticks={reverse_min_profit_ticks}"
    )
    print(
        f"Fee guard: fee_per_qty={fee_per_qty:,.0f} VND | tick_value={tick_value_per_contract:,.0f} VND/tick/contract | "
        f"fee_break_even={fee_break_even_ticks} ticks | buffer={fee_buffer_ticks} ticks | "
        f"min_profit_used={min_profit_ticks} ticks"
    )
    print("Rule: flat -> open long OR short; position exists -> hold, close, or reverse only when profit beats fee guard, except stop-loss/eod.")

    bars: list[dict[str, Any]] = []
    last_bucket: datetime | None = None

    def sync_broker_position() -> PositionView:
        broker_pos_now = try_get_broker_position(broker, symbol)
        if broker_pos_now is not None:
            if broker_pos_now.qty != state.qty:
                print(f"SYNC: broker position {broker_pos_now.qty} from {broker_pos_now.source}; local was {state.qty}")
                state.qty = broker_pos_now.qty
                state.bars_in_trade = 0 if state.qty == 0 else state.bars_in_trade
                state.pending_order_side = ""
                state.pending_order_qty = 0
                state.pending_order_time = 0.0
            if broker_pos_now.avg_price is not None:
                state.entry_price = broker_pos_now.avg_price if state.qty != 0 else None
            return broker_pos_now
        return PositionView(qty=state.qty, avg_price=state.entry_price, source="local_fallback")

    try:
        while True:
            current_vn = now_vn()
            broker_pos = sync_broker_position()
            if check_session and not in_vn30_session(current_vn):
                label = vn30_session_label(current_vn)
                if state.qty != 0:
                    if label in {"closed_after_1445", "weekend"}:
                        print(
                            f"[{current_vn.strftime('%H:%M:%S')} VN] MARKET CLOSED ({label}) with position {state.qty}. "
                            "Cannot submit a normal close now; check broker Positions/Orders manually."
                        )
                    else:
                        print(
                            f"[{current_vn.strftime('%H:%M:%S')} VN] Market not open ({label}) but position is still {state.qty}. "
                            "Tracking it; the runner will try to flatten in the next tradable session/window."
                        )
                else:
                    print(f"[{current_vn.strftime('%H:%M:%S')} VN] Outside VN30 session ({label}); flat and waiting...")
                await asyncio.sleep(30)
                continue

            quote = await redis_client.query(symbol)
            if quote is None or quote.latest_matched_price is None:
                print(f"[{current_vn.strftime('%H:%M:%S')} VN] No quote yet; waiting...")
                await asyncio.sleep(poll_seconds)
                continue

            last_price = as_float(quote.latest_matched_price)
            bucket = floor_minute(current_vn)
            bar = {
                "datetime": bucket.isoformat(sep=" "),
                "last_price": last_price,
                "bid_price_1": quote.bid_price_1,
                "bid_quantity_1": quote.bid_quantity_1,
                "ask_price_1": quote.ask_price_1,
                "ask_quantity_1": quote.ask_quantity_1,
                "bid_price_2": quote.bid_price_2,
                "bid_quantity_2": quote.bid_quantity_2,
                "ask_price_2": quote.ask_price_2,
                "ask_quantity_2": quote.ask_quantity_2,
                "bid_price_3": quote.bid_price_3,
                "bid_quantity_3": quote.bid_quantity_3,
                "ask_price_3": quote.ask_price_3,
                "ask_quantity_3": quote.ask_quantity_3,
                "total_matched_quantity": quote.total_matched_quantity,
            }
            if last_bucket == bucket and bars:
                bars[-1] = bar
            else:
                bars.append(bar)
                last_bucket = bucket
                bars = bars[-max_bars:]
                if state.qty != 0:
                    state.bars_in_trade += 1

            # Sync again after receiving quote so order/position changes during the
            # poll interval are reflected before any entry/exit decision.
            broker_pos = sync_broker_position()

            if state.qty == 0:
                state.entry_price = None
                state.best_price = None
                state.bars_in_trade = 0
            elif state.entry_price is None:
                # Without an entry price, exit logic cannot evaluate PnL. Use current price
                # as a conservative baseline, unless user provides STRATEGY_START_ENTRY_PRICE.
                state.entry_price = last_price
                state.best_price = last_price
                print("WARN: entry price unknown; using current last price as baseline. Set --entry-price for existing positions.")

            print(
                f"[{current_vn.strftime('%H:%M:%S')} VN] px={last_price} bid={quote.bid_price_1} ask={quote.ask_price_1} "
                f"bars={len(bars)} pos={state.qty} entry={state.entry_price} pos_source={broker_pos.source}"
            )

            eod_flatten = is_after_time(current_vn, eod_flatten_time)
            if len(bars) < warmup_bars and not (state.qty != 0 and eod_flatten):
                await asyncio.sleep(poll_seconds)
                continue

            features = build_intraday_features(pd.DataFrame(bars), feature_cfg)
            latest = features.iloc[-1]
            gap = as_float(latest.get("momentum_gap"))
            slope = as_float(latest.get("momentum_slope"))
            imbalance = as_float(latest.get("order_imbalance"))
            spread = as_float(latest.get("spread"))
            print(
                "DEBUG:",
                f"gap={gap:.4f}",
                f"slope={slope:.4f}",
                f"imb={imbalance:.4f}",
                f"spread={spread:.2f}",
                f"bars_in_trade={state.bars_in_trade}",
            )

            if waiting_for_order_response:
                await asyncio.sleep(poll_seconds)
                continue

            # Prevent order spam if a previous limit order is still likely pending.
            if state.pending_order_side:
                elapsed = time_module.time() - state.pending_order_time
                if elapsed < pending_timeout_sec:
                    print(
                        f"WAIT: pending {state.pending_order_side} {state.pending_order_qty} order sent "
                        f"{elapsed:.1f}s ago; not sending another order."
                    )
                    await asyncio.sleep(poll_seconds)
                    continue
                print("WARN: previous order may still be NEW. Check/cancel on website if position did not change.")
                state.pending_order_side = ""
                state.pending_order_qty = 0
                state.pending_order_time = 0.0

            # 1) If already in a position, decide whether to hold, close, or reverse.
            if state.qty != 0:
                if allow_reversal and not eod_flatten:
                    should_reverse, reverse_side, reverse_reason = decide_reversal(
                        features=features,
                        latest=latest,
                        state=state,
                        params=params,
                        regime_params=regime_params,
                        entry_mode=entry_mode,
                        tick_size=tick_size,
                        reverse_min_profit_ticks=reverse_min_profit_ticks,
                    )
                    if should_reverse and reverse_side is not None:
                        # Safer two-step flip: close existing position first.
                        # After broker/position sync confirms flat, the flat block opens the opposite side.
                        side = reverse_side
                        qty = abs(state.qty)
                        price = price_for_side(side, quote, tick_size, aggressive_ticks_close)
                        event = "reverse_close_long_to_short" if state.qty > 0 else "reverse_close_short_to_long"
                        state.desired_reverse_side = reverse_side
                        state.desired_reverse_reason = reverse_reason

                        print(f"SIGNAL -> {event} | {side} {qty} {symbol} @ {price} | {reverse_reason}")
                        waiting_for_order_response = True
                        cl_ord_id = place_limit_order(broker, symbol, side, qty, price, is_closing=True)
                        state.last_order_id = cl_ord_id
                        state.pending_order_side = side
                        state.pending_order_qty = qty
                        state.pending_order_time = time_module.time()
                        append_log(out_log, {
                            "ts": current_vn.isoformat(timespec="seconds"),
                            "event": event,
                            "symbol": symbol,
                            "side": side,
                            "qty": qty,
                            "price": price,
                            "cl_ord_id": cl_ord_id,
                            "real_pos": broker_pos.qty,
                            "local_pos": state.qty,
                            "entry_price": state.entry_price or "",
                            "last_price": last_price,
                            "note": reverse_reason,
                        })
                        await asyncio.sleep(poll_seconds)
                        continue

                should_exit, reason = decide_exit(
                    latest=latest,
                    state=state,
                    params=params,
                    tick_size=tick_size,
                    take_profit_ticks=take_profit_ticks,
                    min_profit_ticks=min_profit_ticks,
                    stop_loss_ticks=stop_loss_ticks,
                    trailing_ticks=trailing_ticks,
                    max_hold_bars=max_hold_bars,
                    eod_flatten=eod_flatten,
                )

                if not should_exit:
                    print(f"HOLD position {state.qty}: {reason}")
                    await asyncio.sleep(poll_seconds)
                    continue

                side = "SELL" if state.qty > 0 else "BUY"
                qty = abs(state.qty)
                price = price_for_side(side, quote, tick_size, aggressive_ticks_close)
                event = "close_long" if side == "SELL" else "close_short"

                print(f"SIGNAL -> {event} | {side} {qty} {symbol} @ {price} | {reason}")
                waiting_for_order_response = True
                cl_ord_id = place_limit_order(broker, symbol, side, qty, price, is_closing=True)
                state.last_order_id = cl_ord_id
                state.pending_order_side = side
                state.pending_order_qty = qty
                state.pending_order_time = time_module.time()
                append_log(out_log, {
                    "ts": current_vn.isoformat(timespec="seconds"),
                    "event": event,
                    "symbol": symbol,
                    "side": side,
                    "qty": qty,
                    "price": price,
                    "cl_ord_id": cl_ord_id,
                    "real_pos": broker_pos.qty,
                    "local_pos": state.qty,
                    "entry_price": state.entry_price or "",
                    "last_price": last_price,
                    "note": reason,
                })
                await asyncio.sleep(poll_seconds)
                continue

            if eod_flatten:
                if state.desired_reverse_side:
                    print(f"EOD FLATTEN WINDOW: cancelling pending reverse-open intent {state.desired_reverse_side}.")
                    state.desired_reverse_side = ""
                    state.desired_reverse_reason = ""
                print(f"EOD FLATTEN WINDOW after {eod_flatten_time}: flat; no new entries.")
                await asyncio.sleep(poll_seconds)
                continue

            # 2) If flat after a reversal close, optionally open the opposite side.
            if state.desired_reverse_side:
                if entry_mode == "regime_adaptive":
                    side_now, reason_now = latest_entry_decision(features, regime_params)
                else:
                    side_now, reason_now = decide_entry(latest, params, entry_mode)
                if force_reverse_after_close or side_now == state.desired_reverse_side:
                    side = state.desired_reverse_side
                    reason = (
                        f"reverse_open_after_close: {state.desired_reverse_reason}; "
                        f"latest_check={reason_now}"
                    )
                    qty = trade_qty
                    price = price_for_side(side, quote, tick_size, aggressive_ticks_open)
                    event = "reverse_open_long" if side == "BUY" else "reverse_open_short"
                    print(f"SIGNAL -> {event} | {side} {qty} {symbol} @ {price} | {reason}")

                    try:
                        waiting_for_order_response = True
                        cl_ord_id = place_limit_order(broker, symbol, side, qty, price, is_closing=False)
                    except Exception as exc:
                        waiting_for_order_response = False
                        print(f"SKIP REVERSE OPEN: {exc}")
                        state.desired_reverse_side = ""
                        state.desired_reverse_reason = ""
                        append_log(out_log, {
                            "ts": current_vn.isoformat(timespec="seconds"),
                            "event": "reverse_open_skipped",
                            "symbol": symbol,
                            "side": side,
                            "qty": qty,
                            "price": price,
                            "cl_ord_id": "",
                            "real_pos": broker_pos.qty,
                            "local_pos": state.qty,
                            "entry_price": "",
                            "last_price": last_price,
                            "note": str(exc),
                        })
                        await asyncio.sleep(poll_seconds)
                        continue

                    state.last_order_id = cl_ord_id
                    state.pending_order_side = side
                    state.pending_order_qty = qty
                    state.pending_order_time = time_module.time()
                    state.desired_reverse_side = ""
                    state.desired_reverse_reason = ""
                    append_log(out_log, {
                        "ts": current_vn.isoformat(timespec="seconds"),
                        "event": event,
                        "symbol": symbol,
                        "side": side,
                        "qty": qty,
                        "price": price,
                        "cl_ord_id": cl_ord_id,
                        "real_pos": broker_pos.qty,
                        "local_pos": state.qty,
                        "entry_price": "",
                        "last_price": last_price,
                        "note": reason,
                    })
                    await asyncio.sleep(poll_seconds)
                    continue

                print(f"REVERSE CANCELLED: wanted {state.desired_reverse_side}, but latest signal is {side_now}; {reason_now}")
                state.desired_reverse_side = ""
                state.desired_reverse_reason = ""

            # 3) If flat, decide whether to open a new 6-contract long OR short position.
            if entry_mode == "regime_adaptive":
                side, reason = latest_entry_decision(features, regime_params)
            else:
                side, reason = decide_entry(latest, params, entry_mode)
            if side is None:
                print(reason)
                await asyncio.sleep(poll_seconds)
                continue

            qty = trade_qty
            price = price_for_side(side, quote, tick_size, aggressive_ticks_open)
            event = "open_long" if side == "BUY" else "open_short"
            print(f"SIGNAL -> {event} | {side} {qty} {symbol} @ {price} | {reason}")

            try:
                waiting_for_order_response = True
                cl_ord_id = place_limit_order(broker, symbol, side, qty, price, is_closing=False)
            except Exception as exc:
                waiting_for_order_response = False
                print(f"SKIP OPEN: {exc}")
                append_log(out_log, {
                    "ts": current_vn.isoformat(timespec="seconds"),
                    "event": "open_skipped",
                    "symbol": symbol,
                    "side": side,
                    "qty": qty,
                    "price": price,
                    "cl_ord_id": "",
                    "real_pos": broker_pos.qty,
                    "local_pos": state.qty,
                    "entry_price": "",
                    "last_price": last_price,
                    "note": str(exc),
                })
                await asyncio.sleep(poll_seconds)
                continue

            state.last_order_id = cl_ord_id
            state.pending_order_side = side
            state.pending_order_qty = qty
            state.pending_order_time = time_module.time()
            append_log(out_log, {
                "ts": current_vn.isoformat(timespec="seconds"),
                "event": event,
                "symbol": symbol,
                "side": side,
                "qty": qty,
                "price": price,
                "cl_ord_id": cl_ord_id,
                "real_pos": broker_pos.qty,
                "local_pos": state.qty,
                "entry_price": "",
                "last_price": last_price,
                "note": reason,
            })
            await asyncio.sleep(poll_seconds)

    except KeyboardInterrupt:
        print("Stopped by user.")
    finally:
        await redis_client.close()
        os._exit(0)


if __name__ == "__main__":
    asyncio.run(main())
