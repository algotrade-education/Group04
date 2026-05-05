from __future__ import annotations

from dataclasses import dataclass

import pandas as pd


@dataclass(frozen=True)
class StrategyParams:
    imbalance_threshold: float = 0.12
    min_spread_ticks: int = 1
    max_spread_ticks: int = 8
    breakout_lookback: int = 20
    cooldown_bars: int = 8
    stop_atr: float = 1.2
    take_profit_atr: float = 2.4
    trailing_atr: float = 1.0
    max_holding_bars: int = 45
    tick_size: float = 0.1


def generate_signals(features: pd.DataFrame, params: StrategyParams, demo_mode: bool = False) -> pd.DataFrame:
    df = features.copy().reset_index(drop=True)
    df["signal"] = 0
    df["position"] = 0
    df["entry_reason"] = ""
    df["exit_reason"] = ""

    current_pos = 0
    entry_price = None
    trailing_stop = None
    cooldown = 0
    bars_in_trade = 0

    for i, row in df.iterrows():
        if cooldown > 0:
            cooldown -= 1

        spread_ticks = (float(row.get("spread", 0.0) or 0.0)) / params.tick_size
        long_entry = (
            cooldown == 0
            and current_pos == 0
            and bool(row.get("long_breakout", False))
            and float(row.get("momentum_gap", 0.0) or 0.0) > 0
            and float(row.get("momentum_slope", 0.0) or 0.0) > 0
            and float(row.get("last_price", 0.0) or 0.0) > float(row.get("trend_ema", 0.0) or 0.0)
            and float(row.get("order_imbalance", 0.0) or 0.0) >= params.imbalance_threshold
            and params.min_spread_ticks <= spread_ticks <= params.max_spread_ticks
        )
        short_entry = (
            cooldown == 0
            and current_pos == 0
            and bool(row.get("short_breakout", False))
            and float(row.get("momentum_gap", 0.0) or 0.0) < 0
            and float(row.get("momentum_slope", 0.0) or 0.0) < 0
            and float(row.get("last_price", 0.0) or 0.0) < float(row.get("trend_ema", 0.0) or 0.0)
            and float(row.get("order_imbalance", 0.0) or 0.0) <= -params.imbalance_threshold
            and params.min_spread_ticks <= spread_ticks <= params.max_spread_ticks
        )

        atr = float(row.get("atr", 0.0) or 0.0)
        px = float(row.get("last_price", 0.0) or 0.0)

        if current_pos == 0:
            if demo_mode:
                # 🔥 SIMPLE MOMENTUM (for real trading demo)
                if float(row.get("momentum_gap", 0.0)) > 0:
                    current_pos = 1
                    entry_price = px
                    bars_in_trade = 0
                    trailing_stop = px - params.stop_atr * atr
                    df.at[i, "signal"] = 1
                    df.at[i, "entry_reason"] = "demo_momentum_long"

                elif float(row.get("momentum_gap", 0.0)) < 0:
                    current_pos = -1
                    entry_price = px
                    bars_in_trade = 0
                    trailing_stop = px + params.stop_atr * atr
                    df.at[i, "signal"] = -1
                    df.at[i, "entry_reason"] = "demo_momentum_short"

            else:
                # original strict logic
                if long_entry:
                    current_pos = 1
                    entry_price = px
                    bars_in_trade = 0
                    trailing_stop = px - params.stop_atr * atr
                    df.at[i, "signal"] = 1
                    df.at[i, "entry_reason"] = "long_breakout_imbalance"

                elif short_entry:
                    current_pos = -1
                    entry_price = px
                    bars_in_trade = 0
                    trailing_stop = px + params.stop_atr * atr
                    df.at[i, "signal"] = -1
                    df.at[i, "entry_reason"] = "short_breakout_imbalance"

        else:
            bars_in_trade += 1
            if current_pos == 1:
                trailing_stop = max(float(trailing_stop), px - params.trailing_atr * atr)
                stop_hit = px <= trailing_stop
                tp_hit = entry_price is not None and px >= entry_price + params.take_profit_atr * atr
                trend_fail = float(row.get("momentum_gap", 0.0) or 0.0) < 0
                timeout = bars_in_trade >= params.max_holding_bars
                if stop_hit or tp_hit or trend_fail or timeout:
                    df.at[i, "signal"] = -1
                    df.at[i, "exit_reason"] = (
                        "stop" if stop_hit else "take_profit" if tp_hit else "trend_fail" if trend_fail else "timeout"
                    )
                    current_pos = 0
                    entry_price = None
                    trailing_stop = None
                    cooldown = params.cooldown_bars
                    bars_in_trade = 0
            elif current_pos == -1:
                trailing_stop = min(float(trailing_stop), px + params.trailing_atr * atr)
                stop_hit = px >= trailing_stop
                tp_hit = entry_price is not None and px <= entry_price - params.take_profit_atr * atr
                trend_fail = float(row.get("momentum_gap", 0.0) or 0.0) > 0
                timeout = bars_in_trade >= params.max_holding_bars
                if stop_hit or tp_hit or trend_fail or timeout:
                    df.at[i, "signal"] = 1
                    df.at[i, "exit_reason"] = (
                        "stop" if stop_hit else "take_profit" if tp_hit else "trend_fail" if trend_fail else "timeout"
                    )
                    current_pos = 0
                    entry_price = None
                    trailing_stop = None
                    cooldown = params.cooldown_bars
                    bars_in_trade = 0

        df.at[i, "position"] = current_pos

    return df
