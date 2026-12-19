"""Parse the Sportamt lane occupancy plans (Belegungspläne) into cells.

Each plan is a grid: one row per 30 min, one column per lane per weekday, each cell a
booking code (1 = public, others = clubs, schools, courses; legend on the right).
Plain text extraction drops empty cells, so cells are placed by the x position of
their characters (pdfplumber), clustered into evenly spaced lane columns.

A plan is "regular" (valid from its "ab <date>" until the next regular plan) or
"temporary" (holiday weeks; the file name holds the range, e.g. "21.-27.12" or
"28.12.-3.1.") and then overrides the regular plan only on those days.
"""

import re
import statistics as st
from dataclasses import dataclass, field
from datetime import date

MONTHS = {"januar": 1, "februar": 2, "märz": 3, "maerz": 3, "april": 4, "mai": 5, "juni": 6,
          "juli": 7, "august": 8, "september": 9, "oktober": 10, "november": 11,
          "dezember": 12}
DAYS = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
DAY_ALIASES = set(DAYS) | {"Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"}
BASIN_NAMES = ("Schwimmerbecken", "Nichtschwimmer", "Sprungbecken", "Variobecken",
               "Schwimmbecken")
PUBLIC = 1


@dataclass
class Plan:
    basin: str                                 # e.g. Schwimmerbecken, Nichtschwimmer
    valid_from: date | None
    valid_to: date | None                      # set for temporary (holiday) plans
    kind: str                                  # regular | temporary
    lanes_per_day: int
    cells: dict = field(default_factory=dict)  # (dow, slot_min, lane) -> code
    legend: dict = field(default_factory=dict)  # code -> label

    def public_lanes(self, dow: int, slot_min: int) -> int | None:
        """Public lanes in the 30-min row containing slot_min, None if the row is empty."""
        row = slot_min - slot_min % 30
        codes = [self.cells.get((dow, row, lane)) for lane in range(self.lanes_per_day)]
        if all(c is None for c in codes):
            return None
        return sum(1 for c in codes if c == PUBLIC)


def _valid_from(text: str) -> date | None:
    m = re.search(r"ab (\d{1,2})\.\s*(\w+)\s+(\d{4})", text)
    if not m or m.group(2).lower() not in MONTHS:
        return None
    return date(int(m.group(3)), MONTHS[m.group(2).lower()], int(m.group(1)))


def temporary_range(name: str, valid_from: date | None) -> tuple[date, date] | None:
    """Holiday plan range from a file name like '21.-27.12' or '28.12.-3.1.'."""
    m = re.search(r"(\d{1,2})\.(\d{1,2})?\.?-(\d{1,2})\.(\d{1,2})\.?", name)
    if not m or not valid_from:
        return None
    end_day, end_month = int(m.group(3)), int(m.group(4))
    year = valid_from.year + (1 if end_month < valid_from.month else 0)
    return valid_from, date(year, end_month, end_day)


def _columns(centers: list[float]) -> tuple[float, float, int]:
    """(first column x, step, column count) from cell x centers."""
    clusters: list[list[float]] = []
    for c in sorted(centers):
        if clusters and c - clusters[-1][-1] <= 4:
            clusters[-1].append(c)
        else:
            clusters.append([c])
    means = [st.mean(c) for c in clusters]
    step = st.median([b - a for a, b in zip(means, means[1:])])
    count = round((means[-1] - means[0]) / step) + 1
    return means[0], step, count


