from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd


@dataclass(frozen=True)
class RegimeAdaptiveParams:
    tick_size: float = 0.1
    min_spread_ticks: int = 1
    max_spread_ticks: int = 4
    breakout_lookback: int = 12
    imbalance_threshold: float = 0.12
    imbalance_persistence_bars: int = 3
    volume_z_threshold: float = 0.25
    min_trend_strength: float = 0.35
    max_dead_atr_ticks: float = 2.0
    high_vol_atr_ticks: float = 18.0
    range_zscore_entry: float = 1.35
    range_zscore_exit: float = 0.25
    stop_atr: float = 1.15
    take_profit_atr: float = 2.1
    trailing_atr: float = 0.9
    max_holding_bars: int = 18
    cooldown_bars: int = 4
    allow_mean_reversion: bool = True


def _num(row: pd.Series, key: str, default: float = 0.0) -> float:
    value = row.get(key, default)
    try:
        if value is None or pd.isna(value):
            return default
        return float(value)
    except Exception:
        return default


def classify_regime(row: pd.Series, params: RegimeAdaptiveParams) -> str:
    spread_ticks = round(_num(row, "spread") / params.tick_size, 6) if params.tick_size > 0 else 0.0
    atr_ticks = round(_num(row, "atr") / params.tick_size, 6) if params.tick_size > 0 else 0.0
    trend_strength = _num(row, "trend_strength")
    range_atr_ratio = _num(row, "range_atr_ratio")

    if spread_ticks > params.max_spread_ticks or spread_ticks < params.min_spread_ticks:
        return "wide_spread"
    if atr_ticks <= 0 or atr_ticks < params.max_dead_atr_ticks:
        return "dead_flat"
    if atr_ticks > params.high_vol_atr_ticks:
        return "high_vol_unstable"
    if trend_strength >= params.min_trend_strength:
        return "trending"
    if range_atr_ratio >= 1.5:
        return "ranging"
    return "dead_flat"


def _recent(series: pd.Series, end: int, bars: int) -> pd.Series:
    start = max(0, end - bars + 1)
    return series.iloc[start : end + 1]


def _entry_signal(df: pd.DataFrame, i: int, params: RegimeAdaptiveParams) -> tuple[int, str, str]:
    row = df.iloc[i]
    regime = classify_regime(row, params)
    if regime in {"wide_spread", "dead_flat", "high_vol_unstable"}:
        return 0, "", f"no_entry_{regime}"

    gap = _num(row, "momentum_gap")
    slope = _num(row, "momentum_slope")
    px = _num(row, "last_price")
    trend_ema = _num(row, "trend_ema", px)
    imb = _num(row, "order_imbalance")
    imb_ema = _num(row, "imbalance_ema", imb)
    volume_z = _num(row, "volume_z")
    zscore = _num(row, "price_zscore")
    vwap_deviation = _num(row, "vwap_deviation")

    recent_imb = _recent(df["order_imbalance"], i, params.imbalance_persistence_bars)
    persistent_buying = len(recent_imb) >= params.imbalance_persistence_bars and float(recent_imb.min()) >= params.imbalance_threshold
    persistent_selling = len(recent_imb) >= params.imbalance_persistence_bars and float(recent_imb.max()) <= -params.imbalance_threshold
    volume_confirmed = volume_z >= params.volume_z_threshold

    if regime == "trending":
        long_ok = (
            bool(row.get("long_breakout", False))
            and gap > 0
            and slope > 0
            and px > trend_ema
            and imb_ema >= params.imbalance_threshold
            and persistent_buying
            and volume_confirmed
        )
        short_ok = (
            bool(row.get("short_breakout", False))
            and gap < 0
            and slope < 0
            and px < trend_ema
            and imb_ema <= -params.imbalance_threshold
            and persistent_selling
            and volume_confirmed
        )
        if long_ok:
            return 1, "momentum_sniffing_long", (
                f"regime=trending gap={gap:.4f} slope={slope:.4f} imb_ema={imb_ema:.4f} volume_z={volume_z:.2f}"
            )
        if short_ok:
            return -1, "momentum_sniffing_short", (
                f"regime=trending gap={gap:.4f} slope={slope:.4f} imb_ema={imb_ema:.4f} volume_z={volume_z:.2f}"
            )

    if regime == "ranging" and params.allow_mean_reversion:
        long_ok = zscore <= -params.range_zscore_entry and vwap_deviation < 0 and imb > 0
        short_ok = zscore >= params.range_zscore_entry and vwap_deviation > 0 and imb < 0
        if long_ok:
            return 1, "mean_reversion_long", (
                f"regime=ranging zscore={zscore:.2f} vwap_dev={vwap_deviation:.2f} imb={imb:.4f}"
            )
        if short_ok:
            return -1, "mean_reversion_short", (
                f"regime=ranging zscore={zscore:.2f} vwap_dev={vwap_deviation:.2f} imb={imb:.4f}"
            )

    return 0, "", f"no_entry_{regime}"


