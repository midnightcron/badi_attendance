"""Free-swimmer model behind the pool page (src/api-pi/pool_model.py)."""

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "api-pi"))

import pool_model as pm  # noqa: E402


def test_school_labels():
    assert pm.is_school("Schulen")
    assert pm.is_school("Kantonsschule Zürich Nord")
    assert not pm.is_school("Schwimmschule Limmatsharks")
    assert not pm.is_school("Limmat-Sharks")


def test_day_kind_summer_and_public_holiday():
    assert pm.day_kind(None, None) == ("school_day", False)
    assert pm.day_kind("Sommerferien", None) == ("summer_holiday", False)
    assert pm.day_kind("Weihnachtsferien", "Weihnachten") == ("school_holiday", True)


def test_temporary_plan_overrides_regular():
    reg = pm.PlanRef(1, "Schwimmerbecken", "regular", date(2026, 10, 9), None, 8)
    old = pm.PlanRef(2, "Schwimmerbecken", "regular", date(2026, 1, 1), None, 8)
    xmas = pm.PlanRef(3, "Schwimmerbecken", "temporary", date(2026, 12, 21), date(2026, 12, 27), 8)
    assert pm.plans_on([reg, old, xmas], date(2026, 12, 19))["Schwimmerbecken"].id == 1
    assert pm.plans_on([reg, old, xmas], date(2026, 12, 23))["Schwimmerbecken"].id == 3
    assert pm.plans_on([reg, old, xmas], date(2026, 6, 1))["Schwimmerbecken"].id == 2


def _example_plan():
    """8 lanes: 4 public, 2 school, 2 club (a squad and a course); kids pool half club."""
    main = pm.PlanRef(1, "Schwimmerbecken", "regular", date(2026, 1, 1), None, 8)
    kids = pm.PlanRef(2, "Nichtschwimmer", "regular", date(2026, 1, 1), None, 2)
    cats = ["public"] * 4 + ["school"] * 2 + ["club:Limmat-Sharks", "club:Swimatic"]
    cells = {(1, 0, 600, i): c for i, c in enumerate(cats)}
    cells.update({(2, 0, 600, 0): "club:ASVZ", (2, 0, 600, 1): "public"})
    return {"Schwimmerbecken": main, "Nichtschwimmer": kids}, cells


def _size_of(basin, label):
    return {"Swimatic": 9.0, "ASVZ": 6.5}.get(label, 4.0)


def test_lanes_school_day_vs_holiday():
    plans, cells = _example_plan()
    term = pm.lanes_at(plans, cells, 0, 615, school_holiday=False, size_of=_size_of)
    assert (term.public, term.total, term.club_units, term.school_units) == (4, 8, 3, 2)
    assert (term.club_lanes, term.school_lanes) == (2, 2)
    assert term.club_people == 4.0 + 9.0 + 6.5
    hol = pm.lanes_at(plans, cells, 0, 615, school_holiday=True)
    assert (hol.public, hol.school_units) == (6, 0)
    assert pm.lanes_at(plans, cells, 0, 700, school_holiday=False) is None


def test_free_swimmers_robins_example():
    """100 people: a class of 20 and two club lanes of 4 leave far fewer per public lane
    than the raw count suggests."""
    lanes = pm.Lanes(public=6, total=8, club_units=2, school_units=0, club_people=8.0)
    free, per_lane = pm.free_swimmers(100, 20, lanes)
    assert free == 72 and per_lane == 12
    free, per_lane = pm.free_swimmers(100, 0, None)
    assert free == 100 and per_lane is None


def test_best_windows_rank_by_per_lane_and_respect_closing():
    slots = [{"slot_min": m, "median": 50, "per_lane": 10.0, "public_lanes": 5, "lanes_total": 8}
             for m in range(360, 1320, 15)]
    for s in slots:
        if 600 <= s["slot_min"] < 660:
            s["per_lane"] = 2.0              # quiet hour 10:00-11:00
        if s["slot_min"] >= 1260:
            s["per_lane"] = 0.5              # quietest, but too close to closing (22:00)
    wins = pm.best_windows(slots, 360, 1320, n=1)
    assert wins[0]["slot_min"] == 600 and wins[0]["per_lane"] == 2.0
    wins = pm.best_windows(slots, 360, 1320, n=3)
    assert all(w["end_min"] <= 1320 - pm.CLOSE_BUFFER for w in wins)
    assert all(a["end_min"] <= b["slot_min"] for a, b in zip(wins, wins[1:]))


def test_verdict():
    assert pm.verdict(40, 50, 70) == "quieter"
    assert pm.verdict(60, 50, 70) == "usual"
    assert pm.verdict(90, 50, 70) == "busier"
    assert pm.verdict(None, 50, 70) is None
