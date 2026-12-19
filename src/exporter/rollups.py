"""Daily rollup of pool occupancy, per Zurich calendar day and opening hours.

occupancy_daily has one row per (day, location): mean, peak and p90 while open, when
the peak happened, and how complete the data was. It is the base for trends and
seasonality, so pages never rescan raw readings. Built from the 15-minute continuous
aggregate. Idempotent: refreshing a day overwrites it.

Opening hours live in opening_hours (one row per location and weekday, dow 0 = Monday),
the single source for the rollup and the pages.
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from groups import CLASS_STAY_MIN

_TZ = ZoneInfo("Europe/Zurich")

SCHEMA = """
CREATE TABLE IF NOT EXISTS opening_hours (
    location  TEXT     NOT NULL,
    dow       SMALLINT NOT NULL CHECK (dow BETWEEN 0 AND 6),   -- 0 = Monday
    open_h    SMALLINT NOT NULL,
    close_h   SMALLINT NOT NULL,
    PRIMARY KEY (location, dow)
);

CREATE TABLE IF NOT EXISTS occupancy_daily (
    day             DATE     NOT NULL,     -- Zurich calendar day
    location        TEXT     NOT NULL,
    dow             SMALLINT NOT NULL,     -- 0 = Monday
    open_slots      SMALLINT NOT NULL,     -- 15-min slots in regular opening hours
    slots_with_data SMALLINT NOT NULL,
    mean_open       REAL,                  -- people, averaged over open slots
    p90_open        REAL,
    peak            REAL,
    peak_at         TIME,                  -- local time of the busiest 15-min slot
    computed_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (day, location)
);
"""

# Regular hours as of Dec 2026. Holiday hours are not modelled here yet.
SEED_HOURS = (
    [("oerlikon", d, 6, 20) for d in (0, 1, 3)]
    + [("oerlikon", d, 6, 22) for d in (2, 4, 5, 6)]
    + [("city", d, 6, 22) for d in range(7)]
)

REFRESH = """
WITH slots AS (
    SELECT bucket AT TIME ZONE 'Europe/Zurich' AS local_ts, 'oerlikon' AS location,
           avg_oerlikon AS v
    FROM occupancy_15min WHERE bucket >= $1 AND bucket < $2
    UNION ALL
    SELECT bucket AT TIME ZONE 'Europe/Zurich', 'city', avg_city
    FROM occupancy_15min WHERE bucket >= $1 AND bucket < $2
),
open_slots AS (
    SELECT s.local_ts::date AS day, s.location, (EXTRACT(ISODOW FROM s.local_ts) - 1)::int AS dow,
           s.local_ts::time AS t, s.v, (h.close_h - h.open_h) * 4 AS open_slots
    FROM slots s
    JOIN opening_hours h
      ON h.location = s.location AND h.dow = EXTRACT(ISODOW FROM s.local_ts) - 1
    WHERE EXTRACT(HOUR FROM s.local_ts) >= h.open_h
      AND EXTRACT(HOUR FROM s.local_ts) < h.close_h
)
INSERT INTO occupancy_daily (day, location, dow, open_slots, slots_with_data, mean_open,
                             p90_open, peak, peak_at, computed_at)
SELECT day, location, min(dow), min(open_slots), count(v),
       avg(v), percentile_cont(0.9) WITHIN GROUP (ORDER BY v), max(v),
       (array_agg(t ORDER BY v DESC NULLS LAST))[1], now()
FROM open_slots
WHERE day >= $3 AND day < $4
GROUP BY day, location
ON CONFLICT (day, location) DO UPDATE SET
    dow = EXCLUDED.dow, open_slots = EXCLUDED.open_slots,
    slots_with_data = EXCLUDED.slots_with_data, mean_open = EXCLUDED.mean_open,
    p90_open = EXCLUDED.p90_open, peak = EXCLUDED.peak, peak_at = EXCLUDED.peak_at,
    computed_at = EXCLUDED.computed_at
