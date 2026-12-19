"""Estimate how many people each booking and the small basins add to the counter.

Analysis, not part of the page. The counter sees everyone in the building; lane swimmers
are what is left after school classes (detected, groups.py), club squads on booked
lanes or basin halves, and people in public small basins (kids/diving pool, City's
Variobecken).

Model per 15-min slot in public opening hours, separately per pool:

    count - class people = day level + smooth time-of-day curve per weekday
                           + sum(beta * booking features)

- Bookings repeat weekly, so they are identified only by plan changes, school holidays
  freeing school slots, and half-hour steps a smooth demand curve cannot absorb.
- Day levels absorb season and weather (removed by demeaning per day).
- Public hours only: after closing the public leaves gradually, which a first version
  blamed on the evening clubs (negative rates).
- Lag: a slot's count includes people who arrived up to ~30 min earlier, so features are
  averaged over the last LAG minutes; the lag with the best holdout fit is used.
- Clubs that always book together are merged; rare ones pooled; all club rates are
  shrunk toward a common prior so thin evidence stays near it.
- Holdout: every 5th day is left out; per-club rates must beat one flat club rate.

    docker compose run --rm -T -e OPENBLAS_NUM_THREADS=1 -v "$PWD/../scripts:/scripts" \\
        exporter nice -n 19 python /scripts/estimate_groups.py
"""

import asyncio
import os
import sys
from collections import defaultdict
from datetime import date, timedelta

import numpy as np

sys.path.insert(0, "/app")
import asyncpg  # noqa: E402
from export import _password  # noqa: E402

FIRST = date(2026, 3, 1)
MIN_SLOTS = 100              # rarer clubs pool into "other clubs"
MERGE_CORR = 0.9             # clubs booked together this consistently are merged
PRIOR = 4.0                  # people per booked unit, the flat default
SHRINK = 400.0               # prior weight, in slot-equivalents
KNOT_EVERY_MIN = 120
LAGS = (0, 15, 30)
BOOT = 100
SMALL_PUBLIC = "small basin public (per half)"


def is_school(label):
    low = (label or "").lower()
    return "schul" in low and "schwimmschule" not in low


async def load(conn, loc):
    days = await conn.fetch("""
        SELECT d.day, d.dow, c.school_holiday,
               coalesce(sh.open_h, h.open_h) AS open_h, coalesce(sh.close_h, h.close_h) AS close_h
        FROM occupancy_daily d JOIN calendar_days c USING (day)
        JOIN opening_hours h ON h.location = d.location AND h.dow = d.dow
        LEFT JOIN special_hours sh ON sh.location = d.location AND sh.day = d.day
        WHERE d.location = $1 AND d.day >= $2 AND d.slots_with_data >= 0.9 * d.open_slots
          AND d.mean_open >= 15 AND c.public_holiday IS NULL
          AND c.school_holiday IS DISTINCT FROM 'Sommerferien'""", loc, FIRST)
    col = f"avg_{loc}"
    slots = await conn.fetch(f"""
        SELECT (bucket AT TIME ZONE 'Europe/Zurich')::date AS day,
               (EXTRACT(HOUR FROM bucket AT TIME ZONE 'Europe/Zurich') * 60
                + EXTRACT(MINUTE FROM bucket AT TIME ZONE 'Europe/Zurich'))::int AS slot,
               {col} AS v,
               (SELECT coalesce(sum(e.size), 0) FROM class_events e
                WHERE e.location = $1 AND e.ts <= bucket + interval '450 seconds'
                  AND e.ts > bucket + interval '450 seconds' - interval '45 minutes') AS classes
        FROM occupancy_15min WHERE bucket >= $2 AND {col} IS NOT NULL""",
        loc, FIRST - timedelta(days=1))
    plans = await conn.fetch(
        "SELECT id, basin, kind, valid_from, valid_to, lanes FROM lane_plans WHERE pool = $1", loc)
    cells = defaultdict(dict)
    for r in await conn.fetch("""
            SELECT c.plan_id, c.dow, c.slot_min, c.lane, c.code, l.label
            FROM lane_plan_cells c LEFT JOIN lane_plan_legend l USING (plan_id, code)
            WHERE c.plan_id = ANY($1)""", [p["id"] for p in plans]):
        cells[r["plan_id"]][(r["dow"], r["slot_min"], r["lane"])] = \
            "public" if r["code"] == 1 else ("school" if is_school(r["label"]) else r["label"])
    return days, slots, plans, cells


