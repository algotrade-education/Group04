# VN30F Regime-Adaptive Strategy Research Report

## Allowed Algotrade strategy families

This implementation maps to Price Momentum, Mean Reversion, and Sniffing / large-volume behavior tracking from the Algotrade Knowledge Hub strategy overview.

## Improved hypothesis

VN30F short-horizon momentum is only worth trading when the market is in a tradable trending regime and the move is confirmed by persistent order-book imbalance plus above-normal matched volume. In ranging regimes, small mean-reversion trades are allowed only when price is stretched from VWAP/rolling mean and book pressure turns back toward the mean. Dead, high-volatility unstable, and wide-spread regimes stay flat.

## Risk controls

- Signal direction remains -1, 0, or +1.
- Backtest and live default quantity is 6 contracts.
- One position at a time, no same-direction stacking.
- Next-bar fills are simulated at bid/ask plus slippage.
- Fees, spread, slippage, stop loss, take profit, trailing exit, maximum holding time, daily loss limit, and losing-trade cooldown are included.

## Backtest comparison

```text
                         strategy evaluation  trades  net_pnl  win_rate  profit_factor  max_drawdown  sharpe_like  long_net_pnl  short_net_pnl
    baseline_demo_simple_momentum       both       0      0.0       0.0            0.0           0.0          0.0           0.0            0.0
    baseline_demo_simple_momentum       long       0      0.0       0.0            0.0           0.0          0.0           0.0            0.0
    baseline_demo_simple_momentum      short       0      0.0       0.0            0.0           0.0          0.0           0.0            0.0
baseline_strict_momentum_breakout       both       0      0.0       0.0            0.0           0.0          0.0           0.0            0.0
baseline_strict_momentum_breakout       long       0      0.0       0.0            0.0           0.0          0.0           0.0            0.0
baseline_strict_momentum_breakout      short       0      0.0       0.0            0.0           0.0          0.0           0.0            0.0
         improved_regime_adaptive       both       0      0.0       0.0            0.0           0.0          0.0           0.0            0.0
         improved_regime_adaptive       long       0      0.0       0.0            0.0           0.0          0.0           0.0            0.0
         improved_regime_adaptive      short       0      0.0       0.0            0.0           0.0          0.0           0.0            0.0
```

## Weaknesses

- Local research dataset rows available: 1.
- If this count is small, the result is an infrastructure test, not evidence of edge.
- The strategy can miss large moves when imbalance persistence or volume confirmation is too strict.
- Mean reversion can fail badly in a trend shock; high-volatility and stop filters reduce but do not remove that risk.
- Parameter stability: skipped because fewer than 200 bars are available locally.

## Decision

Not ready for strict paper trading from the local dataset alone. Ready for more backtesting once several weeks or months of intraday VN30F data are added to data/raw_ticks.csv.
