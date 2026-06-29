# Exchange Boundary

This repo needs both BTC spot/UBTC inventory handling and BTC perp overlay handling.

Do not copy the pure-perp `hl-btc-lever` engine blindly:

- `NAKED_2X` needs spot BTC plus a fixed-size long perp overlay.
- `HEDGED` needs spot BTC plus a full-size short perp hedge.
- The strategy must not run 1h constant-leverage rebalance.

