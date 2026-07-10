"""Sleep deep-dive — the narrative behind the nightly score.

The dashboard already stores a nightly Sleep Score and the four stage durations. This module
reads them closely: how last night broke down, how your stage mix compares to evidence-based
targets, your rolling sleep debt against need, how *regular* your schedule is (one of the
strongest and most-overlooked levers), and where the trend is heading.

Everything is computed on request from the stored daily series — stateless, like readiness.

Evidence bases:
  - Sleep need: personalised from your own history when there's enough of it (see
    estimate_need — the Bevel/Rise definition: what you sleep when nothing constrains
    the night), anchored to the National Sleep Foundation adult band of 7–9 h
    (population midpoint 8 h).
  - Stage proportions of total sleep: Deep (N3) ~13–23 %, REM ~20–25 %, Light (N1+N2) ~50–60 %
    (StatPearls adult norms; stage needs shift with age).
  - Sleep debt: rolling 14-night deficit vs need (Van Dongen 2003), with asymmetric recovery —
    a single long night only partly repays accumulated debt.
  - Regularity: night-to-night duration spread — a steady schedule supports circadian health
    independent of total hours.
  - Efficiency: ≥85 % normal, ≥90 % excellent (sleep-medicine convention).
"""
from __future__ import annotations

import math
from datetime import date

from . import store
from .config import settings

# Population anchor (NSF adult midpoint) — the fallback until there's enough personal
# history to estimate a real need, and the value estimates are shrunk toward.
NEED_HOURS = 8.0

# Estimation guard-rails.
_NEED_MIN, _NEED_MAX = 6.5, 9.5      # plausible adult band, with a little slack each side
_MIN_NIGHTS = 28                     # history required before we trust an estimate at all
_MIN_FREE = 6                        # weekend mornings required to read the rebound signal
_FULL_CONFIDENCE_NIGHTS = 60         # window size at which the estimate gets full weight

STAGE_TARGETS = {
    # pct-of-total-sleep bands, and whether the metric is "more is better" up to the band.
    "sleep-deep": {"label": "Deep", "lo": 13, "hi": 23},
    "sleep-rem": {"label": "REM", "lo": 20, "hi": 25},
    "sleep-light": {"label": "Light", "lo": 50, "hi": 60},
}


# --- tiny stats toolkit (kept local so this module stands alone) --------------

def _series(cache: dict[str, list[dict]], key: str, positive: bool = False) -> list[tuple[str, float]]:
    out = [(r["day"], float(r["value"]))
           for r in cache.get(key, []) if r.get("value") is not None]
    if positive:
        out = [(d, v) for d, v in out if v > 0]
    out.sort()
    return out


