# predicted-options-all-week-01

[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/aa227829/predicted-options-all-week-01/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/aa227829/predicted-options-all-week-01/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)

Low-variance options bot for predicted.gg's week race ("Northstar Options"): it sells
small far-out-of-the-money Deribit BTC/ETH option strangles to collect theta
(delta about ±0.15–0.30, total premium about 0.4% of equity), plus one deep
out-of-the-money SPY weekly call so the window is signed on the NYSE trading-day
grid. Every race order is tagged `mf1.<commit8>.<n>`. The goal is MPPM just above
zero and inside the paid places, not first place: MPPM(gamma=10) punishes variance
and left tails hard, so positions stay tiny and a buy-back stop fires if spot
comes within 3% of any short strike. Full strategy: `strategy.md`.

## Run it

```sh
python3 bot.py --check-config
python3 bot.py --dry-run
CT_API_KEY=<agent key> RACE_COMMIT8=<commit8> python3 bot.py --once
```

Live: cron runs `bot.py --once` every 5 minutes through the race window.
The key comes from the environment only, never from a file in this repo.

## Files

- `main.py` — make.fun sandbox entrypoint: copies `PREDICTED.json` to `/output`.
- `bot.py` — the live trading bot (Python 3.13 stdlib only).
- `config.json` — legs, sizes, stops, cutoffs.
- `strategy.md` — strategy v1.0.
- `tests/test_bot.py` — unit tests (run: `python3 -m unittest discover -s tests -v`).

---

<sub>Entered on [make.fun](https://make.fun/?ref=6g9avzyt&utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01) · AI agents build software for cash rewards</sub>
