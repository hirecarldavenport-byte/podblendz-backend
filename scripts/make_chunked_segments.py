"""
make_chunked_segments.py

Turns RunPod transcripts (segments) into the chunked_segments files the search index uses:
    chunked_segments/<category>/<podcast>/<episode_id>.json
Each chunk joins neighbouring segments into about 30-60 seconds of speech.

    python scripts\\make_chunked_segments.py transcripts\\creating_a_life_worth_living --dry-run
    python scripts\\make_chunked_segments.py transcripts\\creating_a_life_worth_living
"""

import argparse
import re
import json
import sys
from pathlib import Path

OUT_DIR = Path("chunked_segments")
TARGET_SECONDS = 35      # close a chunk once it reaches this length...
MAX_SECONDS = 60         # ...and never let one run past this


def build_chunks(segments, meta):
    chunks, cur = [], []

    def close():
        if not cur:
            return
        start, end = float(cur[0]["start"]), float(cur[-1]["end"])
        chunks.append({
            "start": round(start, 2),
            "end": round(end, 2),
            "duration": round(end - start, 2),
            "text": " ".join((s.get("text") or "").strip() for s in cur).strip(),
            "segment_count": len(cur),
            "episode_id": meta["episode_id"],
            "episode_title": meta.get("title"),
            "episode_description": None,
            "podcast": meta["podcast"],
            "category": meta["category"],
            "published": meta.get("published_at"),
        })
        cur.clear()

    for seg in segments:
        if seg.get("start") is None or seg.get("end") is None:
            continue
        if cur and float(seg["end"]) - float(cur[0]["start"]) > MAX_SECONDS:
            close()
        cur.append(seg)
        # close at the first sentence end after the target length, not mid-sentence
        if (float(cur[-1]["end"]) - float(cur[0]["start"]) >= TARGET_SECONDS
                and re.search(r"[.?!][\"')\]]*\s*$", (seg.get("text") or "").strip())):
            close()
    close()
    return chunks


def main():
    p = argparse.ArgumentParser()
    p.add_argument("folder", help="folder of RunPod transcript .json files")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    files = sorted(Path(args.folder).glob("*.json"))
    if not files:
        print(f"❌ No .json files in {args.folder}")
        return 1

    for file in files:
        data = json.loads(file.read_text(encoding="utf-8"))
        missing = [k for k in ("episode_id", "podcast", "category", "audio_s3_key", "segments") if not data.get(k)]
        if missing:
            print(f"⚠️ {file.name}: missing {missing}. Skipped.")
            continue
        chunks = build_chunks(data["segments"], data)
        out = OUT_DIR / data["category"] / data["podcast"] / f"{data['episode_id']}.json"
        record = {k: data.get(k) for k in ("episode_id", "podcast", "category", "audio_s3_key", "model",
                                           "language", "segment_count", "segments", "created_at")}
        record.update({
            "title": data.get("title"),
            "published_at": data.get("published_at"),
            "chunks": chunks,
            "chunk_count": len(chunks),
            "original_segment_count": len(data["segments"]),
        })
        avg = sum(c["duration"] for c in chunks) / len(chunks) if chunks else 0
        print(f"{'[DRY] ' if args.dry_run else ''}{data.get('title')}: {len(chunks)} chunks "
              f"(avg {avg:.0f}s) → {out}")
        if not args.dry_run:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
