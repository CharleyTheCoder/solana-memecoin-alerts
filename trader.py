#!/usr/bin/env python3
"""Solana memecoin AUTO-TRADER (real money) that runs after the alert scanner.

Buys tokens the scanner just alerted (after a round-trip sellability check), then
manages exits (TP1 / TP2 / stop loss / max hold) every run, with a daily loss cap.
Swaps go through the Jupiter swap API; transactions are signed locally and sent
to a Solana RPC.

Secrets come ONLY from environment variables and are never printed or written:
  TRADER_PRIVATE_KEY  base58 64-byte secret key of the trading wallet
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
  SOLANA_RPC_URL      optional RPC override (may contain an API key: never logged)
  JUPITER_API_KEY     optional; if set, api.jup.ag is used instead of lite-api.jup.ag
Control:
  TRADING_ENABLED     "true" = buys allowed; anything else = no buys (exits still run);
                      "panic" = sell every position this run.
  commands.json       one-shot command written by the trader-command workflow:
                      {"action": "sell-all"} or {"action": "withdraw", "to_address": "..."}

Modes:
  python3 trader.py --run          normal pass (GitHub Actions, after scanner.py --once)
  python3 trader.py --status       print wallet balance and positions (no trading)
  python3 trader.py --test-build   build+sign a Jupiter SOL->BONK swap and simulate it; NEVER sends
"""
import argparse
import base64
import json
import logging
import math
import os
import sys
import time
from datetime import datetime, timezone

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
STATE_PATH = os.path.join(BASE, "state.json")
TRADES_PATH = os.path.join(BASE, "trades.json")
COMMANDS_PATH = os.path.join(BASE, "commands.json")

SOL_MINT = "So11111111111111111111111111111111111111112"
BONK_MINT = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
DEFAULT_RPC = "https://api.mainnet-beta.solana.com"
LAMPORTS = 1_000_000_000
BAD_2022_EXTENSIONS = {"transferFeeConfig", "transferHook", "permanentDelegate", "nonTransferable",
                       "defaultAccountState", "pausableConfig"}

log = logging.getLogger("trader")

DEFAULT_TCFG = {
    "buy_size_sol": 0.05,
    "max_open_positions": 3,
    "fee_reserve_sol": 0.02,
    "slippage_bps": 1200,
    "max_price_impact_pct": 5.0,
    "max_roundtrip_loss_pct": 15.0,
    "take_profit_1_pct": 50.0,
    "take_profit_1_sell_fraction": 0.5,
    "take_profit_2_pct": 100.0,
    "stop_loss_pct": -30.0,
    "max_hold_hours": 6.0,
    "daily_loss_cap_sol": 0.3,
    "max_alert_age_minutes": 30,
    "priority_level": "veryHigh",
    "priority_fee_max_lamports": 1_000_000,
    "confirm_timeout_seconds": 90,
    "swap_attempts": 2,
    "close_empty_token_accounts": True,
    "daily_summary": True,
    "history_limit": 1000,
}


def setup_logging():
    log.setLevel(logging.INFO)
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(h)


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        log.warning("could not read %s: %s", os.path.basename(path), type(e).__name__)
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def load_tcfg():
    cfg = load_json(CONFIG_PATH, {})
    t = dict(DEFAULT_TCFG)
    t.update(cfg.get("trader", {}) or {})
    return t


def utc_day(ts=None):
    return datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc).strftime("%Y-%m-%d")


def sol(lamports):
    return (lamports or 0) / LAMPORTS


# ====================================================================== pure logic (unit tested)
def decide_exit(pos, pnl_pct, now, t):
    """Return (fraction_to_sell, reason) or (0, None). pnl_pct is % vs cost basis of held tokens."""
    if pnl_pct is not None:
        if pnl_pct <= t["stop_loss_pct"]:
            return 1.0, "SL"
        if pnl_pct >= t["take_profit_2_pct"]:
            return 1.0, "TP2"
    age_h = (now - pos["opened_ts"]) / 3600.0
    if age_h >= t["max_hold_hours"]:
        return 1.0, "TIME"
    if pnl_pct is not None and not pos.get("tp1_done") and pnl_pct >= t["take_profit_1_pct"]:
        return float(t["take_profit_1_sell_fraction"]), "TP1"
    return 0.0, None


def cost_basis_lamports(pos, raw_amount):
    """Swap cost (SOL actually swapped in) attributable to raw_amount tokens."""
    if not pos.get("raw_initial"):
        return 0
    return pos["swap_in_lamports"] * raw_amount / pos["raw_initial"]


def pnl_pct_from_quote(pos, raw_amount, quote_out_lamports):
    cb = cost_basis_lamports(pos, raw_amount)
    if cb <= 0 or quote_out_lamports is None:
        return None
    return (quote_out_lamports / cb - 1.0) * 100.0


def daily_realized(trades, day):
    return trades.get("daily", {}).get(day, {}).get("realized_pnl_sol", 0.0)


def buy_block_reason(trades, t, balance_lamports, now, trading_enabled):
    """None if a buy is allowed, else a short reason."""
    if trading_enabled != "true":
        return "trading disabled (TRADING_ENABLED=%s)" % (trading_enabled or "unset")
    if len(trades["positions"]) >= int(t["max_open_positions"]):
        return "max open positions (%d) reached" % int(t["max_open_positions"])
    if daily_realized(trades, utc_day(now)) <= -abs(float(t["daily_loss_cap_sol"])):
        return "daily loss cap hit (%.3f SOL)" % daily_realized(trades, utc_day(now))
    need = int(round((float(t["buy_size_sol"]) + float(t["fee_reserve_sol"])) * LAMPORTS))
    if balance_lamports is None:
        return "balance unknown (RPC error)"
    if balance_lamports < need:
        return "insufficient balance (%.4f SOL, need %.4f)" % (sol(balance_lamports), sol(need))
    return None


def candidates(state, trades, now, t):
    """Alerted mints (newest first) that the trader has never considered and are fresh."""
    out = []
    max_age = float(t["max_alert_age_minutes"]) * 60
    for mint, a in (state.get("alerted") or {}).items():
        if mint in trades["considered"] or mint in trades["positions"]:
            continue
        if a.get("test"):
            continue
        ts = float(a.get("ts") or 0)
        if now - ts > max_age:
            continue
        out.append((ts, mint, a.get("symbol") or "?"))
    out.sort(reverse=True)
    return [(m, s) for _, m, s in out]


