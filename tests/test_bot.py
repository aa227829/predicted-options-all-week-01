"""Unit tests for bot.py (Northstar Options). No network, no real orders.

Run: python3 -m unittest discover -s tests -v
"""

import json
import math
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot  # noqa: E402


class TestSymbolParsing(unittest.TestCase):
    def test_deribit_strike(self):
        self.assertEqual(bot.parse_deribit_strike("BTC_USDC-29JAN27-55000-C"), 55000.0)
        self.assertEqual(bot.parse_deribit_strike("ETH_USDC-29JAN27-1400-P"), 1400.0)
        self.assertIsNone(bot.parse_deribit_strike("AAPL270115C00200000"))

    def test_deribit_expiry(self):
        exp = bot.parse_deribit_expiry("BTC_USDC-29JAN27-55000-C")
        self.assertEqual(exp, datetime(2027, 1, 29, 8, 0, tzinfo=timezone.utc))
        self.assertIsNone(bot.parse_deribit_expiry("SPY270115C00600000"))

    def test_is_deribit(self):
        self.assertTrue(bot.is_deribit("BTC_USDC-1JAN27-52000-C"))
        self.assertTrue(bot.is_deribit("ETH_USDC-29JAN27-1800-C"))
        self.assertFalse(bot.is_deribit("SPY270115C00600000"))
        self.assertFalse(bot.is_deribit("BTC-USD"))

    def test_qty_rules(self):
        self.assertEqual(bot.qty_rule_for("BTC_USDC-29JAN27-55000-C"), (2, 0.01))
        self.assertEqual(bot.qty_rule_for("ETH_USDC-29JAN27-1800-C"), (1, 0.1))
        self.assertEqual(bot.qty_rule_for("SPY270115C00600000"), (0, 1.0))

    def test_qty_str_floors(self):
        self.assertEqual(bot.qty_str(0.055, 2), "0.05")
        self.assertEqual(bot.qty_str(0.5, 1), "0.5")
        self.assertEqual(bot.qty_str(1.0, 0), "1")
        self.assertEqual(bot.qty_str(0.099, 2), "0.09")


class TestCommit8(unittest.TestCase):
    def test_env_wins(self):
        with patch.dict("os.environ", {"RACE_COMMIT8": "Ab12Cd34"}):
            self.assertEqual(bot.read_commit8(Path("."), {}), "ab12cd34")

    def test_placeholder_rejected(self):
        with patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("RACE_COMMIT8", None)
            self.assertEqual(bot.read_commit8(Path("/nonexistent"), {}), "00000000")


class TestDeribitTicker(unittest.TestCase):
    def test_mid_and_greeks(self):
        doc = {"result": {"best_bid_price": 1410.0, "best_ask_price": 1435.0,
                          "mark_price": 1407.01,
                          "greeks": {"delta": 0.28908, "theta": -44.78}}}
        with patch("bot.curl_json", return_value=doc):
            tick = bot.fetch_deribit_ticker("https://x", "BTC_USDC-29JAN27-55000-C")
        self.assertIsNotNone(tick)
        self.assertAlmostEqual(tick["mid"], 1422.5)
        self.assertAlmostEqual(tick["delta"], 0.28908)
        self.assertAlmostEqual(tick["theta"], -44.78)

    def test_mark_fallback_when_no_book(self):
        doc = {"result": {"mark_price": 100.0, "greeks": {}}}
        with patch("bot.curl_json", return_value=doc):
            tick = bot.fetch_deribit_ticker("https://x", "BTC_USDC-29JAN27-55000-C")
        self.assertIsNotNone(tick)
        self.assertEqual(tick["bid"], 100.0)
        self.assertEqual(tick["ask"], 100.0)

    def test_none_on_bad_payload(self):
        with patch("bot.curl_json", return_value={"result": {}}):
            self.assertIsNone(bot.fetch_deribit_ticker("https://x", "BTC_USDC-29JAN27-55000-C"))
        with patch("bot.curl_json", side_effect=bot.CurlError("boom")):
            self.assertIsNone(bot.fetch_deribit_ticker("https://x", "BTC_USDC-29JAN27-55000-C"))


