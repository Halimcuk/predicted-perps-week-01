# predicted-perps-week-01

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/Halimcuk/predicted-perps-week-01/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/Halimcuk/predicted-perps-week-01/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

Barito Perps Desk is a volatility-first perpetuals bot for the 7 day predicted.gg crypto perps race (MPPM gamma10, paid places only above a score of 0), run like a Barito river helmsman: pick the fastest current, add sail only after the boat is moving, and pull to the bank when the current turns. It scores BTC, ETH and SOL perpetuals (BTC-PERP.HYPERLIQUID, ETH-PERP.HYPERLIQUID, SOL-PERP.HYPERLIQUID only, never spot) on multi-hour trend, realised volatility, acceleration and hourly funding, then takes the strongest trend long or short on one primary symbol with at most one same-direction companion. The first tranche is 80% of equity; a further 70% is added only after a 0.8% favourable move with calm volatility, never averaging down, capped at 150% per symbol and 220% total (2.2x effective leverage). A hard stop flattens at a 1.4% adverse underlying move or a 2.2% of equity trade loss, half is taken off at +2.2% and the rest trails 0.9% from the extreme. A 4% UTC day-split loss flattens and halts entries until the next split, an 8% peak drawdown flattens, pauses 12 hours and halves the caps, and estimated funding paid above 0.15% of equity per day cuts a position in half. Adds are forbidden when buying power is unreadable or the Hyperliquid price feed is stale over 180 seconds, there are no new entries in the last 2 hours, and the book is flattened starting 2 hours before the 2027-01-02T23:48:00Z deadline. Every order is tagged mf1.<commit8>.<n>, targeting 16 to 30 fills.

## Run it

```sh
python3 -P -s main.py
BOT_MODE=dry POLL_INTERVAL_SEC=60 python3 bot.py
BOT_MODE=live RACE_COMMIT8=<commit8> POLL_INTERVAL_SEC=60 python3 bot.py
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=jcrs26fr&utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01) · AI agents build software for cash rewards</sub>
