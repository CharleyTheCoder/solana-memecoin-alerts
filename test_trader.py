"""Unit tests for the trader's pure logic (no network). Run: python3 -m unittest test_trader -v"""
import time
import unittest

import trader as T

CFG = dict(T.DEFAULT_TCFG)


def pos(age_h=0.0, tp1=False, swap_in=50_000_000, raw=1_000_000):
    return {"opened_ts": time.time() - age_h * 3600, "tp1_done": tp1, "swap_in_lamports": swap_in,
            "raw_initial": raw, "raw_held": raw, "sol_in_total_lamports": swap_in + 2_100_000}


class ExitTests(unittest.TestCase):
    def d(self, p, pnl):
        return T.decide_exit(p, pnl, time.time(), CFG)

    def test_hold(self):
        self.assertEqual(self.d(pos(), 10), (0.0, None))
        self.assertEqual(self.d(pos(), -29.9), (0.0, None))
        self.assertEqual(self.d(pos(), 49.9), (0.0, None))

    def test_tp1(self):
        self.assertEqual(self.d(pos(), 50), (0.5, "TP1"))
        self.assertEqual(self.d(pos(), 75), (0.5, "TP1"))

    def test_tp1_only_once(self):
        self.assertEqual(self.d(pos(tp1=True), 75), (0.0, None))

    def test_tp2(self):
        self.assertEqual(self.d(pos(tp1=True), 100), (1.0, "TP2"))
        self.assertEqual(self.d(pos(tp1=False), 250), (1.0, "TP2"))

    def test_sl(self):
        self.assertEqual(self.d(pos(), -30), (1.0, "SL"))
        self.assertEqual(self.d(pos(tp1=True), -95), (1.0, "SL"))

    def test_time(self):
        self.assertEqual(self.d(pos(age_h=6.01), 10), (1.0, "TIME"))
        self.assertEqual(self.d(pos(age_h=5.9), 10), (0.0, None))
        self.assertEqual(self.d(pos(age_h=7), None), (1.0, "TIME"))   # no quote still exits on time
        self.assertEqual(self.d(pos(age_h=7), -40), (1.0, "SL"))

    def test_no_quote_holds(self):
        self.assertEqual(self.d(pos(), None), (0.0, None))


class PnlTests(unittest.TestCase):
    def test_pnl_from_quote(self):
        p = pos()
        self.assertAlmostEqual(T.pnl_pct_from_quote(p, 1_000_000, 75_000_000), 50.0)
        self.assertAlmostEqual(T.pnl_pct_from_quote(p, 500_000, 25_000_000), 0.0)   # half the bag
        self.assertAlmostEqual(T.pnl_pct_from_quote(p, 1_000_000, 35_000_000), -30.0)
        self.assertIsNone(T.pnl_pct_from_quote(p, 1_000_000, None))

    def test_meta_parsing(self):
        owner, mint = "OWNER", "MINT"
        meta = {"preTokenBalances": [],
                "postTokenBalances": [{"owner": owner, "mint": mint, "uiTokenAmount": {"amount": "123456", "decimals": 6}},
                                      {"owner": "POOL", "mint": mint, "uiTokenAmount": {"amount": "999", "decimals": 6}}]}
        self.assertEqual(T.token_delta_from_meta(meta, owner, mint), (123456, 6))
        tx = {"transaction": {"message": {"accountKeys": [{"pubkey": owner}, {"pubkey": "X"}]}},
              "meta": {"preBalances": [100, 5], "postBalances": [40, 5]}}
        self.assertEqual(T.sol_delta_from_tx(tx, owner), -60)


class BuyGateTests(unittest.TestCase):
    def tr(self, n_pos=0, day_pnl=0.0):
        return {"positions": {("m%d" % i): {} for i in range(n_pos)},
                "daily": {T.utc_day(): {"realized_pnl_sol": day_pnl}}, "considered": {}}

    def test_ok(self):
        self.assertIsNone(T.buy_block_reason(self.tr(), CFG, 70_000_000, time.time(), "true"))

    def test_balance(self):
        self.assertIn("insufficient", T.buy_block_reason(self.tr(), CFG, 0, time.time(), "true"))
        self.assertIn("insufficient", T.buy_block_reason(self.tr(), CFG, 69_999_999, time.time(), "true"))
        self.assertIn("unknown", T.buy_block_reason(self.tr(), CFG, None, time.time(), "true"))

    def test_kill_switch(self):
        for v in ("false", "", "panic", "TRUE?"):
            self.assertIn("disabled", T.buy_block_reason(self.tr(), CFG, 10**9, time.time(), v))

    def test_max_positions(self):
        self.assertIsNone(T.buy_block_reason(self.tr(2), CFG, 10**9, time.time(), "true"))
        self.assertIn("max open", T.buy_block_reason(self.tr(3), CFG, 10**9, time.time(), "true"))

    def test_daily_cap(self):
        self.assertIsNone(T.buy_block_reason(self.tr(day_pnl=-0.29), CFG, 10**9, time.time(), "true"))
        self.assertIn("daily loss", T.buy_block_reason(self.tr(day_pnl=-0.3), CFG, 10**9, time.time(), "true"))

    def test_candidates(self):
        now = time.time()
        state = {"alerted": {"A": {"ts": now - 60, "symbol": "A"}, "B": {"ts": now - 3600, "symbol": "B"},
                             "C": {"ts": now - 30, "symbol": "C", "test": True}, "D": {"ts": now - 10, "symbol": "D"},
                             "E": {"ts": now - 5, "symbol": "E"}}}
        tr = {"considered": {"E": {}}, "positions": {}}
        self.assertEqual(T.candidates(state, tr, now, CFG), [("D", "D"), ("A", "A")])


if __name__ == "__main__":
    unittest.main()
