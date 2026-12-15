# Solana memecoin alerts (GitHub Actions)

Scanner for new Solana memecoins that sends Telegram alerts, plus an optional real-money auto-trader (`trader.py`, see "Auto-trader" below). The trading wallet key lives only in GitHub secrets, never in this repo.

Every ~5 minutes GitHub Actions runs one scan pass (`python3 scanner.py --once`).
Tokens that pass all filters and were never alerted before are sent to Telegram.
`state.json` (alerted mints + recent alert timestamps) is committed back to this repo
so dedupe and the 10-alerts/hour cap persist across runs.

## Secrets (repo Settings → Secrets and variables → Actions)
| Secret | Purpose |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Telegram bot token (never stored in the repo) |
| `TELEGRAM_CHAT_ID` | Chat that receives alerts |

## Schedule and delays
```yaml
schedule:
  - cron: '*/5 * * * *'
workflow_dispatch:
```
GitHub may delay scheduled runs (sometimes by many minutes, especially at busy times),
and occasionally skip some. That is expected for free scheduled workflows.
Runs are serialized with a `concurrency` group (`cancel-in-progress: false`).

## Keepalive (60-day rule)
GitHub automatically **disables scheduled workflows in public repositories after 60 days
with no repository activity**. State commits count as activity only when they actually
happen (state only changes when a token is alerted or hourly-cap timestamps are pruned).
To be safe, the workflow updates `heartbeat.txt` with the current UTC date **once per day**,
and commits it together with the state. This keeps the repo active even if no alerts fire.
If the schedule ever does get disabled, re-enable it on the Actions tab or run it manually
with "Run workflow".

## Local use
```bash
pip install -r requirements.txt
python3 scanner.py --dry-run    # one scan, prints pass/fail reasons, sends nothing
TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=... python3 scanner.py --once   # one live pass
```

## Data sources (free, public, no keys)
- DexScreener discovery: `https://api.dexscreener.com/token-profiles/latest/v1`,
  `/token-boosts/latest/v1`, `/token-boosts/top/v1`, `/community-takeovers/latest/v1`
- GeckoTerminal discovery: `https://api.geckoterminal.com/api/v2/networks/solana/trending_pools?duration=1h`
  and `/networks/solana/new_pools?page=N`
- DexScreener pair data: `https://api.dexscreener.com/token-pairs/v1/solana/{mint}`
  (all pools; the highest-liquidity pool where the token is the base token is used)
- RugCheck safety: `https://api.rugcheck.xyz/v1/tokens/{mint}/report`

## config.json fields
| Field | Default | Meaning |
|---|---|---|
| `poll_interval_seconds` | 150 | Only used by the old box daemon; Actions uses the cron schedule |
| `max_alerts_per_hour` | 10 | Spam cap: max alerts in any rolling 60 min (timestamps kept in state.json) |
| `recheck_cooldown_minutes` | 10 | A token that passed market filters is re-checked on RugCheck at most once per this many minutes within a run's state |
| `max_rugcheck_lookups_per_scan` | 40 | Max RugCheck report calls per scan |
| `sources.*` | true | Enable/disable each discovery source; `geckoterminal_new_pools_pages` = pages of new pools (0 disables) |
| `filters.max_pair_age_hours` | 24 | Main pair must be younger than this |
| `filters.min_pair_age_minutes` | 5 | Skip brand-new pairs younger than this |
| `filters.min_liquidity_usd` | 20000 | Minimum liquidity of the main pair |
| `filters.exclude_bonding_curve_pairs` | true | Skip tokens still on a launchpad bonding curve (pumpfun, meteoradbc, ...) |
| `filters.require_mint_authority_revoked` | true | Mint authority must be null |
| `filters.require_freeze_authority_revoked` | true | Freeze authority must be null |
| `filters.min_lp_locked_or_burned_pct` | 90 | RugCheck LP locked % of the main pair; unknown = fail |
| `filters.max_top10_holders_pct` | 30 | Top 10 holders must own less than this % |
| `filters.exclude_pool_accounts_from_top10` | true | Exclude AMM / LOCKER / BURN accounts before taking top 10 |
| `filters.reject_rugcheck_danger_risks` | true | Fail on any RugCheck risk with level `danger` |
| `filters.max_rugcheck_score_normalised` | null | Optional cap on RugCheck normalised score; null = disabled |
| `filters.reject_if_rugged` | true | Fail if RugCheck marks the token rugged |
| `filters.volume.min_h1_volume_usd` | 10000 | Minimum 1h volume |
| `filters.volume.min_h1_txns` | 50 | Minimum 1h buys + sells |
| `filters.volume.min_buy_sell_ratio_h1` | 1.2 | 1h buys / sells must be >= this |
| `filters.volume.min_m5_txns` | 5 | Minimum txns in the last 5 minutes |
| `filters.volume.require_rising_activity` | true | Enable the rising check |
| `filters.volume.rising_activity_factor` | 0.8 | Rising threshold |