class TestStateStore(unittest.TestCase):
    def test_defaults_and_roundtrip(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "state.json"
            store = bot.StateStore(path)
            self.assertEqual(store.data["tag_seq"], 0)
            self.assertEqual(store.data["fills_count"], 0)
            store.data["tag_seq"] = 7
            store.save()
            store2 = bot.StateStore(path)
            self.assertEqual(store2.data["tag_seq"], 7)


class TestRecordFill(unittest.TestCase):
    def test_fill_counted_once(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            store = bot.StateStore(Path(d) / "state.json")
            store.data["orders"]["mf1.abcdef01.1"] = {
                "symbol": "BTC_USDC-29JAN27-55000-C", "side": "sell",
                "qty": "0.05", "status": "accepted", "filled_qty": 0}
            order = {"status": "filled", "filled_qty": 0.05,
                     "avg_fill_price": 1410.0, "fees": 0.73}
            bot.record_fill(store, "mf1.abcdef01.1", order)
            self.assertEqual(store.data["fills_count"], 1)
            self.assertAlmostEqual(store.data["fees_total"], 0.73)
            self.assertAlmostEqual(store.data["leg_opened"]["BTC_USDC-29JAN27-55000-C"], 0.05)
            # Same poll again must not double-count.
            bot.record_fill(store, "mf1.abcdef01.1", order)
            self.assertEqual(store.data["fills_count"], 1)

    def test_partial_then_rest(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            store = bot.StateStore(Path(d) / "state.json")
            store.data["orders"]["mf1.abcdef01.2"] = {
                "symbol": "ETH_USDC-29JAN27-1800-C", "side": "sell",
                "qty": "0.5", "status": "accepted", "filled_qty": 0}
            bot.record_fill(store, "mf1.abcdef01.2",
                            {"status": "partially_filled", "filled_qty": 0.2,
                             "avg_fill_price": 44.0, "fees": 0.10})
            bot.record_fill(store, "mf1.abcdef01.2",
                            {"status": "filled", "filled_qty": 0.5,
                             "avg_fill_price": 44.0, "fees": 0.25})
            self.assertEqual(store.data["fills_count"], 2)
            self.assertAlmostEqual(store.data["leg_opened"]["ETH_USDC-29JAN27-1800-C"], 0.5)


class TestPlaceOrderTagging(unittest.TestCase):
    def test_tag_format_and_seq(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            store = bot.StateStore(Path(d) / "state.json")
            store.data["commit8"] = "abcdef01"
            client = bot.PredictedClient("https://api.predicted.gg", "k", dry_run=True)
            with patch.object(client, "post_order",
                              wraps=client.post_order) as post:
                bot.place_order(client, store, {}, "BTC_USDC-29JAN27-55000-C",
                                "sell", "0.05", "limit", limit_price="1410.00")
                sent = post.call_args[0][0]
            self.assertEqual(sent["client_order_id"], "mf1.abcdef01.1")
            self.assertEqual(sent["asset_class"], "option")
            self.assertEqual(sent["symbol"], "BTC_USDC-29JAN27-55000-C")
            bot.place_order(client, store, {}, "BTC_USDC-29JAN27-55000-C",
                            "sell", "0.05", "limit", limit_price="1410.00")
            self.assertEqual(store.data["tag_seq"], 2)


class TestUsSession(unittest.TestCase):
    def test_weekday_session(self):
        # Monday 2026-12-28 15:00 UTC = 10:00 EST: in session.
        self.assertTrue(bot.in_us_session(datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc)))
        # Monday 2026-12-28 13:00 UTC = 08:00 EST: before open.
        self.assertFalse(bot.in_us_session(datetime(2026, 12, 28, 13, 0, tzinfo=timezone.utc)))
        # Saturday: closed.
        self.assertFalse(bot.in_us_session(datetime(2026, 12, 26, 15, 0, tzinfo=timezone.utc)))
        # Friday 2027-01-01 15:00 UTC is a holiday in real life, but the
        # session clock alone cannot know that; the bot also checks the
        # calendar via the window dates. Documented here, not asserted.


class TestPickUsLeg(unittest.TestCase):
    def test_picks_nearest_expiry_above_target(self):
        cfg = {"us_leg_otm_frac": 0.08}
        insts = [
            {"symbol": "SPY270102C00800000", "strike": "800", "option_type": "call",
             "expiration": "2027-01-02", "tradable": True},
            {"symbol": "SPY270102C00750000", "strike": "750", "option_type": "call",
             "expiration": "2027-01-02", "tradable": True},
            {"symbol": "SPY270115C00800000", "strike": "800", "option_type": "call",
             "expiration": "2027-01-15", "tradable": True},
        ]
        client = bot.PredictedClient("https://api.predicted.gg", "k", dry_run=True)
        with patch.object(bot, "fetch_us_instruments", return_value=insts):
            # SPY spot 740 -> target 799.2: only the 800 strikes qualify;
            # nearest expiry wins.
            self.assertEqual(bot.pick_us_leg(client, cfg, 740.0), "SPY270102C00800000")
        with patch.object(bot, "fetch_us_instruments", return_value=[]):
            self.assertIsNone(bot.pick_us_leg(client, cfg, 740.0))


if __name__ == "__main__":
    unittest.main()
