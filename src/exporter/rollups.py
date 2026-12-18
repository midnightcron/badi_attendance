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
