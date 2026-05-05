from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
import pandas as pd

SideFilter = Literal["both", "long", "short"]


@dataclass(frozen=True)
class CostModel:
    fee_per_contract: float = 20000.0
    slippage_ticks: int = 1
    tick_size: float = 0.1
    contract_multiplier: int = 100000
    position_size: int = 6
    daily_loss_limit: float = 1500000.0
    loss_cooldown_bars: int = 4


def _num(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or pd.isna(value):
            return default
        return float(value)
    except Exception:
        return default


def _execution_price(row: pd.Series, side: str, costs: CostModel) -> float:
    last = _num(row.get("last_price"))
    spread = max(_num(row.get("spread")), costs.tick_size)
    bid = _num(row.get("bid_price_1"), last - spread / 2.0)
    ask = _num(row.get("ask_price_1"), last + spread / 2.0)
    slip = costs.slippage_ticks * costs.tick_size
    if side == "BUY":
        return ask + slip
    return bid - slip


def _liquidation_price(row: pd.Series, direction: int, costs: CostModel) -> float:
    return _execution_price(row, "SELL" if direction > 0 else "BUY", costs)


def _target_for_side(raw_target: int, side_filter: SideFilter) -> int:
    if side_filter == "long" and raw_target < 0:
        return 0
    if side_filter == "short" and raw_target > 0:
        return 0
    return raw_target


def _max_drawdown(equity: pd.Series) -> float:
    if equity.empty:
        return 0.0
    return float((equity - equity.cummax()).min())


def _longest_losing_streak(pnls: pd.Series) -> int:
    longest = 0
    current = 0
    for pnl in pnls:
        if pnl < 0:
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    return int(longest)


def summarize_trades(trades: pd.DataFrame, equity: pd.Series, bar_pnl: pd.Series, bars: int) -> dict[str, Any]:
    if "event" not in trades.columns:
        trades = pd.DataFrame(columns=["event", "direction", "net_pnl", "holding_bars"])
    closed = trades[trades["event"] == "close"].copy()
    total_trades = int(len(closed))
    pnl = float(closed["net_pnl"].sum()) if total_trades else 0.0
    wins = closed[closed["net_pnl"] > 0]
    losses = closed[closed["net_pnl"] < 0]
    gross_profit = float(wins["net_pnl"].sum()) if len(wins) else 0.0
    gross_loss = float(losses["net_pnl"].sum()) if len(losses) else 0.0
    profit_factor = gross_profit / abs(gross_loss) if gross_loss < 0 else (np.inf if gross_profit > 0 else 0.0)
    std = float(bar_pnl.std(ddof=1)) if len(bar_pnl) > 1 else 0.0
    sharpe = float(np.sqrt(252 * 345) * bar_pnl.mean() / std) if std > 0 else 0.0

    long_trades = closed[closed["direction"] == 1]
    short_trades = closed[closed["direction"] == -1]

    def side_pnl(side_df: pd.DataFrame) -> float:
        return float(side_df["net_pnl"].sum()) if len(side_df) else 0.0

    def side_win_rate(side_df: pd.DataFrame) -> float:
        return float((side_df["net_pnl"] > 0).mean()) if len(side_df) else 0.0

    return {
        "bars": int(bars),
        "trades": total_trades,
        "net_pnl": pnl,
        "win_rate": float((closed["net_pnl"] > 0).mean()) if total_trades else 0.0,
        "avg_pnl_per_trade": float(closed["net_pnl"].mean()) if total_trades else 0.0,
        "max_drawdown": _max_drawdown(equity),
        "profit_factor": float(profit_factor) if np.isfinite(profit_factor) else "inf",
        "sharpe_like": sharpe,
        "avg_holding_bars": float(closed["holding_bars"].mean()) if total_trades else 0.0,
        "worst_trade": float(closed["net_pnl"].min()) if total_trades else 0.0,
        "longest_losing_streak": _longest_losing_streak(closed["net_pnl"]) if total_trades else 0,
        "long_trades": int(len(long_trades)),
        "long_net_pnl": side_pnl(long_trades),
        "long_win_rate": side_win_rate(long_trades),
        "short_trades": int(len(short_trades)),
        "short_net_pnl": side_pnl(short_trades),
        "short_win_rate": side_win_rate(short_trades),
    }


def run_backtest(
    signals: pd.DataFrame,
    costs: CostModel,
    side_filter: SideFilter = "both",
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Run a next-bar, spread-aware, fee-aware backtest.

    The input signal ``position`` must stay directional: -1, 0, or +1.
    Contract size is applied here through ``costs.position_size``.
    """
    df = signals.copy().reset_index(drop=True)
    if "last_price" not in df.columns:
        raise ValueError("signals DataFrame must contain last_price")
    if "position" not in df.columns:
        raise ValueError("signals DataFrame must contain position")

    if "datetime" in df.columns:
        dt = pd.to_datetime(df["datetime"])
    else:
        dt = pd.Series(pd.date_range("1970-01-01", periods=len(df), freq="min"))
    df["session_date"] = dt.dt.date
    df["raw_target_position"] = df["position"].astype(int).clip(-1, 1)
    df["desired_position"] = 0
    df["executed_position"] = 0
    df["fill_side"] = ""
    df["fill_price"] = np.nan
    df["action"] = ""
    df["realized_pnl"] = 0.0
    df["unrealized_pnl"] = 0.0
    df["equity"] = 0.0
    df["net_pnl"] = 0.0
    df["daily_pnl"] = 0.0
    df["risk_blocked"] = False

    current_pos = 0
    entry_price: float | None = None
    entry_index: int | None = None
    entry_fee = 0.0
    realized = 0.0
    last_equity = 0.0
    cooldown = 0
    session_realized_start = 0.0
    current_session = None
    trade_rows: list[dict[str, Any]] = []

    for i, row in df.iterrows():
        if current_session != row["session_date"]:
            current_session = row["session_date"]
            session_realized_start = realized
            cooldown = 0

        if cooldown > 0:
            cooldown -= 1

        # Signals from bar i-1 are executable on bar i. This avoids same-bar fills.
        raw_target = int(df.at[i - 1, "raw_target_position"]) if i > 0 else 0
        desired = _target_for_side(raw_target, side_filter)
        daily_pnl = realized - session_realized_start

        if costs.daily_loss_limit > 0 and daily_pnl <= -abs(costs.daily_loss_limit):
            desired = 0
            df.at[i, "risk_blocked"] = True
        elif current_pos == 0 and cooldown > 0 and desired != 0:
            desired = 0
            df.at[i, "risk_blocked"] = True

        df.at[i, "desired_position"] = desired

        actions: list[str] = []

        if desired != current_pos:
            if current_pos != 0:
                side = "SELL" if current_pos > 0 else "BUY"
                exit_price = _execution_price(row, side, costs)
                exit_fee = costs.fee_per_contract * costs.position_size
                gross = (exit_price - float(entry_price)) * current_pos * costs.contract_multiplier * costs.position_size
                trade_pnl = gross - entry_fee - exit_fee
                realized += gross - exit_fee
                holding_bars = i - int(entry_index if entry_index is not None else i)
                trade_rows.append(
                    {
                        "entry_index": entry_index,
                        "exit_index": i,
                        "entry_time": df.at[entry_index, "datetime"] if entry_index is not None and "datetime" in df.columns else "",
                        "exit_time": row.get("datetime", ""),
                        "event": "close",
                        "direction": current_pos,
                        "qty": costs.position_size,
                        "entry_price": entry_price,
                        "exit_price": exit_price,
                        "gross_pnl": gross,
                        "fees": entry_fee + exit_fee,
                        "net_pnl": trade_pnl,
                        "holding_bars": holding_bars,
                        "entry_reason": df.at[entry_index, "entry_reason"] if entry_index is not None and "entry_reason" in df.columns else "",
                        "exit_reason": df.at[i - 1, "exit_reason"] if i > 0 and "exit_reason" in df.columns else "",
                    }
                )
                if trade_pnl < 0:
                    cooldown = max(cooldown, costs.loss_cooldown_bars)
                actions.append(f"close_{'long' if current_pos > 0 else 'short'}")
                df.at[i, "fill_side"] = side
                df.at[i, "fill_price"] = exit_price
                current_pos = 0
                entry_price = None
                entry_index = None
                entry_fee = 0.0

            if desired != 0:
                side = "BUY" if desired > 0 else "SELL"
                open_price = _execution_price(row, side, costs)
                entry_fee = costs.fee_per_contract * costs.position_size
                realized -= entry_fee
                current_pos = desired
                entry_price = open_price
                entry_index = i
                actions.append(f"open_{'long' if desired > 0 else 'short'}")
                df.at[i, "fill_side"] = side if not df.at[i, "fill_side"] else f"{df.at[i, 'fill_side']}+{side}"
                df.at[i, "fill_price"] = open_price

        unrealized = 0.0
        if current_pos != 0 and entry_price is not None:
            liquidation = _liquidation_price(row, current_pos, costs)
            unrealized = (liquidation - entry_price) * current_pos * costs.contract_multiplier * costs.position_size

        equity = realized + unrealized
        df.at[i, "executed_position"] = current_pos
        df.at[i, "action"] = "+".join(actions)
        df.at[i, "realized_pnl"] = realized
        df.at[i, "unrealized_pnl"] = unrealized
        df.at[i, "equity"] = equity
        df.at[i, "net_pnl"] = equity - last_equity
        df.at[i, "daily_pnl"] = realized - session_realized_start
        last_equity = equity

    if current_pos != 0 and entry_price is not None and len(df):
        i = len(df) - 1
        row = df.iloc[i]
        side = "SELL" if current_pos > 0 else "BUY"
        exit_price = _execution_price(row, side, costs)
        exit_fee = costs.fee_per_contract * costs.position_size
        gross = (exit_price - float(entry_price)) * current_pos * costs.contract_multiplier * costs.position_size
        trade_pnl = gross - entry_fee - exit_fee
        realized += gross - exit_fee
        holding_bars = i - int(entry_index if entry_index is not None else i)
        trade_rows.append(
            {
                "entry_index": entry_index,
                "exit_index": i,
                "entry_time": df.at[entry_index, "datetime"] if entry_index is not None and "datetime" in df.columns else "",
                "exit_time": row.get("datetime", ""),
                "event": "close",
                "direction": current_pos,
                "qty": costs.position_size,
                "entry_price": entry_price,
                "exit_price": exit_price,
                "gross_pnl": gross,
                "fees": entry_fee + exit_fee,
                "net_pnl": trade_pnl,
                "holding_bars": holding_bars,
                "entry_reason": df.at[entry_index, "entry_reason"] if entry_index is not None and "entry_reason" in df.columns else "",
                "exit_reason": "forced_final_flat",
            }
        )
        final_equity = realized
        df.at[i, "action"] = f"{df.at[i, 'action']}+final_flat".strip("+")
        df.at[i, "fill_side"] = side if not df.at[i, "fill_side"] else f"{df.at[i, 'fill_side']}+{side}"
        df.at[i, "fill_price"] = exit_price
        df.at[i, "executed_position"] = 0
        df.at[i, "realized_pnl"] = realized
        df.at[i, "unrealized_pnl"] = 0.0
        df.at[i, "equity"] = final_equity
        df.at[i, "net_pnl"] = final_equity - last_equity
        df.at[i, "daily_pnl"] = realized - session_realized_start

    trades = pd.DataFrame(trade_rows)
    metrics = summarize_trades(trades, df["equity"], df["net_pnl"], len(df))
    metrics["side_filter"] = side_filter
    metrics["position_size"] = int(costs.position_size)
    metrics["fee_per_contract"] = float(costs.fee_per_contract)
    metrics["slippage_ticks"] = int(costs.slippage_ticks)
    metrics["trade_log"] = trades
    return df, metrics
