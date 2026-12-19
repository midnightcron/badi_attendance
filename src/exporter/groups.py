"""Groups in the pool: school classes from the counter, club swimmers from the lane plans.

School classes arrive together: the counter jumps by 20 or so within seconds, while
free swimmers trickle in one every few minutes. A rise of CLASS_MIN_RISE people within
60 s, outside the opening rush, is a class arrival. Checked against the lane plans
(Aug to Dec 2026): 94 % (City) and 82 % (Oerlikon) of such jumps on school days fall
on a school booking, and on school holidays they almost vanish, although the plans
still list the school slots. Leaving is spread out (showers), so a class is assumed
to stay CLASS_STAY_MIN minutes, one lesson.

Club swimmers do not arrive in a burst. The default per booked lane or basin half is
calibrated on the evenings when clubs hold the whole Oerlikon pool (Mon, Tue, Thu
21:00-21:45). Where better numbers exist, club_sizes overrides it per club: ASVZ from its
public booking API (lesson capacity plus a coach), swim courses from the swimsports.ch
guidance of at most 8 children per instructor. The regression in scripts/estimate_groups.py
could not separate clubs (bookings repeat weekly), so these come from published sources.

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

CREATE TABLE IF NOT EXISTS club_sizes (       -- people per booked lane or basin half
    pool       TEXT NOT NULL,                  -- oerlikon | city | *
    basin      TEXT NOT NULL,                  -- Schwimmerbecken, ... | *
    label      TEXT NOT NULL,                  -- legend label in the lane plan
    per_unit   REAL NOT NULL,
    kind       TEXT NOT NULL,                  -- course | kids_club | api
    source     TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (pool, basin, label)
);

CREATE TABLE IF NOT EXISTS asvz_lessons (
    pool        TEXT        NOT NULL,
    starts      TIMESTAMPTZ NOT NULL,
    ends        TIMESTAMPTZ NOT NULL,
    title       TEXT        NOT NULL,
    places_max  SMALLINT,
    places_free SMALLINT,                      -- as of fetched_at
    fetched_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (pool, starts, title)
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


# Group lessons: up to 8 per instructor (swimsports.ch; Schildkrötli Swimmers FAQ), one
# group per booked unit, plus the instructor.
COURSE = 9.0
_COURSE_SRC = "swim course: max 8 per instructor (swimsports.ch, schildkroetli-swimmers.ch/faq)"
_KIDS_SRC = "kids club, assumed one course-sized group per booked unit (no published size)"
STATIC_SIZES = (
    [("*", "*", lbl, COURSE, "course", _COURSE_SRC) for lbl in (
        "Schwimmschule Limmatsharks", "Swimatic", "Schildkrötli Swimmers", "My Sport",
        "Sportaktiv", "Rheumaliga")]
    + [("*", "*", lbl, COURSE, "kids_club", _KIDS_SRC) for lbl in (
        "Schwimmverein Zürileu", "SV Zürileu", "Limmat-Nixen", "Limmat-Nixen Zürich")]
)

ASVZ_API = "https://asvz.ch/asvz_api/event_search?_format=json&limit=300&f%5B0%5D=facility:{}"
ASVZ_FACILITIES = {"oerlikon": 45590, "city": 45604}


async def ensure_schema(conn) -> None:
    await conn.execute(SCHEMA)
    await conn.executemany(
        "INSERT INTO club_sizes (pool, basin, label, per_unit, kind, source) "
        "VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT (pool, basin, label) DO UPDATE SET "
        "per_unit = EXCLUDED.per_unit, kind = EXCLUDED.kind, source = EXCLUDED.source, "
        "updated_at = now()", STATIC_SIZES)


def fetch_asvz(pool: str) -> list[dict]:
    import json
    import urllib.request
    req = urllib.request.Request(ASVZ_API.format(ASVZ_FACILITIES[pool]),
                                 headers={"User-Agent": "badi-attendance (personal)"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r).get("results", [])


async def refresh_asvz(conn) -> int:
    """Store upcoming ASVZ lessons and derive ASVZ people per booked unit per basin.

    A lesson is matched to the plan rows where ASVZ holds lanes at that weekday and time;
    people per unit = (capacity + 1 coach) / ASVZ units booked then. Median per basin."""
    from datetime import datetime
    from statistics import median
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Zurich")
    n = 0
    for pool in ASVZ_FACILITIES:
        lessons = fetch_asvz(pool)
        rows = []
        for e in lessons:
            if not e.get("from_date") or e.get("places_max") is None:
                continue
            a = datetime.fromisoformat(e["from_date"].replace("Z", "+00:00"))
            b = datetime.fromisoformat(e["to_date"].replace("Z", "+00:00"))
            if (b - a).days >= 1:               # multi-week course entries
                continue
            rows.append((pool, a, b, (e.get("title") or "").strip(), e["places_max"],
                         e.get("places_free")))
        await conn.executemany(
            "INSERT INTO asvz_lessons (pool, starts, ends, title, places_max, places_free, "
            "fetched_at) VALUES ($1, $2, $3, $4, $5, $6, now()) ON CONFLICT (pool, starts, title) "
            "DO UPDATE SET ends = EXCLUDED.ends, places_max = EXCLUDED.places_max, "
            "places_free = EXCLUDED.places_free, fetched_at = now()", rows)
        n += len(rows)
        units = await conn.fetch("""
            WITH cur AS (SELECT DISTINCT ON (basin) * FROM lane_plans
                         WHERE pool = $1 AND kind = 'regular' AND valid_from <= current_date
                         ORDER BY basin, valid_from DESC)
            SELECT cur.basin, c.dow, c.slot_min, count(*) AS units
            FROM cur JOIN lane_plan_cells c ON c.plan_id = cur.id
            JOIN lane_plan_legend l ON l.plan_id = cur.id AND l.code = c.code
            WHERE l.label = 'ASVZ' GROUP BY 1, 2, 3""", pool)
        per_basin: dict[str, list[float]] = {}
        for _, a, b, _, cap, _ in rows:
            la = a.astimezone(tz)
            row = la.hour * 60 + la.minute - la.minute % 30
            for u in units:
                if u["dow"] == la.weekday() and u["slot_min"] == row:
                    per_basin.setdefault(u["basin"], []).append((cap + 1) / u["units"])
        for basin, vals in per_basin.items():
            await conn.execute(
                "INSERT INTO club_sizes (pool, basin, label, per_unit, kind, source) "
                "VALUES ($1, $2, 'ASVZ', $3, 'api', $4) ON CONFLICT (pool, basin, label) "
                "DO UPDATE SET per_unit = EXCLUDED.per_unit, source = EXCLUDED.source, "
                "updated_at = now()", pool, basin, round(median(vals), 1),
                f"ASVZ API: capacity + 1 coach per booked unit, median of {len(vals)} lessons")
    return n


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


__all__ = ["ensure_schema", "refresh_classes", "refresh_club_rate", "refresh_asvz",
           "CLASS_STAY_MIN"]
