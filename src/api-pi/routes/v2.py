"""
Pool page: now vs typical, today's forecast with the best windows, the week ahead,
and trends. Busyness is free swimmers per public lane (pool_model.py), not the raw
count: a school class or a club holding lanes changes how crowded the public lanes are.

Routes:
    GET /                        redirect to /pool/oerlikon
    GET /pool/{location}         HTML shell (Jinja template)
    GET /api/v2/pool?location    JSON for the page, cached 60 s per pool
"""

from __future__ import annotations

import time as _time
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import pool_model as pm

router = APIRouter()

_TZ = ZoneInfo("Europe/Zurich")
_LOCATIONS = {"oerlikon": "Hallenbad Oerlikon", "city": "Hallenbad City"}
_DOW = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_CACHE_S = 60
_cache: dict[str, tuple[float, dict]] = {}
CLUB_PER_UNIT_DEFAULT = 4.0


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def home() -> RedirectResponse:
    return RedirectResponse("/pool/oerlikon", status_code=302)


@router.get("/pool/{location}", response_class=HTMLResponse, include_in_schema=False)
async def pool_page(request: Request, location: str):
    if location not in _LOCATIONS:
        return RedirectResponse("/pool/oerlikon", status_code=302)
    return request.app.state.templates.TemplateResponse(
        request, "home.html", {"location": location, "label": _LOCATIONS[location]})


@router.get("/api/v2/pool")
async def pool_data(
    request: Request,
    location: str = Query(default="oerlikon", pattern="^(oerlikon|city)$"),
) -> JSONResponse:
    hit = _cache.get(location)
    if hit and hit[0] > _time.monotonic():
        data = hit[1]
    else:
        data = await _build(request.app.state.pool, location, datetime.now(_TZ))
        _cache[location] = (_time.monotonic() + _CACHE_S, data)
    return JSONResponse(data, headers={"Cache-Control": f"public, max-age={_CACHE_S}"})


def _hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def _local_midnight(d: date) -> datetime:
    return datetime.combine(d, time.min, _TZ)