def parse(path: str, name: str | None = None) -> list[Plan]:
    """All basins on the plan's first page (a PDF can hold two side by side)."""
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        page = pdf.pages[0]
        words = page.extract_words(x_tolerance=1.5, y_tolerance=2)
        text = page.extract_text() or ""
        heads = sorted((w for w in words if w["text"] in DAY_ALIASES and w["top"] < 200),
                       key=lambda w: w["x0"])
        if not heads or len(heads) % 7:
            raise ValueError(f"expected 7 day headers per basin, found {len(heads)}")
        times = [w for w in words if re.fullmatch(r"\d{2}\.\d{2}", w["text"])
                 and w["x0"] < heads[0]["x0"]]
        left = min(w["x0"] for w in times)          # start times; end times sit further right
        labels = [w for w in times if w["x0"] < left + 5]
        label_right = max(w["x1"] for w in times)
        titles = sorted((w for w in words if w["text"] in BASIN_NAMES), key=lambda w: w["x0"])
        groups = [heads[i:i + 7] for i in range(0, len(heads), 7)]
        legend = {}
        plans_out = []
        for gi, group in enumerate(groups):
            centers = [(w["x0"] + w["x1"]) / 2 for w in group]
            block = st.median([b - a for a, b in zip(centers, centers[1:])])
            lo, hi = centers[0] - block / 2 - 2, centers[-1] + block / 2 + 2
            cells_raw = []
            # A row's codes sit a few points lower than its time label: match the label's
            # vertical band (rows are ~18 pt apart, so bands never overlap).
            for w_label in labels:
                h, m = (int(x) for x in w_label["text"].split("."))
                for w in words:
                    x = (w["x0"] + w["x1"]) / 2
                    if (w_label["top"] - 2 <= w["top"] <= w_label["bottom"]
                            and re.fullmatch(r"\d{1,2}", w["text"])
                            and x > max(lo, label_right + 5) and x < hi):
                        cells_raw.append((h * 60 + m, x, int(w["text"])))
            if not cells_raw:
                raise ValueError(f"no cells found for basin {gi + 1}")
            x0, step, ncols = _columns([c[1] for c in cells_raw])
            if ncols % 7:
                raise ValueError(f"{ncols} columns is not a multiple of 7 days")
            lanes = ncols // 7
            title = next((t["text"] for t in titles if lo - block <= t["x0"] <= hi), None)
            fallback = next((b for b in BASIN_NAMES if b.lower()[:5] in (name or path).lower()),
                            "pool")
            plan = Plan(basin=title or (titles[0]["text"] if titles else fallback),
                        valid_from=_valid_from(text), valid_to=None, kind="regular",
                        lanes_per_day=lanes)
            for slot, x, code in cells_raw:
                col = round((x - x0) / step)
                plan.cells[(col // lanes, slot, col % lanes)] = code
            plans_out.append(plan)
            legend_left = hi
        right = page.crop((legend_left - 10, 0, page.width, page.height)).extract_text() or ""
        for line in right.splitlines():
            m = re.match(r"^(\d{1,2})\s+(\S.*)$", line.strip())
            if m:
                legend[int(m.group(1))] = m.group(2).strip()

    rng = temporary_range(name or path, plans_out[0].valid_from)
    for plan in plans_out:
        plan.legend = legend
        if rng:
            plan.kind, plan.valid_to = "temporary", rng[1]
    return plans_out


HOURS_LINE = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})\s+(\d{1,2})\s*[–-]\s*(\d{1,2})\s*Uhr")


def parse_hours(path: str) -> list[tuple[date, int, int]]:
    """Holiday opening hours ("Montag 21.12.2026 6–22 Uhr ..."): (day, open_h, close_h).

    The first range on a line is public swimming; a sauna range may follow."""
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    return [(date(int(y), int(mo), int(d)), int(a), int(b))
            for d, mo, y, a, b in HOURS_LINE.findall(text)]


def plan_for(plans: list[tuple[str, Plan]], day: date) -> Plan | None:
    """The plan valid on a day: a temporary plan covering it, else the latest regular one."""
    temp = [p for _, p in plans if p.kind == "temporary" and p.valid_from
            and p.valid_from <= day <= p.valid_to]
    if temp:
        return temp[-1]
    regular = sorted((p for _, p in plans if p.kind == "regular" and p.valid_from
                      and p.valid_from <= day), key=lambda p: p.valid_from)
    return regular[-1] if regular else None