def plan_for(plans, basin, day):
    mine = [p for p in plans if p["basin"] == basin and p["valid_from"]]
    temp = [p for p in mine if p["kind"] == "temporary" and p["valid_from"] <= day <= p["valid_to"]]
    reg = sorted((p for p in mine if p["kind"] == "regular" and p["valid_from"] <= day),
                 key=lambda p: p["valid_from"])
    return temp[-1] if temp else (reg[-1] if reg else None)


def row_features(plans, cells, day, dow, row, holiday):
    f = defaultdict(float)
    for basin in {p["basin"] for p in plans}:
        plan = plan_for(plans, basin, day)
        if not plan:
            continue
        small = basin != "Schwimmerbecken"
        for lane in range(plan["lanes"]):
            cat = cells[plan["id"]].get((dow, row, lane))
            if cat is None or cat == "school" and not holiday:
                continue                        # school: classes are subtracted instead
            if cat in ("public", "school"):
                if small:
                    f[SMALL_PUBLIC] += 1
            else:
                f[f"{'small' if small else 'lane'}: {cat}"] += 1
    return f


def lagged(plans, cells, day, dow, slot, holiday, lag, cache):
    """Booking features averaged over the slot and the preceding lag minutes."""
    acc = defaultdict(float)
    steps = [slot - m for m in range(0, lag + 1, 15)]
    for s in steps:
        row = s - s % 30
        key = (day, row)
        if key not in cache:
            cache[key] = row_features(plans, cells, day, dow, row, holiday)
        for k, v in cache[key].items():
            acc[k] += v / len(steps)
    return acc


def spline_basis(slot, dow):
    knots = np.arange(6 * 60, 22 * 60 + 1, KNOT_EVERY_MIN)
    out = np.zeros(7 * len(knots))
    x = np.clip(slot, knots[0], knots[-1])
    i = min(np.searchsorted(knots, x, side="right") - 1, len(knots) - 2)
    w = (x - knots[i]) / (knots[i + 1] - knots[i])
    out[dow * len(knots) + i] = 1 - w
    out[dow * len(knots) + i + 1] = w
    return out


def remap(ids):
    _, inv = np.unique(ids, return_inverse=True)
    return inv


def demean(M, day_ids):
    """Subtract each day's mean (removes day fixed effects)."""
    n = day_ids.max() + 1
    cnt = np.bincount(day_ids, minlength=n).astype(float)
    if M.ndim == 1:
        return M - (np.bincount(day_ids, M, n) / cnt)[day_ids]
    sums = np.zeros((n, M.shape[1]))
    np.add.at(sums, day_ids, M)
    return M - (sums / cnt[:, None])[day_ids]


def fit(F, S, y, day_ids, prior):
    """Coefficients for F (shrunk toward prior; prior 0 = free) and S, with day effects."""
    Fd, Sd, yd = demean(F, day_ids), demean(S, day_ids), demean(y, day_ids)
    X = np.hstack([Fd, Sd])
    k = F.shape[1]
    pen = np.zeros(X.shape[1])
    pen[:k] = np.sqrt(SHRINK) * (prior != 0)
    A = np.vstack([X, np.diag(pen)])
    b = np.concatenate([yd, pen[:k] * prior, np.zeros(S.shape[1])])
    beta, *_ = np.linalg.lstsq(A, b, rcond=None)
    return beta[:k], beta[k:]


def holdout_rmse(F, S, y, day_ids, train, prior):
    """RMSE on held-out days (their day level taken from their own mean)."""
    bf, bs = fit(F[train], S[train], y[train], remap(day_ids[train]), prior)
    test = ~train
    resid = demean(y[test] - F[test] @ bf - S[test] @ bs, remap(day_ids[test]))
    return float(np.sqrt(np.mean(resid ** 2)))


def build(days, slots, plans, cells, lag):
    info = {d["day"]: d for d in days}
    rows, cache = [], {}
    for s in slots:
        d = info.get(s["day"])
        if d is None or not (d["open_h"] * 60 + 15 <= s["slot"] < d["close_h"] * 60):
            continue
        f = lagged(plans, cells, s["day"], d["dow"], s["slot"], d["school_holiday"] is not None,
                   lag, cache)
        rows.append((s["day"], float(s["v"]) - float(s["classes"]), f,
                     spline_basis(s["slot"], d["dow"])))
    return rows


