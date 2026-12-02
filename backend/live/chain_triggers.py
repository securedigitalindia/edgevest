# ============================================================
#  Drishti — live/chain_triggers.py
#  Option-chain triggers: evaluated once per 1-min (5-min until 2026-12-02) option_chain_5m
#  snapshot (called by live/poller.py right after run_capture()), and
#  on fire create a DRAFT trade — never an open one, no alert, no margin
#  until an admin publishes it (see add_manual_trade(status="draft")).
#
#  Config: config.CHAIN_TRIGGERS. Types: "calendar_ratio_credit", "pe_ratio_diagonal_credit" and
#  "vertical_ratio_credit" (same-expiry 1:2 vertical, conviction tiers — see its evaluator). First type:
#    base     = next strike_step above (CE) / below (PE) the front-month
#               NIFTY future's live price
#    K1       = base moved itm_points into the money (default 0 = base itself)
#    K2       = K1 moved far_strike_offset out of the money (default 0 = same
#               strike, a pure calendar)
#    near     = nearest expiry with DTE > min_dte; far = the next one after it
#    trade    = BUY near_lots @ K1 near  +  SELL far_lots @ K2 far
#    credit   = far_lots * far_ltp - near_lots * near_ltp   (premium points;
#               negative = a net debit)
#    fires    = credit > min_credit_pts, once per trigger per side per IST day; each fire
#               sends a Telegram alert stating whether a draft trade is linked or not.
#               Or, for a debit rule, max_debit_pts = N: fires when near*near_lots -
#               far*far_lots < N (same as credit > -N; a net credit also qualifies).
# ============================================================
import math
import os
import sys
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

from config import CHAIN_TRIGGERS, UPSTOX_INSTRUMENT_KEYS
from db import queries
from live import fo_instruments
from live.upstox_client import get_ltp

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "analysis"))
from nifty_pe_ratio_diagonal_simulator import resolve_expiry_triplet  # noqa: E402
from nifty_pe_ratio_diagonal_averaging_backtest import SIDE_CONFIG as _RATIO_SIDE_CONFIG  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
_MAX_SNAPSHOT_AGE = timedelta(minutes=10)   # don't evaluate against a stale chain (capture failed)
_SIDE_ROUND = {"CE": math.ceil, "PE": math.floor}
_failure_alerted: set = set()   # (trigger, side, ist_date) whose draft-failure alert already went out — retries stay silent
_fmt_expiry = lambda d: datetime.strptime(d, "%Y-%m-%d").strftime("%d %b %Y")


def _send_alert(**kwargs) -> None:
    """Telegram alert for a fired trigger — never allowed to break the trigger loop or the draft that was already made."""
    try:
        from live.alert import send_chain_trigger_alert
        send_chain_trigger_alert(**kwargs)
    except Exception as e:
        print(f"  [chain_triggers] Telegram alert failed — {e}", flush=True)


