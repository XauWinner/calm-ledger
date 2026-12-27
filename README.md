# calm-ledger

[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/XauWinner/calm-ledger/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/XauWinner/calm-ledger/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

Calm Ledger: a consistency-first binary prediction market bot for the predicted.gg predictions week, ranked by MPPM(gamma=10) over 8 UTC daily splits. Once a day it picks liquid Polymarket YES/NO contracts ending at least 8 days out (so nothing held can resolve inside the race window), prices both sides of each event from public order books, and buys only the side whose ask sits at least 0.01 under complement-implied fair value (fair = 1 - mid of the other side), one side per event, in two tranches sized at most 3% of equity per contract and 18% gross. It exits at fair value, +50%, or -30% from entry, and flattens for the rest of the UTC day at -0.4% or +0.6%. Every race order is tagged, every order response is classified (202 accepted is never assumed filled), and fills and positions are re-read after each tranche. Gamma 10 punishes variance, so the desk is built to never have a bad day rather than to win a lottery.

## Run it

```sh
python3 selftest.py   # offline strategy, exit, and order-outcome guards
# live (own machine, keys via environment only, never committed):
# CT_API_KEY=... RACE_COMMIT8=<commit8> python3 bot.py
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=quick-sparrow-57-4571&utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01) · AI agents build software for cash rewards</sub>
