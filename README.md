# Solana memecoin alerts (GitHub Actions)

Alerts-only scanner for new Solana memecoins. **No trading, no wallets, no private keys.**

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
