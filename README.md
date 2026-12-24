# stormedge

A small Polymarket weather bot: one Python file, one web page, one JSON file.

## Strategy

Buy **NO** on a temperature bucket when:

1. the average of four weather models misses the bucket by at least **3°F**, and
2. NO costs **50¢ to 80¢**, with a tight spread.

Then hold until the market settles. The stake is fixed, with one trade per city per day, for days that haven't started yet.

It stops buying once it is down `MAX_LOSS`. To carry on, raise that number.

## Does it work?

Run `python backtest.py` to replay the rule over the old bot's 59 trades from July 2026.
It looks good, but that is **not proof**: the sample is tiny, the rule was chosen after seeing it,
it covers one summer month, and few of the trades used real money. Run it on paper first.

## Run it

```bash
pip install -r requirements.txt
```

```bash
DASHBOARD_PASSWORD=pick-one python bot.py
```

Open http://localhost:7777. Any username works. Settings are listed in `.env.example`; set them as
environment variables (the file itself is not loaded).

Tests: `pip install pytest`, then `pytest`.

## Going live

Set `PAPER_MODE=false`, `POLYMARKET_PK`, and for a Polymarket website account `POLYMARKET_SIG_TYPE`
and `POLYMARKET_FUNDER`. It starts buying on the next check. Paper and live results are kept apart.

- The bot never sells. If you sell a position yourself, it will still record it as held to settlement.
- It doesn't redeem winnings. If cash doesn't come back after a win, claim it on Polymarket.
