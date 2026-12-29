"""Mock tests for the one-strike desk; no network, no live orders."""

import json
import os
import tempfile
import unittest
from datetime import date, datetime

import bot
from bind import bind_nonce
from bot import ApiError, ET


def et(day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ET)


class FakeClient:
    def __init__(self, equity=100000, positions=None, fills=0,
                 listed=None, order_errors=None):
        self.equity = equity
        self.positions = positions or []
        self.fills = fills
        self.listed = listed or {}
        self.order_errors = list(order_errors or [])
        self.sent = []
        self.cancelled = []

    def get(self, path):
        if path == "/v1/account":
            return {"equity": str(self.equity), "cash": str(self.equity)}
        if path == "/v1/positions":
            return {"items": self.positions}
        if path.startswith("/v1/fills"):
            return {"items": [{}] * self.fills}
        if path.startswith("/v1/orders"):
            return {"items": [
                {"id": "ord_bind", "symbol": "BTC-USD",
                 "asset_class": "crypto"},
                {"id": "ord_stale", "symbol": "SPY261229C00739000",
                 "asset_class": "option"}]}
        if path.startswith("/v1/instruments/"):
            symbol = path.rsplit("/", 1)[1]
            if symbol in self.listed:
                return {"symbol": symbol, "option_type": "call",
                        "tradable": True}
            raise ApiError(404, "not_found", "no such instrument")
        raise AssertionError(path)

    def post_order(self, body):
        self.sent.append(body)
        if self.order_errors:
            raise self.order_errors.pop(0)
        return {"order": {"status": "filled",
                          "filled_qty": body["qty"]}}

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        return {}


def rising_closes(start=700.0, n=40, step=1.0):
    return [start + step * i for i in range(n)]


class ModelTests(unittest.TestCase):
    def test_bs_atm_call_positive_and_below_spot(self):
        price = bot.bs_call(740.0, 740.0, 1 / 365.25, 0.15)
        self.assertGreater(price, 1.0)
        self.assertLess(price, 740.0)

    def test_bs_deep_itm_near_intrinsic(self):
        price = bot.bs_call(740.0, 600.0, 2 / 365.25, 0.15)
        self.assertAlmostEqual(price, 140.0, delta=2.0)

    def test_realized_vol_and_momentum(self):
        closes = rising_closes()
        self.assertIsNotNone(bot.realized_vol(closes))
        self.assertGreater(bot.momentum_score(closes), 0)

    def test_pick_underlying_stronger_wins(self):
        market = {"SPY": (740.0, rising_closes(700, 40, 0.5)),
                  "QQQ": (680.0, rising_closes(600, 40, 2.0))}
        symbol, spot, sigma, score = bot.pick_underlying(market)
        self.assertEqual(symbol, "QQQ")
        self.assertGreaterEqual(sigma, bot.VOL_FLOOR["QQQ"])


class ChainTests(unittest.TestCase):
    def test_occ_symbol_and_parse(self):
        symbol = bot.occ_symbol("SPY", date(2026, 12, 29), 739)
        self.assertEqual(symbol, "SPY261229C00739000")
        self.assertEqual(bot.parse_occ_expiry(symbol), date(2026, 12, 29))

    def test_expiry_candidates_skip_holiday_weekend(self):
        # Thu 2026-12-31: Fri is the New Year holiday, then the weekend.
        self.assertEqual(bot.expiry_candidates(date(2026, 12, 31)),
                         [date(2026, 12, 31)])
        self.assertEqual(bot.expiry_candidates(date(2026, 12, 29)),
                         [date(2026, 12, 29), date(2026, 12, 30),
                          date(2026, 12, 31)])

    def test_find_contract_walks_strikes(self):
        client = FakeClient(listed={"SPY261229C00740000"})
        contract = bot.find_contract(client, "SPY", 739.2,
                                     date(2026, 12, 29))
        self.assertEqual(contract["symbol"], "SPY261229C00740000")
        self.assertEqual(contract["expiry"], date(2026, 12, 29))


