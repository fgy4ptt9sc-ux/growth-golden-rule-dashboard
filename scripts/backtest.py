"""全期間バックテスト検証スクリプト（日次バッチとは分離）。

買い増し枠100を置き、4方式を比較する:
  A 一括投入して保有
  B 段階買い・保有継続
  C 段階買い＋新高値回復で利確し現金へ戻す
  D 段階買い＋弱気ダイバージェンス利確（利確圏点灯）で現金へ戻す

資金管理（ルール6）: 枠は最初に一度だけ用意し、新しいエピソードで
再設定しない。各打の投入額は枠100に対する割合（C/Dで利確して現金に
戻った後も同じ割合）。未投入現金は次のエピソードへ繰り越し、
投入済み資金は保有を継続し再利用しない。追加資金なし。現金金利0%。

検証は2系統:
  1. 週足近似（エビデンス 2026-12-10検証との突合用。
     シグナル・約定とも週足終値、VIXは週足終値で近似）
  2. 日次方式（シグナルは当日終値、仮想約定は翌取引日の始値／終値）

窓（全期間／2000年〜／2010年〜／2020年〜=アウトオブサンプル）、
ウォークフォワード（年代別窓）、閾値感度分析、シグナル明細も出す。
結果は data/verification.json と data/verification_signals.json に保存。
エビデンスと再現できない場合は reproduced=false とし、
ダッシュボードでは「検証済み」と表示しない。
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common

ROOT = common.ROOT
DATA_DIR = os.path.join(ROOT, "data")

# エビデンス（2026-12-10検証。週足近似、手数料・スリッページ控除前、
# 現金金利0%。買い増し枠100の最終倍率）
EVIDENCE = {
    "source": "2026-12-10検証（週足近似、控除前、現金金利0%）",
    "weekly_full": {
        "ndx": {"period": "1985〜", "A": 243.95, "B": 175.70, "C": 4.01,
                "D": 8.60, "dd_A": -83, "dd_B": -83, "dd_C": -38,
                "dd_D": -31, "cagr_A": 14.3, "cagr_B": 13.4},
        "spx": {"period": "1970〜", "A": 78.04, "B": 87.02, "C": 3.52,
                "D": 6.14, "dd_A": -56, "dd_B": -56, "dd_C": -29,
                "dd_D": -36, "cagr_A": 8.0, "cagr_B": 8.2},
        "acwi": {"period": "2008〜", "A": 4.26, "B": 5.33, "C": 2.06,
                 "D": 2.60, "dd_A": -56, "dd_B": -39,
                 "cagr_A": 8.1, "cagr_B": 9.4},
        "topix": {"period": "2009〜", "A": 6.07, "B": 6.73, "C": 1.73,
                  "D": 1.78, "dd_A": -29, "dd_B": -29,
                  "cagr_A": 10.8, "cagr_B": 11.5},
    },
    "weekly_window_2000": {"ndx": {"A": 7.61, "B": 8.18, "C": 2.60,
                                   "D": 3.31}},
    "weekly_B_delay_1week": {"ndx": 186.57, "spx": 84.67, "acwi": 5.26,
                             "topix": 6.50},
    "notes": [
        "段階買い（B）と一括（A）の優劣は開始時期の窓で入れ替わる。"
        "NASDAQ100の1985年開始では一括が大幅に勝ち、2000年開始では"
        "段階買いが勝つ。2000年以降の窓ではほぼ互角〜段階買いがやや有利。",
        "段階買いの価値はリターン最大化ではなく、深い下落で取得価格を"
        "改善し入口の痛みをならすことにある。",
        "利確して現金に戻す方式（C/D）は最大DDが浅くなる代わりに"
        "最終資産がBの1/3〜1/20となり、機械的利確は棄却。",
        "全資産とも期末現金0（最終的に全額投入）、現金保有週の割合は"
        "3〜20%。",
        "約定をシグナル週終値から翌週終値へ遅らせても、B方式の最終"
        "倍率の変化は数%以内で結論は変わらない。",
        "価格指数の系列は配当分だけ実績が下振れするため、資産間の"
        "倍率比較は前提の差を割り引いて読む。VIX条件は週足終値で近似"
        "（本番判定は日次終値）。TOPIXは1348.T（連動ETF）の代理系列。",
    ],
}

WINDOWS = [("full", None), ("2000", "2000-01-01"), ("2010", "2010-01-01"),
           ("2020_oos", "2020-01-01")]


def _metrics(eq: list[float], dates: list[str], cash_end: float,
             invested: float, cash_periods: int, frame: float) -> dict:
    peak = 0.0
    mdd = 0.0
    for e in eq:
        peak = max(peak, e)
        if peak > 0:
            mdd = min(mdd, e / peak - 1.0)
    multiple = eq[-1] / frame if eq else None
    years = None
    cagr = None
    if len(dates) >= 2:
        years = (date.fromisoformat(dates[-1])
                 - date.fromisoformat(dates[0])).days / 365.25
        if years > 0 and multiple and multiple > 0:
            cagr = (multiple ** (1.0 / years) - 1.0) * 100.0
    return {
        "multiple": common.round_or_none(multiple, 2),
        "max_dd_pct": round(mdd * 100.0, 1),
        "cagr_pct": common.round_or_none(cagr, 1),
        "end_cash": round(cash_end, 2),
        "invested_total": round(invested, 2),
        "cash_period_ratio_pct": round(
            cash_periods / len(eq) * 100.0, 1) if eq else None,
        "start_date": dates[0] if dates else None,
        "end_date": dates[-1] if dates else None,
        "years": common.round_or_none(years, 1),
    }


def _tranches_with_overrides(asset_cfg: dict, dd_shift=0.0, vix_shift=0.0,
                             rsi_override=None) -> list[dict]:
    out = []
    for t in asset_cfg["tranches"]:
        nt = dict(t)
        nt["drawdown_pct"] = t["drawdown_pct"] + dd_shift
        if t.get("vix_min") is not None:
            nt["vix_min"] = t["vix_min"] + vix_shift
        if t.get("rsi_max") is not None and rsi_override is not None:
            nt["rsi_max"] = rsi_override
        out.append(nt)
    return out


def sim_weekly(asset_cfg: dict, weekly: list[dict],
               vix_weekly: dict[str, float], cfg: dict, method: str,
               delay_weeks: int = 0, cost_per_side: float = 0.0,
               tranches_cfg: list[dict] | None = None,
               rsi_series: list | None = None,
               div_confirm_idx: set | None = None) -> dict:
    """週足近似シミュレーション。シグナル・約定とも週足終値。

    delay_weeks=1 の場合は約定を翌週終値に遅らせる（B方式の比較用）。
    D方式は利確圏点灯週に全売却し、発動済みフラグをリセットするが、
    売却週には再買いしない。点灯中（RSI50未満で解除まで）は
    新たな過熱監視を開始しない。
    """
    frame = cfg["backtest"]["frame"]
    tranches_cfg = tranches_cfg or asset_cfg["tranches"]
    closes = [w["close"] for w in weekly]
    dates = [w["last_date"] for w in weekly]
    # 窓計算では RSI・ダイバージェンスを全期間系列から取った値を渡す
    # （エビデンス再現で確認した方式。資金・エピソードは窓開始でリセット）
    rsi = rsi_series if rsi_series is not None else \
        common.rsi_sma_weekly(closes, cfg["rsi"]["period_weeks"])
    tp_cfg = cfg["take_profit"]
    div_confirm = div_confirm_idx if div_confirm_idx is not None else {
        ev["confirm_idx"] for ev in
        common.bearish_divergence_events(
            closes, rsi, tp_cfg["pivot_wing_weeks"])}

    cash = float(frame)
    shares = 0.0
    invested = 0.0
    eq: list[float] = []
    cash_weeks = 0
    signals = []

    if method == "A":
        shares = cash * (1.0 - cost_per_side) / closes[0]
        invested = cash
        cash = 0.0
        eq = [shares * c for c in closes]
        result = _metrics(eq, dates, cash, invested, 0, frame)
        result["signals"] = []
        return result

    ath = closes[0]
    ath_date = dates[0]
    fired = [False] * len(tranches_cfg)
    pending: list[float] = []
    overheat = False
    div_confirmed = False
    tp_active = False
    tp_activated_idx = None

    for i, w in enumerate(weekly):
        c = closes[i]
        r = rsi[i]
        sold_this_week = False
        # 遅延約定（翌週終値）
        for amt in pending:
            a = min(amt, cash)
            if a > 0:
                shares += a * (1.0 - cost_per_side) / c
                cash -= a
                invested += a
        pending = []
        # 新高値でエピソードリセット（Cは利確して現金へ）
        if c > ath:
            if method == "C" and shares > 0:
                cash += shares * c * (1.0 - cost_per_side)
                shares = 0.0
                sold_this_week = True
            ath = c
            ath_date = dates[i]
            fired = [False] * len(tranches_cfg)
        # 利確圏ラッチ（Dの売却判定）
        if r is not None:
            if not tp_active:
                if r >= tp_cfg["rsi_overheat"] and not overheat:
                    overheat = True
                    div_confirmed = False
                if overheat and i in div_confirm:
                    div_confirmed = True
                if overheat and div_confirmed \
                        and r < tp_cfg["rsi_overheat"]:
                    tp_active = True
                    tp_activated_idx = i
                    overheat = False
                    div_confirmed = False
                    if method == "D" and shares > 0:
                        cash += shares * c * (1.0 - cost_per_side)
                        shares = 0.0
                        fired = [False] * len(tranches_cfg)
                        sold_this_week = True
            elif i > tp_activated_idx and r < tp_cfg["rsi_release"]:
                tp_active = False
                tp_activated_idx = None
        # 各打の発動判定（Dの売却週は再買いしない）
        if not (method == "D" and sold_this_week):
            dd_pct = (c / ath - 1.0) * 100.0
            vix = vix_weekly.get(w["week_key"])
            for ti, t in enumerate(tranches_cfg):
                if fired[ti]:
                    continue
                routes = []
                if dd_pct <= t["drawdown_pct"]:
                    routes.append("drawdown")
                if t.get("vix_min") is not None and vix is not None \
                        and vix >= t["vix_min"]:
                    routes.append("vix")
                if t.get("rsi_max") is not None and r is not None \
                        and r <= t["rsi_max"]:
                    routes.append("rsi")
                if routes:
                    fired[ti] = True
                    amt = t["fraction"] * frame
                    signals.append({
                        "date": dates[i], "tranche": t["label"],
                        "routes": routes, "price": round(c, 4),
                        "drawdown_pct": round(dd_pct, 2),
                        "episode_ath": round(ath, 4),
                        "episode_ath_date": ath_date,
                        "amount": round(amt, 2),
                    })
                    if delay_weeks > 0:
                        pending.append(amt)
                    else:
                        a = min(amt, cash)
                        if a > 0:
                            shares += a * (1.0 - cost_per_side) / c
                            cash -= a
                            invested += a
        eq.append(cash + shares * c)
        if cash > 0.01:
            cash_weeks += 1

    result = _metrics(eq, dates, cash, invested, cash_weeks, frame)
    result["signals"] = signals
    return result


def sim_daily(asset_cfg: dict, bars: list[dict],
              vix_by_date: dict[str, float], cfg: dict, method: str,
              exec_price: str = "next_open",
              cost_per_side: float = 0.0) -> dict:
    """日次方式シミュレーション。

    シグナルは当日終値で判定し、仮想約定は翌取引日の始値
    （exec_price="next_open"、調整後始値）または終値
    （"next_close"）。週足RSI経路は確定週の最終取引日にシグナル。
    シグナル確定日と仮想約定日を分離して記録する。
    """
    frame = cfg["backtest"]["frame"]
    tranches_cfg = asset_cfg["tranches"]
    weekly = common.to_weekly(bars)
    closes_w = [w["close"] for w in weekly]
    rsi_w = common.rsi_sma_weekly(closes_w, cfg["rsi"]["period_weeks"])
    # 最終週は進行中の可能性があるためRSI経路・利確圏判定から除く
    rsi_by_date = {weekly[i]["last_date"]: rsi_w[i]
                   for i in range(len(weekly) - 1)
                   if rsi_w[i] is not None}
    tp_cfg = cfg["take_profit"]
    conf_closes = closes_w[:-1]
    conf_rsi = rsi_w[:-1]
    conf_dates = [w["last_date"] for w in weekly[:-1]]
    div_confirm_dates = {
        conf_dates[ev["confirm_idx"]]
        for ev in common.bearish_divergence_events(
            conf_closes, conf_rsi, tp_cfg["pivot_wing_weeks"])}

    cash = float(frame)
    shares = 0.0
    invested = 0.0
    eq: list[float] = []
    dates = [b["date"] for b in bars]
    cash_days = 0
    signals = []

    if method == "A":
        shares = cash * (1.0 - cost_per_side) / bars[0]["adjclose"]
        invested = cash
        cash = 0.0
        eq = [shares * b["adjclose"] for b in bars]
        result = _metrics(eq, dates, cash, invested, 0, frame)
        result["signals"] = []
        return result

    ath = bars[0]["adjclose"]
    ath_date = bars[0]["date"]
    fired = [False] * len(tranches_cfg)
    pending: list[dict] = []  # {side: buy/sell, amount}
    overheat = False
    div_confirmed = False
    tp_active = False
    tp_activated_date = None

    for i, b in enumerate(bars):
        price = b["adjclose"]
        # 前日シグナルの約定（翌取引日の始値／終値）
        for order in pending:
            exec_px = (b["adjopen"] if exec_price == "next_open"
                       else price)
            if exec_px is None or exec_px <= 0:
                exec_px = price
            if order["side"] == "buy":
                a = min(order["amount"], cash)
                if a > 0:
                    shares += a * (1.0 - cost_per_side) / exec_px
                    cash -= a
                    invested += a
                    order["signal"]["exec_date"] = b["date"]
                    order["signal"]["exec_price"] = round(exec_px, 4)
            else:
                if shares > 0:
                    cash += shares * exec_px * (1.0 - cost_per_side)
                    shares = 0.0
        pending = []

        sold_signal_today = False
        if price > ath:
            if method == "C" and shares > 0:
                pending.append({"side": "sell", "amount": None,
                                "signal": {}})
                sold_signal_today = True
            ath = price
            ath_date = b["date"]
            fired = [False] * len(tranches_cfg)

        r = rsi_by_date.get(b["date"])
        if r is not None:
            if not tp_active:
                if r >= tp_cfg["rsi_overheat"] and not overheat:
                    overheat = True
                    div_confirmed = False
                if overheat and b["date"] in div_confirm_dates:
                    div_confirmed = True
                if overheat and div_confirmed \
                        and r < tp_cfg["rsi_overheat"]:
                    tp_active = True
                    tp_activated_date = b["date"]
                    overheat = False
                    div_confirmed = False
                    if method == "D" and shares > 0:
                        pending.append({"side": "sell", "amount": None,
                                        "signal": {}})
                        fired = [False] * len(tranches_cfg)
                        sold_signal_today = True
            elif b["date"] > tp_activated_date \
                    and r < tp_cfg["rsi_release"]:
                tp_active = False
                tp_activated_date = None

        if not (method == "D" and sold_signal_today):
            dd_pct = (price / ath - 1.0) * 100.0
            vix = vix_by_date.get(b["date"])
            for ti, t in enumerate(tranches_cfg):
                if fired[ti]:
                    continue
                routes = []
                if dd_pct <= t["drawdown_pct"]:
                    routes.append("drawdown")
                if t.get("vix_min") is not None and vix is not None \
                        and vix >= t["vix_min"]:
                    routes.append("vix")
                if t.get("rsi_max") is not None and r is not None \
                        and b["date"] > ath_date and r <= t["rsi_max"]:
                    routes.append("rsi")
                if routes:
                    fired[ti] = True
                    amt = t["fraction"] * frame
                    sig = {
                        "date": b["date"], "tranche": t["label"],
                        "routes": routes, "price": round(price, 4),
                        "drawdown_pct": round(dd_pct, 2),
                        "episode_ath": round(ath, 4),
                        "episode_ath_date": ath_date,
                        "amount": round(amt, 2),
                        "exec_date": None, "exec_price": None,
                    }
                    signals.append(sig)
                    pending.append({"side": "buy", "amount": amt,
                                    "signal": sig})
        eq.append(cash + shares * price)
        if cash > 0.01:
            cash_days += 1

    result = _metrics(eq, dates, cash, invested, cash_days, frame)
    result["signals"] = signals
    return result


def enrich_signals(signals: list[dict], period_closes: list[tuple]) -> list[dict]:
    """シグナルに最大追加下落と回復期間を付ける。

    period_closes: [(date, close)] 昇順。最大追加下落は発動後、
    エピソード最高値に対する下落率の最小値（新高値回復まで）。
    回復期間は発動日から終値がエピソード最高値以上になるまでの日数。
    """
    dates = [d for d, _ in period_closes]
    closes = [c for _, c in period_closes]
    index = {d: i for i, d in enumerate(dates)}
    out = []
    for sig in signals:
        i0 = index.get(sig["date"])
        rec = dict(sig)
        if i0 is None:
            rec["max_additional_drawdown_pct"] = None
            rec["recovery_days"] = None
            out.append(rec)
            continue
        ath = sig["episode_ath"]
        min_dd = sig["drawdown_pct"]
        recovery = None
        for j in range(i0, len(closes)):
            dd = (closes[j] / ath - 1.0) * 100.0
            min_dd = min(min_dd, dd)
            if closes[j] >= ath and j > i0:
                recovery = (date.fromisoformat(dates[j])
                            - date.fromisoformat(sig["date"])).days
                break
        rec["max_additional_drawdown_pct"] = round(min_dd, 2)
        rec["recovery_days"] = recovery
        out.append(rec)
    return out


def compare_evidence(weekly_results: dict, delay_results: dict) -> dict:
    """エビデンスとの突合。許容差: 倍率は絶対差0.15または相対7%以内、
    最大DDは2pt以内、CAGRは0.6pt以内。"""
    rows = []
    all_ok = True

    def check(asset_id, item, expected, actual, tol_abs, tol_rel=None):
        nonlocal all_ok
        if actual is None:
            ok = False
            diff = None
        else:
            diff = round(actual - expected, 2)
            ok = abs(diff) <= tol_abs or (
                tol_rel is not None and expected != 0
                and abs(diff / expected) <= tol_rel)
        if not ok:
            all_ok = False
        rows.append({"asset": asset_id, "item": item,
                     "expected": expected, "actual": actual,
                     "diff": diff, "within_tolerance": ok})

    for asset_id, ev in EVIDENCE["weekly_full"].items():
        res = weekly_results[asset_id]["full"]
        for method in "ABCD":
            check(asset_id, f"週足{method}倍率", ev[method],
                  res[method]["multiple"], 0.15, 0.07)
            if f"dd_{method}" in ev:
                check(asset_id, f"週足{method}最大DD%",
                      ev[f"dd_{method}"], res[method]["max_dd_pct"], 2.0)
        for method in "AB":
            check(asset_id, f"週足{method}CAGR%", ev[f"cagr_{method}"],
                  res[method]["cagr_pct"], 0.6)
    for asset_id, ev in EVIDENCE["weekly_window_2000"].items():
        res = weekly_results[asset_id]["2000"]
        for method in "ABCD":
            check(asset_id, f"週足2000年窓{method}倍率", ev[method],
                  res[method]["multiple"], 0.15, 0.07)
    for asset_id, expected in EVIDENCE["weekly_B_delay_1week"].items():
        check(asset_id, "週足B翌週約定倍率", expected,
              delay_results[asset_id]["multiple"], 0.15, 0.07)
    return {"reproduced": all_ok, "rows": rows,
            "tolerance": "倍率: 絶対差0.15または相対7%以内 / "
                         "最大DD: 2pt以内 / CAGR: 0.6pt以内"}


def main() -> int:
    cfg = common.load_config()
    now = datetime.now(timezone.utc)
    period2 = int(time.time()) + 86400
    cost = cfg["backtest"]["cost_per_side_pct"] / 100.0

    vix_fetched = common.fetch_daily(cfg["vix"]["symbol"], 0, period2,
                                     cfg["vix"]["tz"], now=now)
    vix_by_date = {b["date"]: b["adjclose"] for b in vix_fetched["bars"]}
    vix_weekly = {w["week_key"]: w["close"]
                  for w in common.to_weekly(vix_fetched["bars"])}

    weekly_results: dict = {}
    daily_results: dict = {}
    delay_results: dict = {}
    sensitivity: dict = {}
    walk_forward: dict = {}
    signals_out: dict = {}
    data_ranges: dict = {}

    for asset_cfg in cfg["assets"]:
        aid = asset_cfg["id"]
        fetched = common.fetch_daily(asset_cfg["symbol"], 0, period2,
                                     asset_cfg["tz"], now=now)
        bars = fetched["bars"]
        weekly_all = common.to_weekly(bars)
        data_ranges[aid] = {
            "symbol": asset_cfg["symbol"],
            "series_type": asset_cfg["series_type"],
            "start_date": bars[0]["date"],
            "end_date": bars[-1]["date"],
            "daily_bars": len(bars),
            "weekly_bars": len(weekly_all),
        }
        print(f"{asset_cfg['symbol']}: {bars[0]['date']}〜{bars[-1]['date']}"
              f" 日足{len(bars)}本 週足{len(weekly_all)}本")

        # 全期間のRSI・ダイバージェンス（窓計算でもこちらを使う）
        closes_all = [w["close"] for w in weekly_all]
        rsi_all = common.rsi_sma_weekly(closes_all,
                                        cfg["rsi"]["period_weeks"])
        div_all = {ev["confirm_idx"] for ev in
                   common.bearish_divergence_events(
                       closes_all, rsi_all,
                       cfg["take_profit"]["pivot_wing_weeks"])}

        def window_slice(start):
            idx = [i for i, w in enumerate(weekly_all)
                   if start is None or w["last_date"] >= start]
            if not idx:
                return [], [], set()
            i0 = idx[0]
            return (weekly_all[i0:], rsi_all[i0:],
                    {i - i0 for i in div_all if i >= i0})

        # 週足近似: 窓 × 方式（控除前と控除後）
        weekly_results[aid] = {}
        for window_name, start in WINDOWS:
            wk, rsi_wk, div_wk = window_slice(start)
            if len(wk) < 20:
                continue
            entry = {}
            for method in "ABCD":
                res = sim_weekly(asset_cfg, wk, vix_weekly, cfg, method,
                                 rsi_series=rsi_wk,
                                 div_confirm_idx=div_wk)
                res_cost = sim_weekly(asset_cfg, wk, vix_weekly, cfg,
                                      method, cost_per_side=cost,
                                      rsi_series=rsi_wk,
                                      div_confirm_idx=div_wk)
                entry[method] = {k: v for k, v in res.items()
                                 if k != "signals"}
                entry[method]["multiple_after_cost"] = \
                    res_cost["multiple"]
                if window_name == "full" and method == "B":
                    signals_out.setdefault(aid, {})["weekly"] = \
                        enrich_signals(
                            res["signals"],
                            [(w["last_date"], w["close"]) for w in wk])
            weekly_results[aid][window_name] = entry

        # 翌週約定（B方式・全期間）
        delay = sim_weekly(asset_cfg, weekly_all, vix_weekly, cfg, "B",
                           delay_weeks=1)
        delay_results[aid] = {k: v for k, v in delay.items()
                              if k != "signals"}

        # 日次方式: 全期間・翌日始値/終値 × 方式（控除前/後）
        daily_results[aid] = {}
        for exec_price in ("next_open", "next_close"):
            entry = {}
            for method in "ABCD":
                res = sim_daily(asset_cfg, bars, vix_by_date, cfg,
                                method, exec_price=exec_price)
                res_cost = sim_daily(asset_cfg, bars, vix_by_date, cfg,
                                     method, exec_price=exec_price,
                                     cost_per_side=cost)
                entry[method] = {k: v for k, v in res.items()
                                 if k != "signals"}
                entry[method]["multiple_after_cost"] = \
                    res_cost["multiple"]
                if exec_price == "next_open" and method == "B":
                    signals_out.setdefault(aid, {})["daily"] = \
                        enrich_signals(
                            res["signals"],
                            [(b["date"], b["adjclose"]) for b in bars])
            daily_results[aid][exec_price] = entry

        # 感度分析（週足B・全期間）
        sens = {"drawdown_shift": {}, "vix_shift": {}, "rsi_threshold": {}}
        for shift in (-5, 0, 5):
            tc = _tranches_with_overrides(asset_cfg, dd_shift=shift)
            res = sim_weekly(asset_cfg, weekly_all, vix_weekly, cfg, "B",
                             tranches_cfg=tc)
            sens["drawdown_shift"][str(shift)] = {
                "multiple": res["multiple"],
                "max_dd_pct": res["max_dd_pct"]}
        if any(t.get("vix_min") is not None
               for t in asset_cfg["tranches"]):
            for shift in (-5, 0, 5):
                tc = _tranches_with_overrides(asset_cfg, vix_shift=shift)
                res = sim_weekly(asset_cfg, weekly_all, vix_weekly, cfg,
                                 "B", tranches_cfg=tc)
                sens["vix_shift"][str(shift)] = {
                    "multiple": res["multiple"],
                    "max_dd_pct": res["max_dd_pct"]}
        if any(t.get("rsi_max") is not None
               for t in asset_cfg["tranches"]):
            for thr in (28, 32, 36):
                tc = _tranches_with_overrides(asset_cfg,
                                              rsi_override=thr)
                res = sim_weekly(asset_cfg, weekly_all, vix_weekly, cfg,
                                 "B", tranches_cfg=tc)
                sens["rsi_threshold"][str(thr)] = {
                    "multiple": res["multiple"],
                    "max_dd_pct": res["max_dd_pct"]}
        sensitivity[aid] = sens

        # ウォークフォワード: 年代別窓で A/B を比較
        wf = []
        start_year = int(bars[0]["date"][:4])
        for decade_start in range((start_year // 10) * 10, 2030, 10):
            idx = [i for i, w in enumerate(weekly_all)
                   if decade_start <= int(w["last_date"][:4])
                   < decade_start + 10]
            if len(idx) < 52:
                continue
            wk = [weekly_all[i] for i in idx]
            rsi_wk = [rsi_all[i] for i in idx]
            div_wk = {i - idx[0] for i in div_all
                      if idx[0] <= i <= idx[-1]}
            a = sim_weekly(asset_cfg, wk, vix_weekly, cfg, "A",
                           rsi_series=rsi_wk, div_confirm_idx=div_wk)
            b = sim_weekly(asset_cfg, wk, vix_weekly, cfg, "B",
                           rsi_series=rsi_wk, div_confirm_idx=div_wk)
            wf.append({
                "window": f"{decade_start}年代",
                "start_date": wk[0]["last_date"],
                "end_date": wk[-1]["last_date"],
                "A_multiple": a["multiple"], "B_multiple": b["multiple"],
                "A_max_dd_pct": a["max_dd_pct"],
                "B_max_dd_pct": b["max_dd_pct"],
                "B_end_cash": b["end_cash"],
            })
        walk_forward[aid] = wf

    comparison = compare_evidence(weekly_results, delay_results)
    verification = {
        "generated_at": common.now_jst_iso(),
        "config_version": cfg["version"],
        "source": "Yahoo Finance 日足・調整後終値 (adjclose)",
        "data_ranges": data_ranges,
        "method_notes": [
            "方式A=一括投入して保有 / B=段階買い・保有継続 / "
            "C=段階買い＋新高値回復で利確し現金へ / "
            "D=段階買い＋弱気ダイバージェンス利確（利確圏点灯）で現金へ。",
            "買い増し枠100は最初に一度だけ用意し再設定しない。各打の"
            "投入額は枠100に対する割合。未投入現金は繰り越し、投入済み"
            "資金は保有継続・再利用しない。追加資金なし。現金金利0%。",
            "週足近似はシグナル・約定とも週足終値（VIXも週足終値）。"
            "日次方式はシグナル当日終値、仮想約定は翌取引日の始値"
            "（調整後始値）／終値。",
            f"手数料・スリッページは片道{cfg['backtest']['cost_per_side_pct']}%"
            "として控除後の倍率を併記。",
            "窓（2000年〜等）はその窓の開始時点で枠100・最高値・"
            "発動フラグをリセットして計算する（RSI・ダイバージェンスは"
            "全期間系列から取る）。2020年〜は"
            "アウトオブサンプルとして扱う。",
            "D方式は利確圏点灯週に全売却し発動済みフラグをリセット"
            "するが、売却週には再買いしない。点灯中は新たな過熱監視を"
            "開始しない。",
            "過去の成績は将来を保証しない。最大DDを必ず前提に置くこと。",
        ],
        "evidence": EVIDENCE,
        "evidence_comparison": comparison,
        "weekly": weekly_results,
        "weekly_B_delay_1week": delay_results,
        "daily": daily_results,
        "sensitivity": sensitivity,
        "walk_forward": walk_forward,
    }
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(os.path.join(DATA_DIR, "verification.json"), "w",
              encoding="utf-8") as f:
        json.dump(verification, f, ensure_ascii=False,
                  separators=(",", ":"))
    with open(os.path.join(DATA_DIR, "verification_signals.json"), "w",
              encoding="utf-8") as f:
        json.dump({"generated_at": verification["generated_at"],
                   "signals": signals_out}, f, ensure_ascii=False,
                  separators=(",", ":"))
    print(f"verification.json 生成完了 reproduced="
          f"{comparison['reproduced']}")
    for row in comparison["rows"]:
        if not row["within_tolerance"]:
            print(f"  許容差外: {row['asset']} {row['item']} "
                  f"期待{row['expected']} 実際{row['actual']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
