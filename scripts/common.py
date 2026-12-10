"""成長指数「買い増し黄金ルール」ダッシュボード共通モジュール。

日次バッチ (fetch_and_compute.py)、検証スクリプト (backtest.py)、
受け入れテストで同一の計算ロジックを使うための共通処理。
閾値・銘柄設定は config.json に集約し、ここには書かない。

計算仕様（ユーザー仕様に準拠）:
- データ: Yahoo Finance chart API の日足・調整後終値 (adjclose)
- 史上最高値・現在値・下落率・週足RSIは同一系列（調整後終値）
- エピソード制: 調整後終値が過去最高値を厳密に上回ったらリセット
  （同値更新ではリセットしない）。各打は1局面に1回だけ、独立に発動。
  代替経路は VIX終値 / 確定週の週足RSI。
- 週足集計: 取引所タイムゾーンの ISO 週、その週の最終取引日の終値
- 週足RSI: 単純平均方式14週 (rsi_sma_weekly)。
  レバレッジETFの比率RSI（Wilder方式）とは別物なので関数名を分ける。
- 弱気ダイバージェンス: 価格と週足RSIの双方で高値ピボット（±2週）に
  なった同一週同士を対応させる（週ずれピボット同士は比較しない）。
- 利確圏: RSI70到達→弱気ダイバージェンス確定後の70割れで点灯→
  RSI50未満で解除。点灯と解除が同一週なら最低1回の確定週表示（ラッチ）。
"""

from __future__ import annotations

import http.cookiejar
import json
import math
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

JST = ZoneInfo("Asia/Tokyo")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
               "AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/120.0 Safari/537.36")

# 取引所の通常クローズ時刻（進行中バーの判定用）
_SESSION_CLOSE = {
    "America/New_York": dtime(16, 0),
    "Asia/Tokyo": dtime(15, 30),
}

_opener = None


def load_config(path: str | None = None) -> dict:
    with open(path or os.path.join(ROOT, "config.json"),
              encoding="utf-8") as f:
        return json.load(f)


def _get_opener():
    """Cookie を保持する opener（初回に fc.yahoo.com へ接続）。

    GitHub Actions 等の共有IPでは Yahoo chart API が 429 を返しやすい。
    事前に Cookie を得てから API を叩く対策。失敗しても続行する。
    """
    global _opener
    if _opener is not None:
        return _opener
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar))
    opener.addheaders = [("User-Agent", _USER_AGENT),
                         ("Accept", "application/json")]
    try:
        opener.open("https://fc.yahoo.com", timeout=15).read()
    except Exception:
        pass
    _opener = opener
    return _opener


# ---------------------------------------------------------------------------
# Yahoo Finance 取得
# ---------------------------------------------------------------------------
class FetchError(Exception):
    pass