def _evaluate_calendar_ratio_credit(cfg: dict, fut_ltp: float, ts: str, merged: list[str]) -> None:
    from live.manual_trade import add_manual_trade  # late import — manual_trade pulls in the whole trade stack

    symbol = cfg["symbol"]
    today = datetime.now(IST).date()

    upcoming = [e for e in merged if (datetime.strptime(e, "%Y-%m-%d").date() - today).days > cfg["min_dte"]]
    if len(upcoming) < 2:
        return
    near, far = upcoming[0], upcoming[1]

    for side in cfg["sides"]:
        otm = 1 if side == "CE" else -1   # direction of "further out of the money" on the strike axis
        base = _SIDE_ROUND[side](fut_ltp / cfg["strike_step"]) * cfg["strike_step"]
        strike = base - otm * cfg.get("itm_points", 0)          # K1 — near BUY leg
        far_strike = strike + otm * cfg.get("far_strike_offset", 0)  # K2 — far SELL leg
        near_ltp = queries.get_chain_ltp(ts, symbol, near, strike, side)
        far_ltp = queries.get_chain_ltp(ts, symbol, far, far_strike, side)
        if near_ltp is None or far_ltp is None:
            continue
        credit = round(cfg["far_lots"] * far_ltp - cfg["near_lots"] * near_ltp, 2)
        # Threshold: either min_credit_pts (fire when credit > N) or max_debit_pts (fire when
        # near_lots*near_ltp - far_lots*far_ltp < N, i.e. credit > -N — a net credit also qualifies).
        threshold = cfg["min_credit_pts"] if "min_credit_pts" in cfg else -cfg["max_debit_pts"]
        net_label = f"credit {credit:g}" if credit >= 0 else f"debit {-credit:g}"
        rule_label = f"credit > {cfg['min_credit_pts']:g}" if "min_credit_pts" in cfg else f"debit < {cfg['max_debit_pts']:g}"
        # Always logged, fire or not — otherwise there's no visibility into how close a
        # trigger is on a 5-min cycle that doesn't fire (only a fire used to print anything).
        print(f"  [chain_triggers] {cfg['name']} {side}: K={int(strike)}/{int(far_strike)} fut={fut_ltp:.1f} "
              f"near={near_ltp} far={far_ltp} -> {net_label}  ({rule_label}: "
              f"{'MET' if credit > threshold else 'not met'})", flush=True)
        if credit <= threshold:
            continue

        fire_id = queries.claim_chain_trigger_fire(cfg["name"], side, today.isoformat(), credit)
        if fire_id is None:
            continue   # already fired for this side today
        fmt = lambda d: datetime.strptime(d, "%Y-%m-%d").strftime("%d %b %Y")
        legs = [
            {"side": "BUY",  "type": side, "strike": int(strike),     "expiry": fmt(near), "lots": cfg["near_lots"], "price": near_ltp},
            {"side": "SELL", "type": side, "strike": int(far_strike), "expiry": fmt(far),  "lots": cfg["far_lots"],  "price": far_ltp},
        ]
        strikes_txt = f"{int(strike)}" if far_strike == strike else f"{int(strike)}/{int(far_strike)}"
        kind = "CAL" if far_strike == strike else "DIAG"
        note = f"{cfg['near_lots']}:{cfg['far_lots']} {kind} {side} {strikes_txt} (auto · {net_label})"
        snap_ist = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(IST).strftime("%d %b %H:%M IST")
        alert_args = dict(trigger_name=cfg["name"], side=side, rule=rule_label, note=note, legs=legs, credit=credit,
                          fut_ltp=fut_ltp, snapshot_ts_ist=snap_ist)
        try:
            trade_id = add_manual_trade(symbol, legs, note=note, risk_level=cfg.get("risk_level"), status="draft")
            queries.set_chain_trigger_fire_trade(fire_id, trade_id)
            print(f"  [chain_triggers] {cfg['name']} FIRED {side} K={int(strike)}/{int(far_strike)} fut={fut_ltp:.1f} "
                  f"near={near}@{near_ltp} far={far}@{far_ltp} credit={credit} -> draft trade {trade_id}", flush=True)
            try:
                draft_code = (queries.get_recommendation(trade_id) or {}).get("display_code")
            except Exception:
                draft_code = None   # the draft exists either way — never let a lookup failure report it as missing
            _send_alert(draft_code=draft_code, **alert_args)
        except Exception as e:
            queries.release_chain_trigger_fire(fire_id)   # let the next snapshot retry
            print(f"  [chain_triggers] {cfg['name']} {side}: draft creation failed — {e}", flush=True)
            key = (cfg["name"], side, today.isoformat())
            if key not in _failure_alerted:   # one failure alert per trigger/side/day, not one per 1-min retry
                _failure_alerted.add(key)
                _send_alert(draft_error=str(e), **alert_args)


