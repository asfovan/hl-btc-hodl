# AGENTS.md - hl-btc-hodl rules and current status

> Start here before changing this repo. User-facing replies should be in Chinese.

## Project

`hl-btc-hodl` is the planned Hyperliquid BTC-HODL mirror of `btc-hodl unhedge_2x`, running from a USDC/HL account.

North star:

- Keep a BTC spot/UBTC base position.
- In attack mode, the base FSM state is `NAKED_LONG`; execution holds spot BTC plus a fixed-size 1x BTC perp long overlay.
- In defense mode, keep spot BTC and replace the long overlay with a full BTC perp short hedge (`HEDGED`).
- Short-hedge profit buys more BTC. Spot BTC is not sold by the strategy state machine.
- No 1h constant-leverage rebalance. The perp overlay is fixed quantity until the next state transition.
- Keep the FSM naming compatible with `btc-hodl`: `NAKED_LONG <-> HEDGED`. Do not model `NAKED_2X` as a separate third state.

This repo is not the old `hl-btc-lever` V-D bot. V-D is `LEVERED <-> FLAT` and U NAV oriented. This repo is BTC-inventory oriented, while still using a USDC/HL execution account.

## Current Status

2026-06-29 bootstrap only:

- Pure state-machine logic exists in `strategy/state_machine.py`.
- No live exchange execution is wired.
- `bot/state_engine.py` is report-only scaffolding.
- Any production implementation must first be validated in `binance-backtest`.
- Main strategy document: `docs/hl-btc-hodl-strategy.md`.

## Workflow

- Strategy or parameter changes must start in `/home/asfos/projects/binance-backtest`.
- Do not wire cron or mainnet execution without explicit user approval.
- New dated docs/backtest reports must include `YYYY-MM-DD_HHMM`; the canonical main strategy doc is `docs/hl-btc-hodl-strategy.md`.
- Keep this repo independent from `hl-btc-lever` and `btc-hodl`; copy concepts, not shared runtime state.
- Run tests with `python -m pytest tests/` before committing code changes.

## Repo Map

| Path | Purpose |
| --- | --- |
| `strategy/` | Pure state-machine and model code |
| `bot/` | Report-only engine, config and state persistence |
| `exchange/` | Future HL/spot execution adapter boundary |
| `configs/` | Runtime config templates |
| `docs/` | Design notes and backtest handoff records |
| `tests/` | State-machine and persistence tests |
