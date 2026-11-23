"""
backfill_titles.py  -  fill in missing episode titles from the tags inside your audio files.

Why: the database stores each episode's title as its id code, so blends built from most shows
have no episode list.  The real title is tagged inside each MP3 (it is read from the first 256 KB
of the file in S3, so this is cheap).

  python backfill_titles.py            READS ONLY.  Fetches titles, saves episode_titles.csv, shows a summary.
  python backfill_titles.py --apply    ALSO writes them into podblendz.db (a backup copy is made first).

It only covers episodes that are in your search index (the chunked_segments folder), because those
are the only ones a blend can use.  Safe to stop and run again: finished episodes are skipped.
"""
import argparse
import csv
import glob
import os
import shutil
import sqlite3
import struct
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

BUCKET = os.environ.get("PODBLENDZ_RAW_AUDIO_BUCKET", "podblendz-episode-audio")
INDEX_DIR = "chunked_segments"
OUT_CSV = "episode_titles.csv"
DB = "podblendz.db"
RANGE_BYTES = 262144
WORKERS = 8


def _decode(raw):
    if not raw:
        return ""
    enc, body = raw[0], raw[1:]
    try:
        if enc == 0:
            text = body.decode("latin-1")
        elif enc == 1:
            text = body.decode("utf-16")
        elif enc == 2:
            text = body.decode("utf-16-be")
        else:
            text = body.decode("utf-8")
    except UnicodeDecodeError:
        text = body.decode("utf-8", "replace")
    return text.split("\x00")[0].strip()


def read_id3_text(data, wanted=("TIT2", "TALB", "TDRC", "TYER")):
    """Read a few text frames from the start of an MP3 (ID3v2.3 / v2.4).  Works on a partial file."""
    out = {}
    if len(data) < 10 or data[:3] != b"ID3":
        return out
    major = data[3]
    if major not in (3, 4):
        return out
    flags = data[5]
    tag_size = (data[6] << 21) | (data[7] << 14) | (data[8] << 7) | data[9]
    pos = 10
    if flags & 0x40 and len(data) >= pos + 4:                        # extended header
        ext = data[pos:pos + 4]
        ext_size = ((ext[0] << 21) | (ext[1] << 14) | (ext[2] << 7) | ext[3]) if major == 4 else struct.unpack(">I", ext)[0] + 4
        pos += ext_size
    end = min(10 + tag_size, len(data))
    while pos + 10 <= end:
        fid = data[pos:pos + 4]
        if fid[0] == 0:                                               # padding
            break
        raw_size = data[pos + 4:pos + 8]
        if major == 4:
            size = (raw_size[0] << 21) | (raw_size[1] << 14) | (raw_size[2] << 7) | raw_size[3]
        else:
            size = struct.unpack(">I", raw_size)[0]
        body_start = pos + 10
        if size <= 0 or body_start + size > len(data):                # frame runs past what we downloaded
            fid_s = fid.decode("latin-1", "replace")
            if fid_s in wanted and body_start < len(data):
                out[fid_s] = _decode(data[body_start:len(data)])
            break
        fid_s = fid.decode("latin-1", "replace")
        if fid_s in wanted:
            out[fid_s] = _decode(data[body_start:body_start + size])
        if "TIT2" in out and ("TALB" in out or pos > 20000):
            break
        pos = body_start + size
    return out


def episode_files():
    items = []
    for path in glob.glob(os.path.join(INDEX_DIR, "*", "*", "*.json")):
        parts = path.replace("\\", "/").split("/")
        items.append((parts[-1][:-5], parts[-2], parts[-3]))           # hash, show, category
    return items


def fetch_one(s3, hash_, show, category):
    key = f"raw_audio/{category}/{show}/{hash_}.mp3"
    try:
        data = s3.get_object(Bucket=BUCKET, Key=key, Range=f"bytes=0-{RANGE_BYTES - 1}")["Body"].read()
    except Exception as exc:
        return hash_, show, "", "", f"{exc.__class__.__name__}"
    tags = read_id3_text(data)
    title = (tags.get("TIT2") or "").strip()
    album = (tags.get("TALB") or "").strip()
    year = (tags.get("TDRC") or tags.get("TYER") or "")[:4]
    if not title:
        return hash_, show, "", year, "no title tag"
    return hash_, show, title, year, ""


def load_done():
    done = {}
    if os.path.exists(OUT_CSV):
        with open(OUT_CSV, encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                done[r["episode_id"]] = r
    return done


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="write the titles into podblendz.db")
    args = ap.parse_args()

    import boto3
    s3 = boto3.client("s3")
    files = episode_files()
    done = load_done()
    todo = [f for f in files if f[0] not in done]
    print(f"Episodes in your search index: {len(files)} | already fetched: {len(done)} | to fetch: {len(todo)}")

    if todo:
        new_rows, problems = [], {}
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = [pool.submit(fetch_one, s3, h, s, c) for h, s, c in todo]
            for n, fut in enumerate(as_completed(futures), 1):
                h, show, title, year, err = fut.result()
                new_rows.append({"episode_id": h, "show": show, "title": title, "year": year, "problem": err})
                if err:
                    problems[err] = problems.get(err, 0) + 1
                if n % 200 == 0:
                    print(f"  ...{n}/{len(todo)}")
        write_header = not os.path.exists(OUT_CSV)
        with open(OUT_CSV, "a", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["episode_id", "show", "title", "year", "problem"])
            if write_header:
                w.writeheader()
            w.writerows(new_rows)
        done = load_done()
        if problems:
            print("Problems:", problems)

    good = [r for r in done.values() if r["title"]]
    print(f"\nTitles found: {len(good)} of {len(done)}")
    per_show = {}
    for r in done.values():
        s = per_show.setdefault(r["show"], [0, 0])
        s[1] += 1
        s[0] += 1 if r["title"] else 0
    for show, (ok, total) in sorted(per_show.items()):
        print(f"  {show:35s} {ok:4d} / {total}")
    print("\nSamples:")
    for r in good[:8]:
        print(f"  {r['show']:18s} {r['title'][:80]}")

    if not args.apply:
        print("\nREAD ONLY - nothing was written to the database. Add --apply to do that.")
        return 0

    backup = DB + ".before-titles"
    if not os.path.exists(backup):
        shutil.copy2(DB, backup)
        print(f"\nBackup saved: {backup}")
    con = sqlite3.connect(DB)
    cur = con.cursor()
    changed = 0
    for r in good:
        cur.execute("UPDATE episodes SET title = ? WHERE id = ? AND (title IS NULL OR title = '' OR title = id)",
                    (r["title"], r["episode_id"]))
        changed += cur.rowcount
    con.commit()
    con.close()
    print(f"Database updated: {changed} episode title(s) filled in.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