def _evaluate_pe_ratio_diagonal_credit(cfg: dict, fut_ltp: float, ts: str, merged: list[str]) -> None:
    """
    4-leg 1:2:1:2 ratio diagonal — the same shape as the already-backtested strategy
    (docs/prd/pe-ratio-diagonal-strategy.md, analysis/nifty_pe_ratio_diagonal_*):
        BUY  l1_lots @ K   expiry1 (nearest, DTE > min_dte)
        SELL l2_lots @ K2  expiry2 (next after expiry1)
        SELL l3_lots @ K   expiry2
        BUY  l4_lots @ K2  expiry3 (next after expiry2)
    K = base strike next to the futures price (PE floors, CE ceils); K2 = K -/+ leg_gap
    (same signed convention as the calendar family). value = l1_lots*l1 - l2_lots*l2 -
    l3_lots*l3 + l4_lots*l4 (points); credit = -value. Fires when credit > min_credit_pts —
    on real data this combo prices as a DEBIT under normal conditions (verified 2026-09-22:
    -19.25 on the reference snapshot with default lots/gap), so the condition is expected to
    rarely fire, not a bug.
    """
    from live.manual_trade import add_manual_trade

    symbol = cfg["symbol"]
    today = datetime.now(IST).date()

    try:
        expiry1, expiry2, expiry3 = resolve_expiry_triplet(today.isoformat(), merged)
    except ValueError as e:
        print(f"  [chain_triggers] {cfg['name']}: {e} — skipped", flush=True)
        return

    for side in cfg["sides"]:
        side_cfg = _RATIO_SIDE_CONFIG[side]
        k = side_cfg["strike_fn"](fut_ltp + side_cfg["gap_sign"] * cfg.get("initial_gap", 0), cfg["strike_step"])
        k2 = k + side_cfg["gap_sign"] * cfg["leg_gap"]
        l1 = queries.get_chain_ltp(ts, symbol, expiry1, k, side)
        l2 = queries.get_chain_ltp(ts, symbol, expiry2, k2, side)
        l3 = queries.get_chain_ltp(ts, symbol, expiry2, k, side)
        l4 = queries.get_chain_ltp(ts, symbol, expiry3, k2, side)
        if None in (l1, l2, l3, l4):
            continue

        l1_lots, l2_lots, l3_lots, l4_lots = cfg["l1_lots"], cfg["l2_lots"], cfg["l3_lots"], cfg["l4_lots"]
        value = round(l1_lots * l1 - l2_lots * l2 - l3_lots * l3 + l4_lots * l4, 2)
        credit = -value
        net_label = f"credit {credit:g}" if credit >= 0 else f"debit {-credit:g}"
        # Always logged, fire or not — same reasoning as the calendar_ratio_credit evaluator.
        print(f"  [chain_triggers] {cfg['name']} {side}: K={int(k)}/{int(k2)} fut={fut_ltp:.1f} "
              f"l1={l1} l2={l2} l3={l3} l4={l4} -> {net_label}  (credit > {cfg['min_credit_pts']:g}: "
              f"{'MET' if credit > cfg['min_credit_pts'] else 'not met'})", flush=True)
        if credit <= cfg["min_credit_pts"]:
            continue

        fire_id = queries.claim_chain_trigger_fire(cfg["name"], side, today.isoformat(), credit)
        if fire_id is None:
            continue   # already fired for this side today

        legs = [
            {"side": "BUY",  "type": side, "strike": int(k),  "expiry": _fmt_expiry(expiry1), "lots": l1_lots, "price": l1},
            {"side": "SELL", "type": side, "strike": int(k2), "expiry": _fmt_expiry(expiry2), "lots": l2_lots, "price": l2},
            {"side": "SELL", "type": side, "strike": int(k),  "expiry": _fmt_expiry(expiry2), "lots": l3_lots, "price": l3},
            {"side": "BUY",  "type": side, "strike": int(k2), "expiry": _fmt_expiry(expiry3), "lots": l4_lots, "price": l4},
        ]
        note = f"{l1_lots}:{l2_lots}:{l3_lots}:{l4_lots} RATIO DIAG {side} {int(k)}/{int(k2)} (auto · {net_label})"
        snap_ist = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(IST).strftime("%d %b %H:%M IST")
        alert_args = dict(trigger_name=cfg["name"], side=side, rule=f"credit > {cfg['min_credit_pts']:g}",
                          note=note, legs=legs, credit=credit, fut_ltp=fut_ltp, snapshot_ts_ist=snap_ist)
        try:
            trade_id = add_manual_trade(symbol, legs, note=note, risk_level=cfg.get("risk_level"), status="draft")
            queries.set_chain_trigger_fire_trade(fire_id, trade_id)
            print(f"  [chain_triggers] {cfg['name']} FIRED {side} K={int(k)}/{int(k2)} fut={fut_ltp:.1f} "
                  f"l1={l1} l2={l2} l3={l3} l4={l4} credit={credit} -> draft trade {trade_id}", flush=True)
            try:
                draft_code = (queries.get_recommendation(trade_id) or {}).get("display_code")
            except Exception:
                draft_code = None
            _send_alert(draft_code=draft_code, **alert_args)
        except Exception as e:
            queries.release_chain_trigger_fire(fire_id)
            print(f"  [chain_triggers] {cfg['name']} {side}: draft creation failed — {e}", flush=True)
            key = (cfg["name"], side, today.isoformat())
            if key not in _failure_alerted:
                _failure_alerted.add(key)
                _send_alert(draft_error=str(e), **alert_args)


