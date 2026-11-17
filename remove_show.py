"""
remove_show.py  -  take a show out of PodBlendz, then rebuild what it was in.

Use it when a prospect says "take me down", a creator leaves, or a sample you
built for a prospect should come off the site.

  python remove_show.py kevonstage                 DRY RUN: lists what would change. Changes nothing.
  python remove_show.py kevonstage --apply         does it (asks you to confirm first)
  python remove_show.py kevonstage --apply --no-rebuild
                                                   take it down but do not make replacement blends
  python remove_show.py --restore kevonstage       lets the show be used in blends again

What --apply does, in this order:
  1. adds the show to excluded_shows.txt, so no new blend can use it
  2. for every published blend that includes the show:
       a. deletes it from the live site (needs the delete route on the server)
       b. deletes its audio file from S3
       c. deletes it from the local database
       d. builds a replacement blend on the same question, WITHOUT the show.
          If there are not enough other shows on that topic, it says so and
          leaves that question without a blend.
  3. writes removal_log.json so you have a record of what was done

Nothing is deleted if the live site refuses the first delete.
"""

import argparse
import json
import logging
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone

import requests

from blend_helpers import base_title, canonical_creator

log = logging.getLogger("remove_show")

API = os.environ.get("PODBLENDZ_API", "https://api.podblendz.com").rstrip("/")
DB_PATH = "podblendz.db"
AUDIO_BUCKET = os.environ.get("PODBLENDZ_AUDIO_BUCKET", "podblendz-episode-audio")
EXCLUDE_FILE = "excluded_shows.txt"
LOG_FILE = "removal_log.json"
LOCAL_TABLES = ["blend_creators", "blend_podcasts", "blend_episodes", "blend_topics"]


# ---------------------------------------------------------------- helpers

def api_key():
    key = os.environ.get("PODBLENDZ_API_KEY", "").strip()
    return None if not key or key == "change-me" else key


def read_excluded():
    try:
        with open(EXCLUDE_FILE, encoding="utf-8") as f:
            return [ln.rstrip("\n") for ln in f]
    except FileNotFoundError:
        return []


def excluded_slugs():
    out = set()
    for line in read_excluded():
        slug = canonical_creator(line.split("#", 1)[0].strip())
        if slug:
            out.add(slug)
    return out


def add_excluded(slugs):
    have = excluded_slugs()
    new = [s for s in slugs if s not in have]
    if not new:
        return []
    with open(EXCLUDE_FILE, "a", encoding="utf-8") as f:
        stamp = datetime.now().strftime("%Y-%m-%d")
        for s in new:
            f.write(f"{s}   # removed {stamp}\n")
    return new


def remove_excluded(slugs):
    kept, gone = [], []
    for line in read_excluded():
        slug = canonical_creator(line.split("#", 1)[0].strip())
        (gone if slug in slugs else kept).append(line)
    with open(EXCLUDE_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(kept) + ("\n" if kept else ""))
    return gone


def live_blends():
    r = requests.get(f"{API}/blends", timeout=30)
    r.raise_for_status()
    data = r.json()
    return data if isinstance(data, list) else data.get("blends", [])


def creators_of(blend):
    return {canonical_creator(c) for c in (blend.get("creators") or []) if canonical_creator(c)}


def find_matches(blends, needle):
    """Which shows and which blends match.  A partial name is fine
    ('kevonstage' finds 'kevonstage_not_my_best_moment')."""
    want = canonical_creator(needle)
    shows, hits = set(), []
    for b in blends:
        found = {c for c in creators_of(b) if want and (c == want or want in c)}
        if found:
            shows |= found
            hits.append(b)
    return sorted(shows), hits


def question_of(blend):
    q = blend.get("query")
    if q:
        return q.strip()
    try:
        r = requests.get(f"{API}/blend/{blend['id']}", timeout=30)
        if r.ok and r.json().get("query"):
            return r.json()["query"].strip()
    except Exception:
        pass
    return base_title(blend.get("title", ""))


# ---------------------------------------------------------------- the steps

def delete_on_server(blend_id, key):
    r = requests.delete(f"{API}/blend/{blend_id}", headers={"x-api-key": key}, timeout=30)
    if r.ok or r.status_code == 404:
        # 404 here can mean "already gone" or "the server has no delete route".
        # The caller checks the blend list afterwards to tell them apart.
        return r.status_code, r.text[:200]
    return r.status_code, r.text[:200]


def still_listed(blend_id):
    try:
        return any(b.get("id") == blend_id for b in live_blends())
    except Exception:
        return True


def delete_audio(blend_id):
    try:
        import boto3
        boto3.client("s3").delete_object(Bucket=AUDIO_BUCKET, Key=f"blends/{blend_id}/final.mp3")
        return "deleted"
    except Exception as exc:
        return f"NOT deleted ({exc.__class__.__name__}: {str(exc)[:120]})"