"""


def utc_bounds(first: date, last: date) -> tuple[datetime, datetime]:
    """UTC instants covering local days first..last inclusive (DST-safe)."""
    start = datetime.combine(first, time.min, _TZ)
    end = datetime.combine(last + timedelta(days=1), time.min, _TZ)
    return start, end


async def ensure_schema(conn) -> None:
    await conn.execute(SCHEMA)
    await conn.executemany(
        "INSERT INTO opening_hours (location, dow, open_h, close_h) VALUES ($1, $2, $3, $4) "
        "ON CONFLICT (location, dow) DO NOTHING", SEED_HOURS)


async def refresh_daily(conn, first: date, last: date) -> int:
    """Recompute occupancy_daily for local days first..last inclusive. Returns rows."""
    start, end = utc_bounds(first, last)
    status = await conn.execute(REFRESH, start, end, first, last + timedelta(days=1))
    return int(status.split()[-1])


# ── Calendar: school and public holidays (Stadt Zürich) ──────────────────────────
# Official dates from stadt-zuerich.ch/schulferien (PDFs in docs/reference/calendar).
# Spring 2026 predates the published tables: city rule (Sport weeks 7-8, Spring 17-18,
# Summer 29-33, Autumn 41-42; Christmas set by the canton).

SCHOOL_HOLIDAYS = [
    ("Sportferien", date(2026, 2, 9), date(2026, 2, 20)),
    ("Frühlingsferien", date(2026, 4, 20), date(2026, 5, 1)),
    ("Sommerferien", date(2026, 7, 13), date(2026, 8, 14)),
    ("Herbstferien", date(2026, 10, 5), date(2026, 10, 16)),
    ("Weihnachtsferien", date(2026, 12, 21), date(2027, 1, 1)),
    ("Sportferien", date(2027, 2, 15), date(2027, 2, 26)),
    ("Frühlingsferien", date(2027, 4, 26), date(2027, 5, 7)),
    ("Sommerferien", date(2027, 7, 19), date(2027, 8, 20)),
    ("Herbstferien", date(2027, 10, 11), date(2027, 10, 22)),
    ("Weihnachtsferien", date(2027, 12, 20), date(2027, 12, 31)),
    ("Sportferien", date(2028, 2, 14), date(2028, 2, 25)),
    ("Frühlingsferien", date(2028, 4, 17), date(2028, 4, 28)),
    ("Sommerferien", date(2028, 7, 17), date(2028, 8, 18)),
]


def easter(year: int) -> date:
    """Gregorian Easter Sunday (anonymous algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month, day = divmod(h + l_ - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _nth_monday(year: int, month: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(7 - first.weekday()) % 7 + 7 * (n - 1))


def public_holidays(year: int) -> dict[date, str]:
    """Zurich city holidays and half-days that change pool traffic."""
    e = easter(year)
    sechselaeuten = _nth_monday(year, 4, 3)
    if sechselaeuten == e + timedelta(days=1):       # never on Easter Monday
        sechselaeuten += timedelta(days=7)
    return {
        date(year, 1, 1): "Neujahr", date(year, 1, 2): "Berchtoldstag",
        e - timedelta(days=2): "Karfreitag", e + timedelta(days=1): "Ostermontag",
        sechselaeuten: "Sechseläuten", date(year, 5, 1): "Tag der Arbeit",
        e + timedelta(days=39): "Auffahrt", e + timedelta(days=50): "Pfingstmontag",
        _nth_monday(year, 9, 2): "Knabenschiessen", date(year, 8, 1): "Bundesfeier",
        date(year, 12, 25): "Weihnachten", date(year, 12, 26): "Stephanstag",
    }


def calendar_rows(first: date, last: date) -> list[tuple]:
    rows, d = [], first
    while d <= last:
        school = next((n for n, a, b in SCHOOL_HOLIDAYS if a <= d <= b), None)
        rows.append((d, school, public_holidays(d.year).get(d)))
        d += timedelta(days=1)
    return rows


def day_kind(school: str | None, public: str | None) -> str:
    """Which forecast profile a day uses. Public holidays use the Sunday profile.

    Summer holidays are their own season (outdoor pools open, indoor pools nearly
    empty), so the other holidays are not forecast from summer weeks."""
    if public:
        return "public_holiday"
    if school == "Sommerferien":
        return "summer_holiday"
    return "school_holiday" if school else "school_day"


# ── Forecast per 15-min slot from the last 8 matching days ─────────────────────────

FORECAST_SCHEMA = """
CREATE TABLE IF NOT EXISTS calendar_days (
    day            DATE PRIMARY KEY,
    school_holiday TEXT,
    public_holiday TEXT
);

CREATE TABLE IF NOT EXISTS forecast_slots (
    location    TEXT     NOT NULL,
    kind        TEXT     NOT NULL,      -- school_day | school_holiday | summer_holiday
    dow         SMALLINT NOT NULL,      -- 0 = Monday
    slot_min    SMALLINT NOT NULL,      -- minutes after local midnight, 15-min steps
    p25         REAL, median REAL, p75 REAL,
    n_days      SMALLINT NOT NULL,      -- matching days the values come from
    computed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (location, kind, dow, slot_min)
);
-- median people in detected school classes during the slot (groups.py)
ALTER TABLE forecast_slots ADD COLUMN IF NOT EXISTS classes REAL;
"""

FORECAST_REFRESH = """
WITH days AS (                      -- complete, non-holiday days of each kind
    SELECT d.day, d.location, d.dow,
           CASE WHEN c.school_holiday = 'Sommerferien' THEN 'summer_holiday'
                WHEN c.school_holiday IS NOT NULL THEN 'school_holiday'
                ELSE 'school_day' END AS kind                  -- same rule as day_kind()
    FROM occupancy_daily d JOIN calendar_days c USING (day)
    WHERE c.public_holiday IS NULL AND d.slots_with_data >= 0.9 * d.open_slots
      AND d.mean_open >= 15                                   -- skip closures (maintenance)
      AND d.day >= $1::date - 400
), recent AS (                      -- the last 8 per location, kind and weekday
    SELECT * FROM (
        SELECT days.*, row_number() OVER (PARTITION BY location, kind, dow ORDER BY day DESC) AS rn
        FROM days) x
    WHERE rn <= 8
), values AS (
    SELECT r.location, r.kind, r.dow,
           (EXTRACT(HOUR FROM q.bucket AT TIME ZONE 'Europe/Zurich') * 60
            + EXTRACT(MINUTE FROM q.bucket AT TIME ZONE 'Europe/Zurich'))::int AS slot_min,
           r.day,
           CASE r.location WHEN 'oerlikon' THEN q.avg_oerlikon ELSE q.avg_city END AS v,
           (SELECT coalesce(sum(e.size), 0) FROM class_events e       -- present at mid-slot
            WHERE e.location = r.location
              AND e.ts <= q.bucket + interval '450 seconds'
              AND e.ts > q.bucket + interval '450 seconds' - $2::int * interval '1 minute'
           ) AS classes
    FROM recent r
    JOIN occupancy_15min q
      ON q.bucket >= (r.day::timestamp AT TIME ZONE 'Europe/Zurich')
     AND q.bucket < ((r.day + 1)::timestamp AT TIME ZONE 'Europe/Zurich')
)
INSERT INTO forecast_slots (location, kind, dow, slot_min, p25, median, p75, classes, n_days,
                            computed_at)
SELECT location, kind, dow, slot_min,
       percentile_cont(0.25) WITHIN GROUP (ORDER BY v),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY v),
       percentile_cont(0.75) WITHIN GROUP (ORDER BY v),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY classes),
       count(DISTINCT day), now()
FROM values WHERE v IS NOT NULL
GROUP BY location, kind, dow, slot_min
ON CONFLICT (location, kind, dow, slot_min) DO UPDATE SET
    p25 = EXCLUDED.p25, median = EXCLUDED.median, p75 = EXCLUDED.p75,
    classes = EXCLUDED.classes, n_days = EXCLUDED.n_days, computed_at = EXCLUDED.computed_at
"""


async def refresh_forecast(conn, today: date) -> int:
    """Refill calendar_days (this year to 2 years ahead) and recompute forecast_slots."""
    await conn.execute(FORECAST_SCHEMA)
    await conn.executemany(
        "INSERT INTO calendar_days (day, school_holiday, public_holiday) VALUES ($1, $2, $3) "
        "ON CONFLICT (day) DO UPDATE SET school_holiday = EXCLUDED.school_holiday, "
        "public_holiday = EXCLUDED.public_holiday",
        calendar_rows(date(2026, 1, 1), date(today.year + 2, 12, 31)))
    async with conn.transaction():                      # kinds or slots may vanish
        await conn.execute("DELETE FROM forecast_slots")
        status = await conn.execute(FORECAST_REFRESH, today, CLASS_STAY_MIN)
    return int(status.split()[-1])