def _conviction(cfg: dict, credit: float) -> str:
    return "HIGH" if credit >= cfg["high_credit_pts"] else "MEDIUM" if credit >= cfg["medium_credit_pts"] else "LOW"


def _month_expiry(monthlies: list[str], today, k: int) -> str | None:
    """The monthly/quarterly expiry in the calendar month k after today's (M+k in the Day view / backtests)."""
    idx = today.year * 12 + (today.month - 1) + k
    y, m = idx // 12, idx % 12 + 1
    hits = [e for e in monthlies if (int(e[:4]), int(e[5:7])) == (y, m)]
    return min(hits) if hits else None


def _next_month_expiry(monthlies: list[str], today) -> str | None:
    return _month_expiry(monthlies, today, 1)


def _evaluate_vertical_ratio_credit(cfg: dict, fut_ltp, ts: str, merged: list[str], today=None) -> None:
    """
    Same-expiry 1:2 vertical ratio spread (docs/prd/vertical-ratio-credit-trigger.md). Per side:
        E       = nearest strike_step multiple to the snapshot's NIFTY spot (MAX(spot_ltp), the backtest convention)
        BUY  buy_lots  @ E -/+ buy_points   (PE below E, CE above)
        SELL sell_lots @ E -/+ sell_points  — both in next calendar month's expiry
        credit  = sell_lots*sell_ltp - buy_lots*buy_ltp   (points)
    Fires at every snapshot where credit >= min_credit_pts and both legs' open interest >= min_oi — once per
    strike E and conviction tier per IST day (a new E, or a higher tier on the same E, fires again; see _fire_chain_signal). The conviction (LOW/MEDIUM/HIGH, by credit) is stamped on the
    draft's note and the Telegram alert. fut_ltp is unused (spot comes from the snapshot).
    """
    from live.manual_trade import add_manual_trade

    symbol = cfg["symbol"]
    today = today or datetime.now(IST).date()
    expiry = _next_month_expiry(queries.get_monthly_expiries(symbol), today)   # monthly only — `merged` also holds weeklies
    if expiry is None:
        print(f"  [chain_triggers] {cfg['name']}: no expiry in next calendar month stored — skipped", flush=True)
        return
    spot = queries.get_chain_spot(ts, symbol)
    if not spot:
        return
    step = cfg["strike_step"]
    entry = math.floor(spot / step + 0.5) * step

    for side in cfg["sides"]:
        sign = 1 if side == "CE" else -1   # PE strikes lie below E, CE above
        k_buy, k_sell = entry + sign * cfg["buy_points"], entry + sign * cfg["sell_points"]
        buy_ltp, buy_oi = queries.get_chain_quote(ts, symbol, expiry, k_buy, side)
        sell_ltp, sell_oi = queries.get_chain_quote(ts, symbol, expiry, k_sell, side)
        head = f"  [chain_triggers] {cfg['name']} {side}: E={int(entry)} K={int(k_buy)}/{int(k_sell)} spot={spot:.1f} expiry={expiry}"
        if buy_ltp is None or sell_ltp is None:
            missing = " + ".join(n for n, v in (("buy", buy_ltp), ("sell", sell_ltp)) if v is None)
            print(f"{head}  NO PRICE ({missing} strike not in snapshot) — skipped", flush=True)
            continue
        credit = round(cfg["sell_lots"] * sell_ltp - cfg["buy_lots"] * buy_ltp, 2)
        thin = [f"{n} OI {int(v or 0):,} < {cfg['min_oi']:,}" for n, v in (("buy", buy_oi), ("sell", sell_oi)) if (v or 0) < cfg["min_oi"]]
        rule_label = f"credit >= {cfg['min_credit_pts']:g}, OI >= {cfg['min_oi']:g}"
        met = credit >= cfg["min_credit_pts"] and not thin
        verdict = (f"NOT LIQUID ({'; '.join(thin)})" if thin
                   else f"MET, {_conviction(cfg, credit)}" if met else "not met")
        print(f"{head} buy={buy_ltp} sell={sell_ltp} oi={int(buy_oi or 0):,}/{int(sell_oi or 0):,} -> credit {credit:g}  "
              f"({rule_label}: {verdict})", flush=True)
        if not met:
            continue

        _fire_chain_signal(cfg, side, symbol, ts, spot, today, int(k_buy), _conviction(cfg, credit), credit, [
            {"side": "BUY",  "type": side, "strike": int(k_buy),  "expiry": _fmt_expiry(expiry), "lots": cfg["buy_lots"],  "price": buy_ltp},
            {"side": "SELL", "type": side, "strike": int(k_sell), "expiry": _fmt_expiry(expiry), "lots": cfg["sell_lots"], "price": sell_ltp},
        ], f"{cfg['buy_lots']}:{cfg['sell_lots']} VERT {side} {int(k_buy)}/{int(k_sell)}", f"credit {credit:g}", rule_label)