def token_delta_from_meta(meta, owner, mint):
    def tot(lst):
        n, dec = 0, None
        for b in lst or []:
            if b.get("owner") == owner and b.get("mint") == mint:
                n += int(b["uiTokenAmount"]["amount"])
                dec = b["uiTokenAmount"].get("decimals")
        return n, dec
    pre, d1 = tot(meta.get("preTokenBalances"))
    post, d2 = tot(meta.get("postTokenBalances"))
    return post - pre, (d2 if d2 is not None else d1)


def sol_delta_from_tx(tx, owner):
    keys = tx["transaction"]["message"]["accountKeys"]
    keys = [k["pubkey"] if isinstance(k, dict) else k for k in keys]
    i = keys.index(owner)
    return tx["meta"]["postBalances"][i] - tx["meta"]["preBalances"][i]


# ====================================================================== I/O
class Rpc:
    def __init__(self, url):
        self.url = url
        self.s = requests.Session()

    def call(self, method, params=None, retries=3):
        delay = 1.5
        for attempt in range(retries + 1):
            try:
                r = self.s.post(self.url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []},
                                timeout=30)
                if r.status_code == 429 or r.status_code >= 500:
                    raise RuntimeError("HTTP %s" % r.status_code)
                body = r.json()
                if "error" in body:
                    return {"__error__": body["error"]}
                return body.get("result")
            except Exception as e:
                # never log the exception text: the RPC URL may contain an API key
                log.warning("rpc %s failed (%s), attempt %d", method, type(e).__name__, attempt + 1)
                if attempt < retries:
                    time.sleep(delay)
                    delay *= 2
        return {"__error__": "unreachable"}

    @staticmethod
    def ok(res):
        return not (isinstance(res, dict) and "__error__" in res)

    def balance(self, pubkey):
        res = self.call("getBalance", [pubkey, {"commitment": "confirmed"}])
        if not self.ok(res) or res is None:
            return None
        return int(res["value"])

    def token_accounts(self, owner, mint):
        """List of (address, raw_amount, decimals, program) or None on error."""
        res = self.call("getTokenAccountsByOwner", [owner, {"mint": mint},
                                                    {"encoding": "jsonParsed", "commitment": "confirmed"}])
        if not self.ok(res) or res is None:
            return None
        out = []
        for a in res.get("value", []):
            info = a["account"]["data"]["parsed"]["info"]
            ta = info["tokenAmount"]
            out.append((a["pubkey"], int(ta["amount"]), int(ta["decimals"]), a["account"]["owner"]))
        return out

    def token_balance(self, owner, mint):
        accs = self.token_accounts(owner, mint)
        if accs is None:
            return None, None
        return sum(a[1] for a in accs), (accs[0][2] if accs else None)

    def all_token_accounts(self, owner):
        out = []
        for prog in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
            res = self.call("getTokenAccountsByOwner", [owner, {"programId": prog},
                                                        {"encoding": "jsonParsed", "commitment": "confirmed"}])
            if not self.ok(res) or res is None:
                return None
            for a in res.get("value", []):
                info = a["account"]["data"]["parsed"]["info"]
                out.append({"address": a["pubkey"], "mint": info["mint"], "raw": int(info["tokenAmount"]["amount"]),
                            "decimals": int(info["tokenAmount"]["decimals"]), "program": prog})
        return out

    def block_height(self):
        res = self.call("getBlockHeight", [{"commitment": "confirmed"}])
        return int(res) if self.ok(res) and res is not None else None

    def get_tx(self, sig, tries=8):
        for _ in range(tries):
            res = self.call("getTransaction", [sig, {"encoding": "jsonParsed", "commitment": "confirmed",
                                                     "maxSupportedTransactionVersion": 0}])
            if self.ok(res) and res:
                return res
            time.sleep(2.5)
        return None


class Jupiter:
    def __init__(self):
        key = os.environ.get("JUPITER_API_KEY") or ""
        self.headers = {"Accept": "application/json", "User-Agent": "memecoin-trader/1.0"}
        if key:
            self.base = "https://api.jup.ag/swap/v1"
            self.headers["x-api-key"] = key
        else:
            self.base = "https://lite-api.jup.ag/swap/v1"
        self.s = requests.Session()

    def quote(self, input_mint, output_mint, amount, slippage_bps):
        params = {"inputMint": input_mint, "outputMint": output_mint, "amount": str(int(amount)),
                  "slippageBps": str(int(slippage_bps)), "restrictIntermediateTokens": "true"}
        for attempt in range(3):
            try:
                r = self.s.get(self.base + "/quote", params=params, headers=self.headers, timeout=20)
                if r.status_code == 200:
                    q = r.json()
                    if q.get("outAmount"):
                        return q
                    return None
                if r.status_code in (400, 404):
                    log.info("jupiter quote: no route (%s) %s", r.status_code, r.text[:160])
                    return None
                log.warning("jupiter quote HTTP %s", r.status_code)
            except Exception as e:
                log.warning("jupiter quote error %s", type(e).__name__)
            time.sleep(2 * (attempt + 1))
        return None

    def swap_tx(self, quote, user_pubkey, t):
        body = {
            "quoteResponse": quote,
            "userPublicKey": user_pubkey,
            "wrapAndUnwrapSol": True,
            "dynamicComputeUnitLimit": True,
            "prioritizationFeeLamports": {"priorityLevelWithMaxLamports": {
                "maxLamports": int(t["priority_fee_max_lamports"]), "priorityLevel": t["priority_level"]}},
        }
        for attempt in range(3):
            try:
                r = self.s.post(self.base + "/swap", json=body, headers=self.headers, timeout=30)
                if r.status_code == 200:
                    j = r.json()
                    if j.get("swapTransaction"):
                        return j
                    log.warning("jupiter swap: no transaction in response: %s", str(j)[:200])
                    return None
                log.warning("jupiter swap HTTP %s %s", r.status_code, r.text[:200])
                if r.status_code < 500 and r.status_code != 429:
                    return None
            except Exception as e:
                log.warning("jupiter swap error %s", type(e).__name__)
            time.sleep(2 * (attempt + 1))
        return None


