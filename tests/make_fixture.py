"""受け入れテスト用フィクスチャ生成（手動実行）。

2026-12-09終値時点の日足（2025-01-01以降）を Yahoo Finance から取得し
tests/fixtures/bars.json に保存する。米国銘柄は12/9終値、TOPIX(1348.T)
は日本側データ配信ラグで12/10バーが未配信の時点の系列。
ライブ取得データへの一致テストは adjclose の後日修正で誤失敗するため
行わず、このフィクスチャに対して受け入れ値を検証する。
"""

from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "scripts"))
import common

CUTOFF_START = "2025-01-01"
CUTOFF_END = "2026-12-09"


def main() -> int:
    cfg = common.load_config()
    period2 = int(time.time()) + 86400
    series = {}
    symbols = [(a["symbol"], a["tz"]) for a in cfg["assets"]]
    symbols.append((cfg["vix"]["symbol"], cfg["vix"]["tz"]))
    for symbol, tz in symbols:
        fetched = common.fetch_daily(symbol, 0, period2, tz)
        bars = [[b["date"], round(b["adjclose"], 6)]
                for b in fetched["bars"]
                if CUTOFF_START <= b["date"] <= CUTOFF_END]
        series[symbol] = bars
        print(symbol, len(bars), bars[0], bars[-1])
    out = {
        "description": "受け入れテスト入力（日足・調整後終値）。"
                       "2025-01-01〜2026-12-09。米国銘柄は12/9終値、"
                       "1348.Tは12/10バー未配信時点の系列。",
        "source": "Yahoo Finance chart API adjclose",
        "cutoff_end": CUTOFF_END,
        "series": series,
    }
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "fixtures", "bars.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print("saved", path, os.path.getsize(path), "bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
