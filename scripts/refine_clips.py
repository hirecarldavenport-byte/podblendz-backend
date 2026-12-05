"""
scripts/refine_clips.py

Re-cuts each selected clip so it holds one complete thought: it starts where the
speaker begins the point and ends where the point is finished.

How: for each clip, the full transcript around it (about 45 s either side) is shown
to GPT as numbered sentences, and it picks the first and last line of the complete
thought. The answer is checked (in range, 15-90 s, overlaps the original); if it
fails, the clip is snapped to the nearest sentence ends instead.

Transcripts come from chunked_segments/<category>/<podcast>/<episode_id>.json
(their "segments" list), found from the clip's raw_audio path.
"""

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

log = logging.getLogger("refine_clips")

CHUNK_DIR = Path("chunked_segments")
CONTEXT_SECONDS = 45
MIN_SECONDS = 15
MAX_SECONDS = 75
WORKERS = 8
_AUDIO_RE = re.compile(r"raw_audio/([^/]+)/([^/]+)/([^/?#]+)\.mp3")
_END_RE = re.compile(r"[.?!][\"')\]]*\s*$")
_cache = {}


def transcript_for(clip):
    for field in ("source_file", "audio_file"):
        m = _AUDIO_RE.search(str(clip.get(field) or ""))
        if m:
            path = CHUNK_DIR / m.group(1) / m.group(2) / f"{m.group(3)}.json"
            if path not in _cache:
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    segs = [s for s in data.get("segments") or []
                            if s.get("start") is not None and s.get("end") is not None
                            and (s.get("text") or "").strip()]
                    _cache[path] = sorted(segs, key=lambda s: float(s["start"]))
                except Exception:
                    _cache[path] = []
            return _cache[path]
    return []


def ends_sentence(text):
    return bool(_END_RE.search((text or "").strip()))


def snap(segs, start, end):
    """Fallback: widen to whole sentences around the original clip."""
    i = next((k for k, s in enumerate(segs) if float(s["end"]) > start), 0)
    while i > 0 and not ends_sentence(segs[i - 1]["text"]) and start - float(segs[i - 1]["start"]) < 20:
        i -= 1
    j = next((k for k, s in enumerate(segs) if float(s["end"]) >= end), len(segs) - 1)
    while j < len(segs) - 1 and not ends_sentence(segs[j]["text"]) and float(segs[j]["end"]) - end < 20:
        j += 1
    return i, j


def pick_with_gpt(ask, query, window, offset):
    lines = "\n".join(f"[{k}] {s['text'].strip()}" for k, s in enumerate(window))
    prompt = f"""You are editing a podcast clip for a show about this question:
{query}

Here is the transcript around the clip, one numbered line per sentence:
{lines}

Choose the first and last line of ONE complete thought on the question:
- start where the speaker begins making the point (not mid-sentence, not on "and", "so", "but" unless it starts the point)
- end where the point is finished, on a complete sentence (not trailing off, not starting a new topic)
- it should make sense on its own to someone who missed the conversation
- aim for 20 to 50 seconds; shorter is better if the thought is complete

Reply with JSON only: {{"first": <number>, "last": <number>}}"""
    raw = ask(prompt)
    m = re.search(r"\{.*\}", raw or "", re.DOTALL)
    if not m:
        return None
    data = json.loads(m.group())
    a, b = int(data["first"]), int(data["last"])
    if not (0 <= a <= b < len(window)):
        return None
    return offset + a, offset + b


def refine_one(ask, query, clip):
    segs = transcript_for(clip)
    if not segs:
        return clip
    start, end = float(clip["start"]), float(clip["end"])
    lo = next((k for k, s in enumerate(segs) if float(s["end"]) >= start - CONTEXT_SECONDS), 0)
    hi = max([k for k, s in enumerate(segs) if float(s["start"]) <= end + CONTEXT_SECONDS] or [len(segs) - 1])
    window = segs[lo:hi + 1]

    picked, how = None, "gpt"
    try:
        picked = pick_with_gpt(ask, query, window, lo)
    except Exception as exc:
        log.debug("GPT pick failed: %s", exc)
    if picked:
        a, b = picked
        new_s, new_e = float(segs[a]["start"]), float(segs[b]["end"])
        if not (MIN_SECONDS <= new_e - new_s <= MAX_SECONDS) or new_e < start or new_s > end:
            picked = None
    if not picked:
        how = "snap"
        a, b = snap(segs, start, end)
        # keep a snapped clip inside the length limits
        while b > a and float(segs[b]["end"]) - float(segs[a]["start"]) > MAX_SECONDS:
            b -= 1

    out = dict(clip)
    out["start"] = round(float(segs[a]["start"]), 2)
    out["end"] = round(float(segs[b]["end"]), 2)
    out["text"] = " ".join(s["text"].strip() for s in segs[a:b + 1])
    out["refined"] = how
    return out


def refine_selected(query, selected, ask):
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        refined = list(pool.map(lambda c: refine_one(ask, query, c), selected))

    # two refined clips from one episode can now overlap; keep the first
    kept = []
    for clip in refined:
        same = [k for k in kept if (k.get("source_file") or k.get("audio_file")) ==
                (clip.get("source_file") or clip.get("audio_file"))]
        if any(min(clip["end"], k["end"]) - max(clip["start"], k["start"]) > 2 for k in same):
            continue
        kept.append(clip)

    counts = {}
    for c in kept:
        counts[c.get("refined") or "unchanged"] = counts.get(c.get("refined") or "unchanged", 0) + 1
    log.info("Refined clip edges: %s (dropped %d overlap)", counts, len(refined) - len(kept))
    return kept
