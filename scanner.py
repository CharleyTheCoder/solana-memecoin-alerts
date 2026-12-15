#!/usr/bin/env python3
"""Solana memecoin ALERT scanner (single-pass mode for GitHub Actions).

Alerts only: no trading, no wallets, no private keys.
The Telegram bot token is read from the TELEGRAM_BOT_TOKEN environment variable
only and is never written to disk or logs.
"""
import argparse
import html
import json
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
STATE_PATH = os.path.join(BASE, "state.json")
LOG_PATH = os.path.join(BASE, "scanner.log")

DS = "https://api.dexscreener.com"
RC = "https://api.rugcheck.xyz"
GT = "https://api.geckoterminal.com/api/v2"
UA = {"User-Agent": "memecoin-alert-scanner/1.0 (alerts only)", "Accept": "application/json"}
BONDING_CURVE_DEXES = {"pumpfun", "meteoradbc", "launchlab", "moonshot"}

log = logging.getLogger("scanner")


def setup_logging(verbose=False):
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = RotatingFileHandler(LOG_PATH, maxBytes=2_000_000, backupCount=3)
    fh.setFormatter(fmt)
    log.addHandler(fh)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        log.warning("could not read %s: %s (using default)", os.path.basename(path), e)
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def load_config():
    with open(CONFIG_PATH) as f:
        return json.load(f)


def load_state():
    st = load_json(STATE_PATH, {})
    st.setdefault("alerted", {})     # mint -> {"ts": epoch, "symbol": ...}
    st.setdefault("alert_times", []) # epochs of sent alerts (rolling 1h cap)
    st.setdefault("checked", {})     # mint -> epoch of last RugCheck lookup (cooldown)
    return st


# ---------------------------------------------------------------- HTTP
class Http:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update(UA)

    def get_json(self, url, params=None, retries=3, timeout=20):
        delay = 2
        for attempt in range(retries + 1):
            try:
                r = self.s.get(url, params=params, timeout=timeout)
                if r.status_code == 429 or r.status_code >= 500:
                    ra = r.headers.get("Retry-After")
                    wait = min(float(ra), 60) if ra and ra.replace(".", "").isdigit() else delay
                    log.warning("HTTP %s from %s; retry in %.0fs", r.status_code, url.split("?")[0], wait)
                    if attempt < retries:
                        time.sleep(wait)
                        delay *= 2
                        continue
                    return None
                if r.status_code == 404:
                    return None
                if r.status_code != 200:
                    log.warning("HTTP %s from %s", r.status_code, url.split("?")[0])
                    return None
                return r.json()
            except (requests.RequestException, ValueError) as e:
                log.warning("request error for %s: %s", url.split("?")[0], type(e).__name__)
                if attempt < retries:
                    time.sleep(delay)
                    delay *= 2
        return None