PLAN_SCHEMA = """
CREATE TABLE IF NOT EXISTS lane_plans (
    id          SERIAL PRIMARY KEY,
    sha256      TEXT     NOT NULL,          -- archived PDF (/mnt/data/belegungsplaene)
    pool        TEXT     NOT NULL,          -- oerlikon | city
    basin       TEXT     NOT NULL,          -- Schwimmerbecken, Nichtschwimmer, ...
    kind        TEXT     NOT NULL,          -- regular | temporary (holiday weeks)
    valid_from  DATE,
    valid_to    DATE,                       -- temporary plans only
    lanes       SMALLINT NOT NULL,          -- lanes (or basin parts) per weekday
    source_file TEXT     NOT NULL,
    UNIQUE (sha256, basin)
);
CREATE TABLE IF NOT EXISTS lane_plan_cells (
    plan_id  INTEGER  NOT NULL REFERENCES lane_plans(id) ON DELETE CASCADE,
    dow      SMALLINT NOT NULL,             -- 0 = Monday
    slot_min SMALLINT NOT NULL,             -- start of the 30-min row
    lane     SMALLINT NOT NULL,             -- 0-based
    code     SMALLINT NOT NULL,             -- 1 = public
    PRIMARY KEY (plan_id, dow, slot_min, lane)
);
CREATE TABLE IF NOT EXISTS special_hours (   -- holiday hours, override opening_hours
    location TEXT     NOT NULL,
    day      DATE     NOT NULL,
    open_h   SMALLINT NOT NULL,
    close_h  SMALLINT NOT NULL,
    sha256   TEXT     NOT NULL,             -- archived PDF it came from
    PRIMARY KEY (location, day)
);
CREATE TABLE IF NOT EXISTS lane_plan_legend (
    plan_id INTEGER  NOT NULL REFERENCES lane_plans(id) ON DELETE CASCADE,
    code    SMALLINT NOT NULL,
    label   TEXT     NOT NULL,
    PRIMARY KEY (plan_id, code)
);
"""


async def load_new(conn, archive: str) -> int:
    """Parse archived lane plans not yet in the database. Returns plans added."""
    import json
    from pathlib import Path

    await conn.execute(PLAN_SCHEMA)
    known = {r["sha256"] for r in await conn.fetch("SELECT DISTINCT sha256 FROM lane_plans")}
    manifest = json.loads((Path(archive) / "manifest.json").read_text())
    known_hours = {r["sha256"] for r in
                   await conn.fetch("SELECT DISTINCT sha256 FROM special_hours")}
    added = 0
    for entry in manifest:
        if "oeffnungszeit" in entry["name"] and entry["sha256"] not in known_hours \
                and entry["pool"] in ("oerlikon", "city"):
            await conn.executemany(
                "INSERT INTO special_hours VALUES ($1, $2, $3, $4, $5) ON CONFLICT (location, day) "
                "DO UPDATE SET open_h = EXCLUDED.open_h, close_h = EXCLUDED.close_h, "
                "sha256 = EXCLUDED.sha256",
                [(entry["pool"], d, a, b, entry["sha256"])
                 for d, a, b in parse_hours(str(Path(archive) / entry["file"]))])
            continue
        if entry["sha256"] in known or not re.search(r"(schwimm|becken)", entry["name"]):
            continue
        for plan in parse(str(Path(archive) / entry["file"]), entry["name"]):
            async with conn.transaction():
                plan_id = await conn.fetchval(
                    "INSERT INTO lane_plans (sha256, pool, basin, kind, valid_from, valid_to, "
                    "lanes, source_file) VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING id",
                    entry["sha256"], entry["pool"], plan.basin, plan.kind, plan.valid_from,
                    plan.valid_to, plan.lanes_per_day, entry["file"])
                await conn.executemany(
                    "INSERT INTO lane_plan_cells VALUES ($1, $2, $3, $4, $5)",
                    [(plan_id, d, s_, ln, c) for (d, s_, ln), c in plan.cells.items()])
                await conn.executemany(
                    "INSERT INTO lane_plan_legend VALUES ($1, $2, $3)",
                    [(plan_id, c, lbl) for c, lbl in plan.legend.items()])
            added += 1
    return added


__all__ = ["Plan", "parse", "parse_hours", "plan_for", "temporary_range", "load_new", "PUBLIC"]