def _fire_chain_signal(cfg: dict, side: str, symbol: str, ts: str, spot: float, today, strike_key, conviction: str,
                       net_credit: float, legs: list, head: str, net_label: str, rule_label: str) -> None:
    """
    One multi-fire signal: claims (trigger, side, day, strike, conviction tier) — skipped if that strike already fired
    at this tier or higher today — then creates the draft trade and sends the Telegram alert. A rise in conviction on a
    strike that fired before is a new fire, labelled "up from LOW". Never raises into the evaluation loop.
    """
    from live.manual_trade import add_manual_trade

    signal_id, prev = queries.claim_chain_signal(cfg["name"], side, today.isoformat(), strike_key, conviction, net_credit)
    if signal_id is None:
        return   # this strike already fired at this conviction (or higher) today
    note = f"{head} (auto · {net_label} · {conviction} conviction{' · up from ' + prev if prev else ''})"
    snap_ist = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(IST).strftime("%d %b %H:%M IST")
    alert_args = dict(trigger_name=cfg["name"], side=side, rule=rule_label, note=note, legs=legs, credit=net_credit,
                      fut_ltp=spot, snapshot_ts_ist=snap_ist, conviction=conviction, spot_label="Spot")
    try:
        trade_id = add_manual_trade(symbol, legs, note=note, risk_level=cfg.get("risk_level"), status="draft")
        queries.set_chain_signal_trade(signal_id, trade_id)
        print(f"  [chain_triggers] {cfg['name']} FIRED {side} {head} {net_label} {conviction}"
              f"{' (up from ' + prev + ')' if prev else ''} -> draft trade {trade_id}", flush=True)
        try:
            draft_code = (queries.get_recommendation(trade_id) or {}).get("display_code")
        except Exception:
            draft_code = None
        _send_alert(draft_code=draft_code, **alert_args)
    except Exception as e:
        queries.release_chain_signal(signal_id)   # let the next snapshot retry
        print(f"  [chain_triggers] {cfg['name']} {side} {head}: draft creation failed — {e}", flush=True)
        key = (cfg["name"], side, today.isoformat(), str(strike_key))
        if key not in _failure_alerted:
            _failure_alerted.add(key)
            _send_alert(draft_error=str(e), **alert_args)


