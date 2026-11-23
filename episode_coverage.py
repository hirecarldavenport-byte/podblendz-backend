"""
episode_coverage.py  -  READ-ONLY.  Shows which shows have episode titles on record and which do not.
Changes nothing.  Run it in the podblendz-backend folder:   python episode_coverage.py
"""
import csv
import os
import sqlite3
from collections import Counter

DB = "podblendz.db"
CSV = os.environ.get("PODBLENDZ_EPISODES_CSV", "episodes_truth.csv")

print("=== episodes_truth.csv ===")
if os.path.exists(CSV):
    with open(CSV, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    print("columns:", list(rows[0].keys()) if rows else "(empty)")
    print("rows:", len(rows), "| with a title:", sum(1 for r in rows if (r.get("title") or "").strip()))
    show_col = next((c for c in (rows[0].keys() if rows else []) if "podcast" in c.lower() or "show" in c.lower() or "feed" in c.lower()), None)
    if show_col:
        counts = Counter((r.get(show_col) or "").strip() for r in rows if (r.get("title") or "").strip())
        print(f"titled episodes per show (column '{show_col}'):")
        for name, n in counts.most_common(40):
            print(f"  {n:6d}  {name}")
    else:
        print("no show column found; first row:", rows[0] if rows else None)
else:
    print("not found:", CSV)

print("\n=== podblendz.db episodes table ===")
if os.path.exists(DB):
    con = sqlite3.connect(DB)
    cur = con.cursor()
    cols = [r[1] for r in cur.execute("PRAGMA table_info(episodes)")]
    print("columns:", cols)
    total = cur.execute("SELECT COUNT(*) FROM episodes").fetchone()[0]
    untitled = cur.execute("SELECT COUNT(*) FROM episodes WHERE title IS NULL OR title = '' OR title = id").fetchone()[0]
    print("rows:", total, "| with no real title:", untitled)
    pcol = next((c for c in cols if "podcast" in c.lower()), None)
    if pcol:
        print(f"episodes with NO real title, per show (column '{pcol}'):")
        for name, n in cur.execute(
                f"SELECT {pcol}, COUNT(*) FROM episodes WHERE title IS NULL OR title = '' OR title = id "
                f"GROUP BY {pcol} ORDER BY 2 DESC LIMIT 40"):
            print(f"  {n:6d}  {name}")
        print("episodes WITH a real title, per show:")
        for name, n in cur.execute(
                f"SELECT {pcol}, COUNT(*) FROM episodes WHERE title IS NOT NULL AND title != '' AND title != id "
                f"GROUP BY {pcol} ORDER BY 2 DESC LIMIT 40"):
            print(f"  {n:6d}  {name}")
    con.close()
else:
    print("not found:", DB)
