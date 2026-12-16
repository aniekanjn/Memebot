# Meme coin bot (Solana, paper trading)

This bot watches Pump.fun tokens that graduate to a real DEX pool. It drops anything that fails the safety rules and buys only coins with strong, healthy trading. Then it sells by fixed rules.

**This version trades fake money (paper mode) on live prices.** No wallet or private key is needed. Run it for about two weeks and look at the results before risking real SOL.

## How it decides

1. **Graduation:** PumpPortal reports that a Pump.fun token has moved to a DEX pool.
2. **Wait 3 minutes:** most rugs and dead coins show themselves early.
3. **Market check (DexScreener).** The coin needs all of these:
   - at least $20k liquidity
   - at least $5k volume in the last 5 minutes
   - at least 20 buys in the last 5 minutes
   - more buys than sells (ratio of 1.2 or higher)
   - not already up more than 300% in the last hour

   A coin that fails can be checked again for up to 30 minutes.
4. **Safety check (RugCheck).** The coin is rejected for good if any of these is true:
   - the creator can still mint new tokens or freeze wallets
   - it uses risky token extensions
   - RugCheck lists any "danger" risk
   - the top 10 holders own more than 30% (pool not counted)
   - less than 90% of the liquidity is locked or burned
   - insider wallet networks are found
5. **Buy:** 2% of the balance, with simulated 1% fees and price impact. At most 5 open trades. New buys stop for the day after a 10% loss.
6. **Exits:**
   - stop-loss at −35%
   - sell 50% of what's left at 2x, again at 5x, and again at 10x
   - after the first take-profit, a 30% trailing stop from the highest price
   - time stop: sell if the coin isn't up 10% after 45 minutes
   - emergency exit if liquidity falls 60%

Every check and every trade is saved in `memebot.db`. The paper balance and open trades are saved in `memebot_state.json`, so they survive a restart.

## The app

While the bot runs, open **http://127.0.0.1:8080** in a browser on the same device. It shows your balance and chart, open trades (with a Sell button), coins being checked, rejections, history and all settings. Pause/Resume stops or restarts new buys. The app only listens on this device, so nobody else on your network can reach it.

## Easy setup

See **START HERE.txt** for Android, Windows and Mac steps. The bot uses only Python's built-in tools, so nothing else needs installing.

## Manual setup (optional)

With Python 3.9 or newer installed:

```bash
cd memebot
cp .env.example .env
python bot.py
```

## See results

```bash
python report.py
```

This shows trades, win rate, average win and loss, total P&L, why trades closed, and the most common reasons coins were rejected.

## Telegram alerts (optional)

1. In Telegram, message **@BotFather**, send `/newbot`, and copy the token.
2. Send any message to your new bot, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy the `chat.id` number.
3. Put both in `.env` as `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.

## Tuning

Every rule is a setting in `.env` (see `.env.example`). Change one thing at a time and compare `report.py` results over at least a few days.

## Tests

```bash
pip install pytest websockets   # test tools only, not needed to run the bot
python -m pytest -q tests
```

## Before going live (not in this version)

- Paper results stay positive after fees over 200+ trades.
- A separate hot wallet holding only trading money; key kept in `.env`, never shared.
- Execution through the Jupiter Swap API with tight slippage and MEV protection.


## Strategies

Eight paper strategies run side by side, each with its own account: Survivor momentum (Pump.fun graduates 5-20 minutes old, above $160k and rising, +20%/-15%), Short big meme coins (Hyperliquid futures, no leverage), Launch scalper (waits up to 60 s after launch for buying to pick up, then +14%/-21%, out after 5 minutes), Launch survivors (waits 60 s, skips dumps and serial launchers, trailing stop 25% below the peak once up 20%, -20% stop, out after 10 minutes), Launch momentum (buys 1-5 minute old coins with 19-80 SOL in the curve and strong recent buying, +8%/-18%, out after 6 minutes) Research checklist (1-3 minute old coins with 19-80 SOL in the curve and strong buying, first-time creators who bought 0.3-2 SOL, a Telegram/X/website link, 0.3+ SOL per trade so not bot-driven, no bundled launch, and a book pattern; out after 10 minutes), Meme futures, book patterns (Hyperliquid meme coin futures, long or short on the book's patterns; replays a month of 15-minute candles every 12 hours and trades only the side and exits that made money on the newest part of that month, 1x), and Launch sniper learned (follows a rule only once it has made money on newer launches it was not chosen on). Launch costs are 2.25% per side (Pump.fun's 1.25% fee plus a tip) on top of price impact. Every strategy follows the rules of "Candlesticks, Fibonacci, and Chart Pattern Trading Tools" (Fischer & Fischer): it only buys (or shorts) when one of the book's setups is on the chart: a 38.2/50/61.8% Fibonacci correction with the book's entry rule (break of the previous 1-3 candle highs), a candlestick reversal (engulfing, piercing, morning star, hammer, harami, belt-hold) inside a Fibonacci correction, or a 3-point chart pattern (three rising valleys, double bottom; three falling peaks, double top for shorts). A bearish candlestick vetoes a buy. Launch coins use 10-second candles from the bot's own price reads, graduates use GeckoTerminal 1-minute candles, shorts use Hyperliquid 15-minute candles. The PHI-ellipse is proprietary and not used. Turn this off in Settings (BOOK_RULES=0). New Pump.fun coins cannot be shorted: nobody lends them and they have no futures.