def group_features(rows):
    """Pool rare clubs, merge clubs booked together. Returns (names, F matrix)."""
    keys = sorted({k for r in rows for k, v in r[2].items() if v})
    raw = np.array([[r[2].get(k, 0.0) for k in keys] for r in rows])
    active = (raw > 0).sum(axis=0)
    names, cols = [], []
    pooled = defaultdict(lambda: np.zeros(len(rows)))
    for j, k in enumerate(keys):
        if k != SMALL_PUBLIC and active[j] < MIN_SLOTS:
            pooled[k.split(":")[0] + ": other clubs"] += raw[:, j]
        else:
            names.append(k)
            cols.append(raw[:, j])
    for k, c in pooled.items():
        names.append(k)
        cols.append(c)
    merged = True
    while merged:
        merged = False
        C = np.corrcoef(np.array(cols))
        for a in range(len(names)):
            for b in range(a + 1, len(names)):
                if SMALL_PUBLIC not in (names[a], names[b]) and C[a, b] > MERGE_CORR:
                    names[a] = f"{names[a]} + {names[b]}"
                    cols[a] = cols[a] + cols[b]
                    del names[b], cols[b]
                    merged = True
                    break
            if merged:
                break
    return names, np.array(cols).T


def analyse(loc, data):
    best = None
    for lag in LAGS:
        rows = build(*data, lag)
        names, F = group_features(rows)
        S = np.array([r[3] for r in rows])[:, 1:]
        y = np.array([r[1] for r in rows])
        day_ids = remap(np.array([r[0].toordinal() for r in rows]))
        train = (day_ids % 5) != 0
        is_club = np.array([n != SMALL_PUBLIC for n in names])
        prior = np.where(is_club, PRIOR, 0.0)
        rmse = holdout_rmse(F, S, y, day_ids, train, prior)
        Ff = np.column_stack([F[:, is_club].sum(axis=1), F[:, ~is_club].sum(axis=1)])
        rmse_flat = holdout_rmse(Ff, S, y, day_ids, train, np.zeros(2))
        rmse_fixed = holdout_rmse(F[:, ~is_club], S, y - PRIOR * Ff[:, 0], day_ids, train,
                                  np.zeros(1))
        print(f"{loc} lag {lag:2d} min: holdout RMSE per-club {rmse:.2f}, one fitted club rate "
              f"{rmse_flat:.2f}, fixed {PRIOR:.0f} per unit {rmse_fixed:.2f} ({len(rows)} slots)",
              flush=True)
        if best is None or rmse < best[0]:
            best = (rmse, lag, names, F, S, y, day_ids, prior, Ff)

    rmse, lag, names, F, S, y, day_ids, prior, Ff = best
    beta, _ = fit(F, S, y, day_ids, prior)
    flat, _ = fit(Ff, S, y, day_ids, np.zeros(2))
    rng = np.random.default_rng(1)
    n_days = day_ids.max() + 1
    by_day = [np.where(day_ids == d)[0] for d in range(n_days)]
    boots = []
    for _ in range(BOOT):
        pick = rng.integers(0, n_days, n_days)
        sel = np.concatenate([by_day[d] for d in pick])
        ids = np.concatenate([np.full(len(by_day[d]), i) for i, d in enumerate(pick)])
        boots.append(fit(F[sel], S[sel], y[sel], ids, prior)[0])
    lo, hi = np.percentile(np.array(boots), [5, 95], axis=0)
    active = (F > 0).sum(axis=0)
    print(f"\n== {loc}: lag {lag} min, {len(y)} slots, {n_days} days. One fitted rate: "
          f"{flat[0]:.1f} per club unit, {flat[1]:.1f} per public small-basin half.")
    print(f"   people per booked lane or basin half (clubs shrunk toward {PRIOR:.0f}), "
          "90 % interval, slots")
    for k, b, a, z, n in sorted(zip(names, beta, lo, hi, active), key=lambda t: -t[1]):
        print(f"  {k[:62]:62s} {b:6.1f}   [{a:5.1f}, {z:5.1f}]   {n}")
    print(flush=True)


async def main():
    conn = await asyncpg.connect(os.environ["DATABASE_URL"], password=_password())
    try:
        for loc in ("oerlikon", "city"):
            analyse(loc, await load(conn, loc))
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