def _debit_conviction(cfg: dict, debit: float) -> str:
    return "HIGH" if debit < cfg["high_below"] else "MEDIUM" if debit < cfg["medium_below"] else "LOW"


def _evaluate_diagonal_debit_conviction(cfg: dict, fut_ltp, ts: str, merged: list[str], today=None) -> None:
    """
    Month diagonal scanned across a strike range (docs/prd/diagonal-debit-conviction-trigger.md). Per side, at each
    snapshot: E = 100-multiple nearest the snapshot's NIFTY spot; for every strike S in the range
    (PE: E+itm .. E-otm, CE: E-itm .. E+otm) price  near_qty @ S (M+1)  +  far_qty @ S -/+ far_offset (M+2),
        debit = near_qty*near_ltp + far_qty*far_ltp   (points; negative = net credit)
    Quantities are signed (+buy / -sell); debit = near_qty*near_ltp + far_qty*far_ltp. Both legs must be liquid
    (near OI >= near_min_oi, far OI >= far_min_oi). The strike with the LOWEST liquid debit (= largest credit)
    is reported in the log; EVERY liquid strike whose debit < max_debit_pts fires, once per strike and conviction tier per IST day (a rise in tier on the same strike fires again). Conviction by that debit:
    < high_below HIGH, < medium_below MEDIUM, else LOW (stamped in the draft note and the Telegram alert).
    """
    from live.manual_trade import add_manual_trade

    symbol = cfg["symbol"]
    today = today or datetime.now(IST).date()
    monthlies = queries.get_monthly_expiries(symbol)
    near, far = _month_expiry(monthlies, today, 1), _month_expiry(monthlies, today, 2)
    if near is None or far is None:
        print(f"  [chain_triggers] {cfg['name']}: next-month / month-after expiry not both stored — skipped", flush=True)
        return
    spot = queries.get_chain_spot(ts, symbol)
    if not spot:
        return
    step = cfg["strike_step"]
    entry = math.floor(spot / step + 0.5) * step

    for side in cfg["sides"]:
        sign = 1 if side == "CE" else -1   # PE: far leg and OTM lie below, CE above
        lo, hi = (entry - cfg["itm_points"], entry + cfg["otm_points"]) if side == "CE" else (entry - cfg["otm_points"], entry + cfg["itm_points"])
        thr = cfg["max_debit_pts"]
        rule_label = (f"debit < {thr:g}" if thr > 0 else f"credit > {-thr:g}") + f" (strikes {int(lo)}-{int(hi)})"
        oi_rule = f"OI near>={cfg['near_min_oi']:,} far>={cfg['far_min_oi']:,}"
        near_act = "BUY" if cfg["near_qty"] > 0 else "SELL"
        far_act = "BUY" if cfg["far_qty"] > 0 else "SELL"
        print(f"  [chain_triggers] {cfg['name']} {side}: E={int(entry)} spot={spot:.1f} near={near} far={far} "
              f"{near_act} {abs(cfg['near_qty'])} @ S, {far_act} {abs(cfg['far_qty'])} @ S{'+' if sign > 0 else '-'}{cfg['far_offset']} "
              f"— rule {rule_label}, {oi_rule}", flush=True)
        cands = []   # (debit, S, far_strike, near_ltp, far_ltp) for every liquid strike in the range
        k = lo
        while k <= hi:
            far_strike = k + sign * cfg["far_offset"]
            near_ltp, near_oi = queries.get_chain_quote(ts, symbol, near, k, side)
            far_ltp, far_oi = queries.get_chain_quote(ts, symbol, far, far_strike, side)
            # One log line per strike, every cycle — the same detail the vertical trigger prints,
            # so a no-fire is explainable from the log alone (no price, illiquid, or rule not met).
            line = f"  [chain_triggers] {cfg['name']} {side}   S={int(k)}/{int(far_strike)}"
            if near_ltp is None or far_ltp is None:
                missing = " + ".join(n for n, v in (("near", near_ltp), ("far", far_ltp)) if v is None)
                print(f"{line}  NO PRICE ({missing} strike not in snapshot) — skipped", flush=True)
                k += step
                continue
            debit = round(cfg["near_qty"] * near_ltp + cfg["far_qty"] * far_ltp, 2)
            net = f"credit {-debit:g}" if debit < 0 else f"debit {debit:g}"
            line += f"  near={near_ltp} far={far_ltp} oi={int(near_oi or 0):,}/{int(far_oi or 0):,} -> {net}"
            thin = [f"{n} OI {int(v or 0):,} < {m:,}" for n, v, m in
                    (("near", near_oi, cfg["near_min_oi"]), ("far", far_oi, cfg["far_min_oi"])) if (v or 0) < m]
            if thin:
                print(f"{line}  NOT LIQUID ({'; '.join(thin)}) — skipped", flush=True)
            else:
                cands.append((debit, k, far_strike, near_ltp, far_ltp))
                verdict = f"MET, {_debit_conviction(cfg, debit)}" if debit < thr else "not met"
                print(f"{line}  ({verdict})", flush=True)
            k += step
        if not cands:
            print(f"  [chain_triggers] {cfg['name']} {side}: no liquid strike priced in {int(lo)}-{int(hi)}", flush=True)
            continue
        cands.sort()   # best (lowest debit = largest credit) first
        met_list = [c for c in cands if c[0] < thr]
        best = cands[0]
        net_label = f"credit {-best[0]:g}" if best[0] < 0 else f"debit {best[0]:g}"
        print(f"  [chain_triggers] {cfg['name']} {side}: best S={int(best[1])}/{int(best[2])} "
              f"near={best[3]} far={best[4]} -> {net_label}; {len(met_list)} of {len(cands)} liquid strikes meet the rule", flush=True)
        for debit, strike, far_strike, near_ltp, far_ltp in met_list:   # every qualifying strike fires (once per conviction tier)
            _fire_chain_signal(cfg, side, symbol, ts, spot, today, int(strike), _debit_conviction(cfg, debit), -debit, [
                {"side": "BUY" if cfg["near_qty"] > 0 else "SELL", "type": side, "strike": int(strike),     "expiry": _fmt_expiry(near), "lots": abs(cfg["near_qty"]), "price": near_ltp},
                {"side": "BUY" if cfg["far_qty"] > 0 else "SELL",  "type": side, "strike": int(far_strike), "expiry": _fmt_expiry(far),  "lots": abs(cfg["far_qty"]),  "price": far_ltp},
            ], f"{abs(cfg['near_qty'])}:{abs(cfg['far_qty'])} DIAG {side} {int(strike)}/{int(far_strike)}",
                f"credit {-debit:g}" if debit < 0 else f"debit {debit:g}", rule_label)


