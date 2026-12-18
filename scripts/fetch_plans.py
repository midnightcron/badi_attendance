#!/usr/bin/env python3
"""Archive the Sportamt's lane occupancy plans and opening-hours PDFs, weekly.

Lane plans change by season and around holidays (holiday plans are online for only
a week or two), and the free-swimmer estimate needs the plan that was valid on any
past day. Each run downloads every pool-related PDF from the pool pages and keeps a
file only when its content is new; manifest.json records when each version was
first and last seen. Standard library only; runs on the host from a systemd timer.

    python3 scripts/fetch_plans.py            # fetch and archive
    python3 scripts/fetch_plans.py --wayback  # also import Internet Archive captures
    python3 scripts/fetch_plans.py --import FILE.pdf...   # PDFs found on Robin's devices
"""

import hashlib
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ARCHIVE = Path(os.environ.get("PLANS_ARCHIVE", "/mnt/data/belegungsplaene"))
BASE = "https://www.stadt-zuerich.ch"
POOL_PAGES = {
    "oerlikon": "/de/stadtleben/sport-und-erholung/sport-und-badeanlagen/hallenbaeder/oerlikon.html",
    "city": "/de/stadtleben/sport-und-erholung/sport-und-badeanlagen/hallenbaeder/city.html",
}
RELEVANT = re.compile(r"(schwimm|becken|oeffnungszeit|ferien|feiertag)", re.I)
UA = {"User-Agent": "badi-attendance plan archive (personal, weekly)"}


def get(url: str, timeout: int = 60) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return r.read()


def pdf_links(html: str) -> list[str]:
    """Pool-related PDF paths on a pool page (sports halls and site plans skipped)."""
    paths = sorted(set(re.findall(r'href="([^"]+\.pdf)"', html)))
    return [p for p in paths if RELEVANT.search(p.rsplit("/", 1)[-1])]


def load_manifest(archive: Path) -> list[dict]:
    f = archive / "manifest.json"
    return json.loads(f.read_text()) if f.exists() else []


def save_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False))
    os.replace(tmp, path)


def store(archive: Path, manifest: list[dict], pool: str, url: str, content: bytes,
          seen: str, source: str) -> bool:
    """Record one download. Returns True when this content is new."""
    sha = hashlib.sha256(content).hexdigest()
    for entry in manifest:
        if entry["sha256"] == sha:
            entry["last_seen"] = max(entry["last_seen"], seen)
            entry["first_seen"] = min(entry["first_seen"], seen)
            return False
    name = url.rsplit("/", 1)[-1]
    rel = f"files/{sha[:12]}-{name}"
    (archive / "files").mkdir(parents=True, exist_ok=True)
    (archive / rel).write_bytes(content)
    manifest.append({"pool": pool, "name": name, "url": url, "sha256": sha,
                     "bytes": len(content), "file": rel, "source": source,
                     "first_seen": seen, "last_seen": seen})
    return True


def fetch_live(archive: Path, manifest: list[dict], now: str) -> tuple[int, int]:
    checked = new = 0
    for pool, page in POOL_PAGES.items():
        html = get(BASE + page).decode("utf-8", "replace")
        links = pdf_links(html)
        if not links:
            raise RuntimeError(f"no plan PDFs found on the {pool} page (layout changed?)")
        for path in links:
            url = urllib.parse.urljoin(BASE, path)
            content = get(url)
            if not content.startswith(b"%PDF"):
                raise RuntimeError(f"{url} did not return a PDF")
            checked += 1
            new += store(archive, manifest, pool, url, content, now, "live")
    return checked, new


def fetch_wayback(archive: Path, manifest: list[dict]) -> int:
    """Import plan PDFs the Internet Archive captured from the current plan folder."""
    folder = ("stadt-zuerich.ch/content/dam/web/de/stadtleben/sport-und-erholung/"
              "dokumente/badeanlagen/")
    cdx = ("https://web.archive.org/cdx/search/cdx?" + urllib.parse.urlencode(
        {"url": folder, "matchType": "prefix", "output": "json", "filter": "statuscode:200",
         "fl": "timestamp,original"}))
    new = 0
    for ts, original in json.loads(get(cdx, timeout=180))[1:]:
        name = original.rsplit("/", 1)[-1]
        if not name.lower().endswith(".pdf") or not RELEVANT.search(name):
            continue
        content = get(f"https://web.archive.org/web/{ts}id_/{original}", timeout=120)
        if content.startswith(b"%PDF"):
            pool = "city" if "city" in name else "oerlikon" if "erlikon" in name else "other"
            seen = datetime.strptime(ts, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).isoformat()
            new += store(archive, manifest, pool, original, content, seen, "wayback")
    return new


def import_files(archive: Path, manifest: list[dict], paths: list[str], now: str) -> int:
    """Add plan PDFs saved elsewhere (e.g. old downloads). Pool comes from the name."""
    new = 0
    for p in paths:
        content = Path(p).read_bytes()
        if not content.startswith(b"%PDF"):
            raise RuntimeError(f"{p} is not a PDF")
        name = re.sub(r"^[0-9a-f]{8}-", "", Path(p).name)       # strip upload prefixes
        pool = "city" if "city" in name else "oerlikon" if "erlikon" in name else "other"
        new += store(archive, manifest, pool, f"upload:{name}", content, now, "upload")
    return new


def main(argv: list[str]) -> int:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest(ARCHIVE)
    if "--import" in argv:
        n = import_files(ARCHIVE, manifest, argv[argv.index("--import") + 1:], now)
        save_json(ARCHIVE / "manifest.json", sorted(manifest, key=lambda m: (m["name"],
                                                                             m["first_seen"])))
        print(f"imported {n} new version(s)")
        return 0
    status = {"finished_at": now, "ok": False}
    try:
        checked, new = fetch_live(ARCHIVE, manifest, now)
        if "--wayback" in argv:
            new += fetch_wayback(ARCHIVE, manifest)
        status.update(ok=True, checked=checked, new_versions=new, versions=len(manifest))
    except Exception as e:
        status["error"] = f"{type(e).__name__}: {e}"
    save_json(ARCHIVE / "manifest.json", sorted(manifest, key=lambda m: (m["name"],
                                                                         m["first_seen"])))
    save_json(ARCHIVE / "status.json", status)
    print(json.dumps(status))
    return 0 if status["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
