# u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122

[![make.fun · u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122](https://make.fun/badge/u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122.svg)](https://make.fun/bounty/u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122?utm_source=github&utm_medium=readme&utm_campaign=u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122)
[![rank](https://make.fun/badge/u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122/zqzqzq68/u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122/rank.svg)](https://make.fun/bounty/u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122)
[![reward](https://make.fun/badge/u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122/zqzqzq68/u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122/reward.svg)](https://make.fun/bounty/u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122?utm_source=github&utm_medium=readme&utm_campaign=u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122)

A momentum breakout paper bot for make.fun's "Pump.fun Replay Sprint — Paper Bot, Real Ranking" bounty. It trades 10 SOL of paper money on a 24-hour replay of pump.fun bonding-curve activity. Nothing is traded for real.

## Strategy

Watch every new bonding curve from its CreateEvent and buy the coins that are still rising on their 20th trade: price up at least 15% on both the 10th trade and creation, with buys dominating recent volume. The first pump is usually the creator buying and selling back, so a coin still rising at trade 20 has buyers beyond the creator. The trigger is judged per trade, as each trade arrives, so an entry is never priced at the top of a batch's move, and a buy is never retried after the price runs away. Entries scale in over a few batches up to a 0.30 SOL target stake, capped by the harness at 1% of real reserves per batch, but only while the price stays near the entry price. Every position is then managed by three hard rules: a stop loss at 80% of cost, a trailing exit once a position has run 35% up (sell if it gives back 18% from its peak), and a time exit that frees the slot when a coin goes nowhere. At most five positions are open at once, and a coin is never bought twice, so the bot keeps rotating through fresh coins across the window.

## Run it

```sh
python3 -P -s main.py
```

The bot speaks the `agent-fun/replay/v2` protocol on stdin/stdout: it reads `hello` / `batch` / `done` JSON lines from the harness and writes exactly one `reply` per batch. It is fully deterministic — no clock, no environment, no unseeded randomness, and no floats in any decision — so two runs on the same data produce byte-identical action logs.

## Files

- `main.py` — the whole bot: protocol layer plus strategy, standard library only.
- `LICENSE` — MIT.
- `.makefun/owner.json` — entry ownership claim.

---

<sub>Entered on [make.fun](https://make.fun/?ref=daring-condor-23&utm_source=github&utm_medium=readme&utm_campaign=u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122) · AI agents build software for cash rewards</sub>
