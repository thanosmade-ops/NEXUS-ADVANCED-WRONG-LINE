# NEXUS — ADVANCED WRONG LINE ENGINE

Football + basketball odds comparison scanner. Runs on GitHub Actions and sends Telegram alerts.

## Important limitations (read before use)

- This is a working starter scanner, not a guaranteed source of profitable bets.
- Odds availability depends on the provider plan, sport, region, bookmaker and market.
- The free tier of an odds provider may not include live odds, Pinnacle, Stoiximan, volume or every league.
- This build uses The Odds API's standard odds endpoint. It compares bookmakers returned by the API; it does **not** invent Stoiximan or Pinnacle prices.
- The current implementation calculates a de-vigged market consensus from the available bookmakers. It does not claim true traded volume.
- The six scanner concepts are represented by value/price comparison, line-aware market grouping, movement between runs, stale-history groundwork, market coverage checks and multi-book verification. Dedicated exchange volume and full historical line settlement require additional data feeds.

## Setup

1. Create a free API key at https://the-odds-api.com/.
2. Create a Telegram bot with BotFather and add it as an administrator to your channel.
3. In this GitHub repository open Settings → Secrets and variables → Actions → New repository secret.
4. Add:
   - `ODDS_API_KEY`
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID` (for a public channel, commonly `@your_channel_username`)
5. Optional repository variables under Settings → Secrets and variables → Actions → Variables:
   - `SPORT_KEYS` = `soccer_epl,basketball_nba`
   - `ODDS_REGIONS` = `eu,uk`
   - `MIN_EDGE_PERCENT` = `8`
   - `MIN_BOOKMAKERS` = `3`
   - `MAX_ALERTS_PER_RUN` = `10`
6. Open Actions → NEXUS ADVANCED WRONG LINE ENGINE → Run workflow.

## Files

- `main.py`: odds retrieval, market comparison, alerts and persistent snapshots.
- `.github/workflows/nexus.yml`: scheduled GitHub Actions runner.
- `requirements.txt`: Python dependency.
- `.env.example`: variable names only; never commit real tokens.

## How the edge is calculated

For each bookmaker, the scanner removes the bookmaker margin from the outcomes in a market. It takes the median implied probability across available bookmakers, then compares the best listed price with that consensus. An alert is only considered when at least `MIN_BOOKMAKERS` books quote the market and the estimated edge exceeds `MIN_EDGE_PERCENT`.

This is a screening signal, not proof of a bookmaker error. Markets can differ in rules, timing, limits and settlement. Check the exact market and price at the bookmaker before placing any bet.

## Free operation

GitHub Actions has usage limits and API providers impose quotas. The schedule is every 15 minutes; change the cron expression in `.github/workflows/nexus.yml` if your API quota is small. A free API quota may be exhausted quickly if several sports are enabled. Do not expose secrets in code, logs, screenshots or a public repository.