def fetch_daily(symbol: str, period1: int, period2: int, tz_name: str,
                retries: int = 5, now: datetime | None = None) -> dict:
    """Yahoo chart API から日足を取得し、取引所TZの日付で整形して返す。

    戻り値: {symbol, currency, exchange_tz, price_type, bars, missing_bars}
    bars: [{date, adjclose, close, open, adjopen}]（adjopen は
    open × adjclose/close で調整した始値。約定シミュレーション用）。
    取引時間中の当日バーは終値が未確定のため除外し、
    dropped_in_progress にその日付を記録する（推測で補完しない）。
    取得失敗時は FetchError を送出する。
    """
    hosts = ["query1.finance.yahoo.com", "query2.finance.yahoo.com"]
    path = "/v8/finance/chart/" + urllib.parse.quote(symbol, safe="")
    query = urllib.parse.urlencode({
        "period1": period1,
        "period2": period2,
        "interval": "1d",
        "events": "div,splits",
    })
    last_err = None
    payload = None
    opener = _get_opener()
    for attempt in range(retries):
        host = hosts[attempt % len(hosts)]
        url = f"https://{host}{path}?{query}"
        req = urllib.request.Request(url, headers={
            "User-Agent": _USER_AGENT,
            "Accept": "application/json",
        })
        try:
            with opener.open(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429:
                time.sleep(15 * (attempt + 1) + random.uniform(0, 5))
            else:
                time.sleep(2 * (attempt + 1))
        except (urllib.error.URLError, TimeoutError,
                json.JSONDecodeError) as e:
            last_err = e
            time.sleep(2 * (attempt + 1))
    if payload is None:
        raise FetchError(f"{symbol}: 取得失敗 ({last_err})")

    chart = payload.get("chart") or {}
    if chart.get("error"):
        raise FetchError(f"{symbol}: APIエラー {chart['error']}")
    results = chart.get("result") or []
    if not results:
        raise FetchError(f"{symbol}: 結果が空です")
    result = results[0]
    meta = result.get("meta") or {}
    timestamps = result.get("timestamp") or []
    indicators = result.get("indicators") or {}
    quote = (indicators.get("quote") or [{}])[0]
    closes = quote.get("close") or []
    opens = quote.get("open") or []
    adj_list = indicators.get("adjclose") or []
    adjcloses = adj_list[0].get("adjclose") if adj_list else None

    price_type = "adjclose"
    if not adjcloses:
        adjcloses = closes
        price_type = "close"
    if not timestamps or not adjcloses:
        raise FetchError(f"{symbol}: 日足データがありません")

    tz = ZoneInfo(tz_name)
    now_local = (now or datetime.now(timezone.utc)).astimezone(tz)
    close_time = _SESSION_CLOSE.get(tz_name, dtime(16, 0))
    bars = []
    missing = 0
    dropped_in_progress = None
    seen_dates = set()
    for i, ts in enumerate(timestamps):
        adj = adjcloses[i] if i < len(adjcloses) else None
        close = closes[i] if i < len(closes) else None
        open_ = opens[i] if i < len(opens) else None
        d = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(tz).date()
        if adj is None or (isinstance(adj, float) and math.isnan(adj)):
            missing += 1
            continue
        if d in seen_dates:
            continue
        seen_dates.add(d)
        # 取引時間中の当日バーは終値未確定のため使わない
        if d == now_local.date() and now_local.time() < close_time:
            dropped_in_progress = d.isoformat()
            continue
        adjopen = None
        if open_ is not None and close:
            adjopen = float(open_) * float(adj) / float(close)
        bars.append({
            "date": d.isoformat(),
            "adjclose": float(adj),
            "close": float(close) if close is not None else None,
            "open": float(open_) if open_ is not None else None,
            "adjopen": adjopen,
        })
    bars.sort(key=lambda b: b["date"])
    if not bars:
        raise FetchError(f"{symbol}: 有効な日足がありません")
    return {
        "symbol": symbol,
        "currency": meta.get("currency"),
        "exchange_tz": meta.get("exchangeTimezoneName") or tz_name,
        "long_name": meta.get("longName"),
        "price_type": price_type,
        "bars": bars,
        "missing_bars": missing,
        "dropped_in_progress": dropped_in_progress,
    }


def quality_flags(bars: list[dict]) -> list[str]:
    """欠損・異常値のフラグを返す（推測で補完はしない）。"""
    flags = []
    prev = None
    for b in bars:
        v = b["adjclose"]
        if v <= 0:
            flags.append(f"非正の価格: {b['date']} {v}")
        if prev is not None:
            d0 = date.fromisoformat(prev["date"])
            d1 = date.fromisoformat(b["date"])
            gap = (d1 - d0).days
            if gap > 10:
                flags.append(f"取引日ギャップ{gap}日: {prev['date']}→{b['date']}")
            if prev["adjclose"] > 0:
                chg = v / prev["adjclose"] - 1.0
                if abs(chg) > 0.60:
                    flags.append(
                        f"前日比の極端な跳び {chg:+.1%}: {b['date']}")
        prev = b
    return flags


# ---------------------------------------------------------------------------
# 週足集計と確定週判定
# ---------------------------------------------------------------------------
def to_weekly(bars: list[dict]) -> list[dict]:
    """日足を ISO 週で集計し、その週の最終取引日の調整後終値を採用する。

    bars の date は取引所TZの日付である前提（祝日週も同じ扱い）。
    戻り値: [{week_key, week_start(月曜), last_date, close, trading_days}]
    """
    weeks: dict[tuple[int, int], dict] = {}
    for b in bars:
        d = date.fromisoformat(b["date"])
        iso = d.isocalendar()
        key = (iso[0], iso[1])
        monday = d - timedelta(days=d.weekday())
        w = weeks.get(key)
        if w is None:
            weeks[key] = {
                "week_key": f"{iso[0]}-W{iso[1]:02d}",
                "week_start": monday.isoformat(),
                "last_date": b["date"],
                "close": b["adjclose"],
                "trading_days": 1,
            }
        else:
            w["trading_days"] += 1
            if b["date"] >= w["last_date"]:
                w["last_date"] = b["date"]
                w["close"] = b["adjclose"]
    return [weeks[k] for k in sorted(weeks.keys())]


def confirmed_week_count(weekly: list[dict], tz_name: str,
                         now: datetime | None = None) -> int:
    """確定週の本数を返す（末尾の進行中の週を除いた数）。

    最終週は、その週の金曜クローズ（取引所TZ）を過ぎていれば確定週。
    それ以前（週の途中・金曜取引時間中）は進行中の週として除く。
    """
    if not weekly:
        return 0
    tz = ZoneInfo(tz_name)
    now_local = (now or datetime.now(timezone.utc)).astimezone(tz)
    last = weekly[-1]
    friday = date.fromisoformat(last["week_start"]) + timedelta(days=4)
    close_time = _SESSION_CLOSE.get(tz_name, dtime(16, 0))
    friday_close = datetime.combine(friday, close_time, tzinfo=tz)
    if now_local >= friday_close:
        return len(weekly)
    return len(weekly) - 1


# ---------------------------------------------------------------------------
# 週足RSI（単純平均方式）
# ---------------------------------------------------------------------------
def rsi_sma_weekly(closes: list[float], period: int = 14) -> list[float | None]:
    """単純平均方式 RSI（Cutler方式）。直近 period 週の変化の平均で計算。

    レバレッジETFの比率RSI（Wilder方式 rsi_wilder_weekly）とは別物。
    初期 period 週は判定に使わないため None（index period から値が入る）。
    欠損週は呼び出し側でその週を飛ばす前提（推測補完しない）。
    """
    n = len(closes)
    out: list[float | None] = [None] * n
    diffs = [None] + [closes[i] - closes[i - 1] for i in range(1, n)]
    for i in range(period, n):
        gains = 0.0
        losses = 0.0
        for j in range(i - period + 1, i + 1):
            d = diffs[j]
            if d > 0:
                gains += d
            else:
                losses -= d
        avg_gain = gains / period
        avg_loss = losses / period
        if avg_loss == 0:
            out[i] = 100.0 if avg_gain > 0 else 50.0
        else:
            out[i] = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    return out


# ---------------------------------------------------------------------------
# ピボットと弱気ダイバージェンス
# ---------------------------------------------------------------------------
def find_pivots(values: list, kind: str, wing: int = 2) -> list[int]:
    """±wing 週ピボットのインデックス一覧（kind: "low" / "high"）。

    ピボット週 i は i+wing 週目の終値が確定した時点で確定する。
    None を含む窓はピボットにしない。同値はピボットにしない（厳密比較）。
    """
    pivots = []
    n = len(values)
    for i in range(wing, n - wing):
        v = values[i]
        if v is None:
            continue
        window = values[i - wing:i + wing + 1]
        if any(x is None for x in window):
            continue
        others = window[:wing] + window[wing + 1:]
        if kind == "low" and all(v < x for x in others):
            pivots.append(i)
        elif kind == "high" and all(v > x for x in others):
            pivots.append(i)
    return pivots


def bearish_divergence_events(closes: list[float],
                              rsi: list[float | None],
                              wing: int = 2) -> list[dict]:
    """弱気ダイバージェンスの確定イベント一覧。

    価格と週足RSIの双方で高値ピボットになった同一週（共同ピボット）の
    直近2つを比べ、価格が高値更新・RSI高値切り下がりなら成立。
    確定週インデックスは2つ目のピボット + wing。
    系列は確定週のみで構成されている前提。
    """
    price_pivots = set(find_pivots(closes, "high", wing))
    rsi_pivots = set(find_pivots(rsi, "high", wing))
    joint = sorted(price_pivots & rsi_pivots)
    events = []
    for i1, i2 in zip(joint, joint[1:]):
        if closes[i2] > closes[i1] and rsi[i2] < rsi[i1]:
            events.append({
                "pivot1_idx": i1, "pivot2_idx": i2,
                "confirm_idx": i2 + wing,
                "price_1": closes[i1], "price_2": closes[i2],
                "rsi_1": rsi[i1], "rsi_2": rsi[i2],
            })
    return events


def divergence_status(closes: list[float], rsi: list[float | None],
                      dates: list[str], wing: int = 2,
                      valid_weeks: int = 4) -> dict:
    """直近の弱気ダイバージェンス状態（確定週系列前提）。

    確定日から valid_weeks 週間以内を「点灯中」とし、判定日を記録する。
    """
    result = {"active": False, "judged_date": None, "pivot_dates": [],
              "detail": None}
    events = bearish_divergence_events(closes, rsi, wing)
    if not events:
        return result
    ev = events[-1]
    latest_idx = len(closes) - 1
    result["pivot_dates"] = [dates[ev["pivot1_idx"]], dates[ev["pivot2_idx"]]]
    result["judged_date"] = dates[ev["confirm_idx"]]
    result["detail"] = {
        "price_1": ev["price_1"], "price_2": ev["price_2"],
        "rsi_1": round(ev["rsi_1"], 2), "rsi_2": round(ev["rsi_2"], 2),
    }
    result["active"] = (latest_idx - ev["confirm_idx"]) <= valid_weeks
    return result


def take_profit_scan(closes: list[float], rsi: list[float | None],
                     dates: list[str], cfg_tp: dict) -> dict:
    """利確圏アラートの状態管理（確定週系列前提、銘柄ごとに独立）。

    RSI≥overheat で過熱監視開始。監視中に弱気ダイバージェンスが確定し、
    その後 RSI<overheat になった週に点灯。RSI<release で解除するが、
    点灯と解除が同一週の場合は最低1回の確定週表示を行い、
    次の確定週で解除を判定する（ラッチ）。
    点灯中は新たな過熱監視を開始しない（解除後に RSI≥overheat で再開）。
    """
    overheat_line = cfg_tp["rsi_overheat"]
    release_line = cfg_tp["rsi_release"]
    wing = cfg_tp["pivot_wing_weeks"]
    div_confirm = {ev["confirm_idx"]
                   for ev in bearish_divergence_events(closes, rsi, wing)}
    state = {
        "active": False,
        "overheat_start_date": None,
        "divergence_confirmed_date": None,
        "activated_date": None,
        "released_date": None,
        "events": [],  # [{type, date}] 全履歴
    }
    overheat = False
    div_confirmed = False
    activated_idx = None
    for i, r in enumerate(rsi):
        if r is None:
            continue
        if not state["active"]:
            if r >= overheat_line and not overheat:
                overheat = True
                div_confirmed = False
                state["overheat_start_date"] = dates[i]
                state["events"].append(
                    {"type": "overheat_start", "date": dates[i]})
            if overheat and i in div_confirm and not div_confirmed:
                div_confirmed = True
                state["divergence_confirmed_date"] = dates[i]
                state["events"].append(
                    {"type": "divergence_confirmed", "date": dates[i]})
            if overheat and div_confirmed and r < overheat_line:
                state["active"] = True
                activated_idx = i
                state["activated_date"] = dates[i]
                state["events"].append(
                    {"type": "activated", "date": dates[i]})
                overheat = False
                div_confirmed = False
                # ラッチ: 点灯週では解除判定をしない
                continue
        else:
            if i > activated_idx and r < release_line:
                state["active"] = False
                state["released_date"] = dates[i]
                state["events"].append(
                    {"type": "released", "date": dates[i]})
                activated_idx = None
    state["overheat_monitoring"] = overheat
    return state


# ---------------------------------------------------------------------------
# エピソード判定（日次）
# ---------------------------------------------------------------------------
def episode_scan(asset_cfg: dict, bars: list[dict],
                 vix_by_date: dict[str, float],
                 weekly: list[dict], weekly_rsi: list[float | None],
                 n_confirmed_weeks: int) -> list[dict]:
    """全期間のエピソードと各打の発動記録を機械的に判定する。

    - 調整後終値が過去最高値を厳密に上回ったら新エピソード開始
      （同値ではリセットしない）。系列先頭が最初のエピソード開始。
    - 下落率経路・VIX経路は日次終値で判定（VIXは同じ取引日の終値）。
      エピソード開始日も判定対象（下落率は0%のため発動しないが、
      VIX経路は開始日に成立し得る）。
    - 週足RSI経路は確定週RSIで判定し、発動日はその週の最終取引日。
      エピソード開始日より後に終わる週のみ対象。
    - 各打は局面内1回だけ。発動日は最初に成立した経路の日付。
      各経路の初到達日をすべて記録し、同日成立の経路を併記する。
    """
    tranches_cfg = asset_cfg["tranches"]

    def new_episode(start_date: str, ath: float) -> dict:
        return {
            "start_date": start_date,
            "ath": ath,
            "ath_date": start_date,
            "end_date": None,
            "tranches": [{
                "label": t["label"],
                "fired": False,
                "fired_date": None,
                "fired_routes": [],
                "routes": {},  # route -> {date, value}
            } for t in tranches_cfg],
        }

    episodes: list[dict] = []
    ath = None
    ep = None
    for b in bars:
        price = b["adjclose"]
        if ath is None or price > ath:
            if ep is not None:
                ep["end_date"] = b["date"]
                episodes.append(ep)
            ath = price
            ep = new_episode(b["date"], ath)
        dd_pct = (price / ath - 1.0) * 100.0
        vix = vix_by_date.get(b["date"])
        for ti, t in enumerate(tranches_cfg):
            rec = ep["tranches"][ti]
            if "drawdown" not in rec["routes"] \
                    and dd_pct <= t["drawdown_pct"]:
                rec["routes"]["drawdown"] = {
                    "date": b["date"], "value": round(dd_pct, 2)}
            if t.get("vix_min") is not None and vix is not None \
                    and "vix" not in rec["routes"] and vix >= t["vix_min"]:
                rec["routes"]["vix"] = {
                    "date": b["date"], "value": round(vix, 2)}
    if ep is not None:
        episodes.append(ep)

    # 週足RSI経路（確定週のみ）
    rsi_weeks = [(weekly[i]["last_date"], weekly_rsi[i])
                 for i in range(min(n_confirmed_weeks, len(weekly)))
                 if weekly_rsi[i] is not None]
    for ep in episodes:
        for ti, t in enumerate(tranches_cfg):
            if t.get("rsi_max") is None:
                continue
            rec = ep["tranches"][ti]
            for last_date, r in rsi_weeks:
                if last_date <= ep["start_date"]:
                    continue
                if ep["end_date"] is not None and last_date >= ep["end_date"]:
                    break
                if r <= t["rsi_max"]:
                    rec["routes"]["rsi"] = {
                        "date": last_date, "value": round(r, 2)}
                    break

    # 発動日・発動経路の確定
    for ep in episodes:
        for rec in ep["tranches"]:
            if not rec["routes"]:
                continue
            first_date = min(v["date"] for v in rec["routes"].values())
            rec["fired"] = True
            rec["fired_date"] = first_date
            rec["fired_routes"] = sorted(
                k for k, v in rec["routes"].items()
                if v["date"] == first_date)
    return episodes


# ---------------------------------------------------------------------------
# 現在状態・バッジ・距離
# ---------------------------------------------------------------------------
def asset_current_state(asset_cfg: dict, bars: list[dict],
                        episodes: list[dict], cfg: dict) -> dict:
    """現在値・下落率・次の打までの距離・バッジを計算する。"""
    cur = bars[-1]
    ep = episodes[-1]
    ath = ep["ath"]
    dd_pct = (cur["adjclose"] / ath - 1.0) * 100.0
    tranches = []
    for t, rec in zip(asset_cfg["tranches"], ep["tranches"]):
        # 次の打までの「あと何%下落すれば到達するか」
        target_price = ath * (1.0 + t["drawdown_pct"] / 100.0)
        additional_fall_pct = None
        if not rec["fired"]:
            additional_fall_pct = (1.0 - target_price / cur["adjclose"]) * 100.0
        tranches.append({
            "label": t["label"],
            "drawdown_pct": t["drawdown_pct"],
            "vix_min": t.get("vix_min"),
            "rsi_max": t.get("rsi_max"),
            "fraction": t["fraction"],
            "fired": rec["fired"],
            "fired_date": rec["fired_date"],
            "fired_routes": rec["fired_routes"],
            "routes": rec["routes"],
            "target_price": target_price,
            "additional_fall_pct": additional_fall_pct,
        })
    unfired = [t for t in tranches if not t["fired"]]
    next_tranche = None
    if unfired:
        next_tranche = min(unfired,
                           key=lambda t: t["additional_fall_pct"])
    return {
        "current_value": cur["adjclose"],
        "basis_date": cur["date"],
        "ath": ath,
        "ath_date": ep["ath_date"],
        "episode_start_date": ep["start_date"],
        "drawdown_pct": dd_pct,
        "tranches": tranches,
        "next_tranche_label": next_tranche["label"] if next_tranche else None,
        "next_additional_fall_pct": (next_tranche["additional_fall_pct"]
                                     if next_tranche else None),
        "any_fired": any(t["fired"] for t in tranches),
        "latest_fired_date": max(
            (t["fired_date"] for t in tranches if t["fired"]),
            default=None),
    }


def badge_for_state(state: dict, take_profit_active: bool,
                    cfg: dict) -> dict:
    """状態バッジ（優先順位: 買い増しアラート＞利確圏＞警戒＞待機）。

    色だけでなく文言とアイコン（形状）を併用する。
    """
    warn_pct = cfg["badge"]["warn_additional_fall_pct"]
    if state["any_fired"]:
        return {"key": "buy_alert", "label": "買い増しアラート",
                "icon": "circle"}
    if take_profit_active:
        return {"key": "take_profit", "label": "利確圏（過熱・買い増し停止）",
                "icon": "diamond"}
    nxt = state["next_additional_fall_pct"]
    if nxt is not None and nxt <= warn_pct:
        return {"key": "warn", "label": "警戒", "icon": "triangle"}
    return {"key": "wait", "label": "待機", "icon": "square"}


# ---------------------------------------------------------------------------
# 古いデータ判定
# ---------------------------------------------------------------------------
def _weekend_adjusted_age_hours(fetched_at: datetime,
                                now: datetime) -> float:
    """fetched_at からの経過時間（土日を除く）。

    週末・連休で市場が休場しているだけの場合に、正常な最新データを
    「古い」と誤警告しないための調整。土曜0時〜月曜0時の区間を除く。
    """
    if now <= fetched_at:
        return 0.0
    total = (now - fetched_at).total_seconds()
    # 除外する週末区間を日単位で積算
    day = fetched_at.date()
    end_day = now.date()
    weekend_seconds = 0.0
    while day <= end_day:
        if day.weekday() >= 5:  # 土・日
            day_start = datetime.combine(day, dtime.min,
                                         tzinfo=fetched_at.tzinfo)
            day_end = day_start + timedelta(days=1)
            overlap_start = max(day_start, fetched_at)
            overlap_end = min(day_end, now)
            if overlap_end > overlap_start:
                weekend_seconds += (overlap_end - overlap_start).total_seconds()
        day += timedelta(days=1)
    return max(0.0, (total - weekend_seconds) / 3600.0)


def stale_status(fetched_at_iso: str | None, basis_date: str | None,
                 cfg: dict, now: datetime | None = None) -> dict:
    """古いデータ判定。

    ① fetched_at（日本時間）が現在から stale.fetched_at_hours 以上前
       （土日を除いた経過時間で数える）
    ② 基準日（取引日）がカレンダー日で stale.basis_calendar_days 以上前
    のいずれかで「古い」とする。判定に使った値を返す。
    """
    now_jst = (now or datetime.now(timezone.utc)).astimezone(JST)
    reasons = []
    fetched_age_h = None
    basis_age_d = None
    if fetched_at_iso:
        fetched_at = datetime.fromisoformat(fetched_at_iso)
        if fetched_at.tzinfo is None:
            fetched_at = fetched_at.replace(tzinfo=JST)
        fetched_age_h = _weekend_adjusted_age_hours(
            fetched_at.astimezone(JST), now_jst)
        if fetched_age_h >= cfg["stale"]["fetched_at_hours"]:
            reasons.append(
                f"取得日時が{cfg['stale']['fetched_at_hours']}時間以上前")
    else:
        reasons.append("取得日時がありません")
    if basis_date:
        basis_age_d = (now_jst.date()
                       - date.fromisoformat(basis_date)).days
        if basis_age_d >= cfg["stale"]["basis_calendar_days"]:
            reasons.append(
                f"基準日が{cfg['stale']['basis_calendar_days']}日以上前")
    else:
        reasons.append("基準日がありません")
    return {
        "stale": bool(reasons),
        "reasons": reasons,
        "fetched_at": fetched_at_iso,
        "fetched_age_hours_excl_weekend": (
            round(fetched_age_h, 1) if fetched_age_h is not None else None),
        "basis_date": basis_date,
        "basis_age_calendar_days": basis_age_d,
    }


def now_jst_iso() -> str:
    return datetime.now(JST).isoformat(timespec="seconds")


def round_or_none(v, digits=2):
    return round(v, digits) if v is not None else None