_EVALUATORS = {
    "calendar_ratio_credit": _evaluate_calendar_ratio_credit,
    "pe_ratio_diagonal_credit": _evaluate_pe_ratio_diagonal_credit,
    "vertical_ratio_credit": _evaluate_vertical_ratio_credit,
    "diagonal_debit_conviction": _evaluate_diagonal_debit_conviction,
}
_NO_FUT_TYPES = {"vertical_ratio_credit", "diagonal_debit_conviction"}   # price off the snapshot's spot — never wait on (or skip for) the Upstox futures fetch


def _fetch_fut_ltp(symbol: str) -> float | None:
    """Front-month future's live LTP for `symbol` — one Upstox call. Callers cache this per
    run_chain_triggers() call so every trigger on the same symbol shares one fetch instead of
    each evaluator hitting Upstox separately (found 2026-09-22: with 7 triggers all on NIFTY50,
    each fetching its own fut_ltp meant 7 live calls per 5-min cycle for the identical number)."""
    today = datetime.now(IST).date()
    front = fo_instruments.nifty_front_fut(today)
    if front is None:
        print(f"  [chain_triggers] {symbol}: no front-month future found — skipped", flush=True)
        return None
    fut_ltp = get_ltp([front[0]]).get(front[0])
    return fut_ltp or None


