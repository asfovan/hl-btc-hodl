# Exchange Boundary

This repo needs both BTC spot/UBTC inventory handling and BTC perp overlay handling.

Do not copy the pure-perp `hl-btc-lever` engine blindly:

- `NAKED_LONG` needs spot BTC plus a fixed-size long perp overlay when `unhedge_2x` is active.
- `HEDGED` needs spot BTC plus a full-size short perp hedge.
- The strategy must not run 1h constant-leverage rebalance.
