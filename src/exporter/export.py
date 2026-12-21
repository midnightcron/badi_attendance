"""
Nightly Parquet export of occupancy data.

Reads yesterday's rows from PostgreSQL and writes a Parquet file to
the local SSD mount:
    /data/parquet/year=YYYY/month=MM/day=DD/occupancy.parquet

Schema matches the existing Azure export format for ML/analytics compatibility:
    timestamp           datetime64[us, UTC]
    occupancy_oerlikon  Int32 (nullable)
    occupancy_city      Int32 (nullable)
    hour                int8
    minute              int8
    day_of_week         int8
    is_open_oerlikon    bool
    is_open_city        bool

Invoked by:
    docker compose run --rm exporter     (from systemd timer badi-exporter.timer)

Environment variables:
    DATABASE_URL   postgresql://badi@postgres/badi
    PARQUET_DIR    /data/parquet  (mounted from /mnt/data/parquet on host)
"""

import asyncio
import logging
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import asyncpg
import pandas as pd

_TZ = ZoneInfo("Europe/Zurich")
_PW_FILE = Path("/run/secrets/pg_password")

_HOURS_OERLIKON: dict[int, tuple[int, int]] = {
    0: (6, 20), 1: (6, 20), 2: (6, 22), 3: (6, 20),
    4: (6, 22), 5: (6, 22), 6: (6, 22),
}
_HOURS_CITY: dict[int, tuple[int, int]] = {i: (6, 22) for i in range(7)}

logging.basicConfig(
    level="INFO",
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("exporter")


def _password() -> str:
    if _PW_FILE.exists():
        return _PW_FILE.read_text().strip()
    return os.getenv("PG_PASSWORD", "")


def _is_open(dow: int, h: int, hours: dict) -> bool:
    oh, ch = hours.get(dow, (0, 0))
    return oh <= h < ch


async def export_yesterday() -> None:
    await export_day((datetime.now(_TZ) - timedelta(days=1)).date())


async def export_day(yesterday) -> None:
    """One Zurich calendar day (local midnight to midnight, DST-safe) to parquet."""
    from rollups import utc_bounds
    log.info(f"Exporting {yesterday}")
    start, end = utc_bounds(yesterday, yesterday)

    dsn = os.environ["DATABASE_URL"]
    conn = await asyncpg.connect(dsn, password=_password())
    try:
        rows = await conn.fetch(
            """
            SELECT ts, occupancy_oerlikon, occupancy_city
            FROM occupancy
            WHERE ts >= $1 AND ts < $2
            ORDER BY ts
            """,
            start, end,
        )
    finally:
        await conn.close()

    if not rows:
        log.warning(f"No rows for {yesterday} — skipping")
        return

    df = pd.DataFrame([dict(r) for r in rows])

    df["ts"] = df["ts"].dt.tz_convert("UTC")
    df = df.rename(columns={"ts": "timestamp"})

    local_ts = df["timestamp"].dt.tz_convert(_TZ)
    df["hour"] = local_ts.dt.hour.astype("int8")
    df["minute"] = local_ts.dt.minute.astype("int8")
    df["day_of_week"] = local_ts.dt.day_of_week.astype("int8")

    df["occupancy_oerlikon"] = pd.array(df["occupancy_oerlikon"], dtype="Int32")
    df["occupancy_city"] = pd.array(df["occupancy_city"], dtype="Int32")

    df["is_open_oerlikon"] = df.apply(
        lambda r: _is_open(int(r["day_of_week"]), int(r["hour"]), _HOURS_OERLIKON),
        axis=1,
    )
    df["is_open_city"] = df.apply(
        lambda r: _is_open(int(r["day_of_week"]), int(r["hour"]), _HOURS_CITY),
        axis=1,
    )

    parquet_dir = Path(os.getenv("PARQUET_DIR", "/data/parquet"))
    out_path = (parquet_dir / f"year={yesterday.year}" / f"month={yesterday.month:02d}"
                / f"day={yesterday.day:02d}" / "occupancy.parquet")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    df.to_parquet(out_path, index=False, compression="snappy", engine="pyarrow")
    log.info(f"Exported {len(df)} rows → {out_path} ({out_path.stat().st_size:,} bytes)")


async def refresh_rollups(backfill: bool = False) -> int:
    """Daily rollup: the last 7 local days nightly (late readings), or all history."""
    import rollups
    today = datetime.now(_TZ).date()
    conn = await asyncpg.connect(os.environ["DATABASE_URL"], password=_password())
    try:
        await rollups.ensure_schema(conn)
        first = (await conn.fetchval("SELECT min(ts) FROM occupancy")).astimezone(_TZ).date() \
            if backfill else today - timedelta(days=7)
        rows = await rollups.refresh_daily(conn, first, today - timedelta(days=1))
        import plans                    # first: creates special_hours, which groups reads
        new_plans = await plans.load_new(conn, os.getenv("PLANS_DIR", "/data/plans"))
        import groups
        await groups.ensure_schema(conn)
        classes = await groups.refresh_classes(conn, first, today - timedelta(days=1))
        slots = await rollups.refresh_forecast(conn, today)
        club_rate = await groups.refresh_club_rate(conn, today)
        try:                            # external API: never fail the nightly job on it
            asvz = await groups.refresh_asvz(conn)
        except Exception as e:
            log.warning(f"ASVZ lessons not refreshed: {type(e).__name__}: {e}")
            asvz = None
    finally:
        await conn.close()
    log.info(f"Daily rollup: {rows} rows from {first}; class arrivals: {classes}; "
             f"forecast: {slots} slots; club swimmers per lane: {club_rate}; "
             f"lane plans added: {new_plans}; ASVZ lessons: {asvz}")
    return rows


async def _traced_export(backfill: bool = False) -> None:
    import telemetry
    telemetry.setup("badi-exporter")
    try:
        with telemetry.tracer.start_as_current_span("badi.export_yesterday"):
            await export_yesterday()
        with telemetry.tracer.start_as_current_span("badi.rollup_daily") as s:
            s.set_attribute("badi.rollup_rows", await refresh_rollups(backfill))
    finally:
        telemetry.shutdown()


async def reexport(first) -> int:
    """Rewrite the parquet files from `first` to yesterday (one-off after the day fix)."""
    day, last, n = first, (datetime.now(_TZ) - timedelta(days=1)).date(), 0
    while day <= last:
        await export_day(day)
        day, n = day + timedelta(days=1), n + 1
    return n


if __name__ == "__main__":
    if "--reexport" in sys.argv:
        from datetime import date
        first = date.fromisoformat(sys.argv[sys.argv.index("--reexport") + 1])
        print(f"Re-exported {asyncio.run(reexport(first))} days")
    else:
        asyncio.run(_traced_export(backfill="--backfill" in sys.argv))