### Volume rule ("volume picking up")
All must hold: 1h volume >= $10,000; 1h txns >= 50; 1h buys/sells >= 1.2; last-5-minute
txns >= 5; and last-5-minute txns >= 0.8 x the average 5-minute txn count over the
preceding 55 minutes of the hour.

## Alert format
Token name + $SYMBOL, mint, A bold "🟢 Buy on Fomo" link (https://fomo.family/tokens/solana/{mint}, no referral code) right under the mint and again as the first link in the links row, plus a "🟢 Buy on Fomo" inline keyboard button. Then price, market cap / FDV, liquidity, pair age, 1h volume, 1h and 5m buy/sell counts, safety checks (mint/freeze revoked, LP locked %, top-10 %), RugCheck score, links to DexScreener / RugCheck / Solscan, and "Not financial advice, DYOR".

## Auto-trader (real money)
`trader.py --run` runs in the same Actions job right after the scan. It trades from a
dedicated wallet whose secret key lives only in the `TRADER_PRIVATE_KEY` repo secret
(never in this repo). Deposit SOL to the wallet's public address to fund it.

- **Buys**: each token the scanner just alerted (alert < 30 min old, never considered
  before, never bought twice), after these checks: freeze authority null and no risky
  Token-2022 extensions (transfer fee/hook, permanent delegate...), a Jupiter buy quote
  with price impact <= 5%, and a round-trip quote (buy then sell back) losing <= 15%
  (honeypot / no-sell-route guard). Size 0.05 SOL, max 3 open positions, 0.02 SOL kept
  for fees. A buy is skipped (not retried later) if the wallet is short; a low-balance
  Telegram notice is sent at most once per UTC day.
- **Exits** (checked every run with a Jupiter quote for selling the real held amount):
  sell 50% at +50%, the rest at +100%, all at -30% (stop loss) or after 6 hours.
  Empty token accounts are closed afterwards to recover their rent.
- **Daily loss cap**: once net realized PnL for the UTC day reaches -0.3 SOL, no new buys
  until the next UTC day (exits keep running).
- **Execution**: Jupiter Swap API v1 (`https://lite-api.jup.ag/swap/v1/quote` and `/swap`;
  `https://api.jup.ag/swap/v1` if a `JUPITER_API_KEY` secret is set), 12% slippage,
  dynamic compute units, priority fee level `veryHigh` capped at 0.001 SOL. Transactions
  are signed locally, sent to `https://api.mainnet-beta.solana.com` (or the
  `SOLANA_RPC_URL` secret), and confirmed; actual SOL spent/received and tokens are read
  from the confirmed transaction. A failed swap is retried once.
- **State**: `trades.json` (positions, history, daily PnL), committed back each run.
- **Telegram**: every buy/sell (amounts, price, PnL, reason TP1/TP2/SL/TIME, Solscan +
  Fomo links), failures, and a daily summary when there is anything to report.
- All numbers live under `trader` in `config.json`.

### Controls
| What | How |
|---|---|
| Stop new buys (keep managing exits) | `gh variable set TRADING_ENABLED --body false -R CharleyTheCoder/solana-memecoin-alerts` |
| Resume buying | `gh variable set TRADING_ENABLED --body true -R CharleyTheCoder/solana-memecoin-alerts` |
| Panic: sell everything every run | `gh variable set TRADING_ENABLED --body panic -R CharleyTheCoder/solana-memecoin-alerts` |
| Sell all positions once | `gh workflow run trader-command.yml -f action=sell-all -R CharleyTheCoder/solana-memecoin-alerts` |
| Sell all + withdraw all SOL | `gh workflow run trader-command.yml -f action=withdraw -f to_address=YOUR_SOL_ADDRESS -R CharleyTheCoder/solana-memecoin-alerts` |

These can also be run from the repo's Actions tab ("Run workflow").

Tests: `python3 -m unittest test_trader -v`. Safe API check (builds and simulates a
BONK swap, never sends): `TRADER_PRIVATE_KEY=... python3 trader.py --test-build`.