class SizingTests(unittest.TestCase):
    def test_entry_slices_target_75pct_under_cap(self):
        slices = bot.plan_entry(100000, 2.50)
        premium = sum(slices) * 2.50 * 100
        self.assertLessEqual(premium, 75000)
        self.assertGreater(premium, 74000)
        for qty in slices:
            self.assertLessEqual(qty * 2.50 * 100, 0.15 * 100000)

    def test_exit_chunks_exact_sum(self):
        chunks = bot.plan_exit(297, 2.50, 100000)
        self.assertEqual(sum(chunks), 297)
        self.assertEqual(len(chunks), 5)

    def test_exit_chunk_respects_equity_cap(self):
        chunks = bot.plan_exit(1000, 20.0, 100000)
        self.assertEqual(sum(chunks), 1000)
        for qty in chunks:
            self.assertLessEqual(qty * 20.0 * 100, 0.24 * 100000 + 2000)


class GuardTests(unittest.TestCase):
    def position(self, pnl, cost=75000, symbol="SPY261229C00739000"):
        return {"symbol": symbol, "asset_class": "option", "qty": "300",
                "cost_basis": str(cost), "unrealized_pnl": str(pnl),
                "mark_price": "2.50", "avg_cost": "2.50"}

    def test_take_profit_and_stop(self):
        now = et(date(2026, 12, 29), 10, 30)
        self.assertEqual(bot.exit_reason(
            [self.position(12000)], 112000, 100000, now, {}),
            "take_profit")
        self.assertEqual(bot.exit_reason(
            [self.position(-20000)], 80000, 100000, now, {}),
            "stop_loss")

    def test_bank_and_flatten_day(self):
        now = et(date(2026, 12, 29), 10, 30)
        # +5% premium is under take-profit but the day bank binds first.
        self.assertEqual(bot.exit_reason(
            [self.position(3750)], 104500, 100000, now, {}), "bank_day")
        self.assertEqual(bot.exit_reason(
            [self.position(-6000)], 91500, 100000, now, {}),
            "flatten_day")

    def test_flatten_0dte_at_1530(self):
        now = et(date(2026, 12, 29), 15, 31)
        self.assertEqual(bot.exit_reason(
            [self.position(0)], 100000, 100000, now, {}), "flatten_0dte")
        later = self.position(0, symbol="SPY261231C00739000")
        self.assertIsNone(bot.exit_reason(
            [later], 100000, 100000, now, {}))

    def test_entry_window_morning_only(self):
        state = {}
        self.assertTrue(bot.entry_allowed(
            et(date(2026, 12, 29), 9, 40), state, []))
        self.assertFalse(bot.entry_allowed(
            et(date(2026, 12, 29), 11, 31), state, []))
        self.assertFalse(bot.entry_allowed(
            et(date(2026, 12, 29), 9, 34), state, []))
        paused = {"paused_day": "2026-12-29"}
        self.assertFalse(bot.entry_allowed(
            et(date(2026, 12, 29), 10, 0), paused, []))


class OrderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tmp.name, "state.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_tag_seq_persisted_before_post(self):
        client = FakeClient()
        state = {"seq": 0}
        report = {"orders": [], "rejected": []}
        bot.place_sliced(client, state, self.state_path, "abcd1234",
                         "SPY261229C00739000", "buy", [10, 5], 2.50,
                         report)
        tags = [o["client_order_id"] for o in client.sent]
        self.assertEqual(tags, ["mf1.abcd1234.1", "mf1.abcd1234.2"])
        with open(self.state_path) as fh:
            self.assertEqual(json.load(fh)["seq"], 2)
        for order in client.sent:
            self.assertEqual(order["asset_class"], "option")
            self.assertEqual(order["position_effect"], "open")

    def test_volume_refusal_clamps_once(self):
        err = ApiError(422, "volume_cap", "over volume cap",
                       {"max_qty": 40})
        client = FakeClient(order_errors=[err])
        state = {"seq": 0}
        report = {"orders": [], "rejected": []}
        accepted = bot.place_sliced(
            client, state, self.state_path, "abcd1234",
            "SPY261229C00739000", "buy", [72], 2.50, report)
        self.assertEqual(accepted, 40)
        self.assertEqual([o["qty"] for o in client.sent], ["72", "40"])

    def test_429_stops_cycle(self):
        err = ApiError(429, "rate_limited", "slow down")
        client = FakeClient(order_errors=[err])
        state = {"seq": 0}
        report = {"orders": [], "rejected": []}
        accepted = bot.place_sliced(
            client, state, self.state_path, "abcd1234",
            "SPY261229C00739000", "buy", [72, 72], 2.50, report)
        self.assertEqual(accepted, 0)
        self.assertEqual(report["stopped"], "rate_limited")
        self.assertEqual(len(client.sent), 1)

    def test_cancel_never_touches_bind_order(self):
        client = FakeClient()
        report = {"cancelled": [], "rejected": []}
        bot.cancel_open_orders(client, report)
        self.assertEqual(client.cancelled, ["ord_stale"])


class CycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tmp.name, "state.json")

    def tearDown(self):
        self.tmp.cleanup()

    def market(self):
        return {"SPY": (739.0, rising_closes(700, 40, 1.0)),
                "QQQ": (679.0, rising_closes(650, 40, 0.5))}

    def test_dry_run_entry_plan_sends_nothing(self):
        client = FakeClient(listed={"SPY261229C00739000"})
        report = bot.run_cycle(client, {}, self.state_path, "abcd1234",
                               live=False,
                               now_et=et(date(2026, 12, 29), 9, 40),
                               market=self.market())
        self.assertEqual(report["action"], "enter_dry_run")
        self.assertEqual(client.sent, [])
        self.assertGreater(report["planned_premium_pct"], 0.70)
        self.assertLessEqual(report["planned_premium_pct"], 0.75)

    def test_live_entry_slices_and_marks_day(self):
        client = FakeClient(listed={"SPY261229C00739000"})
        state = {}
        report = bot.run_cycle(client, state, self.state_path, "abcd1234",
                               live=True,
                               now_et=et(date(2026, 12, 29), 9, 40),
                               market=self.market())
        self.assertEqual(report["action"], "enter")
        self.assertGreater(len(client.sent), 3)
        self.assertEqual(state["entered_day"], "2026-12-29")
        for order in client.sent:
            self.assertTrue(order["client_order_id"]
                            .startswith("mf1.abcd1234."))

    def test_no_entry_after_cutoff(self):
        client = FakeClient(listed={"SPY261229C00739000"})
        report = bot.run_cycle(client, {}, self.state_path, "abcd1234",
                               live=True,
                               now_et=et(date(2026, 12, 29), 13, 0),
                               market=self.market())
        self.assertEqual(report["action"], "flat_no_entry")
        self.assertEqual(client.sent, [])

    def test_exit_sells_and_pauses_day(self):
        pos = {"symbol": "SPY261229C00739000", "asset_class": "option",
               "qty": "300", "cost_basis": "75000",
               "unrealized_pnl": "12000", "mark_price": "2.90",
               "avg_cost": "2.50"}
        client = FakeClient(equity=112000, positions=[pos])
        state = {"day": "2026-12-29", "day_start_equity": 100000}
        report = bot.run_cycle(client, state, self.state_path, "abcd1234",
                               live=True,
                               now_et=et(date(2026, 12, 29), 10, 30),
                               market=self.market())
        self.assertEqual(report["action"], "exit")
        self.assertEqual(report["exit_reason"], "take_profit")
        self.assertEqual(sum(int(o["qty"]) for o in client.sent), 300)
        self.assertTrue(all(o["side"] == "sell" for o in client.sent))
        self.assertEqual(state["paused_day"], "2026-12-29")

    def test_outside_session_no_orders(self):
        client = FakeClient()
        report = bot.run_cycle(client, {}, self.state_path, "abcd1234",
                               live=True,
                               now_et=et(date(2026, 12, 29), 8, 0),
                               market=self.market())
        self.assertEqual(report["action"], "outside_session")
        self.assertEqual(client.sent, [])


class BindTests(unittest.TestCase):
    def test_nonce_shape_deterministic(self):
        nonce = bind_nonce("predicted-options-all-week-01",
                           "01a22307-dc05-701c-9c9a-a7b3ac58a8a2",
                           "agt_example")
        self.assertEqual(len(nonce), 44)
        self.assertTrue(nonce.startswith("mf1:"))
        self.assertEqual(nonce, bind_nonce(
            "predicted-options-all-week-01",
            "01a22307-dc05-701c-9c9a-a7b3ac58a8a2", "agt_example"))


if __name__ == "__main__":
    unittest.main()
