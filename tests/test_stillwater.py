"""Unit tests for Stillwater Perps strategy math and order tagging.

Run with: python3 -m unittest discover -s tests -v
No network, no venue calls: every function under test is pure.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bind
import bot


def rising(n: int = 80, start: float = 100.0, step: float = 0.001):
    return [start * (1.0 + step) ** i for i in range(n)]


def falling(n: int = 80, start: float = 100.0, step: float = 0.001):
    return [start * (1.0 - step) ** i for i in range(n)]


class TagTests(unittest.TestCase):
    def test_tag_format(self):
        self.assertEqual(bot.make_tag("0123abcd", 7), "mf1.0123abcd.7")

    def test_tag_rejects_placeholder(self):
        with self.assertRaises(ValueError):
            bot.make_tag("00000000", 1)

    def test_tag_rejects_bad_counter(self):
        with self.assertRaises(ValueError):
            bot.make_tag("0123abcd", 0)


class SignalTests(unittest.TestCase):
    def test_rising_tape_scores_positive(self):
        self.assertGreater(bot.signal_score(rising()), 0)

    def test_falling_tape_scores_negative(self):
        self.assertLess(bot.signal_score(falling()), 0)

    def test_flat_tape_scores_zero(self):
        self.assertEqual(bot.signal_score([100.0] * 80), 0.0)

    def test_short_history_scores_zero(self):
        self.assertEqual(bot.signal_score(rising(20)), 0.0)

    def test_disagreement_scores_zero(self):
        # Strong rise, then a gentle 4-hour slide: the EMA gap is
        # still positive but the trailing return is negative, so the
        # two confirmations disagree and the bot takes no side.
        base = rising(64, step=0.002)
        closes = base + [base[-1] * (1.0 - 0.001) ** i
                         for i in range(1, 17)]
        self.assertEqual(bot.signal_score(closes), 0.0)


class SizingTests(unittest.TestCase):
    def test_zero_score_is_flat(self):
        self.assertEqual(bot.coin_target(0.0, 100000.0, 1.0), 0.0)

    def test_strong_long_hits_coin_cap(self):
        target = bot.coin_target(0.05, 100000.0, 1.0)
        self.assertAlmostEqual(target, bot.COIN_CAP * 100000.0)

    def test_weak_short_is_small_and_negative(self):
        target = bot.coin_target(-0.001, 100000.0, 1.0)
        self.assertLess(target, 0)
        self.assertLess(abs(target), bot.COIN_CAP * 100000.0)

    def test_gross_cap_scales_down(self):
        targets = {"BTC": 3500.0, "ETH": 3500.0, "SOL": -3500.0}
        scaled = bot.scale_to_gross_cap(targets, 100000.0)
        gross = sum(abs(v) for v in scaled.values())
        self.assertAlmostEqual(gross, bot.GROSS_CAP * 100000.0)
        self.assertLess(scaled["SOL"], 0)

    def test_gross_cap_leaves_small_book_alone(self):
        targets = {"BTC": 1000.0, "ETH": -500.0, "SOL": 0.0}
        self.assertEqual(bot.scale_to_gross_cap(targets, 100000.0), targets)

    def test_volatility_dampener_steps(self):
        self.assertEqual(bot.volatility_dampener(0.001), 1.0)
        self.assertEqual(bot.volatility_dampener(0.0025), 0.75)
        self.assertEqual(bot.volatility_dampener(0.01), 0.5)

    def test_realized_volatility_flat_is_zero(self):
        self.assertEqual(bot.realized_volatility([100.0] * 40), 0.0)


class FundingTests(unittest.TestCase):
    def test_positive_funding_blocks_long_add(self):
        self.assertTrue(bot.funding_blocks(1, 0.001))

    def test_positive_funding_allows_short_add(self):
        self.assertFalse(bot.funding_blocks(-1, 0.001))

    def test_negative_funding_blocks_short_add(self):
        self.assertTrue(bot.funding_blocks(-1, -0.001))

    def test_small_funding_blocks_nothing(self):
        self.assertFalse(bot.funding_blocks(1, 0.0001))
        self.assertFalse(bot.funding_blocks(-1, -0.0001))


class QtyTests(unittest.TestCase):
    def test_qty_decimals_per_coin(self):
        # Venue steps: BTC 1e-5, ETH 1e-4, SOL 0.01; always floored.
        self.assertEqual(bot.format_qty("BTC", 0.01234567), "0.01234")
        self.assertEqual(bot.format_qty("ETH", 1.23456), "1.2345")
        self.assertEqual(bot.format_qty("SOL", -12.509), "12.50")
        self.assertEqual(bot.format_qty("SOL", 12.51), "12.51")

    def test_qty_below_venue_step_floors_to_zero(self):
        # A sub-step quantity must floor to an explicit zero string
        # (which the cycle treats as "do not order"), never round up
        # to one step the budget or position cannot cover.
        self.assertEqual(bot.format_qty("SOL", 0.009), "0.00")
        self.assertEqual(bot.format_qty("BTC", 0.000001), "0.00000")
        self.assertEqual(bot.format_qty("ETH", -0.00009), "0.0000")

    def test_qty_rejects_non_finite_and_unknown_coin(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                bot.format_qty("BTC", bad)
        with self.assertRaises(ValueError):
            bot.format_qty("DOGE", 1.0)


class BindTests(unittest.TestCase):
    def test_nonce_shape_and_determinism(self):
        nonce = bind.compute_bind_nonce("predicted-perps-week-01",
                                        "acct-1", "agt_example")
        self.assertRegex(nonce, r"^mf1:[a-z2-7]{40}$")
        self.assertEqual(nonce, bind.compute_bind_nonce(
            "predicted-perps-week-01", "acct-1", "agt_example"))

    def test_nonce_depends_on_agent(self):
        a = bind.compute_bind_nonce("predicted-perps-week-01", "acct-1",
                                    "agt_one")
        b = bind.compute_bind_nonce("predicted-perps-week-01", "acct-1",
                                    "agt_two")
        self.assertNotEqual(a, b)


if __name__ == "__main__":
    unittest.main()