def latest_entry_decision(features: pd.DataFrame, params: RegimeAdaptiveParams) -> tuple[str | None, str]:
    """Return BUY/SELL for a flat live account, preserving -1/0/+1 signal semantics."""
    if features.empty:
        return None, "no_features"
    signal, reason, detail = _entry_signal(features.reset_index(drop=True), len(features) - 1, params)
    if signal == 1:
        return "BUY", f"{reason}: {detail}"
    if signal == -1:
        return "SELL", f"{reason}: {detail}"
    return None, detail


def generate_regime_adaptive_signals(features: pd.DataFrame, params: RegimeAdaptiveParams) -> pd.DataFrame:
    """Generate strict research signals.

    Signal direction remains -1/0/+1. Contract quantity belongs in execution and
    backtesting layers, not in the signal.
    """
    df = features.copy().reset_index(drop=True)
    df["signal"] = 0
    df["position"] = 0
    df["regime"] = ""
    df["entry_reason"] = ""
    df["exit_reason"] = ""

    current_pos = 0
    entry_price: float | None = None
    entry_type = ""
    best_price: float | None = None
    bars_in_trade = 0
    cooldown = 0

    for i, row in df.iterrows():
        if cooldown > 0:
            cooldown -= 1

        regime = classify_regime(row, params)
        df.at[i, "regime"] = regime
        px = _num(row, "last_price")
        atr = max(_num(row, "atr"), params.tick_size)
        gap = _num(row, "momentum_gap")
        slope = _num(row, "momentum_slope")
        zscore = _num(row, "price_zscore")
        vwap_deviation = _num(row, "vwap_deviation")

        if current_pos == 0:
            if cooldown == 0:
                entry_signal, reason, detail = _entry_signal(df, i, params)
                if entry_signal != 0:
                    current_pos = entry_signal
                    entry_price = px
                    entry_type = reason
                    best_price = px
                    bars_in_trade = 0
                    df.at[i, "signal"] = entry_signal
                    df.at[i, "entry_reason"] = detail
        else:
            bars_in_trade += 1
            if current_pos == 1:
                best_price = max(best_price if best_price is not None else px, px)
                stop_hit = entry_price is not None and px <= entry_price - params.stop_atr * atr
                take_profit = entry_price is not None and px >= entry_price + params.take_profit_atr * atr
                trailing = best_price is not None and px <= best_price - params.trailing_atr * atr and px > (entry_price or px)
                momentum_fail = entry_type.startswith("momentum") and (gap < 0 or slope < 0 or regime != "trending")
                mean_revert_done = entry_type.startswith("mean_reversion") and (zscore >= -params.range_zscore_exit or vwap_deviation >= 0)
                timeout = bars_in_trade >= params.max_holding_bars
                force_flat = regime in {"wide_spread", "high_vol_unstable"}
                if stop_hit or take_profit or trailing or momentum_fail or mean_revert_done or timeout or force_flat:
                    df.at[i, "signal"] = -1
                    df.at[i, "exit_reason"] = (
                        "stop" if stop_hit else "take_profit" if take_profit else "trailing"
                        if trailing else "momentum_fail" if momentum_fail else "mean_revert_done"
                        if mean_revert_done else "timeout" if timeout else f"risk_flat_{regime}"
                    )
                    current_pos = 0
                    entry_price = None
                    entry_type = ""
                    best_price = None
                    bars_in_trade = 0
                    cooldown = params.cooldown_bars
            else:
                best_price = min(best_price if best_price is not None else px, px)
                stop_hit = entry_price is not None and px >= entry_price + params.stop_atr * atr
                take_profit = entry_price is not None and px <= entry_price - params.take_profit_atr * atr
                trailing = best_price is not None and px >= best_price + params.trailing_atr * atr and px < (entry_price or px)
                momentum_fail = entry_type.startswith("momentum") and (gap > 0 or slope > 0 or regime != "trending")
                mean_revert_done = entry_type.startswith("mean_reversion") and (zscore <= params.range_zscore_exit or vwap_deviation <= 0)
                timeout = bars_in_trade >= params.max_holding_bars
                force_flat = regime in {"wide_spread", "high_vol_unstable"}
                if stop_hit or take_profit or trailing or momentum_fail or mean_revert_done or timeout or force_flat:
                    df.at[i, "signal"] = 1
                    df.at[i, "exit_reason"] = (
                        "stop" if stop_hit else "take_profit" if take_profit else "trailing"
                        if trailing else "momentum_fail" if momentum_fail else "mean_revert_done"
                        if mean_revert_done else "timeout" if timeout else f"risk_flat_{regime}"
                    )
                    current_pos = 0
                    entry_price = None
                    entry_type = ""
                    best_price = None
                    bars_in_trade = 0
                    cooldown = params.cooldown_bars

        df.at[i, "position"] = current_pos

    return df
