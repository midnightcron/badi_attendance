"""Groups in the pool: school classes from the counter, club swimmers from the lane plans.

School classes arrive together: the counter jumps by 20 or so within seconds, while
free swimmers trickle in one every few minutes. A rise of CLASS_MIN_RISE people within
60 s, outside the opening rush, is a class arrival. Checked against the lane plans
(Aug to Dec 2026): 94 % (City) and 82 % (Oerlikon) of such jumps on school days fall
on a school booking, and on school holidays they almost vanish, although the plans
still list the school slots. Leaving is spread out (showers), so a class is assumed
to stay CLASS_STAY_MIN minutes, one lesson.

Club swimmers do not arrive in a burst. Their number per booked lane is calibrated on
the evenings when clubs hold the whole Oerlikon pool (Mon, Tue, Thu 21:00-21:45).

detect_classes() is a SQL function so the API detects today's classes live with the
same rule the nightly job uses for history.
"""

from datetime import date

CLASS_MIN_RISE = 12
CLASS_STAY_MIN = 45

SCHEMA = f"""
CREATE OR REPLACE FUNCTION detect_classes(loc TEXT, t0 TIMESTAMPTZ, t1 TIMESTAMPTZ)
RETURNS TABLE (ts TIMESTAMPTZ, size INT) LANGUAGE sql STABLE AS $$
    WITH s AS (
        SELECT o.ts, CASE loc WHEN 'oerlikon' THEN o.occupancy_oerlikon
                              ELSE o.occupancy_city END AS v
        FROM occupancy o WHERE o.ts >= t0 - interval '1 minute' AND o.ts < t1
    ), rise AS (
        SELECT s.ts, s.v - min(s.v) OVER (ORDER BY s.ts RANGE BETWEEN interval '60 seconds'
                                          PRECEDING AND CURRENT ROW) AS r
        FROM s WHERE s.v IS NOT NULL
    ), hit AS (
        SELECT rise.ts, rise.r, lag(rise.ts) OVER (ORDER BY rise.ts) AS prev
        FROM rise WHERE rise.r >= {CLASS_MIN_RISE} AND rise.ts >= t0
    ), grp AS (
        SELECT hit.*, sum(CASE WHEN prev IS NULL OR hit.ts - prev > interval '3 minutes'
                               THEN 1 ELSE 0 END) OVER (ORDER BY hit.ts) AS g
        FROM hit
    ), ev AS (
        SELECT min(grp.ts) AS ts, max(grp.r)::int AS size FROM grp GROUP BY g
    )
    SELECT ev.ts, ev.size FROM ev
    JOIN opening_hours h
      ON h.location = loc AND h.dow = EXTRACT(ISODOW FROM ev.ts AT TIME ZONE 'Europe/Zurich') - 1
    LEFT JOIN special_hours sh
      ON sh.location = loc AND sh.day = (ev.ts AT TIME ZONE 'Europe/Zurich')::date
    WHERE (ev.ts AT TIME ZONE 'Europe/Zurich')::time
              >= make_time(coalesce(sh.open_h, h.open_h), 10, 0)     -- skip the opening queue
      AND (ev.ts AT TIME ZONE 'Europe/Zurich')::time
              < make_time(coalesce(sh.close_h, h.close_h), 0, 0)
$$;

CREATE TABLE IF NOT EXISTS class_events (
    location TEXT        NOT NULL,
    ts       TIMESTAMPTZ NOT NULL,      -- first reading of the jump
    size     SMALLINT    NOT NULL,      -- people within 60 s
    PRIMARY KEY (location, ts)
);

CREATE TABLE IF NOT EXISTS estimate_params (
    key         TEXT PRIMARY KEY,
    value       REAL NOT NULL,
    note        TEXT,
    computed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

CLUB_CALIBRATION = """
WITH club_evenings AS (
    SELECT q.avg_oerlikon AS v
    FROM occupancy_15min q
    JOIN calendar_days c ON c.day = (q.bucket AT TIME ZONE 'Europe/Zurich')::date
    WHERE q.bucket > $1::date - 90
      AND c.school_holiday IS NULL AND c.public_holiday IS NULL
      AND EXTRACT(ISODOW FROM q.bucket AT TIME ZONE 'Europe/Zurich') IN (1, 2, 4)
      AND (q.bucket AT TIME ZONE 'Europe/Zurich')::time BETWEEN '21:00' AND '21:45'
)
SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY v), count(*) FROM club_evenings
"""
CLUB_UNITS = 12     # Oerlikon at 21:00: 8 lanes plus 2 halves each of the two small basins


async def ensure_schema(conn) -> None:
    await conn.execute(SCHEMA)


async def refresh_classes(conn, first: date, last: date) -> int:
    """Re-detect class arrivals for local days first..last inclusive. Returns events."""
    from rollups import utc_bounds
    start, end = utc_bounds(first, last)
    n = 0
    async with conn.transaction():
        await conn.execute("DELETE FROM class_events WHERE ts >= $1 AND ts < $2", start, end)
        for loc in ("oerlikon", "city"):
            status = await conn.execute(
                "INSERT INTO class_events SELECT $1, ts, size FROM detect_classes($1, $2, $3)",
                loc, start, end)
            n += int(status.split()[-1])
    return n


async def refresh_club_rate(conn, today: date) -> float | None:
    """Club swimmers per booked lane or basin half, from the last 90 days."""
    median, n = await conn.fetchrow(CLUB_CALIBRATION, today)
    if not median or n < 20:
        return None
    rate = round(median / CLUB_UNITS, 2)
    await conn.execute(
        "INSERT INTO estimate_params (key, value, note, computed_at) VALUES ($1, $2, $3, now()) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, note = EXCLUDED.note, "
        "computed_at = EXCLUDED.computed_at",
        "club_per_unit", rate,
        f"median {median:.0f} people on {CLUB_UNITS} booked units, {n} slots, Oerlikon "
        "Mon/Tue/Thu 21:00-21:45 school days, last 90 days")
    return rate


__all__ = ["ensure_schema", "refresh_classes", "refresh_club_rate", "CLASS_STAY_MIN"]
