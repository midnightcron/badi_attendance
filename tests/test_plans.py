"""Lane plan parser, checked against the saved Sportamt PDFs (needs pdfplumber)."""

import sys
from datetime import date
from pathlib import Path

import pytest

pytest.importorskip("pdfplumber")
sys.path.insert(0, str(Path(__file__).parent.parent / "src" / "exporter"))
import plans  # noqa: E402

REF = Path(__file__).parent.parent / "docs" / "reference" / "belegungsplaene" / "2026-12-18"


def test_oerlikon_swimmer_pool_cells():
    [p] = plans.parse(str(REF / "oerlikon-schwimmerbecken.pdf"))
    assert (p.basin, p.kind, p.valid_from, p.lanes_per_day) == \
        ("Schwimmerbecken", "regular", date(2026, 10, 9), 8)
    assert [p.cells.get((0, 360, ln)) for ln in range(8)] == [3, 3, 1, 1, 1, 1, 1, 1]
    assert p.public_lanes(0, 360) == 6 and p.public_lanes(0, 1200) == 0
    assert p.public_lanes(5, 1290) == 8 and p.legend[1] == "Öffentlichkeit"


def test_two_basins_on_one_page():
    nichtschwimmer = REF / "oerlikon-nichtschwimmer-sprungbecken.pdf"
    basins = {p.basin: p for p in plans.parse(str(nichtschwimmer))}
    assert set(basins) == {"Nichtschwimmer", "Sprungbecken"}
    assert [basins["Nichtschwimmer"].cells.get((0, 480, ln)) for ln in range(2)] == [2, 1]
    assert [basins["Sprungbecken"].cells.get((0, 600, ln)) for ln in range(2)] == [20, 2]


def test_holiday_plan_is_temporary():
    [p] = plans.parse(str(REF / "oelikon-schwimmbecken-28.12.-3.1.pdf"),
                      "oelikon-schwimmbecken-28.12.-3.1.pdf")
    assert p.kind == "temporary" and p.valid_to == date(2027, 1, 3)


def test_city_six_lanes():
    [p] = plans.parse(str(REF / "city-schwimmerbecken.pdf"))
    assert p.lanes_per_day == 6 and p.public_lanes(0, 360) == 6


def test_temporary_range_crosses_new_year():
    assert plans.temporary_range("x-28.12.-3.1.pdf", date(2026, 12, 28))[1] == date(2027, 1, 3)
    assert plans.temporary_range("x-21.-27.12.pdf", date(2026, 12, 21))[1] == date(2026, 12, 27)
    assert plans.temporary_range("oerlikon-schwimmerbecken.pdf", date(2026, 10, 9)) is None


def test_plan_for_prefers_holiday_plan():
    regular = plans.Plan("Schwimmerbecken", date(2026, 10, 9), None, "regular", 8)
    holiday = plans.Plan("Schwimmerbecken", date(2026, 12, 21), date(2026, 12, 27), "temporary", 8)
    pl = [("a", regular), ("b", holiday)]
    assert plans.plan_for(pl, date(2026, 12, 23)) is holiday
    assert plans.plan_for(pl, date(2026, 12, 29)) is regular
    assert plans.plan_for(pl, date(2026, 1, 1)) is None
