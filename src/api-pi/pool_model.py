"""Free-swimmer model for the pool page: pure functions over rows the route loads.

free swimmers = count - people in detected school classes - club swimmers on booked lanes
per lane      = free swimmers / public lanes in the main basin

- Classes: detected from the counter (groups.py in the exporter): live for today,
  the forecast's typical class people for other days.
- Clubs: people per booked lane or basin half from club_sizes where known (ASVZ from its
  booking API, swim courses 8 + instructor), else the calibrated default.
- Lane plans: on school holidays the school slots are treated as public (classes
  stop coming; the plans keep listing them).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

MAIN_BASIN = "Schwimmerbecken"
SLOT = 15
WINDOW_MIN = 60          # best windows are at least this long
CLOSE_BUFFER = 15        # and end this long before closing


def is_school(label: str | None) -> bool:
    if not label:
        return False
    low = label.lower()
    return "schul" in low and "schwimmschule" not in low


def day_kind(school: str | None, public: str | None) -> tuple[str, bool]:
    """(forecast kind, use the Sunday profile). Mirrors rollups.day_kind in the exporter."""
    if school == "Sommerferien":
        kind = "summer_holiday"
    else:
        kind = "school_holiday" if school else "school_day"
    return kind, bool(public)


@dataclass
class PlanRef:
    id: int
    basin: str
    kind: str
    valid_from: date | None
    valid_to: date | None
    lanes: int


def plans_on(plans: list[PlanRef], day: date) -> dict[str, PlanRef]:
    """Per basin: a temporary (holiday) plan covering the day, else the latest regular one."""
    out: dict[str, PlanRef] = {}
    for basin in {p.basin for p in plans}:
        mine = [p for p in plans if p.basin == basin and p.valid_from]
        temp = [p for p in mine if p.kind == "temporary" and p.valid_from <= day <= p.valid_to]
        regular = sorted((p for p in mine if p.kind == "regular" and p.valid_from <= day),
                         key=lambda p: p.valid_from)
        if temp:
            out[basin] = temp[-1]
        elif regular:
            out[basin] = regular[-1]
    return out


@dataclass
class Lanes:
    public: int          # public lanes in the main basin
    total: int           # lanes in the main basin
    club_units: int      # lanes or basin halves booked by clubs, all basins (for the model)
    school_units: int    # booked by schools (0 on school holidays: treated as public)
    club_lanes: int = 0  # main basin only (for display)
    school_lanes: int = 0
    club_people: float = 0.0   # estimated people on all club bookings


def lanes_at(day_plans: dict[str, PlanRef], cells: dict, dow: int, slot_min: int,
             school_holiday: bool, size_of=None) -> Lanes | None:
    """Lane use in the plan row holding slot_min. cells: (plan_id, dow, row, lane) ->
    'public' | 'school' | 'club:<label>'. size_of(basin, label) -> people per unit."""
    main = day_plans.get(MAIN_BASIN)
    if not main:
        return None
    row = slot_min - slot_min % 30
    public = club = school = club_lanes = school_lanes = 0
    people = 0.0
    seen = False
    for basin, plan in day_plans.items():
        for lane in range(plan.lanes):
            cat = cells.get((plan.id, dow, row, lane))
            if cat is None:
                continue
            seen = True
            if cat == "school" and school_holiday:
                cat = "public"
            in_main = basin == MAIN_BASIN
            if cat == "public":
                public += in_main
            elif cat == "school":
                school += 1
                school_lanes += in_main
            else:
                club += 1
                club_lanes += in_main
                if size_of:
                    people += size_of(basin, cat.partition(":")[2])
    if not seen:
        return None
    return Lanes(public=public, total=main.lanes, club_units=club, school_units=school,
                 club_lanes=club_lanes, school_lanes=school_lanes, club_people=people)


def free_swimmers(count: float | None, classes: float,
                  lanes: Lanes | None) -> tuple[float | None, float | None]:
    """(people not in classes or clubs, per public lane). Per lane is None without a plan
    or public lanes."""
    if count is None:
        return None, None
    clubs = lanes.club_people if lanes else 0.0
    free = max(count - classes - clubs, 0.0)
    if not lanes or lanes.public == 0:
        return free, None
    return free, free / lanes.public


def best_windows(slots: list[dict], start_min: int, close_min: int, n: int = 3) -> list[dict]:
    """Quietest non-overlapping windows of WINDOW_MIN minutes, starting at or after
    start_min and ending CLOSE_BUFFER before close. Ranked by free swimmers per lane,
    or by people where no lane plan exists."""
    by_min = {s["slot_min"]: s for s in slots}
    steps = WINDOW_MIN // SLOT
    cands = []
    for sm in sorted(by_min):
        if sm < start_min or sm + WINDOW_MIN > close_min - CLOSE_BUFFER:
            continue
        win = [by_min.get(sm + i * SLOT) for i in range(steps)]
        if any(w is None or w.get("median") is None for w in win):
            continue
        per_lane = [w.get("per_lane") for w in win]
        has_lanes = all(p is not None for p in per_lane)
        if any(w.get("public_lanes") == 0 for w in win):
            continue
        people = sum(w["median"] for w in win) / steps
        score = sum(per_lane) / steps if has_lanes else people
        cands.append({
            "slot_min": sm, "end_min": sm + WINDOW_MIN, "people": round(people),
            "per_lane": round(sum(per_lane) / steps, 1) if has_lanes else None,
            "public_lanes": min(w["public_lanes"] for w in win) if has_lanes else None,
            "lanes_total": win[0].get("lanes_total"), "score": score,
        })
    cands.sort(key=lambda c: (c["score"], c["slot_min"]))
    picks: list[dict] = []
    for c in cands:
        if all(c["end_min"] <= p["slot_min"] or c["slot_min"] >= p["end_min"] for p in picks):
            picks.append(c)
        if len(picks) == n:
            break
    for p in picks:
        del p["score"]
    return sorted(picks, key=lambda p: p["slot_min"])


def verdict(count: float | None, p25: float | None, p75: float | None) -> str | None:
    if count is None or p25 is None or p75 is None:
        return None
    if count < p25:
        return "quieter"
    if count > p75:
        return "busier"
    return "usual"