def sol_usd():
    try:
        r = requests.get("https://lite-api.jup.ag/price/v3", params={"ids": SOL_MINT}, timeout=15)
        return float(r.json()[SOL_MINT]["usdPrice"])
    except Exception:
        return None


def tg_send(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log.warning("telegram not configured; message not sent")
        return False
    url = "https://api.telegram.org/bot" + token + "/sendMessage"
    for attempt in range(3):
        try:
            r = requests.post(url, json={"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                                         "disable_web_page_preview": True}, timeout=20)
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            if r.status_code == 200 and body.get("ok"):
                return True
            log.warning("telegram send failed: HTTP %s", r.status_code)
            if r.status_code == 429:
                time.sleep(min(int((body.get("parameters") or {}).get("retry_after", 5)), 60))
                continue
            if r.status_code < 500:
                return False
        except requests.RequestException as e:
            log.warning("telegram send error: %s", type(e).__name__)  # never log text (URL has token)
        time.sleep(3 * (attempt + 1))
    return False


def links(mint, sig=None):
    parts = []
    if sig:
        parts.append('<a href="https://solscan.io/tx/%s">Solscan tx</a>' % sig)
    parts.append('<a href="https://fomo.family/tokens/solana/%s">Fomo</a>' % mint)
    parts.append('<a href="https://dexscreener.com/solana/%s">DexScreener</a>' % mint)
    return " | ".join(parts)


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def fmt_price(x):
    if x is None:
        return "?"
    if x >= 1:
        return "%.4f" % x
    return "%.4g" % x


# ====================================================================== trader
class Trader:
    def __init__(self, t, dry=False):
        from solders.keypair import Keypair
        self.t = t
        self.dry = dry
        sk = (os.environ.get("TRADER_PRIVATE_KEY") or "").strip()
        if not sk:
            raise SystemExit("TRADER_PRIVATE_KEY not set")
        try:
            if sk.startswith("["):
                self.kp = Keypair.from_bytes(bytes(json.loads(sk)))
            else:
                self.kp = Keypair.from_base58_string(sk)
        except Exception:
            raise SystemExit("TRADER_PRIVATE_KEY is not a valid Solana secret key")
        del sk
        self.pub = str(self.kp.pubkey())
        self.rpc = Rpc(os.environ.get("SOLANA_RPC_URL") or DEFAULT_RPC)
        self.jup = Jupiter()
        self.trades = self.load_trades()
        self._solusd = None

    # ------------------------------------------------------------ state
    def load_trades(self):
        tr = load_json(TRADES_PATH, None)
        fresh = tr is None
        tr = tr or {}
        tr.setdefault("version", 1)
        tr.setdefault("considered", {})
        tr.setdefault("positions", {})
        tr.setdefault("history", [])
        tr.setdefault("daily", {})
        tr.setdefault("notices", {})
        tr.setdefault("pending", None)
        tr["wallet"] = self.pub
        if fresh:
            # bootstrap: never buy tokens alerted before the trader existed
            st = load_json(STATE_PATH, {})
            for mint, a in (st.get("alerted") or {}).items():
                tr["considered"][mint] = {"ts": time.time(), "symbol": a.get("symbol"), "result": "pre-trader alert"}
            tr["created_ts"] = time.time()
            log.info("trades.json created; %d earlier alerts marked as not-to-buy", len(tr["considered"]))
        return tr

    def save(self):
        if self.dry:
            return
        h = self.trades["history"]
        lim = int(self.t["history_limit"])
        if len(h) > lim:
            self.trades["history"] = h[-lim:]
        save_json(TRADES_PATH, self.trades)

    def day_rec(self, ts=None):
        return self.trades["daily"].setdefault(utc_day(ts), {"realized_pnl_sol": 0.0, "buys": 0, "sells": 0})

    def usd(self):
        if self._solusd is None:
            self._solusd = sol_usd() or 0.0
        return self._solusd or None

    # ------------------------------------------------------------ tx plumbing
    def sign_b64(self, tx_b64):
        from solders.transaction import VersionedTransaction
        raw = VersionedTransaction.from_bytes(base64.b64decode(tx_b64))
        signed = VersionedTransaction(raw.message, [self.kp])
        return signed

    def send_and_confirm(self, signed, last_valid_bh):
        """Send a signed tx and wait for a definite outcome.
        Returns ("ok"|"failed"|"unknown", signature, err). "failed" means it definitely did not
        land successfully (on-chain error, preflight rejection, or blockhash expired unseen)."""
        sig = str(signed.signatures[0])
        b64 = base64.b64encode(bytes(signed)).decode()
        res = self.rpc.call("sendTransaction", [b64, {"encoding": "base64", "skipPreflight": False,
                                                      "preflightCommitment": "confirmed", "maxRetries": 0}], retries=1)
        if not self.rpc.ok(res):
            err = res["__error__"]
            msg = err.get("message", "") if isinstance(err, dict) else str(err)
            # preflight/simulation rejection: the tx was never broadcast
            if isinstance(err, dict) and err.get("code") in (-32002, -32003, -32602):
                return "failed", sig, "rejected: " + msg[:200]
            log.warning("sendTransaction error (%s); will poll status anyway", msg[:120])
        deadline = time.time() + float(self.t["confirm_timeout_seconds"])
        last_resend = time.time()
        while True:
            time.sleep(2)
            st = self.rpc.call("getSignatureStatuses", [[sig], {"searchTransactionHistory": False}])
            if self.rpc.ok(st) and st and st.get("value") and st["value"][0]:
                v = st["value"][0]
                if v.get("err"):
                    return "failed", sig, "on-chain error: %s" % json.dumps(v["err"])[:200]
                if v.get("confirmationStatus") in ("confirmed", "finalized"):
                    return "ok", sig, None
            bh = self.rpc.block_height()
            if bh is not None and last_valid_bh and bh > last_valid_bh:
                # blockhash expired: one last definitive status check with history
                st = self.rpc.call("getSignatureStatuses", [[sig], {"searchTransactionHistory": True}])
                if self.rpc.ok(st) and st and st.get("value") and st["value"][0]:
                    v = st["value"][0]
                    if v.get("err"):
                        return "failed", sig, "on-chain error: %s" % json.dumps(v["err"])[:200]
                    return "ok", sig, None
                if self.rpc.ok(st):
                    return "failed", sig, "expired without landing"
            if time.time() > deadline:
                return "unknown", sig, "confirmation timeout"
            if time.time() - last_resend > 4:
                self.rpc.call("sendTransaction", [b64, {"encoding": "base64", "skipPreflight": True,
                                                        "maxRetries": 0}], retries=0)
                last_resend = time.time()

    def swap(self, input_mint, output_mint, amount, label):
        """Quote+swap with up to swap_attempts tries. Returns dict(status, sig, quote, err)."""
        if self.trades.get("pending"):
            return {"status": "skipped", "sig": None, "quote": None, "err": "another tx is still pending"}
        last = {"status": "failed", "sig": None, "quote": None, "err": "no attempt"}
        for attempt in range(int(self.t["swap_attempts"])):
            q = self.jup.quote(input_mint, output_mint, amount, self.t["slippage_bps"])
            if not q:
                last = {"status": "failed", "sig": None, "quote": None, "err": "no Jupiter route/quote"}
                time.sleep(2)
                continue
            sw = self.jup.swap_tx(q, self.pub, self.t)
            if not sw:
                last = {"status": "failed", "sig": None, "quote": q, "err": "Jupiter swap build failed"}
                time.sleep(2)
                continue
            if sw.get("simulationError"):
                last = {"status": "failed", "sig": None, "quote": q,
                        "err": "simulation error: %s" % json.dumps(sw["simulationError"])[:200]}
                time.sleep(2)
                continue
            signed = self.sign_b64(sw["swapTransaction"])
            sig = str(signed.signatures[0])
            self.trades["pending"] = {"label": label, "sig": sig, "input": input_mint, "output": output_mint,
                                      "amount": int(amount), "ts": time.time(),
                                      "last_valid_block_height": sw.get("lastValidBlockHeight")}
            self.save()
            status, sig, err = self.send_and_confirm(signed, sw.get("lastValidBlockHeight"))
            log.info("%s attempt %d: %s %s %s", label, attempt + 1, status, sig, err or "")
            if status in ("ok", "unknown"):
                return {"status": status, "sig": sig, "quote": q, "err": err}
            self.trades["pending"] = None
            self.save()
            last = {"status": "failed", "sig": sig, "quote": q, "err": err}
            time.sleep(3)
        return last

    def simple_tx(self, instructions):
        """Build+sign+send a small tx (close accounts / transfer) with a tiny priority fee."""
        from solders.compute_budget import set_compute_unit_limit, set_compute_unit_price
        from solders.hash import Hash
        from solders.message import MessageV0
        from solders.transaction import VersionedTransaction
        res = self.rpc.call("getLatestBlockhash", [{"commitment": "confirmed"}])
        if not self.rpc.ok(res) or not res:
            return "failed", None, "no blockhash"
        bh = Hash.from_string(res["value"]["blockhash"])
        ixs = [set_compute_unit_limit(20_000 + 5_000 * len(instructions)), set_compute_unit_price(50_000)] + instructions
        msg = MessageV0.try_compile(self.kp.pubkey(), ixs, [], bh)
        tx = VersionedTransaction(msg, [self.kp])
        return self.send_and_confirm(tx, res["value"]["lastValidBlockHeight"])

    def fee_for(self, instructions):
        from solders.compute_budget import set_compute_unit_limit, set_compute_unit_price
        from solders.hash import Hash
        from solders.message import MessageV0
        res = self.rpc.call("getLatestBlockhash", [{"commitment": "confirmed"}])
        if not self.rpc.ok(res) or not res:
            return None
        ixs = [set_compute_unit_limit(20_000 + 5_000 * len(instructions)), set_compute_unit_price(50_000)] + instructions
        msg = MessageV0.try_compile(self.kp.pubkey(), ixs, [], Hash.from_string(res["value"]["blockhash"]))
        fee = self.rpc.call("getFeeForMessage", [base64.b64encode(bytes(msg)).decode(), {"commitment": "confirmed"}])
        if not self.rpc.ok(fee) or not fee or fee.get("value") is None:
            return None
        return int(fee["value"])

    def close_empty_accounts(self, only_mints=None):
        """Close empty token accounts to recover their rent (~0.002 SOL each). Best effort."""
        if not self.t.get("close_empty_token_accounts", True) or self.dry:
            return 0
        from solders.instruction import AccountMeta, Instruction
        from solders.pubkey import Pubkey
        accs = self.rpc.all_token_accounts(self.pub)
        if not accs:
            return 0
        empty = [a for a in accs if a["raw"] == 0 and a["mint"] != SOL_MINT
                 and (only_mints is None or a["mint"] in only_mints)]
        recovered = 0
        for i in range(0, len(empty), 8):
            chunk = empty[i:i + 8]
            ixs = [Instruction(Pubkey.from_string(a["program"]), bytes([9]),
                               [AccountMeta(Pubkey.from_string(a["address"]), False, True),
                                AccountMeta(self.kp.pubkey(), False, True),
                                AccountMeta(self.kp.pubkey(), True, False)]) for a in chunk]
            before = self.rpc.balance(self.pub)
            status, sig, err = self.simple_tx(ixs)
            after = self.rpc.balance(self.pub)
            log.info("close %d empty token accounts: %s %s %s", len(chunk), status, sig, err or "")
            if status == "ok" and before is not None and after is not None:
                recovered += after - before
        return recovered

    # ------------------------------------------------------------ reconcile
    def reconcile_pending(self):
        p = self.trades.get("pending")
        if not p:
            return
        log.warning("found pending tx from an interrupted run: %s %s", p.get("label"), p.get("sig"))
        st = self.rpc.call("getSignatureStatuses", [[p["sig"]], {"searchTransactionHistory": True}])
        landed = (self.rpc.ok(st) and st and st.get("value") and st["value"][0]
                  and not st["value"][0].get("err"))
        if not landed:
            bh = self.rpc.block_height()
            if bh is not None and p.get("last_valid_block_height") and bh <= p["last_valid_block_height"]:
                log.info("pending tx may still land; leaving it for the next run")
                return
            log.info("pending tx did not land; clearing")
            self.trades["pending"] = None
            self.save()
            return
        if p["input"] == SOL_MINT:
            mint = p["output"]
            c = self.trades["considered"].get(mint, {})
            self.record_buy(mint, c.get("symbol") or "?", p["sig"], {"inAmount": p["amount"]}, notify=True)
        else:
            mint = p["input"]
            pos = self.trades["positions"].get(mint)
            if pos:
                self.record_sell(mint, pos, p["sig"], "RECOVERED", notify=True)
        self.trades["pending"] = None
        self.save()

    def sync_positions(self):
        """Make positions match on-chain balances (handles manual sells / dust)."""
        for mint, pos in list(self.trades["positions"].items()):
            raw, dec = self.rpc.token_balance(self.pub, mint)
            if raw is None:
                continue  # RPC trouble: don't touch
            if raw == 0:
                log.warning("position %s has 0 on-chain balance; closing record", pos["symbol"])
                self.trades["history"].append({"ts": time.time(), "type": "vanished", "mint": mint,
                                               "symbol": pos["symbol"]})
                del self.trades["positions"][mint]
                continue
            if raw != pos["raw_held"]:
                log.info("position %s on-chain %d vs recorded %d; using on-chain", pos["symbol"], raw, pos["raw_held"])
                pos["raw_held"] = raw
        self.save()

    # ------------------------------------------------------------ buy
    def token_program_ok(self, mint):
        res = self.rpc.call("getAccountInfo", [mint, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        if not self.rpc.ok(res) or not res or not res.get("value"):
            return False, "mint account unreadable"
        v = res["value"]
        if v["owner"] == TOKEN_PROGRAM:
            info = v["data"]["parsed"]["info"]
        elif v["owner"] == TOKEN_2022_PROGRAM:
            info = v["data"]["parsed"]["info"]
            for ext in info.get("extensions", []) or []:
                name = ext.get("extension")
                if name == "transferFeeConfig":
                    st = ext.get("state", {})
                    bps = max(int((st.get("newerTransferFee") or {}).get("transferFeeBasisPoints", 0)),
                              int((st.get("olderTransferFee") or {}).get("transferFeeBasisPoints", 0)))
                    if bps > 0:
                        return False, "Token-2022 transfer fee %d bps" % bps
                elif name in BAD_2022_EXTENSIONS:
                    return False, "Token-2022 extension %s" % name
        else:
            return False, "unknown token program"
        if info.get("freezeAuthority"):
            return False, "freeze authority still set"
        return True, None

    def sellability_check(self, mint, lamports):
        q1 = self.jup.quote(SOL_MINT, mint, lamports, self.t["slippage_bps"])
        if not q1:
            return False, "no buy route", None
        impact = abs(float(q1.get("priceImpactPct") or 0)) * 100
        if impact > float(self.t["max_price_impact_pct"]):
            return False, "buy price impact %.1f%%" % impact, None
        q2 = self.jup.quote(mint, SOL_MINT, int(q1["outAmount"]), self.t["slippage_bps"])
        if not q2:
            return False, "no sell route (possible honeypot)", None
        rt = int(q2["outAmount"]) / lamports
        loss = (1 - rt) * 100
        if loss > float(self.t["max_roundtrip_loss_pct"]):
            return False, "round-trip loss %.1f%%" % loss, None
        return True, "round-trip loss %.1f%%, impact %.2f%%" % (loss, impact), q1

    def try_buys(self, state, trading_enabled):
        now = time.time()
        cands = candidates(state, self.trades, now, self.t)
        bal = self.rpc.balance(self.pub)
        log.info("wallet %s balance %s SOL; %d open positions; %d new buy candidates",
                 self.pub, "?" if bal is None else "%.4f" % sol(bal), len(self.trades["positions"]), len(cands))
        if not cands:
            if bal is not None and bal < int((self.t["buy_size_sol"] + self.t["fee_reserve_sol"]) * LAMPORTS):
                log.info("insufficient balance for buys (%.4f SOL); waiting for deposit", sol(bal))
            return
        for mint, symbol in cands:
            if self.trades.get("pending"):
                log.warning("a tx is pending; no more buys this run")
                break
            reason = buy_block_reason(self.trades, self.t, bal, time.time(), trading_enabled)
            if reason:
                log.info("skip buy %s %s: %s", symbol, mint, reason)
                self.trades["considered"][mint] = {"ts": time.time(), "symbol": symbol, "result": "skipped: " + reason}
                if reason.startswith("insufficient balance"):
                    self.low_balance_notice(bal, symbol)
                self.save()
                continue
            self.trades["considered"][mint] = {"ts": time.time(), "symbol": symbol, "result": "checking"}
            self.save()
            ok, why = self.token_program_ok(mint)
            if ok:
                ok, why, _ = self.sellability_check(mint, int(self.t["buy_size_sol"] * LAMPORTS))
            if not ok:
                log.info("skip buy %s %s: %s", symbol, mint, why)
                self.trades["considered"][mint]["result"] = "skipped: " + why
                self.save()
                continue
            log.info("BUY %s %s (%s)", symbol, mint, why)
            lamports = int(round(self.t["buy_size_sol"] * LAMPORTS))
            res = self.swap(SOL_MINT, mint, lamports, "buy %s" % symbol)
            if res["status"] == "ok":
                self.record_buy(mint, symbol, res["sig"], res["quote"], notify=True)
                self.trades["considered"][mint]["result"] = "bought"
                self.trades["pending"] = None
            elif res["status"] == "unknown":
                self.trades["considered"][mint]["result"] = "buy unconfirmed (reconcile next run)"
                tg_send("⚠️ <b>Buy unconfirmed</b> %s: tx sent but not confirmed yet; will check next run.\n%s"
                        % (esc(symbol), links(mint, res["sig"])))
            else:
                self.trades["considered"][mint]["result"] = "buy failed: " + str(res["err"])
                self.trades["history"].append({"ts": time.time(), "type": "buy_failed", "mint": mint,
                                               "symbol": symbol, "err": res["err"], "sig": res["sig"]})
                tg_send("❌ <b>Buy failed</b> %s (tried %d times): %s\nNo SOL was swapped.\n%s"
                        % (esc(symbol), int(self.t["swap_attempts"]), esc(res["err"]), links(mint, res["sig"])))
            self.save()
            bal = self.rpc.balance(self.pub)

    def record_buy(self, mint, symbol, sig, quote, notify):
        tx = self.rpc.get_tx(sig)
        swap_in = int(quote.get("inAmount") or 0)
        sol_total = None
        raw = dec = None
        if tx:
            try:
                sol_total = -sol_delta_from_tx(tx, self.pub)
                raw, dec = token_delta_from_meta(tx["meta"], self.pub, mint)
            except Exception as e:
                log.warning("could not parse buy tx: %s", type(e).__name__)
        if not raw or raw <= 0:
            raw, dec = self.rpc.token_balance(self.pub, mint)
        if not raw:
            log.error("buy %s confirmed but no tokens found; not recording position", symbol)
            tg_send("⚠️ Buy tx for %s confirmed but no tokens found in wallet. Check manually.\n%s"
                    % (esc(symbol), links(mint, sig)))
            return
        dec = dec if dec is not None else 6
        if sol_total is None or sol_total <= 0:
            sol_total = swap_in
        ui = raw / (10 ** dec)
        price_sol = sol(swap_in) / ui if ui else None
        usd = self.usd()
        pos = {"symbol": symbol, "opened_ts": time.time(), "raw_initial": raw, "raw_held": raw, "decimals": dec,
               "swap_in_lamports": swap_in, "sol_in_total_lamports": sol_total, "entry_price_sol": price_sol,
               "entry_price_usd": price_sol * usd if (price_sol and usd) else None, "tp1_done": False,
               "buy_sig": sig, "sell_fail_count": 0, "sell_fail_notified": False, "realized_lamports": 0}
        self.trades["positions"][mint] = pos
        self.day_rec()["buys"] += 1
        self.trades["history"].append({"ts": time.time(), "type": "buy", "mint": mint, "symbol": symbol,
                                       "sol_in": sol(sol_total), "swap_in_sol": sol(swap_in), "tokens": ui,
                                       "price_sol": price_sol, "price_usd": pos["entry_price_usd"], "sig": sig})
        self.save()
        if notify:
            tg_send("🟢 <b>BUY</b> %s\nSpent: %.4f SOL (incl. fees + token account rent %.4f)\n"
                    "Got: %s tokens\nEntry price: %s SOL%s\nPlan: sell %d%% at +%g%%, rest at +%g%%, "
                    "stop %g%%, max %gh\n%s"
                    % (esc(symbol), sol(sol_total), sol(sol_total - swap_in), "{:,.2f}".format(ui),
                       fmt_price(price_sol),
                       (" (~$%s)" % fmt_price(pos["entry_price_usd"])) if pos["entry_price_usd"] else "",
                       int(self.t["take_profit_1_sell_fraction"] * 100), self.t["take_profit_1_pct"],
                       self.t["take_profit_2_pct"], self.t["stop_loss_pct"], self.t["max_hold_hours"],
                       links(mint, sig)))

    def low_balance_notice(self, bal, symbol):
        day = utc_day()
        if self.trades["notices"].get("low_balance_day") == day:
            return
        self.trades["notices"]["low_balance_day"] = day
        need = self.t["buy_size_sol"] + self.t["fee_reserve_sol"]
        tg_send("💤 <b>Auto-trader: low balance</b>\nSkipped buying %s: wallet has %.4f SOL, needs at least %.3f SOL "
                "(%.3f per buy + %.3f fee reserve).\nDeposit SOL to:\n<code>%s</code>\n(Shown once per day.)"
                % (esc(symbol), sol(bal or 0), need, self.t["buy_size_sol"], self.t["fee_reserve_sol"], self.pub))

    # ------------------------------------------------------------ sell
    def record_sell(self, mint, pos, sig, reason, notify, quote_out=None):
        tx = self.rpc.get_tx(sig)
        sold_raw = sol_out = None
        if tx:
            try:
                d, _ = token_delta_from_meta(tx["meta"], self.pub, mint)
                sold_raw = -d
                sol_out = sol_delta_from_tx(tx, self.pub)
            except Exception as e:
                log.warning("could not parse sell tx: %s", type(e).__name__)
        raw_now, _ = self.rpc.token_balance(self.pub, mint)
        if sold_raw is None or sold_raw <= 0:
            if raw_now is not None:
                sold_raw = pos["raw_held"] - raw_now
            else:
                sold_raw = 0
        if sol_out is None:
            sol_out = int(quote_out or 0)
        frac_of_initial = sold_raw / pos["raw_initial"] if pos["raw_initial"] else 1.0
        cost = pos["sol_in_total_lamports"] * frac_of_initial
        pnl = sol_out - cost
        pnl_pct = (sol_out / cost - 1) * 100 if cost > 0 else 0.0
        pos["realized_lamports"] = pos.get("realized_lamports", 0) + pnl
        pos["raw_held"] = raw_now if raw_now is not None else max(0, pos["raw_held"] - sold_raw)
        dec = pos["decimals"]
        ui_sold = sold_raw / (10 ** dec)
        price_sol = (sol_out / LAMPORTS) / ui_sold if ui_sold else None
        dr = self.day_rec()
        dr["realized_pnl_sol"] = round(dr["realized_pnl_sol"] + sol(pnl), 9)
        dr["sells"] += 1
        closed = pos["raw_held"] <= 0
        self.trades["history"].append({"ts": time.time(), "type": "sell", "mint": mint, "symbol": pos["symbol"],
                                       "reason": reason, "tokens": ui_sold, "sol_out": sol(sol_out),
                                       "cost_sol": sol(cost), "pnl_sol": sol(pnl), "pnl_pct": pnl_pct,
                                       "price_sol": price_sol, "closed": closed, "sig": sig})
        if closed:
            del self.trades["positions"][mint]
        self.save()
        if notify:
            usd = self.usd()
            tg_send("%s <b>SELL %s</b> %s%s\nSold: %s tokens%s\nReceived: %.4f SOL (cost %.4f)\n"
                    "PnL: %+.1f%% (%+.4f SOL)\nExit price: %s SOL%s\nToday's realized PnL: %+.4f SOL\n%s"
                    % ("🟢" if pnl >= 0 else "🔴", reason, esc(pos["symbol"]),
                       "" if closed else " (partial)", "{:,.2f}".format(ui_sold),
                       "" if closed else " (still holding %s)" % "{:,.2f}".format(pos["raw_held"] / 10 ** dec),
                       sol(sol_out), sol(cost), pnl_pct, sol(pnl), fmt_price(price_sol),
                       (" (~$%s)" % fmt_price(price_sol * usd)) if (price_sol and usd) else "",
                       dr["realized_pnl_sol"], links(mint, sig)))

    def sell(self, mint, pos, fraction, reason, notify_fail=True):
        raw_now, _ = self.rpc.token_balance(self.pub, mint)
        if raw_now is None:
            log.warning("cannot read balance for %s; skip sell this run", pos["symbol"])
            return False
        pos["raw_held"] = raw_now
        if raw_now == 0:
            del self.trades["positions"][mint]
            self.save()
            return True
        amount = raw_now if fraction >= 0.999 else int(raw_now * fraction)
        if amount <= 0:
            return False
        res = self.swap(mint, SOL_MINT, amount, "sell %s %s" % (reason, pos["symbol"]))
        if res["status"] == "ok":
            pos["sell_fail_count"] = 0
            pos["sell_fail_notified"] = False
            if reason == "TP1":
                pos["tp1_done"] = True
            q = res["quote"] or {}
            self.record_sell(mint, pos, res["sig"], reason, notify=True, quote_out=q.get("outAmount"))
            self.trades["pending"] = None
            self.save()
            if mint not in self.trades["positions"]:
                rec = self.close_empty_accounts(only_mints={mint})
                if rec > 0:
                    self.day_rec()["realized_pnl_sol"] = round(self.day_rec()["realized_pnl_sol"] + sol(rec), 9)
                    self.save()
            return True
        if res["status"] in ("unknown", "skipped"):
            log.warning("sell of %s %s; will retry/reconcile next run", pos["symbol"], res["status"])
            return False
        pos["sell_fail_count"] = pos.get("sell_fail_count", 0) + 1
        self.trades["history"].append({"ts": time.time(), "type": "sell_failed", "mint": mint,
                                       "symbol": pos["symbol"], "reason": reason, "err": res["err"]})
        self.save()
        if notify_fail and not pos.get("sell_fail_notified"):
            pos["sell_fail_notified"] = True
            self.save()
            tg_send("⚠️ <b>Sell failed</b> %s (%s): %s\nKeeping the position and retrying every run. "
                    "(You'll only get this notice once until a sell succeeds.)\n%s"
                    % (esc(pos["symbol"]), reason, esc(res["err"]), links(mint, res["sig"])))
        return False

    def manage_exits(self, panic=False):
        for mint, pos in list(self.trades["positions"].items()):
            if mint not in self.trades["positions"]:
                continue
            if panic:
                self.sell(mint, pos, 1.0, "PANIC")
                continue
            q = self.jup.quote(mint, SOL_MINT, pos["raw_held"], self.t["slippage_bps"])
            out = int(q["outAmount"]) if q else None
            pnl = pnl_pct_from_quote(pos, pos["raw_held"], out)
            frac, reason = decide_exit(pos, pnl, time.time(), self.t)
            log.info("position %s: held %d, quote %s SOL, pnl %s, age %.2fh -> %s",
                     pos["symbol"], pos["raw_held"], "?" if out is None else "%.5f" % sol(out),
                     "?" if pnl is None else "%+.1f%%" % pnl, (time.time() - pos["opened_ts"]) / 3600,
                     reason or "hold")
            pos["last_pnl_pct"] = pnl
            pos["last_check_ts"] = time.time()
            if reason:
                self.sell(mint, pos, frac, reason)
        self.save()

    # ------------------------------------------------------------ commands
    def sell_all(self, reason):
        results = []
        for mint, pos in list(self.trades["positions"].items()):
            ok = self.sell(mint, pos, 1.0, reason)
            results.append((pos["symbol"], ok))
        # also sweep any stray tokens not tracked as positions? no: only tracked positions are sold
        self.close_empty_accounts()
        return results

    def withdraw(self, to_address):
        from solders.pubkey import Pubkey
        from solders.system_program import TransferParams, transfer
        try:
            dest = Pubkey.from_string(to_address.strip())
        except Exception:
            tg_send("❌ Withdraw cancelled: <code>%s</code> is not a valid Solana address." % esc(to_address))
            return False
        if str(dest) == self.pub:
            tg_send("❌ Withdraw cancelled: destination is the trading wallet itself.")
            return False
        results = self.sell_all("WITHDRAW")
        unsold = [s for s, ok in results if not ok]
        bal = self.rpc.balance(self.pub)
        if not bal:
            tg_send("Withdraw: wallet balance is 0 SOL, nothing to send.")
            return False
        probe = [transfer(TransferParams(from_pubkey=self.kp.pubkey(), to_pubkey=dest, lamports=1))]
        fee = self.fee_for(probe)
        if fee is None:
            tg_send("❌ Withdraw failed: could not compute network fee. Try again.")
            return False
        amount = bal - fee
        if amount <= 0:
            tg_send("Withdraw: balance too small to cover the fee.")
            return False
        ix = [transfer(TransferParams(from_pubkey=self.kp.pubkey(), to_pubkey=dest, lamports=amount))]
        status, sig, err = self.simple_tx(ix)
        self.trades["history"].append({"ts": time.time(), "type": "withdraw", "to": str(dest),
                                       "sol": sol(amount), "status": status, "sig": sig, "err": err})
        self.save()
        if status == "ok":
            tg_send("💸 <b>Withdrawal sent</b>: %.6f SOL to <code>%s</code>%s\n"
                    '<a href="https://solscan.io/tx/%s">Solscan tx</a>'
                    % (sol(amount), str(dest), ("\n⚠️ Could not sell: %s" % ", ".join(unsold)) if unsold else "", sig))
            return True
        tg_send("❌ <b>Withdrawal %s</b>: %s\n%s" % (status, esc(err),
                ('<a href="https://solscan.io/tx/%s">Solscan tx</a>' % sig) if sig else ""))
        return False

    def run_command(self):
        cmd = load_json(COMMANDS_PATH, None)
        if not cmd or not cmd.get("action"):
            return
        action = cmd["action"]
        log.info("executing command: %s", action)
        os.remove(COMMANDS_PATH)
        self.trades["history"].append({"ts": time.time(), "type": "command", "action": action,
                                       "to": cmd.get("to_address")})
        self.save()
        if action == "sell-all":
            res = self.sell_all("SELL-ALL")
            bal = self.rpc.balance(self.pub)
            tg_send("🧹 <b>Sell-all done</b>: %s\nWallet balance: %.4f SOL\nNote: buying continues on new alerts "
                    "unless TRADING_ENABLED is set to false."
                    % (", ".join("%s %s" % (esc(s), "sold" if ok else "FAILED") for s, ok in res) or "no open positions",
                       sol(bal or 0)))
        elif action == "withdraw":
            self.withdraw(cmd.get("to_address") or "")
        else:
            log.warning("unknown command %s ignored", action)

    # ------------------------------------------------------------ summary
    def daily_summary(self):
        if not self.t.get("daily_summary", True):
            return
        today = utc_day()
        last = self.trades["notices"].get("summary_day")
        if last == today:
            return
        self.trades["notices"]["summary_day"] = today
        self.save()
        if last is None:
            return  # first run ever: start counting from today
        yday = utc_day(time.time() - 86400)
        d = self.trades["daily"].get(yday, {})
        bal = self.rpc.balance(self.pub)
        if not d and not self.trades["positions"] and not bal:
            return  # nothing to report (empty wallet, no activity)
        lines = ["📊 <b>Auto-trader daily summary</b> (%s UTC)" % yday,
                 "Balance: %.4f SOL" % sol(bal or 0),
                 "Buys: %d, sells: %d" % (d.get("buys", 0), d.get("sells", 0)),
                 "Realized PnL: %+.4f SOL" % d.get("realized_pnl_sol", 0.0),
                 "Open positions: %d" % len(self.trades["positions"])]
        for m, p in self.trades["positions"].items():
            lines.append(" • %s: %s since %s" % (esc(p["symbol"]),
                         "?" if p.get("last_pnl_pct") is None else "%+.1f%%" % p["last_pnl_pct"],
                         datetime.fromtimestamp(p["opened_ts"], tz=timezone.utc).strftime("%H:%M UTC")))
        tg_send("\n".join(lines))


# ====================================================================== modes
def run(trading_enabled):
    t = load_tcfg()
    tr = Trader(t)
    log.info("trader start: wallet %s, TRADING_ENABLED=%s, jupiter=%s", tr.pub, trading_enabled, tr.jup.base)
    tr.reconcile_pending()
    if tr.trades.get("pending"):
        log.warning("a previous tx is still pending; skipping trading this run")
        tr.save()
        return 0
    tr.sync_positions()
    tr.run_command()
    tr.manage_exits(panic=(trading_enabled == "panic"))
    state = load_json(STATE_PATH, {})
    tr.try_buys(state, trading_enabled)
    tr.daily_summary()
    tr.save()
    log.info("trader done: %d open positions, today's realized PnL %+.4f SOL",
             len(tr.trades["positions"]), daily_realized(tr.trades, utc_day()))
    return 0


def status():
    t = load_tcfg()
    tr = Trader(t, dry=True)
    bal = tr.rpc.balance(tr.pub)
    print("wallet", tr.pub)
    print("balance_sol", None if bal is None else sol(bal))
    print("open_positions", len(tr.trades["positions"]))
    for m, p in tr.trades["positions"].items():
        print(" ", p["symbol"], m, p["raw_held"])


def test_build():
    """Quote + build + sign a real SOL->BONK swap tx and simulate it. Never sends anything."""
    t = load_tcfg()
    tr = Trader(t, dry=True)
    lamports = int(t["buy_size_sol"] * LAMPORTS)
    print("wallet", tr.pub, "jupiter", tr.jup.base)
    print("balance_sol", sol(tr.rpc.balance(tr.pub) or 0))
    ok, why, q = tr.sellability_check(BONK_MINT, lamports)
    print("bonk_roundtrip_check", ok, why)
    q = q or tr.jup.quote(SOL_MINT, BONK_MINT, lamports, t["slippage_bps"])
    print("quote_out_raw", q and q["outAmount"], "impact_pct", q and q.get("priceImpactPct"))
    sw = tr.jup.swap_tx(q, tr.pub, t)
    print("swap_built", bool(sw), "lastValidBlockHeight", sw and sw.get("lastValidBlockHeight"),
          "prioFee", sw and sw.get("prioritizationFeeLamports"), "simErr", sw and sw.get("simulationError"))
    signed = tr.sign_b64(sw["swapTransaction"])
    from solders.message import to_bytes_versioned
    verified = signed.signatures[0].verify(tr.kp.pubkey(), to_bytes_versioned(signed.message))
    print("signed_ok", verified, "fee_payer_is_wallet", str(signed.message.account_keys[0]) == tr.pub)
    sim = tr.rpc.call("simulateTransaction", [base64.b64encode(bytes(signed)).decode(),
                                              {"encoding": "base64", "sigVerify": True, "commitment": "confirmed"}])
    if tr.rpc.ok(sim) and sim:
        v = sim["value"]
        print("simulation_err", json.dumps(v.get("err")), "logs_tail", (v.get("logs") or [])[-2:])
    else:
        print("simulation_rpc_error", str(sim)[:200])
    print("NOT SENT (test mode)")


def main():
    ap = argparse.ArgumentParser(description="Solana memecoin auto-trader")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--run", action="store_true")
    g.add_argument("--status", action="store_true")
    g.add_argument("--test-build", action="store_true")
    a = ap.parse_args()
    setup_logging()
    if a.run:
        sys.exit(run((os.environ.get("TRADING_ENABLED") or "").strip().lower()))
    elif a.status:
        status()
    else:
        test_build()


if __name__ == "__main__":
    main()
