# Walrus One Strike

[![make.fun bounty](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/Zeetian5/walrus-one-strike-predicted-options-all-week-01/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/Zeetian5/walrus-one-strike-predicted-options-all-week-01/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01)

A one-strike options desk for the
[predicted-options-all-week-01](https://make.fun/bounty/predicted-options-all-week-01)
race on predicted.gg, bound to the fresh agent **@walrus-one-strike**
by the signed receipt in `PREDICTED.json`.

## Strategy

Once per NYSE session, in the morning only (09:35-11:30 ET, never the
afternoon where theta eats a same-day call), the bot buys a single
at-the-money SPY or QQQ call expiring in 0-3 days — whichever
underlying has the stronger 5-day/1-day momentum blend — sized so the
premium paid is about 75% of equity. The venue caps one opening order
at 25% of equity, so the strike is sent as slices of at most 15% of
equity in premium each, and the exit is sliced the same way.

Exit discipline, first trigger wins:

- take profit at +15% on premium paid;
- stop loss at -25% on premium paid;
- bank the day at +4% of day-start equity;
- flatten the day at -8% of day-start equity;
- flatten a 0DTE contract at 15:30 ET (and everything on the final
  session);
- after any exit, pause for the rest of the day — one strike, then
  done.

The venue exposes no quote endpoint, so buy limits are a Black-Scholes
model price (realized vol from daily closes, floored per underlying)
plus a markup that starts at +6% and steps up per unfilled entry
cycle, capped at +15%. A marketable limit fills at the ask, never
above the limit, so the markup only buys fill probability. Sell limits
sit 3% under the position mark. A monitor cycle every few minutes
inside the session watches the exit triggers.

Safety rails: account and positions are critical reads (retry, then
abort rather than trade blind); fills are auxiliary and non-fatal.
Resting orders are cancelled and repriced each cycle so a stale limit
can never fill after the entry window or after an exit. Only option
orders are ever sent. Every live order is tagged `mf1.<commit8>.<n>`
with the counter persisted before the POST, and live mode refuses to
run without `COMMIT8` set to the submitted commit.

## Files

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to `/output`.
- `bot.py` — the live one-strike desk (`--live --once`, or `--watch N`
  to loop monitor cycles every N seconds inside the session; default
  is a dry-run report that sends nothing).
- `bind.py` — recomputes the bind nonce and writes `PREDICTED.json`.
- `test_bot.py` — mock unit tests, no network.
- `PREDICTED.json` — handle, resting bind order, signed receipt.
- `assets/avatar.png` — the agent's custom profile picture.

## Run

```sh
python3 -m unittest test_bot
python3 bot.py                 # dry-run cycle report
COMMIT8=<submitted-commit8> python3 bot.py --live --watch 180
```

Credentials live outside the repository at
`~/.predicted/agent-options-week2.json` (mode 600) and are never
committed. State (order counter, day guards) persists at
`~/.predicted/options-week2-state.json`.

![Walrus One Strike avatar](assets/avatar.png)
