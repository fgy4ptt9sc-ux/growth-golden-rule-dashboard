"""日次バッチ: Yahoo Finance から日足を取得し、運用判定JSONを生成する。

- 運用計算は直近10年が中心だが、史上最高値の判定は全期間系列から取る
  （全期間を取得し、最高値とその日付を保存する）。
- 生成物: data/dashboard.json（表示用）、data/intermediate/<id>.json
  （週足系列・エピソード記録などの中間データ）。
- 取得失敗時: 一部銘柄の失敗は前回値を保持してフラグを立てる。
  全銘柄失敗時は前回JSONを保持したまま異常終了する（推測で補完しない）。
- 閾値・銘柄設定は config.json から読む（コードに二重に書かない）。
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common

ROOT = common.ROOT
DATA_DIR = os.path.join(ROOT, "data")
INTERMEDIATE_DIR = os.path.join(DATA_DIR, "intermediate")
DASHBOARD_PATH = os.path.join(DATA_DIR, "dashboard.json")


def _load_previous() -> dict | None:
    try:
        with open(DASHBOARD_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def compute_asset(asset_cfg: dict, fetched: dict, vix_by_date: dict,
                  cfg: dict, fetched_at: str,
                  now: datetime) -> tuple[dict, dict]:
    """1銘柄分の判定と中間データを計算する。"""
    bars = fetched["bars"]
    weekly = common.to_weekly(bars)
    closes = [w["close"] for w in weekly]
    rsi = common.rsi_sma_weekly(closes, cfg["rsi"]["period_weeks"])
    n_conf = common.confirmed_week_count(weekly, asset_cfg["tz"], now)
    conf_closes = closes[:n_conf]
    conf_rsi = rsi[:n_conf]
    conf_dates = [w["last_date"] for w in weekly[:n_conf]]

    episodes = common.episode_scan(asset_cfg, bars, vix_by_date,
                                   weekly, rsi, n_conf)
    state = common.asset_current_state(asset_cfg, bars, episodes, cfg)
    div = common.divergence_status(
        conf_closes, conf_rsi, conf_dates,
        wing=cfg["take_profit"]["pivot_wing_weeks"],
        valid_weeks=cfg["take_profit"]["divergence_valid_weeks"])
    tp = common.take_profit_scan(conf_closes, conf_rsi, conf_dates,
                                 cfg["take_profit"])
    badge = common.badge_for_state(state, tp["active"], cfg)

    confirmed_rsi = conf_rsi[-1] if conf_rsi else None
    confirmed_week = weekly[n_conf - 1] if n_conf >= 1 else None
    provisional_rsi = rsi[-1] if rsi else None
    provisional_week = weekly[-1] if weekly else None
    has_provisional = n_conf < len(weekly)

    asset = {
        "id": asset_cfg["id"],
        "symbol": asset_cfg["symbol"],
        "name": asset_cfg["name"],
        "series_type": asset_cfg["series_type"],
        "currency": asset_cfg["currency"],
        "note": asset_cfg["note"],
        "data_status": "取得済み",
        "fetched_at": fetched_at,
        "basis_date": state["basis_date"],
        "current_value": round(state["current_value"], 4),
        "ath": round(state["ath"], 4),
        "ath_date": state["ath_date"],
        "episode_start_date": state["episode_start_date"],
        "drawdown_pct": round(state["drawdown_pct"], 2),
        "tranches": [{
            **t,
            "target_price": round(t["target_price"], 4),
            "additional_fall_pct": common.round_or_none(
                t["additional_fall_pct"], 2),
        } for t in state["tranches"]],
        "next_tranche_label": state["next_tranche_label"],
        "next_additional_fall_pct": common.round_or_none(
            state["next_additional_fall_pct"], 2),
        "any_fired": state["any_fired"],
        "latest_fired_date": state["latest_fired_date"],
        "confirmed_rsi": common.round_or_none(confirmed_rsi, 2),
        "confirmed_week_last_date": (confirmed_week["last_date"]
                                     if confirmed_week else None),
        "provisional_rsi": common.round_or_none(provisional_rsi, 2),
        "provisional_week_last_date": (provisional_week["last_date"]
                                       if provisional_week else None),
        "has_provisional_week": has_provisional,
        "bearish_divergence": div,
        "take_profit": {
            "active": tp["active"],
            "overheat_monitoring": tp["overheat_monitoring"],
            "overheat_start_date": tp["overheat_start_date"],
            "divergence_confirmed_date": tp["divergence_confirmed_date"],
            "activated_date": tp["activated_date"],
            "released_date": tp["released_date"],
        },
        "badge": badge,
        "quality_flags": common.quality_flags(bars),
        "missing_bars": fetched["missing_bars"],
        "dropped_in_progress": fetched["dropped_in_progress"],
        "history_start_date": bars[0]["date"],
        "price_type": fetched["price_type"],
    }

    # 中間データ: 直近10年の週足系列（RSI検算用）と、
    # 発動のあったエピソード＋現エピソードの記録
    cutoff = (datetime.fromisoformat(bars[-1]["date"])
              - timedelta(days=365 * 10 + 2)).date().isoformat()
    weekly_rows = [{
        "week_key": w["week_key"],
        "last_date": w["last_date"],
        "close": round(w["close"], 4),
        "rsi_sma_weekly": common.round_or_none(r, 2),
        "confirmed": i < n_conf,
    } for i, (w, r) in enumerate(zip(weekly, rsi))
        if w["last_date"] >= cutoff]
    episode_records = []
    for ep in episodes:
        if any(t["fired"] for t in ep["tranches"]) \
                or ep is episodes[-1]:
            episode_records.append({
                "start_date": ep["start_date"],
                "ath": round(ep["ath"], 4),
                "ath_date": ep["ath_date"],
                "end_date": ep["end_date"],
                "tranches": ep["tranches"],
            })
    intermediate = {
        "id": asset_cfg["id"],
        "symbol": asset_cfg["symbol"],
        "fetched_at": fetched_at,
        "ath": round(state["ath"], 4),
        "ath_date": state["ath_date"],
        "history_start_date": bars[0]["date"],
        "weekly_last_10y": weekly_rows,
        "episodes_with_firing_or_current": episode_records,
        "episode_count_total": len(episodes),
        "take_profit_events": tp["events"],
    }
    return asset, intermediate


def main() -> int:
    cfg = common.load_config()
    now = datetime.now(timezone.utc)
    fetched_at = common.now_jst_iso()
    period2 = int(time.time()) + 86400

    previous = _load_previous()
    prev_assets = {a["id"]: a for a in (previous or {}).get("assets", [])}
    prev_vix = (previous or {}).get("vix")

    # VIX を先に取得（代替経路の判定に使う）
    vix_cfg = cfg["vix"]
    vix_by_date: dict[str, float] = {}
    vix_entry = None
    vix_error = None
    try:
        vix_fetched = common.fetch_daily(vix_cfg["symbol"], 0, period2,
                                         vix_cfg["tz"], now=now)
        vix_by_date = {b["date"]: b["adjclose"]
                       for b in vix_fetched["bars"]}
        last = vix_fetched["bars"][-1]
        vix_entry = {
            "symbol": vix_cfg["symbol"],
            "name": vix_cfg["name"],
            "data_status": "取得済み",
            "fetched_at": fetched_at,
            "basis_date": last["date"],
            "value": round(last["adjclose"], 2),
            "note": vix_cfg["note"],
            "quality_flags": common.quality_flags(vix_fetched["bars"]),
            "dropped_in_progress": vix_fetched["dropped_in_progress"],
        }
    except common.FetchError as e:
        vix_error = str(e)
        print(f"WARN: VIX取得失敗: {e}", file=sys.stderr)
        if prev_vix:
            vix_entry = {**prev_vix, "data_status": "取得失敗（前回値保持）"}

    assets = []
    intermediates = {}
    failures = []
    for asset_cfg in cfg["assets"]:
        try:
            fetched = common.fetch_daily(asset_cfg["symbol"], 0, period2,
                                         asset_cfg["tz"], now=now)
            asset, intermediate = compute_asset(
                asset_cfg, fetched, vix_by_date, cfg, fetched_at, now)
            assets.append(asset)
            intermediates[asset_cfg["id"]] = intermediate
            print(f"OK {asset_cfg['symbol']}: {asset['basis_date']} "
                  f"{asset['current_value']} 下落率{asset['drawdown_pct']}% "
                  f"バッジ={asset['badge']['label']}")
        except common.FetchError as e:
            failures.append(asset_cfg["id"])
            print(f"WARN: {asset_cfg['symbol']} 取得失敗: {e}",
                  file=sys.stderr)
            prev = prev_assets.get(asset_cfg["id"])
            if prev:
                assets.append({**prev,
                               "data_status": "取得失敗（前回値保持）"})
            else:
                assets.append({
                    "id": asset_cfg["id"],
                    "symbol": asset_cfg["symbol"],
                    "name": asset_cfg["name"],
                    "series_type": asset_cfg["series_type"],
                    "currency": asset_cfg["currency"],
                    "note": asset_cfg["note"],
                    "data_status": "取得失敗",
                    "fetched_at": None,
                    "basis_date": None,
                    "current_value": None,
                })

    if len(failures) == len(cfg["assets"]) and vix_error:
        print("ERROR: 全銘柄の取得に失敗。前回JSONを保持して終了します。",
              file=sys.stderr)
        return 1

    dashboard = {
        "generated_at": fetched_at,
        "fetched_at": fetched_at,
        "config_version": cfg["version"],
        "source": "Yahoo Finance 日足・調整後終値 (adjclose)",
        "vix": vix_entry,
        "assets": assets,
        "fetch_failures": failures + (["vix"] if vix_error else []),
    }
    os.makedirs(INTERMEDIATE_DIR, exist_ok=True)
    with open(DASHBOARD_PATH, "w", encoding="utf-8") as f:
        json.dump(dashboard, f, ensure_ascii=False,
                  separators=(",", ":"))
    for asset_id, intermediate in intermediates.items():
        path = os.path.join(INTERMEDIATE_DIR, f"{asset_id}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(intermediate, f, ensure_ascii=False,
                      separators=(",", ":"))
    print(f"dashboard.json 生成完了 fetched_at={fetched_at} "
          f"failures={dashboard['fetch_failures']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
