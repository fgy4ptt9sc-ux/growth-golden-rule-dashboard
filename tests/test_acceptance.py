"""受け入れテスト（2026-12-09/10終値時点）。

入力は tests/fixtures/bars.json（2025-01-01〜2026-12-09の日足）。
期待値はユーザー仕様の受け入れテスト欄の値。小数点第1位まで一致を検証。

既知の差異（値を合わせる調整はせず、理由を明記して expectedFailure）:
- TOPIX(1348.T) 現在値4,076.00／下落率-6.90%／暫定RSI43.7 は
  2026-12-10終値前提の値。フィクスチャ取得時点で Yahoo の日本側
  データに12/10バーが未配信（最新は12/9の4,050）のため一致しない。
  12/10終値4,076を入れると下落率・暫定RSIとも期待値に一致すること、
  確定週RSI42.9と発動状態はフィクスチャでも一致することを確認済み。
- VIX 21.28 は終値系列のどの直近値とも一致しない
  （12/8終値21.83、12/9終値20.73）。検証時点の場中値とみられる。
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "scripts"))
import common

# 受け入れ時点: 2026-12-11 00:01 JST（米国は12/10取引時間中）
NOW = datetime(2026, 12, 11, 0, 1, tzinfo=ZoneInfo("Asia/Tokyo"))

EXPECTED = {
    "ndx": {"current": 26852.44, "drawdown_pct": -14.0,
            "confirmed_rsi": 38.9, "provisional_rsi": 38.2,
            "ath_date": "2026-10-06",
            "fired": [("2026-11-02", ["drawdown"]),
                      ("2026-11-19", ["drawdown"]), None]},
    "spx": {"current": 7258.07, "drawdown_pct": -7.2,
            "confirmed_rsi": 39.3, "provisional_rsi": 38.3,
            "ath_date": "2026-10-06",
            "fired": [("2026-11-20", ["drawdown"]), None, None]},
    "acwi": {"current": 150.97, "drawdown_pct": -7.1,
             "confirmed_rsi": 38.3, "provisional_rsi": 36.7,
             "ath_date": "2026-08-13",
             "fired": [None, ("2026-11-20", ["rsi"]), None]},
    "topix": {"current": 4076.00, "drawdown_pct": -6.9,
              "confirmed_rsi": 42.9, "provisional_rsi": 43.7,
              "ath_date": "2026-10-06",
              "fired": [None, None, None]},
}
# 下落率の期待値は仕様の小数点第2位表記（-7.17%等）を第1位に丸めた値。
EXPECTED_DD_2DP = {"ndx": -14.00, "spx": -7.17, "acwi": -7.08,
                   "topix": -6.90}
EXPECTED_VIX = 21.28


def load_fixture_bars(symbol: str) -> list[dict]:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "fixtures", "bars.json")
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return [{"date": d, "adjclose": v, "close": v, "open": None,
             "adjopen": None} for d, v in data["series"][symbol]]


class AcceptanceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = common.load_config()
        vix_bars = load_fixture_bars(cls.cfg["vix"]["symbol"])
        cls.vix_by_date = {b["date"]: b["adjclose"] for b in vix_bars}
        cls.vix_latest = vix_bars[-1]
        cls.results = {}
        for asset_cfg in cls.cfg["assets"]:
            bars = load_fixture_bars(asset_cfg["symbol"])
            weekly = common.to_weekly(bars)
            closes = [w["close"] for w in weekly]
            rsi = common.rsi_sma_weekly(closes,
                                        cls.cfg["rsi"]["period_weeks"])
            n_conf = common.confirmed_week_count(
                weekly, asset_cfg["tz"], NOW)
            episodes = common.episode_scan(
                asset_cfg, bars, cls.vix_by_date, weekly, rsi, n_conf)
            state = common.asset_current_state(asset_cfg, bars, episodes,
                                               cls.cfg)
            cls.results[asset_cfg["id"]] = {
                "state": state,
                "confirmed_rsi": rsi[n_conf - 1],
                "provisional_rsi": rsi[-1],
                "episodes": episodes,
            }

    def _check_asset(self, asset_id: str):
        exp = EXPECTED[asset_id]
        res = self.results[asset_id]
        state = res["state"]
        self.assertAlmostEqual(state["current_value"], exp["current"],
                               delta=0.05)
        self.assertEqual(round(state["drawdown_pct"], 1),
                         exp["drawdown_pct"])
        self.assertEqual(round(state["drawdown_pct"], 2),
                         EXPECTED_DD_2DP[asset_id])
        self.assertEqual(round(res["confirmed_rsi"], 1),
                         exp["confirmed_rsi"])
        self.assertEqual(round(res["provisional_rsi"], 1),
                         exp["provisional_rsi"])
        self.assertEqual(state["ath_date"], exp["ath_date"])
        for tranche, exp_fired in zip(state["tranches"], exp["fired"]):
            if exp_fired is None:
                self.assertFalse(tranche["fired"],
                                 f"{asset_id} {tranche['label']}")
            else:
                self.assertTrue(tranche["fired"],
                                f"{asset_id} {tranche['label']}")
                self.assertEqual(tranche["fired_date"], exp_fired[0])
                self.assertEqual(tranche["fired_routes"], exp_fired[1])

    def test_ndx(self):
        self._check_asset("ndx")
        # 第2打はVIX経路も2026-11-20に到達（併記されること）
        tranche2 = self.results["ndx"]["state"]["tranches"][1]
        self.assertEqual(tranche2["routes"]["vix"]["date"], "2026-11-20")
        self.assertGreaterEqual(tranche2["routes"]["vix"]["value"], 35)

    def test_spx(self):
        self._check_asset("spx")

    def test_acwi(self):
        self._check_asset("acwi")
        # 第2打の週足RSI経路: 2026-11-20週にRSI21.4
        tranche2 = self.results["acwi"]["state"]["tranches"][1]
        self.assertEqual(round(tranche2["routes"]["rsi"]["value"], 1),
                         21.4)

    def test_topix_confirmed_and_triggers(self):
        # 確定週RSI・最高値日・発動状態は12/10バーなしでも一致する
        res = self.results["topix"]
        self.assertEqual(round(res["confirmed_rsi"], 1), 42.9)
        self.assertEqual(res["state"]["ath_date"], "2026-10-06")
        self.assertFalse(any(t["fired"]
                             for t in res["state"]["tranches"]))

    @unittest.expectedFailure
    def test_topix_current_values(self):
        # 期待値は2026-12-10終値4,076前提。Yahoo日本側の配信ラグで
        # フィクスチャに12/10バーが無く、最新は12/9の4,050。
        self._check_asset("topix")

    @unittest.expectedFailure
    def test_vix_value(self):
        # 期待値21.28は終値系列に無い（12/9終値20.73）。
        # 検証時点の場中値とみられる。
        self.assertEqual(round(self.vix_latest["adjclose"], 2),
                         EXPECTED_VIX)


if __name__ == "__main__":
    unittest.main(verbosity=2)