def run_chain_triggers() -> None:
    """
    Evaluate every configured option-chain trigger. Callers wrap this in try/except (never
    crash the poll loop).

    2026-09-22: the real per-cycle cost wasn't the futures fetch (already deduped, see
    _fetch_fut_ltp) — it was get_option_chain_max_ts() and get_merged_cadence_dates(),
    which every evaluator used to call for itself. get_merged_cadence_dates() alone measured
    ~2.9-4s/call on the real 1.95M-row option_chain_5m table (an index on expiry_type helped,
    ~2.9s down from ~4s, but SQLite still walks every matching leaf entry for DISTINCT — see
    db/init_db.py's idx_option_chain_5m_sym_type_expiry comment), so 7 independent calls cost
    20-29s every single 5-min cycle. Both are now fetched once (ts globally — it isn't
    symbol-specific; merged once per distinct symbol) and passed into every evaluator.
    """
    if not CHAIN_TRIGGERS:
        return
    ts = queries.get_option_chain_max_ts()
    if not ts:
        return
    age = datetime.now(timezone.utc) - datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    if age > _MAX_SNAPSHOT_AGE:
        print(f"  [chain_triggers] latest chain snapshot {ts} is stale — all triggers skipped this cycle", flush=True)
        return

    fut_ltp_by_symbol: dict[str, float | None] = {}
    merged_by_symbol: dict[str, list[str]] = {}
    for cfg in CHAIN_TRIGGERS:
        fn = _EVALUATORS.get(cfg["type"])
        if fn is None:
            print(f"  [chain_triggers] unknown type {cfg['type']!r} for {cfg.get('name')} — skipped", flush=True)
            continue
        symbol = cfg["symbol"]
        if cfg["type"] in _NO_FUT_TYPES:
            fut_ltp = None
        else:
            if symbol not in fut_ltp_by_symbol:
                fut_ltp_by_symbol[symbol] = _fetch_fut_ltp(symbol)
            fut_ltp = fut_ltp_by_symbol[symbol]
            if not fut_ltp:
                continue
        if cfg["type"] in _NO_FUT_TYPES:
            merged = []   # that type reads its own monthly-expiry list — skip the 3-4 s weekly+monthly merge
        else:
            if symbol not in merged_by_symbol:
                merged_by_symbol[symbol] = queries.get_merged_cadence_dates(symbol, include_quarterly=True)
            merged = merged_by_symbol[symbol]
        try:
            fn(cfg, fut_ltp, ts, merged)
        except Exception as e:
            print(f"  [chain_triggers] {cfg.get('name')} failed — {e}", flush=True)
