"""
backfill_titles.py  -  fill in missing episode titles from the tags inside your audio files.

Why: the database stores each episode's title as its id code, so blends built from most shows
have no episode list.  The real title is tagged inside each MP3 and is read with a few small
downloads from S3 (not the whole file).

  python backfill_titles.py            READS ONLY.  Fetches titles, saves episode_titles.csv, shows a summary.
  python backfill_titles.py --apply    ALSO writes them into podblendz.db (a backup copy is made first).

It only covers episodes in your search index (the chunked_segments folder), because those are the
only ones a blend can use.  Safe to stop and run again: episodes that already have a title are
skipped, and the ones that failed are tried again.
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
FIRST_READ = 262144
HOP_READ = 8192
MAX_REQUESTS = 14
WORKERS = 8
SMALL_FRAME = 1_000_000          # text frames are tiny; anything bigger is skipped over, not downloaded

TITLE_IDS = ("TIT2", "TT2")
ALBUM_IDS = ("TALB", "TAL")
YEAR_IDS = ("TDRC", "TYER", "TYE")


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


class Reader:
    """Reads bytes of a file by position, downloading only what is needed."""

    def __init__(self, get_range):
        self.get_range = get_range
        self.start, self.buf, self.requests = 0, b"", 0

    def read(self, pos, n, want=None):
        if self.start <= pos and pos + n <= self.start + len(self.buf):
            return self.buf[pos - self.start:pos - self.start + n]
        if self.requests >= MAX_REQUESTS:
            return b""
        self.requests += 1
        size = max(n, want or HOP_READ)
        data = self.get_range(pos, size)
        self.start, self.buf = pos, data
        return data[:n] if len(data) >= n else b""


def read_id3_text(get_range):
    """Title, album and year from the ID3v2 tag at the start of an MP3 (v2.2, v2.3 and v2.4)."""
    r = Reader(get_range)
    head = r.read(0, 10, FIRST_READ)
    out = {}
    if len(head) < 10 or head[:3] != b"ID3":
        return out
    major, flags = head[3], head[5]
    if major not in (2, 3, 4):
        return out
    tag_end = 10 + ((head[6] << 21) | (head[7] << 14) | (head[8] << 7) | head[9])
    pos = 10
    if major >= 3 and flags & 0x40:                                     # extended header
        ext = r.read(pos, 4)
        if len(ext) < 4:
            return out
        pos += ((ext[0] << 21) | (ext[1] << 14) | (ext[2] << 7) | ext[3]) if major == 4 else struct.unpack(">I", ext)[0] + 4
    id_len, hdr_len = (3, 6) if major == 2 else (4, 10)

    while pos + hdr_len <= tag_end:
        h = r.read(pos, hdr_len)
        if len(h) < hdr_len or h[0] == 0:
            break
        fid = h[:id_len].decode("latin-1", "replace")
        sz = h[id_len:id_len + (3 if major == 2 else 4)]
        if major == 2:
            size = (sz[0] << 16) | (sz[1] << 8) | sz[2]
        elif major == 4:
            size = (sz[0] << 21) | (sz[1] << 14) | (sz[2] << 7) | sz[3]
        else:
            size = struct.unpack(">I", sz)[0]
        body = pos + hdr_len
        if size <= 0 or body + size > tag_end + 1:
            break
        if fid in TITLE_IDS + ALBUM_IDS + YEAR_IDS and size <= SMALL_FRAME:
            data = r.read(body, size, size)
            if len(data) == size:
                text = _decode(data)
                if fid in TITLE_IDS:
                    out["TIT2"] = text
                elif fid in ALBUM_IDS:
                    out["TALB"] = text
                elif "TDRC" not in out:
                    out["TDRC"] = text
        if "TIT2" in out:
            break
        pos = body + size                                                # skip frames we do not need (cover art)
    return out


def episode_files():
    items = []
    for path in glob.glob(os.path.join(INDEX_DIR, "*", "*", "*.json")):
        parts = path.replace("\\", "/").split("/")
        items.append((parts[-1][:-5], parts[-2], parts[-3]))             # hash, show, category
    return items


_key_map = None


def key_for(s3, hash_, show, category):
    """Where the audio really is.  Normally raw_audio/<category>/<show>/<hash>.mp3; otherwise look it up."""
    global _key_map
    guess = f"raw_audio/{category}/{show}/{hash_}.mp3"
    return guess


def build_key_map(s3):
    keys = {}
    pager = s3.get_paginator("list_objects_v2")
    for page in pager.paginate(Bucket=BUCKET, Prefix="raw_audio/"):
        for obj in page.get("Contents", []):
            name = obj["Key"].rsplit("/", 1)[-1]
            if name.endswith(".mp3"):
                keys[name[:-4]] = obj["Key"]
    return keys


def fetch_one(s3, hash_, show, category, key=None):
    key = key or f"raw_audio/{category}/{show}/{hash_}.mp3"

    def get_range(start, length):
        try:
            return s3.get_object(Bucket=BUCKET, Key=key, Range=f"bytes={start}-{start + length - 1}")["Body"].read()
        except Exception as exc:
            if exc.__class__.__name__ in ("InvalidRange",):
                return b""
            raise

    try:
        tags = read_id3_text(get_range)
    except Exception as exc:
        return {"episode_id": hash_, "show": show, "title": "", "year": "", "problem": exc.__class__.__name__}
    title = (tags.get("TIT2") or "").strip()
    year = (tags.get("TDRC") or "")[:4]
    return {"episode_id": hash_, "show": show, "title": title, "year": year,
            "problem": "" if title else "no title tag"}


def load_done():
    done = {}
    if os.path.exists(OUT_CSV):
        with open(OUT_CSV, encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                done[r["episode_id"]] = r
    return done


def save_done(done):
    with open(OUT_CSV, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["episode_id", "show", "title", "year", "problem"])
        w.writeheader()
        w.writerows(done.values())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="write the titles into podblendz.db")
    ap.add_argument("--retry", action="store_true", help="look again at files that had no title tag")
    args = ap.parse_args()

    import boto3
    s3 = boto3.client("s3", config=boto3.session.Config(max_pool_connections=WORKERS * 2))
    files = episode_files()
    done = load_done()
    todo = [f for f in files if f[0] not in done
            or (not done[f[0]]["title"] and (args.retry or done[f[0]]["problem"] != "no title tag"))]
    print(f"Episodes in your search index: {len(files)} | with a title already: "
          f"{sum(1 for r in done.values() if r['title'])} | to fetch or retry: {len(todo)}")

    if todo:
        key_map = None
        results, problems = {}, {}
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = {pool.submit(fetch_one, s3, h, s, c): (h, s, c) for h, s, c in todo}
            for n, fut in enumerate(as_completed(futures), 1):
                row = fut.result()
                results[row["episode_id"]] = row
                if n % 200 == 0:
                    print(f"  ...{n}/{len(todo)}")

        missing = [futures[f] for f in futures if results[futures[f][0]]["problem"] in ("ClientError", "NoSuchKey")]
        if missing:
            print(f"{len(missing)} file(s) are not where the index says. Listing the bucket to find them...")
            key_map = build_key_map(s3)
            print(f"  found {len(key_map)} audio files in the bucket")
            with ThreadPoolExecutor(max_workers=WORKERS) as pool:
                futs = []
                for h, s, c in missing:
                    if h in key_map:
                        futs.append(pool.submit(fetch_one, s3, h, s, c, key_map[h]))
                    else:
                        results[h]["problem"] = "audio file not found in bucket"
                for fut in as_completed(futs):
                    row = fut.result()
                    results[row["episode_id"]] = row

        for row in results.values():
            done[row["episode_id"]] = row
            if row["problem"]:
                problems[row["problem"]] = problems.get(row["problem"], 0) + 1
        save_done(done)
        if problems:
            print("Still without a title:", problems)

    # second source: titles already listed in episodes_truth.csv (the blend builder reads this too)
    truth = {}
    csv_path = os.environ.get("PODBLENDZ_EPISODES_CSV", "episodes_truth.csv")
    if os.path.exists(csv_path):
        with open(csv_path, encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                if (r.get("title") or "").strip():
                    truth[r["episode_hash"]] = r["title"].strip()
    from_csv = 0
    for r in done.values():
        if not r["title"] and r["episode_id"] in truth:
            r["title"], r["problem"] = truth[r["episode_id"]], ""
            from_csv += 1
    save_done(done)
    if from_csv:
        print(f"\n{from_csv} more title(s) came from episodes_truth.csv")

    good = [r for r in done.values() if r["title"]]
    print(f"\nTitles found: {len(good)} of {len(done)}")
    per_show = {}
    for r in done.values():
        s = per_show.setdefault(r["show"], [0, 0])
        s[1] += 1
        s[0] += 1 if r["title"] else 0
    for show, (ok, total) in sorted(per_show.items()):
        flag = "" if ok == total else "   <-- short"
        print(f"  {show:35s} {ok:4d} / {total}{flag}")
    print("\nSamples (first from each of a few shows):")
    shown = set()
    for r in good:
        if r["show"] in ("diary_of_a_ceo", "ologies", "lex_fridman", "hidden_brain", "huberman_lab", "science_vs") and r["show"] not in shown:
            shown.add(r["show"])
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