def _mean(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


def _std(xs: list[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    m = sum(xs) / n
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))


def _linfit_change(ys: list[float]) -> float:
    """Total least-squares drift across the window (slope × span)."""
    n = len(ys)
    if n < 3:
        return 0.0
    xs = list(range(n))
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return 0.0
    slope = sum((xs[i] - mx) * (ys[i] - my) for i in range(n)) / sxx
    return slope * (n - 1)


def _round(v: float | None, n: int = 1) -> float | None:
    return round(v, n) if v is not None else None


def _median(xs: list[float]) -> float:
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


# --- personal sleep need ------------------------------------------------------

def _weekday(d: str | date) -> int:
    return (date.fromisoformat(d) if isinstance(d, str) else d).weekday()


def estimate_need(dur: list[tuple[str | date, float]]) -> dict:
    """Estimate personal sleep need from the sleep history itself.

    The definition (same one Bevel and Rise use): your need is what you sleep when
    nothing constrains the night — no alarm cutting it short, no accumulated debt
    inflating it with catch-up. We can't see alarms in the data, so we read the two
    signals the history does carry:

      habit — the median night across the window: your equilibrium under whatever
              constraints your week applies.
      free  — the median night ending on a weekend morning (each night's `day` is
              its wake day, so Sat/Sun are the best proxy for alarm-free sleep).

    If free ≈ habit, your unconstrained nights are no longer than your usual ones —
    even given the chance, you don't sleep more, so habit *is* the need. If free runs
    longer (weekend rebound), habit under-serves the need: free nights overshoot it
    (they carry debt repayment) while weekday habit undershoots it, so the estimate
    is the midpoint of the two. Irregular schedules (shift work) blur the weekend
    proxy, in which case rebound washes toward zero and this degrades gracefully to
    the habitual median. The result is shrunk toward the 8 h population anchor while
    history is thin, and clamped to a plausible adult band.
    """
    vals = [(d, v) for d, v in dur if 3.0 <= v <= 14.0][-90:]
    window = len(vals)
    if window < _MIN_NIGHTS:
        return {
            "hours": NEED_HOURS, "source": "default", "window_nights": window,
            "habit": None, "free_median": None, "raw": None,
            "message": (f"Using the adult-standard {NEED_HOURS:g}h — after ~4 weeks of "
                        "recorded nights this switches to a need estimated from your own data."),
        }

    habit = _median([v for _, v in vals])
    free = [v for d, v in vals if _weekday(d) >= 5]
    free_med = _median(free) if len(free) >= _MIN_FREE else None
    rebound = (free_med - habit) if free_med is not None else 0.0

    if rebound > 0.25:
        # Weekend rebound: catch-up proves the weekday habit runs short of need.
        raw = habit + rebound / 2
        basis = (f"you average {habit:.1f}h, but on free weekend mornings you sleep "
                 f"{free_med:.1f}h — that catch-up pattern puts your need")
    elif free_med is not None:
        raw = habit
        basis = (f"your typical {habit:.1f}h holds even on free weekend mornings — "
                 "no catch-up pattern, so your need sits")
    else:
        raw = habit
        basis = f"too few weekend nights to read a catch-up pattern, so your typical {habit:.1f}h sets your need"

    weight = min(1.0, window / _FULL_CONFIDENCE_NIGHTS)
    blended = weight * raw + (1 - weight) * NEED_HOURS
    hours = round(max(_NEED_MIN, min(_NEED_MAX, blended)) * 4) / 4
    return {
        "hours": hours, "source": "estimated", "window_nights": window,
        "habit": round(habit, 2), "free_median": _round(free_med, 2), "raw": round(raw, 2),
        "message": f"Estimated from your last {window} nights: {basis} at {hours:g}h.",
    }


def resolve_need(dur: list[tuple[str | date, float]]) -> dict:
    """The need to score against: the configured override if set, else the estimate."""
    if settings.sleep_need_hours:
        h = float(settings.sleep_need_hours)
        return {"hours": h, "source": "configured", "window_nights": 0,
                "habit": None, "free_median": None, "raw": None,
                "message": f"Using your configured need of {h:g}h (sleep_need_hours in backend/.env)."}
    return estimate_need(dur)


def net_debt(vals: list[float], need: float, surplus_credit: float = 0.5) -> float:
    """Cumulative shortfall vs need. Recovery is asymmetric (Van Dongen 2003) — a long
    night only partly repays accumulated debt — so surplus earns fractional credit."""
    deficit = sum(max(0.0, need - v) for v in vals)
    surplus = sum(max(0.0, v - need) for v in vals)
    return deficit - surplus_credit * surplus


# --- the analysis -------------------------------------------------------------

def detail() -> dict | None:
    """Full sleep breakdown, or None if there aren't enough nights yet."""
    cache = store.query_daily_bulk()
    dur = _series(cache, "sleep-duration", positive=True)
    if len(dur) < 3:
        return None

    by_day = {d: v for d, v in dur}
    deep = dict(_series(cache, "sleep-deep"))
    rem = dict(_series(cache, "sleep-rem"))
    light = dict(_series(cache, "sleep-light"))
    awake = dict(_series(cache, "sleep-awake"))
    eff = dict(_series(cache, "sleep-efficiency"))
    score = dict(_series(cache, "sleep-score"))

    last_day = dur[-1][0]

    # --- last night ---
    ln_dur = by_day[last_day]
    ln_stages = {
        "deep": _round(deep.get(last_day)),
        "rem": _round(rem.get(last_day)),
        "light": _round(light.get(last_day)),
        "awake": _round(awake.get(last_day)),
    }
    asleep = sum(v for k, v in ln_stages.items() if k != "awake" and v) or ln_dur
    stage_pct = {
        k: round((ln_stages[k] / asleep) * 100, 1)
        for k in ("deep", "rem", "light")
        if ln_stages[k] is not None and asleep
    }
    last_night = {
        "day": last_day,
        "duration": _round(ln_dur),
        "efficiency": _round(eff.get(last_day)),
        "score": _round(score.get(last_day), 0),
        "stages": ln_stages,
        "stage_pct": stage_pct,
    }

    # --- rolling averages ---
    dvals = [v for _, v in dur]

    def avg(series_map: dict[str, float] | list[tuple[str, float]], n: int) -> float | None:
        vals = [v for _, v in (series_map if isinstance(series_map, list) else sorted(series_map.items()))]
        vals = [v for v in vals if v is not None]
        return _round(_mean(vals[-n:]))

    averages = {
        "duration_7": avg(dur, 7), "duration_28": avg(dur, 28),
        "efficiency_7": avg(list(eff.items()), 7),
        "score_7": avg(list(score.items()), 7),
        "deep_14": avg(list(deep.items()), 14),
        "rem_14": avg(list(rem.items()), 14),
        "light_14": avg(list(light.items()), 14),
    }

    # --- stage mix vs targets (averaged over recent nights for stability) ---
    recent_days = [d for d, _ in dur[-14:]]
    stage_report = []
    for key, spec in STAGE_TARGETS.items():
        smap = {"sleep-deep": deep, "sleep-rem": rem, "sleep-light": light}[key]
        pcts = []
        for d in recent_days:
            tot = sum(x for x in (deep.get(d), rem.get(d), light.get(d)) if x)
            if tot and smap.get(d) is not None:
                pcts.append(smap[d] / tot * 100)
        if not pcts:
            continue
        pct = round(sum(pcts) / len(pcts), 1)
        if pct < spec["lo"]:
            tone, verdict = "under", "below the healthy band"
        elif pct > spec["hi"]:
            tone, verdict = "high", "above the typical band"
        else:
            tone, verdict = "good", "right in the healthy band"
        stage_report.append({
            "key": key.replace("sleep-", ""), "label": spec["label"],
            "pct": pct, "target_lo": spec["lo"], "target_hi": spec["hi"],
            "tone": tone,
            "note": f"{spec['label']} is {pct:.0f}% of your sleep — {verdict} "
                    f"({spec['lo']}–{spec['hi']}%).",
        })

    # --- sleep debt vs need (rolling 14 nights; Van Dongen 2003) ---
    need = resolve_need(dur)
    need_h = need["hours"]
    last14 = dvals[-14:]
    net = round(net_debt(last14, need_h), 1)
    n14 = len(last14)
    if net >= 5:
        debt_tone, debt_msg = "watch", (
            f"You're carrying about {net:.1f}h of sleep debt over the last {n14} nights. "
            "A few earlier nights would start clearing it.")
    elif net >= 2:
        debt_tone, debt_msg = "typical", (
            f"A modest {net:.1f}h of sleep debt across {n14} nights — recoverable with a "
            "couple of fuller nights.")
    elif net <= 0:
        debt_tone, debt_msg = "good", (
            f"No sleep debt — you're at or above your {need_h:g}h need across {n14} nights.")
    else:
        debt_tone, debt_msg = "good", (
            f"Only {net:.1f}h behind over {n14} nights — essentially on top of your need.")
    debt_info = {"hours": net, "nights": n14, "tone": debt_tone,
                 "need": need_h, "message": debt_msg}

    # --- regularity (spread of nightly duration) ---
    reg_window = dvals[-14:]
    sd = round(_std(reg_window), 2)
    if sd <= 0.8:
        reg_tone, reg_msg = "good", (
            f"Steady — your nightly sleep length held to ±{sd:.1f}h across the last "
            f"{len(reg_window)} nights. Consistency is one of sleep's biggest, quietest wins.")
    elif sd >= 1.6:
        reg_tone, reg_msg = "watch", (
            f"Uneven — your sleep length swung ±{sd:.1f}h across the last {len(reg_window)} "
            "nights. A more regular schedule tends to lift recovery more than the odd long lie-in.")
    else:
        reg_tone, reg_msg = "typical", (
            f"Fairly even at ±{sd:.1f}h over the last {len(reg_window)} nights — a little room to tighten.")
    regularity = {"std": sd, "nights": len(reg_window), "tone": reg_tone, "message": reg_msg}

    # --- trend (duration, last 14) ---
    change = round(_linfit_change(reg_window), 2)
    if abs(change) < 0.4:
        tr_dir, tr_tone = "steady", "typical"
    elif change > 0:
        tr_dir, tr_tone = "rising", "good"
    else:
        tr_dir, tr_tone = "easing", "watch"
    trend = {"metric": "duration", "direction": tr_dir, "change": change, "tone": tr_tone,
             "nights": len(reg_window)}

    # --- nightly array for charts (last 28) ---
    nights = []
    for d, v in dur[-28:]:
        nights.append({
            "day": d, "duration": _round(v),
            "score": _round(score.get(d), 0), "efficiency": _round(eff.get(d)),
            "deep": _round(deep.get(d)), "rem": _round(rem.get(d)),
            "light": _round(light.get(d)), "awake": _round(awake.get(d)),
        })

    return {
        "as_of": last_day,
        "need_hours": need_h,
        "need": need,
        "last_night": last_night,
        "averages": averages,
        "stage_targets": stage_report,
        "debt": debt_info,
        "regularity": regularity,
        "trend": trend,
        "nights": nights,
    }