def delete_local(blend_id):
    if not os.path.exists(DB_PATH):
        return f"{DB_PATH} not found here"
    removed = 0
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.cursor()
        tables = {r[0] for r in cur.execute("select name from sqlite_master where type='table'")}
        for t in LOCAL_TABLES:
            if t in tables:
                removed += cur.execute(f"delete from {t} where blend_id = ?", (blend_id,)).rowcount
        if "blends" in tables:
            removed += cur.execute("delete from blends where id = ?", (blend_id,)).rowcount
        conn.commit()
    return f"{removed} row(s) deleted"


def rebuild(question):
    """Run the normal generator.  Exit codes: 0 ok, 4 not enough shows."""
    proc = subprocess.run([sys.executable, "generate_blend.py", question],
                          capture_output=True, text=True)
    tail = (proc.stdout + proc.stderr).strip().splitlines()[-6:]
    return proc.returncode, "\n".join(tail)


# ---------------------------------------------------------------- main

def main(argv=None):
    p = argparse.ArgumentParser(description="Take a show out of PodBlendz and rebuild its blends.")
    p.add_argument("show", help="the show's name or part of it, e.g. kevonstage")
    p.add_argument("--apply", action="store_true", help="really do it (default is a dry run)")
    p.add_argument("--no-rebuild", action="store_true", help="take it down but make no replacements")
    p.add_argument("--restore", action="store_true", help="allow this show in blends again")
    p.add_argument("--yes", action="store_true", help="skip the confirmation question")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    if args.restore:
        gone = remove_excluded({canonical_creator(args.show)} | {
            s for s in excluded_slugs() if canonical_creator(args.show) in s})
        print("Removed from the exclusion list:" if gone else "Not on the exclusion list.")
        for g in gone:
            print("  ", g.strip())
        return 0

    try:
        blends = live_blends()
    except Exception as exc:
        print(f"Could not read the live blend list ({exc}). Nothing was changed.")
        return 1

    shows, hits = find_matches(blends, args.show)
    if not hits:
        print(f'No published blend includes a show matching "{args.show}". Nothing to do.')
        already = [s for s in excluded_slugs() if canonical_creator(args.show) in s]
        if already:
            print("(It is already on the exclusion list: " + ", ".join(already) + ")")
        return 0

    print(f'\nShows that match "{args.show}": {", ".join(shows)}')
    print(f"Published blends that include them: {len(hits)}\n")
    for b in hits:
        others = sorted(creators_of(b) - set(shows))
        print(f'  - {base_title(b.get("title", ""))}')
        print(f'      id {b.get("id")} | {len(others)} other show(s) would remain')
    print()

    if not args.apply:
        print("DRY RUN: nothing was changed. Add --apply to do it.")
        return 0

    key = api_key()
    if not key:
        print("Set PODBLENDZ_API_KEY first (the same key generate_blend.py uses).")
        return 1

    if not args.yes:
        answer = input(f'Type the word REMOVE to take {", ".join(shows)} out of {len(hits)} blend(s): ')
        if answer.strip() != "REMOVE":
            print("Cancelled. Nothing was changed.")
            return 0

    report = {"when": datetime.now(timezone.utc).isoformat(), "shows": shows, "blends": []}

    added = add_excluded(shows)
    print("Added to excluded_shows.txt:" if added else "Already on excluded_shows.txt.", ", ".join(added))

    for n, b in enumerate(hits):
        bid, question = b["id"], question_of(b)
        entry = {"id": bid, "question": question}
        print(f'\n[{n + 1}/{len(hits)}] {question}')

        status, body = delete_on_server(bid, key)
        if status >= 400 or still_listed(bid):
            entry["server"] = f"NOT deleted (HTTP {status} {body})"
            print("   The live site did NOT remove it:", entry["server"])
            if n == 0:
                print("\nStopping here. Nothing else was deleted. The server probably needs its delete route "
                      "added first. The show is already excluded from NEW blends.")
                report["blends"].append(entry)
                break
            report["blends"].append(entry)
            continue
        entry["server"] = "deleted"
        entry["audio"] = delete_audio(bid)
        entry["local"] = delete_local(bid)
        print("   site: deleted | audio:", entry["audio"], "| local:", entry["local"])

        if args.no_rebuild:
            entry["rebuild"] = "skipped"
        else:
            code, tail = rebuild(question)
            entry["rebuild"] = {0: "rebuilt without the show",
                                4: "NOT rebuilt: not enough other shows on this topic"}.get(
                code, f"FAILED (exit {code})")
            print("   rebuild:", entry["rebuild"])
            if code not in (0, 4):
                print("   " + tail.replace("\n", "\n   "))
        report["blends"].append(entry)

    with open(LOG_FILE, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    print(f"\nDone. A record was saved to {LOG_FILE}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
