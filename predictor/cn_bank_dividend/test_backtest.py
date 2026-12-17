import unittest

import pandas as pd

import backtest as bt


class MechanicsTest(unittest.TestCase):
    def setUp(self):
        cal = pd.bdate_range("2015-01-01", "2016-12-31")
        price = pd.Series(10.0, index=cal)
        divs = pd.DataFrame({"ex_date": [pd.Timestamp("2015-07-01")], "cash10": [5.0], "bonus10": [2.0]})
        rights = pd.DataFrame({"ex_date": [pd.Timestamp("2016-03-01")], "ratio10": [1.0], "price": [5.0]})
        bt.NAMES["T"] = "T"
        self.market = bt.build_market(["T"], {"T": price}, {"T": divs}, {"T": rights}, cal)

    def test_cash_mode_dividend_bonus_and_rights(self):
        res = bt.simulate(self.market, ["T"], 2015, 1, "mcap", "cash")
        s = res["series"]
        sh0 = bt.ANNUAL_AMOUNT * (1 - bt.FEE_RATE) / 10
        self.assertAlmostEqual(s["div"].sum(), sh0 * 0.5)  # 0.5/share on original shares
        sh1 = sh0 * 1.2 + sh0  # 10送2, then the 2016-01 buy
        self.assertAlmostEqual(s["contrib"].sum(), 2 * bt.ANNUAL_AMOUNT + sh1 * 0.1 * 5.0)  # 10配1 @5
        self.assertAlmostEqual(s["value"].iloc[-1], sh1 * 1.1 * 10)

    def test_reinvest_mode_buys_shares(self):
        res = bt.simulate(self.market, ["T"], 2015, 1, "mcap", "reinvest")
        self.assertEqual(res["series"]["div"].sum(), 0)
        sh0 = bt.ANNUAL_AMOUNT * (1 - bt.FEE_RATE) / 10
        expected = sh0 * 1.2 + sh0 * 0.5 * (1 - bt.FEE_RATE) / 10
        jul = res["series"].loc["2015-07-01", "value"]
        self.assertAlmostEqual(jul, expected * 10)

    def test_xirr(self):
        flows = [(pd.Timestamp("2015-01-01"), -100.0), (pd.Timestamp("2016-01-01"), 110.0)]
        self.assertAlmostEqual(bt.xirr(flows), 0.1, delta=1e-3)

    def test_longest_underwater_percentage_uses_calendar_days(self):
        idx = pd.to_datetime(["2020-01-01", "2020-01-02", "2020-01-06", "2020-01-10"])
        res = {
            "series": pd.DataFrame(
                {
                    "value": [100.0, 90.0, 95.0, 100.0],
                    "contrib": [100.0, 0.0, 0.0, 0.0],
                    "div": [0.0, 0.0, 0.0, 0.0],
                },
                index=idx,
            ),
            "flows": [(idx[0], -100.0)],
            "picks": [],
        }

        result = bt.metrics(res)

        self.assertEqual(result["longest_underwater_days"], 8)
        self.assertAlmostEqual(result["longest_underwater_pct"], 8 / 9)


if __name__ == "__main__":
    unittest.main()