async def _build(pool, location: str, now: datetime) -> dict:
    col = f"occupancy_{location}"
    today = now.date()
    days = [today + timedelta(days=i) for i in range(8)]

    hours = {r["dow"]: (r["open_h"], r["close_h"]) for r in await pool.fetch(
        "SELECT dow, open_h, close_h FROM opening_hours WHERE location = $1", location)}
    special = {r["day"]: (r["open_h"], r["close_h"]) for r in await pool.fetch(
        "SELECT day, open_h, close_h FROM special_hours WHERE location = $1 "
        "AND day BETWEEN $2 AND $3", location, today, days[-1])}
    cal = {r["day"]: (r["school_holiday"], r["public_holiday"]) for r in await pool.fetch(
        "SELECT day, school_holiday, public_holiday FROM calendar_days "
        "WHERE day BETWEEN $1 AND $2", today, days[-1])}
    fc = {(r["kind"], r["dow"], r["slot_min"]): r for r in await pool.fetch(
        "SELECT kind, dow, slot_min, p25, median, p75, classes, n_days FROM forecast_slots "
        "WHERE location = $1", location)}
    club_rate = await pool.fetchval(
        "SELECT value FROM estimate_params WHERE key = 'club_per_unit'") or CLUB_PER_UNIT_DEFAULT
    sizes = {(r["pool"], r["basin"], r["label"]): r["per_unit"] for r in await pool.fetch(
        "SELECT pool, basin, label, per_unit FROM club_sizes WHERE pool IN ($1, '*')", location)}

    def size_of(basin: str, label: str) -> float:
        for key in ((location, basin, label), (location, "*", label), ("*", "*", label)):
            if key in sizes:
                return sizes[key]
        return club_rate

    plans = [pm.PlanRef(r["id"], r["basin"], r["kind"], r["valid_from"], r["valid_to"],
                        r["lanes"]) for r in await pool.fetch(
        "SELECT id, basin, kind, valid_from, valid_to, lanes FROM lane_plans WHERE pool = $1",
        location)]
    day_plans = {d: pm.plans_on(plans, d) for d in days}
    plan_ids = sorted({p.id for dp in day_plans.values() for p in dp.values()})
    cells = {}
    for r in await pool.fetch(
            "SELECT c.plan_id, c.dow, c.slot_min, c.lane, c.code, l.label "
            "FROM lane_plan_cells c LEFT JOIN lane_plan_legend l USING (plan_id, code) "
            "WHERE c.plan_id = ANY($1)", plan_ids):
        cat = ("public" if r["code"] == 1 else "school" if pm.is_school(r["label"])
               else f"club:{r['label'] or r['code']}")
        cells[(r["plan_id"], r["dow"], r["slot_min"], r["lane"])] = cat

    # Today: live readings, 15-min actuals and classes detected so far
    recent = await pool.fetch(
        f"SELECT ts, {col} AS v FROM occupancy WHERE ts > now() - interval '20 minutes' "
        f"AND {col} IS NOT NULL ORDER BY ts")
    actual = {int(r["slot_min"]): float(r["v"]) for r in await pool.fetch(
        f"""SELECT (EXTRACT(HOUR FROM ts AT TIME ZONE 'Europe/Zurich') * 60
                   + floor(EXTRACT(MINUTE FROM ts AT TIME ZONE 'Europe/Zurich') / 15) * 15
                  )::int AS slot_min, avg({col}) AS v
            FROM occupancy WHERE ts >= $1 AND {col} IS NOT NULL GROUP BY 1""",
        _local_midnight(today))}
    classes_today = await pool.fetch(
        "SELECT ts, size FROM detect_classes($1, $2, now()) ORDER BY ts",
        location, _local_midnight(today))

    def hours_on(d: date) -> tuple[int, int]:
        return special.get(d) or hours[d.weekday()]

    def classes_live(at: datetime) -> list[dict]:
        stay = timedelta(minutes=45)
        return [{"at": r["ts"].astimezone(_TZ).strftime("%H:%M"), "size": r["size"]}
                for r in classes_today if r["ts"] <= at < r["ts"] + stay]

    def day_slots(d: date) -> tuple[list[dict], dict]:
        school, public = cal.get(d, (None, None))
        kind, sunday = pm.day_kind(school, public)
        pdow = 6 if sunday else d.weekday()
        open_h, close_h = hours_on(d)
        rows = []
        n_days = None
        for sm in range(open_h * 60, close_h * 60, pm.SLOT):
            f = fc.get((kind, pdow, sm)) or fc.get(("school_day", pdow, sm))
            if f is None:
                continue
            n_days = f["n_days"] if n_days is None else min(n_days, f["n_days"])
            lanes = pm.lanes_at(day_plans[d], cells, d.weekday(), sm, school is not None,
                                size_of)
            classes = float(f["classes"] or 0)
            free, per_lane = pm.free_swimmers(f["median"], classes, lanes)
            row = {
                "slot_min": sm, "t": _hhmm(sm),
                "p25": _r(f["p25"]), "median": _r(f["median"]), "p75": _r(f["p75"]),
                "classes": round(classes), "free": _r(free), "per_lane": _r(per_lane, 1),
                "public_lanes": lanes.public if lanes else None,
                "lanes_total": lanes.total if lanes else None,
                "club_units": lanes.club_units if lanes else None,
            }
            if d == today:
                row["actual"] = _r(actual.get(sm))
            rows.append(row)
        meta = {"date": d.isoformat(), "dow": _DOW[d.weekday()], "open_h": open_h,
                "close_h": close_h, "school_holiday": school, "public_holiday": public,
                "kind": kind, "n_days": n_days,
                "special_hours": d in special and special[d] != hours[d.weekday()]}
        return rows, meta

    # Now
    now_min = now.hour * 60 + now.minute
    open_h, close_h = hours_on(today)
    is_open = open_h * 60 <= now_min < close_h * 60
    today_rows, today_meta = day_slots(today)
    count = _median([r["v"] for r in recent if r["ts"] > now - timedelta(minutes=2)])
    earlier = _median([r["v"] for r in recent
                       if now - timedelta(minutes=17) <= r["ts"] <= now - timedelta(minutes=13)])
    slot_now = next((r for r in today_rows if r["slot_min"] <= now_min < r["slot_min"] + 15), None)
    lanes_now = pm.lanes_at(day_plans[today], cells, today.weekday(), now_min,
                            today_meta["school_holiday"] is not None, size_of) if is_open else None
    live_classes = classes_live(now) if is_open else []
    free_now, per_lane_now = pm.free_swimmers(
        count if is_open else None, sum(c["size"] for c in live_classes), lanes_now)
    now_block = {
        "time": now.strftime("%H:%M"), "is_open": is_open, "open_h": open_h, "close_h": close_h,
        "count": _r(count) if is_open else None,
        "delta_15": _r(count - earlier) if is_open and count is not None and earlier is not None
        else None,
        "typical": slot_now and {k: slot_now[k] for k in ("p25", "median", "p75", "per_lane")},
        "verdict": pm.verdict(count, slot_now and slot_now["p25"], slot_now and slot_now["p75"])
        if is_open else None,
        "classes": live_classes, "free": _r(free_now), "per_lane": _r(per_lane_now, 1),
        "public_lanes": lanes_now.public if lanes_now else None,
        "lanes_total": lanes_now.total if lanes_now else None,
        "club_lanes": lanes_now.club_lanes if lanes_now else None,
        "club_people": _r(lanes_now.club_people) if lanes_now else None,
        "school_lanes": lanes_now.school_lanes if lanes_now else None,
    }

    # Focus day: today while a full window still fits, else the next day
    if now_min + pm.WINDOW_MIN <= close_h * 60 - pm.CLOSE_BUFFER:
        focus_rows, focus_meta = today_rows, today_meta
        start = now_min - now_min % 15 + 15 if is_open else 0     # from the next slot on
        focus_meta["label"] = "Today"
    else:
        focus_rows, focus_meta = day_slots(days[1])
        start = 0
        focus_meta["label"] = "Tomorrow"
    f_close = focus_meta["close_h"] * 60
    windows = pm.best_windows(focus_rows, start, f_close)
    for w in windows:
        w["start"], w["end"] = _hhmm(w["slot_min"]), _hhmm(w["end_min"])

    # Week ahead, hourly
    week = []
    for i, d in enumerate(days[:7]):
        rows, meta = (today_rows, today_meta) if i == 0 else day_slots(d)
        cells_h = []
        for h in range(meta["open_h"], meta["close_h"]):
            hr = [r for r in rows if h * 60 <= r["slot_min"] < h * 60 + 60]
            if not hr:
                continue
            pl = [r["per_lane"] for r in hr if r["per_lane"] is not None]
            cells_h.append({
                "h": h,
                "people": round(sum(r["median"] for r in hr) / len(hr)),
                "per_lane": round(sum(pl) / len(pl), 1) if len(pl) == len(hr) else None,
                "public_lanes": min((r["public_lanes"] for r in hr
                                     if r["public_lanes"] is not None), default=None),
                "classes": max(r["classes"] for r in hr),
                "past": i == 0 and (h + 1) * 60 <= now_min,
            })
        week.append({**meta, "label": "Today" if i == 0 else _DOW[d.weekday()],
                     "day": d.day, "hours": cells_h})

    # Trends: weekly means of the daily rollup
    trend_rows = await pool.fetch(
        """SELECT date_trunc('week', day)::date AS wk, avg(mean_open) AS mean, avg(peak) AS peak,
                  count(*) AS n
           FROM occupancy_daily
           WHERE location = $1 AND day >= $2 AND day < $3
             AND slots_with_data >= 0.5 * open_slots AND mean_open >= 15
           GROUP BY 1 ORDER BY 1""", location, today - timedelta(weeks=40), today)
    trends = [{"week": r["wk"].isoformat(), "mean": _r(r["mean"]), "peak": _r(r["peak"]),
               "days": r["n"]} for r in trend_rows]

    return {
        "location": location, "label": _LOCATIONS[location],
        "now": now_block,
        "focus": {**focus_meta, "slots": focus_rows, "windows": windows,
                  "now_slot": now_min - now_min % 15 if focus_meta["label"] == "Today" else None},
        "week": week, "trends": trends,
        "model": {"club_per_unit": round(club_rate, 1), "class_stay_min": 45},
    }


def _r(v, nd: int = 0):
    if v is None:
        return None
    return round(float(v), nd) if nd else round(float(v))


def _median(vals: list) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    mid = len(s) // 2
    return float(s[mid]) if len(s) % 2 else (s[mid - 1] + s[mid]) / 2