# ---------------------------------------------------------------- discovery
def discover(http, cfg):
    src = cfg.get("sources", {})
    found = {}  # mint -> set(source names)

    def add(mint, source):
        if mint:
            found.setdefault(mint, set()).add(source)

    ds_lists = [
        ("dexscreener_token_profiles_latest", "/token-profiles/latest/v1"),
        ("dexscreener_token_boosts_latest", "/token-boosts/latest/v1"),
        ("dexscreener_token_boosts_top", "/token-boosts/top/v1"),
        ("dexscreener_community_takeovers_latest", "/community-takeovers/latest/v1"),
    ]
    for key, path in ds_lists:
        if not src.get(key, True):
            continue
        data = http.get_json(DS + path)
        if isinstance(data, list):
            for x in data:
                if isinstance(x, dict) and x.get("chainId") == "solana":
                    add(x.get("tokenAddress"), key)
        time.sleep(0.3)

    def gt_pools(data, source):
        if not isinstance(data, dict):
            return
        for p in data.get("data") or []:
            bt = (((p.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id") or ""
            if bt.startswith("solana_"):
                add(bt[len("solana_"):], source)

    if src.get("geckoterminal_trending_pools_1h", True):
        gt_pools(http.get_json(GT + "/networks/solana/trending_pools", {"duration": "1h"}), "geckoterminal_trending")
        time.sleep(1.5)
    pages = int(src.get("geckoterminal_new_pools_pages", 0) or 0)
    for pg in range(1, pages + 1):
        gt_pools(http.get_json(GT + "/networks/solana/new_pools", {"page": pg}), "geckoterminal_new_pools")
        time.sleep(2.0)
    return found


def fetch_pairs(http, mints):
    """mint -> list of DexScreener pairs (all pools for the token), or None on failure."""
    out = {}
    for m in mints:
        data = http.get_json(DS + "/token-pairs/v1/solana/" + m)
        if isinstance(data, dict):
            data = data.get("pairs")
        out[m] = data if isinstance(data, list) else None
        time.sleep(0.25)
    return out


def best_pair(mint, pairs):
    cands = [p for p in pairs or []
             if p.get("chainId") == "solana" and (p.get("baseToken") or {}).get("address") == mint]
    if not cands:
        return None
    return max(cands, key=lambda p: fnum((p.get("liquidity") or {}).get("usd")))


# ---------------------------------------------------------------- filters
def fnum(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def market_checks(pair, f, now_ms):
    """Filters that only need DexScreener data. Returns (failed_reasons, info)."""
    fails = []
    liq = fnum((pair.get("liquidity") or {}).get("usd"))
    created = pair.get("pairCreatedAt")
    age_h = (now_ms - created) / 3.6e6 if created else None
    vol = pair.get("volume") or {}
    tx = pair.get("txns") or {}
    h1 = tx.get("h1") or {}
    m5 = tx.get("m5") or {}
    info = {
        "liquidity": liq,
        "age_h": age_h,
        "dex": pair.get("dexId"),
        "pair": pair.get("pairAddress"),
        "vol_h1": fnum(vol.get("h1")),
        "vol_m5": fnum(vol.get("m5")),
        "buys_h1": int(h1.get("buys") or 0),
        "sells_h1": int(h1.get("sells") or 0),
        "buys_m5": int(m5.get("buys") or 0),
        "sells_m5": int(m5.get("sells") or 0),
    }
    if f.get("exclude_bonding_curve_pairs", True) and pair.get("dexId") in BONDING_CURVE_DEXES:
        fails.append("still on bonding curve (%s)" % pair.get("dexId"))
    max_age = fnum(f.get("max_pair_age_hours", 24))
    min_age_m = fnum(f.get("min_pair_age_minutes", 0))
    if age_h is None:
        fails.append("pair age unknown")
    else:
        if age_h >= max_age:
            fails.append("age %.1fh >= %gh" % (age_h, max_age))
        if age_h * 60 < min_age_m:
            fails.append("age %.0fm < %gm" % (age_h * 60, min_age_m))
    min_liq = fnum(f.get("min_liquidity_usd", 20000))
    if liq < min_liq:
        fails.append("liquidity $%s < $%s" % (format(liq, ",.0f"), format(min_liq, ",.0f")))

    v = f.get("volume", {})
    b, s = info["buys_h1"], info["sells_h1"]
    tx_h1 = b + s
    tx_m5 = info["buys_m5"] + info["sells_m5"]
    ratio = b / s if s else float(b)
    info["bs_ratio_h1"] = ratio
    min_vol = fnum(v.get("min_h1_volume_usd", 10000))
    if info["vol_h1"] < min_vol:
        fails.append("1h volume $%s < $%s" % (format(info["vol_h1"], ",.0f"), format(min_vol, ",.0f")))
    if tx_h1 < int(v.get("min_h1_txns", 50)):
        fails.append("1h txns %d < %s" % (tx_h1, v.get("min_h1_txns", 50)))
    min_ratio = fnum(v.get("min_buy_sell_ratio_h1", 1.2))
    if ratio < min_ratio:
        fails.append("1h buy/sell ratio %.2f < %g" % (ratio, min_ratio))
    if tx_m5 < int(v.get("min_m5_txns", 5)):
        fails.append("5m txns %d < %s" % (tx_m5, v.get("min_m5_txns", 5)))
    if v.get("require_rising_activity", True):
        factor = fnum(v.get("rising_activity_factor", 1.0), 1.0)
        # last-5-minute rate vs average 5-minute rate over the preceding 55 minutes
        prev_tx_rate = max(tx_h1 - tx_m5, 0) / 11.0
        prev_vol_rate = max(info["vol_h1"] - info["vol_m5"], 0) / 11.0
        # "rising" = txn count in the last 5m is at least rising_activity_factor x the
        # average 5-minute txn count over the preceding 55 minutes of the hour.
        info["rising"] = tx_m5 >= factor * prev_tx_rate
        if not info["rising"]:
            fails.append("txns not rising (5m txns %d vs prior avg/5m %.1f, need >= %.2fx)"
                         % (tx_m5, prev_tx_rate, factor))
    return fails, info


EXCLUDED_HOLDER_TYPES = {"AMM", "LOCKER", "BURN"}


def safety_checks(rep, pair_addr, f):
    fails = []
    tok = rep.get("token") or {}
    mint_auth = rep.get("mintAuthority") or tok.get("mintAuthority")
    freeze_auth = rep.get("freezeAuthority") or tok.get("freezeAuthority")
    info = {"mint_revoked": not mint_auth, "freeze_revoked": not freeze_auth,
            "score": rep.get("score"), "score_norm": rep.get("score_normalised")}
    if f.get("require_mint_authority_revoked", True) and mint_auth:
        fails.append("mint authority NOT revoked")
    if f.get("require_freeze_authority_revoked", True) and freeze_auth:
        fails.append("freeze authority NOT revoked")
    if f.get("reject_if_rugged", True) and rep.get("rugged"):
        fails.append("RugCheck flags token as rugged")

    markets = rep.get("markets") or []
    mk = next((m for m in markets if m.get("pubkey") == pair_addr), None)
    lp_pct = (mk.get("lp") or {}).get("lpLockedPct") if mk is not None else None
    info["lp_locked_pct"] = lp_pct
    info["lp_market_type"] = (mk or {}).get("marketType")
    min_lp = fnum(f.get("min_lp_locked_or_burned_pct", 90))
    if lp_pct is None:
        fails.append("LP lock status unknown for main pair")
    elif fnum(lp_pct) < min_lp:
        fails.append("LP locked/burned %.1f%% < %.0f%%" % (fnum(lp_pct), min_lp))

    known = rep.get("knownAccounts") or {}
    pool_keys = set(m.get("pubkey") for m in markets)
    holders = []
    excluded = 0
    for h in rep.get("topHolders") or []:
        k = known.get(h.get("owner")) or known.get(h.get("address")) or {}
        is_pool = (k.get("type") in EXCLUDED_HOLDER_TYPES or h.get("owner") in pool_keys
                   or h.get("address") in pool_keys)
        if f.get("exclude_pool_accounts_from_top10", True) and is_pool:
            excluded += 1
            continue
        holders.append(fnum(h.get("pct")))
    top10 = sum(holders[:10]) if holders else None
    info["top10_pct"] = top10
    info["top10_excluded_pools"] = excluded
    max_t10 = fnum(f.get("max_top10_holders_pct", 30))
    if top10 is None:
        fails.append("holder data unavailable")
    elif top10 >= max_t10:
        fails.append("top10 holders %.1f%% >= %.0f%%" % (top10, max_t10))

    risks = rep.get("risks") or []
    dangers = [r.get("name") for r in risks if str(r.get("level", "")).lower() in ("danger", "critical")]
    info["risks"] = [(r.get("name"), r.get("level")) for r in risks]
    info["dangers"] = dangers
    if f.get("reject_rugcheck_danger_risks", True) and dangers:
        fails.append("RugCheck danger risk: " + ", ".join(str(d) for d in dangers))
    mx = f.get("max_rugcheck_score_normalised")
    if mx is not None and rep.get("score_normalised") is not None and fnum(rep.get("score_normalised")) > fnum(mx):
        fails.append("RugCheck score %s > %s" % (rep.get("score_normalised"), mx))
    return fails, info


# ---------------------------------------------------------------- telegram
def tg_send(text, chat_id, reply_markup=None):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        log.error("TELEGRAM_BOT_TOKEN not set in environment; cannot send")
        return False
    url = "https://api.telegram.org/bot" + token + "/sendMessage"
    for attempt in range(3):
        try:
            payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                       "disable_web_page_preview": True}
            if reply_markup:
                payload["reply_markup"] = reply_markup
            r = requests.post(url, json=payload, timeout=20)
            try:
                body = r.json()
            except ValueError:
                body = {}
            if r.status_code == 200 and body.get("ok"):
                return True
            desc = str(body.get("description", ""))[:200].replace(token, "[redacted]")
            log.warning("telegram send failed: HTTP %s %s", r.status_code, desc)
            if r.status_code == 429:
                time.sleep(min(int((body.get("parameters") or {}).get("retry_after", 5)), 60))
                continue
            if r.status_code < 500:
                return False
        except requests.RequestException as e:
            # never log the exception text: it can contain the request URL (with token)
            log.warning("telegram send error: %s", type(e).__name__)
        time.sleep(3 * (attempt + 1))
    return False


def fmt_usd(x):
    x = fnum(x)
    if x >= 1e9:
        return "$%.2fB" % (x / 1e9)
    if x >= 1e6:
        return "$%.2fM" % (x / 1e6)
    if x >= 1e3:
        return "$%.1fK" % (x / 1e3)
    return "$%.2f" % x


def fmt_price(x):
    x = fnum(x)
    if x == 0:
        return "n/a"
    if x >= 1:
        return "$%s" % format(x, ",.4f")
    return ("$%.10f" % x).rstrip("0")


def fmt_age(h):
    if h is None:
        return "n/a"
    if h < 1:
        return "%.0fm" % (h * 60)
    return "%.1fh" % h


def fomo_url(mint):
    """Fomo token page for a Solana mint (no referral code)."""
    return "https://fomo.family/tokens/solana/" + str(mint)


def fomo_keyboard(mint):
    """Inline keyboard with a single 'Buy on Fomo' URL button."""
    return {"inline_keyboard": [[{"text": "🟢 Buy on Fomo", "url": fomo_url(mint)}]]}


def build_alert(c, header="🚨 <b>Solana memecoin alert</b>"):
    p = c["pair_obj"]
    i = c["info"]
    s = c["safety"]
    mint = c["mint"]
    name = html.escape((p.get("baseToken") or {}).get("name") or "?")
    sym = html.escape((p.get("baseToken") or {}).get("symbol") or "?")
    mc, fdv = p.get("marketCap"), p.get("fdv")
    lp, t10 = s.get("lp_locked_pct"), s.get("top10_pct")
    warns = [str(n) for n, lvl in s.get("risks", []) if str(lvl).lower() not in ("danger", "critical")]
    lines = [
        header,
        "<b>%s</b> ($%s)" % (name, sym),
        "Mint: <code>%s</code>" % html.escape(mint),
        '<a href="%s"><b>🟢 Buy on Fomo</b></a>' % html.escape(fomo_url(mint)),
        "Price: %s" % fmt_price(p.get("priceUsd")),
        "Market cap: %s | FDV: %s" % (fmt_usd(mc) if mc else "n/a", fmt_usd(fdv) if fdv else "n/a"),
        "Liquidity: %s (%s)" % (fmt_usd(i["liquidity"]), html.escape(str(i["dex"]))),
        "Pair age: %s" % fmt_age(i["age_h"]),
        "1h volume: %s | 1h buys/sells: %d/%d (ratio %.2f)" % (fmt_usd(i["vol_h1"]), i["buys_h1"], i["sells_h1"], i["bs_ratio_h1"]),
        "5m buys/sells: %d/%d | 5m volume: %s" % (i["buys_m5"], i["sells_m5"], fmt_usd(i["vol_m5"])),
        "",
        "<b>Safety checks passed</b>",
        "✅ Mint authority revoked" if s.get("mint_revoked") else "❌ Mint authority active",
        "✅ Freeze authority revoked" if s.get("freeze_revoked") else "❌ Freeze authority active",
        "✅ LP locked/burned: %.1f%%" % fnum(lp) if lp is not None else "LP locked: unknown",
        ("✅ Top 10 holders: %.1f%% (pool/LP accounts excluded)" % t10 if t10 is not None else "Top 10 holders: n/a"),
        "RugCheck score: %s (normalised, lower = safer)" % s.get("score_norm")
        + ("; warnings: " + html.escape(", ".join(warns)) if warns else "; no danger risks"),
        "",
        '<a href="%s"><b>🟢 Buy on Fomo</b></a> | ' % html.escape(fomo_url(mint))
        + '<a href="https://dexscreener.com/solana/%s">DexScreener</a> | ' % html.escape(str(i["pair"]))
        + '<a href="https://rugcheck.xyz/tokens/%s">RugCheck</a> | ' % html.escape(mint)
        + '<a href="https://solscan.io/token/%s">Solscan</a>' % html.escape(mint),
        "",
        "Not financial advice, DYOR",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- scan
def scan(cfg, state, persist_state=False, dry_run=True):
    http = Http()
    f = cfg.get("filters", {})
    now = time.time()
    now_ms = now * 1000
    found = discover(http, cfg)
    log.info("discovered %d unique Solana candidate mints", len(found))

    todo = [m for m in found if m not in state["alerted"]]
    if len(todo) < len(found):
        log.info("skipping %d already-alerted mints", len(found) - len(todo))

    pairs_by_mint = fetch_pairs(http, todo)
    results = []
    cooldown = fnum(cfg.get("recheck_cooldown_minutes", 10)) * 60
    rc_budget = int(cfg.get("max_rugcheck_lookups_per_scan", 40))
    for m in todo:
        pairs = pairs_by_mint.get(m)
        entry = {"mint": m, "sources": sorted(found[m])}
        results.append(entry)
        if pairs is None:
            entry.update(status="error", symbol="?", fails=["DexScreener pair lookup failed"])
            continue
        p = best_pair(m, pairs)
        if p is None:
            entry.update(status="fail", symbol="?", fails=["no Solana pair with token as base"])
            continue
        entry["pair_obj"] = p
        entry["symbol"] = (p.get("baseToken") or {}).get("symbol") or "?"
        fails, info = market_checks(p, f, now_ms)
        entry["info"] = info
        if fails:
            entry.update(status="fail", fails=fails, stage="market")
            continue
        last = state["checked"].get(m)
        if not dry_run and last and now - last < cooldown:
            entry.update(status="cooldown", fails=["passed market filters recently; RugCheck recheck cooldown"])
            continue
        if rc_budget <= 0:
            entry.update(status="deferred", fails=["RugCheck lookup budget for this scan exhausted"])
            continue
        rc_budget -= 1
        rep = http.get_json(RC + "/v1/tokens/" + m + "/report", retries=3, timeout=30)
        state["checked"][m] = time.time()
        time.sleep(0.6)
        if not isinstance(rep, dict) or not rep.get("mint"):
            entry.update(status="error", fails=["RugCheck report unavailable"])
            continue
        sfails, sinfo = safety_checks(rep, info["pair"], f)
        entry["safety"] = sinfo
        if sfails:
            entry.update(status="fail", fails=sfails, stage="safety")
        else:
            entry.update(status="pass", fails=[])

    state["checked"] = {k: v for k, v in state["checked"].items() if now - v < 2 * 86400}
    if persist_state:
        save_json(STATE_PATH, state)
    return results


def rank_key(c):
    i = c.get("info") or {}
    return (i.get("vol_h1", 0), i.get("bs_ratio_h1", 0))


def print_report(results):
    order = {"pass": 0, "fail": 1, "cooldown": 2, "deferred": 3, "error": 4}
    rs = sorted(results, key=lambda r: (order.get(r["status"], 9),
                                        0 if r.get("stage") != "market" else 1, -rank_key(r)[0]))
    counts = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    print("\n=== Scan results: %d candidates evaluated | " % len(results)
          + ", ".join("%s=%d" % (k, v) for k, v in sorted(counts.items())) + " ===")
    for r in rs:
        i = r.get("info") or {}
        s = r.get("safety") or {}
        line = "[%-8s] %-12s %s" % (r["status"].upper(), str(r.get("symbol", "?"))[:12], r["mint"])
        if i:
            line += " | %s liq=$%s age=%s v1h=$%s b/s=%s/%s" % (
                i.get("dex"), format(i.get("liquidity", 0), ",.0f"), fmt_age(i.get("age_h")),
                format(i.get("vol_h1", 0), ",.0f"), i.get("buys_h1"), i.get("sells_h1"))
        if s:
            lp, t10 = s.get("lp_locked_pct"), s.get("top10_pct")
            line += " | mint=%s freeze=%s LP=%s top10=%s rcScore=%s" % (
                "rev" if s.get("mint_revoked") else "ACTIVE",
                "rev" if s.get("freeze_revoked") else "ACTIVE",
                "?" if lp is None else "%.0f%%" % lp,
                "?" if t10 is None else "%.1f%%" % t10, s.get("score_norm"))
        print(line)
        if r.get("fails"):
            print("           -> " + "; ".join(r["fails"]))
    return counts


def get_chat_id(cfg):
    """Chat id from TELEGRAM_CHAT_ID env (GitHub secret), falling back to config."""
    return str(os.environ.get("TELEGRAM_CHAT_ID") or cfg.get("telegram_chat_id") or "").strip()


# ---------------------------------------------------------------- daemon
def alerts_last_hour(state):
    cutoff = time.time() - 3600
    state["alert_times"] = [t for t in state["alert_times"] if t > cutoff]
    return len(state["alert_times"])


def run_once(dry_run=False):
    """Single scan pass (GitHub Actions mode).

    Live mode sends a Telegram alert for every token that passes all filters and
    has not been alerted before, respecting the rolling hourly cap, then saves
    state.json (committed back to the repo by the workflow).
    Dry-run mode prints results only and never sends or writes state.
    Returns process exit code.
    """
    cfg = load_config()
    state = load_state()
    results = scan(cfg, state, persist_state=False, dry_run=dry_run)
    counts = print_report(results)
    passing = sorted([r for r in results if r["status"] == "pass"], key=rank_key, reverse=True)
    evaluated = len(results)
    if dry_run:
        log.info("dry-run scan: %d evaluated, %d passed", evaluated, len(passing))
        print("SUMMARY evaluated=%d passed=%d alerts_sent=0 mode=dry-run" % (evaluated, len(passing)))
        return 0

    chat_id = get_chat_id(cfg)
    if not os.environ.get("TELEGRAM_BOT_TOKEN") or not chat_id:
        log.error("TELEGRAM_BOT_TOKEN and/or chat id (TELEGRAM_CHAT_ID) missing; cannot send alerts")
        return 2
    cap = int(cfg.get("max_alerts_per_hour", 10))
    sent = 0
    failed = 0
    held = 0
    for c in passing:
        if c["mint"] in state["alerted"]:
            continue
        if alerts_last_hour(state) >= cap:
            held += 1
            log.info("hourly alert cap (%d) reached; holding %s %s for a later run", cap, c["symbol"], c["mint"])
            continue
        if tg_send(build_alert(c), chat_id, fomo_keyboard(c["mint"])):
            state["alerted"][c["mint"]] = {"ts": time.time(), "symbol": c["symbol"]}
            state["alert_times"].append(time.time())
            sent += 1
            log.info("ALERT sent: %s %s", c["symbol"], c["mint"])
        else:
            failed += 1
            log.warning("alert NOT sent for %s %s; will retry next run", c["symbol"], c["mint"])
        time.sleep(1.2)
    alerts_last_hour(state)  # prune old timestamps
    save_json(STATE_PATH, state)
    log.info("scan done: %d evaluated, %d passed, %d alerts sent, %d held by cap, %d send failures",
             evaluated, len(passing), sent, held, failed)
    print("SUMMARY evaluated=%d passed=%d alerts_sent=%d held_by_cap=%d send_failures=%d"
          % (evaluated, len(passing), sent, held, failed))
    return 1 if failed else 0


def send_test():
    """Send ONE real message: best passing candidate, else a 'scanner live' message."""
    cfg = load_config()
    chat_id = get_chat_id(cfg)
    state = load_state()
    results = scan(cfg, state, persist_state=True, dry_run=True)
    print_report(results)
    passing = sorted([r for r in results if r["status"] == "pass" and r["mint"] not in state["alerted"]],
                     key=rank_key, reverse=True)
    if passing:
        c = passing[0]
        ok = tg_send(build_alert(c, header="🧪 <b>TEST ALERT</b> (scanner test: best current candidate)"), chat_id,
                     fomo_keyboard(c["mint"]))
        if ok:
            state["alerted"][c["mint"]] = {"ts": time.time(), "symbol": c["symbol"], "test": True}
            state["alert_times"].append(time.time())
            save_json(STATE_PATH, state)
        log.info("test alert for %s %s sent=%s", c["symbol"], c["mint"], ok)
        print("TEST_ALERT candidate=%s %s sent=%s" % (c["symbol"], c["mint"], ok))
    else:
        f = cfg.get("filters", {})
        v = f.get("volume", {})
        text = ("✅ <b>Solana memecoin scanner is live</b>\n"
                "No token passes all filters right now, so this is a status message.\n\n"
                "<b>Filters</b>\n"
                "• Solana only, pair age %s min – %s h\n"
                "• Liquidity ≥ %s\n"
                "• Mint &amp; freeze authority revoked\n"
                "• LP locked/burned ≥ %s%%\n"
                "• Top 10 holders &lt; %s%% (pools excluded)\n"
                "• 1h vol ≥ %s, ≥ %s txns, buys/sells ≥ %s, activity rising\n"
                "• No RugCheck danger-level risks\n\n"
                "Checked %d candidates this scan. You'll get an alert here when one passes.\n\n"
                "Not financial advice, DYOR") % (
            f.get("min_pair_age_minutes", 0), f.get("max_pair_age_hours"), fmt_usd(f.get("min_liquidity_usd")),
            f.get("min_lp_locked_or_burned_pct"), f.get("max_top10_holders_pct"),
            fmt_usd(v.get("min_h1_volume_usd")), v.get("min_h1_txns"), v.get("min_buy_sell_ratio_h1"),
            len(results))
        ok = tg_send(text, chat_id)
        log.info("live status message sent=%s", ok)
        print("TEST_ALERT candidate=none sent=%s" % ok)


def main():
    ap = argparse.ArgumentParser(description="Solana memecoin alert scanner (alerts only)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--once", action="store_true",
                   help="one live scan pass: send alerts for passing tokens, update state.json (GitHub Actions)")
    g.add_argument("--dry-run", action="store_true", help="one scan pass, print results, no Telegram, no state writes")
    g.add_argument("--send-test", action="store_true", help="one scan, then send ONE real Telegram message")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    setup_logging(a.verbose)
    if a.once:
        sys.exit(run_once(dry_run=False))
    elif a.send_test:
        send_test()
    else:
        run_once(dry_run=True)


if __name__ == "__main__":
    main()
