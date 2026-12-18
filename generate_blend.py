"""
generate_blend.py  (replaces Test_full_pipeline.py)

Usage, from the project root:

    python generate_blend.py "How does sleep affect memory?"
    python generate_blend.py "How does sleep affect memory?" --force
    python generate_blend.py "Some topic" --skip-publish
    python generate_blend.py "Some topic" --check-claims   (checks statements, saves a report)
    python generate_blend.py --republish media/<blend id>_metadata.json

Needs the PODBLENDZ_API_KEY environment variable to publish.
"""

import argparse
import asyncio
import csv
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone

import edge_tts          # TODO: unofficial service; move to Azure Speech for commercial use
import requests
from openai import OpenAI
from pydub import AudioSegment

from podpal.audio.builder import AudioBuilder, ClipRange, AudioOptions
from podpal.db.database import SessionLocal
from podpal.db.blend_store import create_blend

from blend_helpers import (
    BOARDS,
    base_title,
    canonical_creator,
    classify_board,
    creator_from_path,
    dedupe_episodes,
    normalize_query,
)

log = logging.getLogger("generate_blend")

PUBLISH_URL = os.environ.get("PODBLENDZ_PUBLISH_URL", "https://api.podblendz.com/publish-blend")
BLENDS_URL = os.environ.get("PODBLENDZ_BLENDS_URL", "https://api.podblendz.com/blends")
DB_PATH = "podblendz.db"
AUDIO_BUCKET = os.environ.get("PODBLENDZ_AUDIO_BUCKET", "podblendz-episode-audio")
VOICE = "en-US-AndrewMultilingualNeural"   # chosen Dec 2026; same voice exists in official Azure Speech

LEAD_PADDING_MS = 4000
TRAIL_PADDING_MS = 12000
MIN_CLIP_MS = 15000
REFINED_LEAD_MS = 250        # refined clips start on a sentence; a breath before it
REFINED_TRAIL_MS = 700       # ...and end on one; let the last word ring out
MAX_SEGMENTS = 65
MERGE_GAP_MS = 3000          # clips from one episode join only if this close together
WARN_MINUTES = 20

_client = None


def client():
    global _client
    if _client is None:
        _client = OpenAI()
    return _client


def chat(prompt):
    response = client().chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": prompt}],
    )
    return (response.choices[0].message.content or "").strip()


# ---------------------------------------------------------------------------
# Audio pieces
# ---------------------------------------------------------------------------

async def _tts_to_file(text, path):
    await edge_tts.Communicate(text=text, voice=VOICE).save(path)


TTS_STATS = {"ok": 0, "failed": 0}


TTS_RETRIES = 5              # the free voice service drops requests now and then
# If the main voice keeps failing, try the same speaker's standard (non-multilingual)
# version, which runs on a different, steadier back end and sounds nearly identical.
FALLBACK_VOICES = ["en-US-AndrewNeural"]


async def _tts_with_voice(text, path, voice):
    await edge_tts.Communicate(text=text, voice=voice).save(path)


def generate_tts(text, path):
    last = None
    plan = [(VOICE, a) for a in range(1, TTS_RETRIES + 1)] + \
           [(v, a) for v in FALLBACK_VOICES for a in (1, 2, 3)]
    for voice, attempt in plan:
        try:
            asyncio.run(_tts_with_voice(text, path, voice))
            if os.path.exists(path) and os.path.getsize(path) > 0:
                TTS_STATS["ok"] += 1
                if voice != VOICE:
                    log.info("Narration recorded with backup voice %s", voice)
                elif attempt > 1:
                    log.info("Narration recorded on try %d", attempt)
                return path
        except Exception as exc:
            last = exc
        time.sleep(2 * attempt)          # back off: 2 s, 4 s, 6 s...
    TTS_STATS["failed"] += 1
    log.warning("Narration could not be recorded after %d tries (%s: %s)", len(plan),
                type(last).__name__ if last else "empty file", str(last)[:120] if last else "")
    log.debug("TTS failure detail", exc_info=last is not None)
    return None


def create_silence(duration_ms, path):
    AudioSegment.silent(duration=duration_ms).export(path, format="mp3")
    return path


def media_path(suffix):
    return f"media/{uuid.uuid4()}_{suffix}.mp3"


# ---------------------------------------------------------------------------
# Narration text
# ---------------------------------------------------------------------------

def generate_intro(query):
    try:
        return chat(f"""
You are the host of PodBlendz.

Create a natural podcast intro.

Topic: {query}

Say:
- From PodBlendz...
- what this episode covers
- why it matters

Max 18 words.
""")
    except Exception:
        return f"From PodBlendz, this episode explores {query}. Enjoy."


SHOW_NAMES = {
    "huberman_lab": "Huberman Lab",
    "lex_fridman": "Lex Fridman",
    "lex_fridman_podcast": "Lex Fridman",
    "hidden_brain": "Hidden Brain",
    "ted_talks_daily": "TED Talks Daily",
    "diary_of_a_ceo": "The Diary of a CEO",
    "science_vs": "Science Vs",
    "short_wave": "NPR Short Wave",
    "dna_today": "DNA Today",
    "ologies": "Ologies",
    "creating_a_life_worth_living": "Creating a Life Worth Living",
}


def pretty_show(slug):
    return SHOW_NAMES.get(slug) or str(slug).replace("_", " ").title()


def shows_in_order(blend):
    """Contributing shows, in the order they first speak."""
    ordered = []
    for step in blend:
        if step.get("type") != "speaker":
            continue
        slug = canonical_creator(step.get("podcast_title")) or creator_from_path(step.get("audio_file"))
        if slug and slug not in ordered:
            ordered.append(slug)
    return ordered


def roster_line(slugs):
    """'You'll hear from A, B and C.' Built from real names, never invented."""
    names = [pretty_show(s) for s in slugs]
    if not names:
        return ""
    if len(names) == 1:
        return f"You'll hear from {names[0]}."
    return "You'll hear from " + ", ".join(names[:-1]) + f" and {names[-1]}."


def show_name_for(source_path):
    parts = str(source_path).replace("\\", "/").split("/")
    if len(parts) > 2:
        return pretty_show(canonical_creator(parts[-2]))
    return "this podcast"


def generate_source_narration(source_path, text, query):
    show_name = show_name_for(source_path)
    try:
        return chat(f"""
You are a professional podcast narrator introducing a podcast clip.

Topic: {query}
Podcast: {show_name}

Clip:
"{text}"

Write ONE sentence.
Mention the podcast name.
Summarize ONLY ideas clearly present in the clip.
Do NOT infer facts. Do not mention things not explicitly discussed.
The listener should understand what they are about to hear.
Max 15 words.
""")
    except Exception:
        return f"From {show_name}, this next perspective adds insight."


def pick_board_with_llm(query):
    """Used only when no keyword rule matched."""
    try:
        answer = chat(
            "Pick the single best board for this podcast topic.\n"
            f"Boards: {', '.join(BOARDS)}\n"
            f"Topic: {query}\n"
            "Reply with the board name only."
        ).strip().strip(".")
        for board in BOARDS:
            if answer.lower() == board.lower():
                return board
    except Exception:
        log.exception("Board lookup failed")
    return None


def choose_board(query):
    board = classify_board(query) or pick_board_with_llm(query)
    if not board:
        log.warning("Could not pick a board for %r; saving as Uncategorized", query)
        return "Uncategorized"
    return board


# ---------------------------------------------------------------------------
# Timeline
# ---------------------------------------------------------------------------

# Spoken at the end of every blend, after the closing takeaway.  Same words every time.
CLOSING_LINE = (
    "Liked what you heard? Go deeper: the full episodes, when available, are linked below. This was PodBlendz, where podcast knowledge comes together."
)


# ---------------------------------------------------------------------------
# Cold open: the blend starts with its strongest few seconds, a Partner's voice
# first when a Partner is in it, then one narrator line naming the show and the
# question.  The hook clip plays again later, in its place.
# ---------------------------------------------------------------------------

PARTNERS_FILE = os.environ.get("PODBLENDZ_PARTNERS_FILE", "partner_shows.txt")
HOOK_MIN_S = 7.0             # shortest hook worth playing
HOOK_MAX_S = 16.0            # longest; past this it stops being a hook
HOOK_LEAD_MS = 300           # a breath before a hook that starts mid-clip
HOOK_TRAIL_MS = 700          # let the last word ring out
HOOK_CANDIDATES = 12         # sentence runs offered to GPT to choose from
LAST_HOOK = {}               # what the last build_timeline used, saved in the metadata
HOOK_MIN_RELEVANCE = 60      # a Partner clip must score this to open a blend
ROTATION_MARGIN = 10         # hooks this close in strength count as a tie
ROTATION_DAYS = 30           # how far back "recent openings" looks
OPENINGS_LOG = os.environ.get("PODBLENDZ_OPENINGS_LOG", "media/openings_log.csv")

_HOOK_FILLER = {"the", "a", "an", "of", "and", "with", "podcast", "show"}


def _name_tokens(text):
    return {t for t in re.split(r"[^a-z0-9]+", str(text or "").lower()) if t and t not in _HOOK_FILLER}


def load_partners(path=PARTNERS_FILE):
    """Partner shows, one per line, optionally with a plan after a bar:
        As A Man Readeth | Growth
    Any spelling works ('as_a_man_readeth' too).  Lines starting with # are notes.
    Read fresh on every build.  The plan is used for reports, never to override the hook."""
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                if not line:
                    continue
                name, _, plan = line.partition("|")
                toks = _name_tokens(name)
                if toks:
                    out.append({"name": name.strip(), "tokens": toks, "plan": plan.strip() or "Free"})
    except FileNotFoundError:
        pass
    return out


def partner_of(step, partners):
    """The Partner a clip belongs to (every word of its name appears in the clip's
    show names or paths), or None."""
    if not partners:
        return None
    have = set()
    for k in ("podcast_id", "podcast_title", "audio_file", "source_file"):
        have |= _name_tokens(step.get(k))
    for p in partners:
        if p["tokens"] <= have:
            return p
    return None


def is_partner_step(step, partners):
    return partner_of(step, partners) is not None


def _sentences(text):
    parts = re.split(r"(?<=[.!?])\s+", " ".join(str(text or "").split()))
    return [p for p in parts if p]


def _hook_windows(step):
    """Runs of whole sentences whose estimated length is a good hook.
    Timing is estimated from the clip's speaking rate (words per second)."""
    sents = _sentences(step.get("text"))
    counts = [len(s.split()) for s in sents]
    total_words = sum(counts)
    dur = float(step["end"]) - float(step["start"])
    if not sents or total_words == 0 or dur <= 0:
        return [], 0.0
    wps = total_words / dur
    windows = []
    before = 0
    for i in range(len(sents)):
        words = 0
        for j in range(i, len(sents)):
            words += counts[j]
            secs = words / wps
            if secs > HOOK_MAX_S:
                break
            if secs >= HOOK_MIN_S:
                windows.append({"i": i, "j": j, "before": before, "words": words,
                                "text": " ".join(sents[i:j + 1])})
        before += counts[i]
    return windows, wps


def _ask_best_window(windows, query, show):
    """GPT picks the run most likely to keep someone listening.  Falls back to
    the first run (the clip's own opening, whose start time is exact)."""
    if len(windows) == 1:
        return windows[0]
    offered = windows[:HOOK_CANDIDATES]
    listing = "\n".join(f"{n + 1}. {w['text']}" for n, w in enumerate(offered))
    try:
        answer = chat(f"""
You are choosing the first few seconds of a podcast blend about: {query}
The speaker is from {show}. Here are possible openings, each a few sentences long:

{listing}

Pick the one that would make a listener most want to keep listening:
a surprising claim, a strong opinion, a vivid personal moment or a sharp question.
Avoid greetings, filler, setup, ads, and lines that only make sense with context.
Reply with the number only.
""")
        match = re.search(r"\d+", answer or "")
        if match and 1 <= int(match.group()) <= len(offered):
            return offered[int(match.group()) - 1]
    except Exception as exc:
        log.warning("Hook choice failed (%s); using the clip's opening", exc)
    return windows[0]


def _rate_hook(text, query):
    """0-100: how strongly these words would keep a new listener listening."""
    try:
        answer = chat(f"""
A podcast blend about "{query}" could open with this line:

"{text}"

Rate from 0 to 100 how strongly it would make a new listener keep listening
(surprising, specific, emotional or provocative scores high; generic, slow,
or needing context scores low). Reply with the number only.
""")
        match = re.search(r"\d{1,3}", answer or "")
        if match:
            return max(0, min(100, int(match.group())))
    except Exception as exc:
        log.warning("Hook rating failed (%s)", exc)
    return 50


# ---- openings log: who opened which blend, for rotation and Partner reports ----

def _log_rows():
    try:
        with open(OPENINGS_LOG, encoding="utf-8", newline="") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def recent_openings(show, days=ROTATION_DAYS):
    """How many published blends this show opened in the last `days` days."""
    cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
    n = 0
    for row in _log_rows():
        if row.get("show") != show:
            continue
        try:
            if datetime.fromisoformat(row.get("date", "")).timestamp() >= cutoff:
                n += 1
        except ValueError:
            continue
    return n


def record_opening(payload):
    """Add a published blend's opener to the log (once per blend)."""
    hook = payload.get("hook") or {}
    if not hook.get("show"):
        return
    blend_id = str(payload.get("id"))
    rows = _log_rows()
    if any(r.get("blend_id") == blend_id for r in rows):
        return
    new = not os.path.exists(OPENINGS_LOG)
    try:
        with open(OPENINGS_LOG, "a", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["date", "blend_id", "show", "partner", "plan", "featured", "how", "title"])
            w.writerow([datetime.now(timezone.utc).isoformat(timespec="seconds"), blend_id,
                        hook.get("show"), "yes" if hook.get("partner") else "no", hook.get("plan") or "",
                        "yes" if hook.get("featured") else "no", hook.get("how") or "",
                        payload.get("title") or ""])
        log.info("Opening logged: %s opened %s", hook.get("show"), payload.get("title"))
    except OSError as exc:
        log.warning("Could not write %s (%s)", OPENINGS_LOG, exc)


def _hook_from(step, query, show):
    """Best sentence run of one clip, with its start and end in milliseconds."""
    windows, wps = _hook_windows(step)
    if not windows:
        return None
    w = _ask_best_window(windows, query, show)
    start_s, end_s = float(step["start"]), float(step["end"])
    t0 = start_s + w["before"] / wps
    t1 = start_s + (w["before"] + w["words"]) / wps
    exact_start = w["i"] == 0 and step.get("refined")
    lead = REFINED_LEAD_MS if exact_start else HOOK_LEAD_MS
    return {
        "clip_id": step["audio_file"],
        "start_ms": max(0, int(t0 * 1000) - lead),
        "end_ms": int(min(t1, end_s) * 1000) + HOOK_TRAIL_MS,
        "text": w["text"],
        "show": show,
    }


def pick_hook(blend, query, partners=None, featured=None):
    """Who opens the blend, and with which seconds.

    1. A featured show (--feature) opens its own featured blend.
    2. Otherwise each Partner in the blend whose clip clears HOOK_MIN_RELEVANCE puts
       forward its best line; the strongest line wins, and when two are within
       ROTATION_MARGIN points, the Partner with fewer recent openings goes first.
       Paying more does not override this: plans buy featured blends instead.
    3. No Partner qualifies: the best line among the most relevant clips opens.
    Returns the hook plus `also`, the other Partners in the blend (named after it)."""
    partners = list(partners or [])
    speakers = [s for s in blend if s.get("type") == "speaker" and s.get("text")
                and s.get("audio_file") and s.get("start") is not None and s.get("end") is not None]
    if not speakers:
        return None

    def show_of(step):
        return pretty_show(canonical_creator(step.get("podcast_title")) or creator_from_path(step.get("audio_file")))

    # every Partner present, best clip first
    best_by_partner = {}
    for s in sorted(speakers, key=lambda s: s.get("relevance") or 0, reverse=True):
        p = partner_of(s, partners)
        if p and p["name"] not in best_by_partner:
            best_by_partner[p["name"]] = (p, s)

    # 1. featured blend: the featured show opens
    if featured:
        ftoks = [{"name": f, "tokens": _name_tokens(f), "plan": ""} for f in featured if _name_tokens(f)]
        fsteps = sorted([s for s in speakers if partner_of(s, ftoks)],
                        key=lambda s: s.get("relevance") or 0, reverse=True)
        for step in fsteps[:3]:
            hook = _hook_from(step, query, show_of(step))
            if hook:
                p = partner_of(step, partners)
                hook.update(partner=bool(p), plan=(p or {}).get("plan", ""), featured=True,
                            how="featured blend")
                hook["also"] = [show_of(s) for n, (q, s) in best_by_partner.items()
                                if show_of(s) != hook["show"]]
                return hook

    # 2. Partners compete on the strength of their best line, with a fair rotation
    contenders = []
    for name, (p, step) in best_by_partner.items():
        if (step.get("relevance") or 0) < HOOK_MIN_RELEVANCE:
            log.info("Partner %s is in the blend but its best clip (%s) is below %d to open",
                     name, step.get("relevance"), HOOK_MIN_RELEVANCE)
            continue
        hook = _hook_from(step, query, show_of(step))
        if not hook:
            continue
        hook["score"] = _rate_hook(hook["text"], query)
        hook["recent"] = recent_openings(hook["show"])
        hook.update(partner=True, plan=p["plan"], featured=False)
        contenders.append(hook)
    if contenders:
        contenders.sort(key=lambda h: h["score"], reverse=True)
        top = contenders[0]["score"]
        close = [h for h in contenders if h["score"] >= top - ROTATION_MARGIN]
        pick = sorted(close, key=lambda h: (h["recent"], -h["score"]))[0]
        for h in contenders:
            log.info("Hook candidate %s: strength %d, opened %d in %d days",
                     h["show"], h["score"], h["recent"], ROTATION_DAYS)
        pick["how"] = ("strongest line" if pick is contenders[0]
                       else "rotation (within %d points, fewer recent openings)" % ROTATION_MARGIN)
        pick["also"] = [show_of(s) for n, (q, s) in best_by_partner.items() if show_of(s) != pick["show"]]
        return pick

    # 3. no Partner can open: the best line among the most relevant clips
    for step in sorted(speakers, key=lambda s: s.get("relevance") or 0, reverse=True)[:3]:
        hook = _hook_from(step, query, show_of(step))
        if hook:
            hook.update(partner=False, plan="", featured=False, how="most relevant clip")
            hook["also"] = [show_of(s) for n, (q, s) in best_by_partner.items()]
            return hook
    return None


def _join(names):
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def hook_line(hook, query):
    """The narrator line after the hook: who that was, the other Partners in the
    blend, and today's question."""
    q = query.strip()
    if q and q[-1] not in "?!.":
        q += "."
    also = [a for a in (hook.get("also") or []) if a][:3]
    middle = f" Also in today's blend: {_join(also)}." if also else ""
    return f"That was {hook['show']}.{middle} Today on PodBlendz: {q}"


def build_timeline(blend, query, dedupe=False, cold_open=True, partners=None, featured=None):
    """Returns (clips, number_of_real_speaker_clips)."""
    os.makedirs("media", exist_ok=True)

    clips = []
    state = {"group": None, "speaker_clips": 0}
    seen_texts = set()          # per blend (the old global one leaked between runs)
    introduced = set()
    last_audio = None

    def flush():
        group = state["group"]
        if group:
            clips.append(ClipRange(**group))
            state["speaker_clips"] += 1
            state["group"] = None

    def add_audio(path, ms=60000):
        clips.append(ClipRange(path, 0, ms))

    def add_silence(ms):
        clips.append(ClipRange(create_silence(ms, media_path("silence")), 0, ms))

    LAST_HOOK.clear()
    hook = pick_hook(blend, query, partners, featured) if cold_open else None
    if hook:
        # Cold open: the hook, a beat, one line naming the show and the question
        log.info("Cold open (%s%s, %s, %.1f s): %s", hook["show"], ", Partner" if hook["partner"] else "",
                 hook.get("how"), (hook["end_ms"] - hook["start_ms"]) / 1000, hook["text"])
        clips.append(ClipRange(hook["clip_id"], hook["start_ms"], hook["end_ms"]))
        add_silence(500)
        line = hook_line(hook, query)
        log.info("Opening: %s", line)
        line_audio = generate_tts(line, media_path("intro"))
        if line_audio:
            add_audio(line_audio)
        else:
            log.warning("The line after the cold open could not be recorded.")
        add_silence(700)
        LAST_HOOK.update({k: hook.get(k) for k in ("show", "partner", "plan", "featured", "how", "also",
                                                   "start_ms", "end_ms", "text")})
    else:
        if cold_open:
            log.info("No clip had a usable hook; using the classic opening.")
        # Classic opening: what the episode is about and why it matters, then who you will hear from
        opening = (generate_intro(query).strip() + " " + roster_line(shows_in_order(blend))).strip()
        log.info("Opening: %s", opening)
        intro_audio = generate_tts(opening, media_path("intro"))
        if intro_audio:
            add_audio(intro_audio)
        else:
            log.warning("The opening narration could not be recorded, so this blend has no introduction.")
        add_silence(700)

    first_step = True
    for step in blend:
        # build_blend starts with its own spoken opening; after a cold open it would be a
        # second introduction, so it is skipped.
        if first_step:
            first_step = False
            if hook and step.get("type") == "narration":
                continue
        if len(clips) > MAX_SEGMENTS:
            break

        kind = step.get("type")

        if kind == "narration":
            flush()
            text = step.get("text")
            if not text:
                continue
            tts = generate_tts(text, media_path("narration"))
            if tts:
                add_audio(tts)
                add_silence(500)
            last_audio = None

        elif kind == "speaker":
            text = step.get("text")
            audio_file = step.get("audio_file")
            start, end = step.get("start"), step.get("end")
            if not text or not audio_file or start is None or end is None:
                continue
            # The signed URL changes every time it is generated, so identify the
            # episode by its stable source_file when there is one.
            source_key = step.get("source_file") or audio_file

            if dedupe:
                key = hashlib.md5(" ".join(text.lower().split()).encode()).hexdigest()
                if key in seen_texts:
                    continue
                seen_texts.add(key)

            if last_audio != source_key and source_key not in introduced:
                flush()
                introduced.add(source_key)
                intro = generate_source_narration(audio_file, text, query)
                log.info("Source intro (%s): %s", show_name_for(audio_file), intro)
                tts = generate_tts(intro, media_path("source"))
                if tts:
                    add_audio(tts)
                    add_silence(400)

            if step.get("refined"):
                # edges already sit on sentence boundaries: just a breath either side
                start_ms = max(0, int(start * 1000) - REFINED_LEAD_MS)
                end_ms = int(end * 1000) + REFINED_TRAIL_MS
            else:
                start_ms = max(0, int(start * 1000) - LEAD_PADDING_MS)
                end_ms = int(end * 1000) + TRAIL_PADDING_MS
                if end_ms - start_ms < MIN_CLIP_MS:
                    end_ms += MIN_CLIP_MS

            # Join with the previous clip only when they touch or overlap.  The old
            # rule stretched the first clip's end to the later clip's end, so two
            # clips minutes (or hours) apart in one episode became one huge clip.
            group = state["group"]
            touching = (
                group is not None
                and last_audio == source_key
                and start_ms <= group["end_ms"] + MERGE_GAP_MS
                and end_ms >= group["start_ms"] - MERGE_GAP_MS
            )
            if touching and group is not None:
                group["start_ms"] = min(group["start_ms"], start_ms)
                group["end_ms"] = max(group["end_ms"], end_ms)
            else:
                flush()
                state["group"] = {
                    "clip_id": audio_file,
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                }
            last_audio = source_key

        elif kind == "pause":
            add_silence(int(step.get("duration", 0.5) * 1000))

    flush()

    # Sign-off: points listeners to the full episodes, then the tagline
    closing_audio = generate_tts(CLOSING_LINE, media_path("closing"))
    if closing_audio:
        add_silence(600)
        add_audio(closing_audio)
    else:
        log.warning("The closing line could not be recorded, so this blend ends without a sign-off.")
    return clips, state["speaker_clips"]


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------

TRUTH_CSV = os.environ.get("PODBLENDZ_EPISODES_CSV", "episodes_truth.csv")
_truth = None


def episode_from_truth(episode_id):
    """Title and publish date from episodes_truth.csv (the database stores the
    episode id in the title column for most episodes).  Loaded once."""
    global _truth
    if _truth is None:
        _truth = {}
        try:
            import csv
            with open(TRUTH_CSV, encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    title = (row.get("title") or "").strip()
                    if title:
                        _truth[row.get("episode_hash")] = {
                            "title": title, "published": (row.get("published") or "").strip()}
            log.info("Episode titles loaded from %s: %d", TRUTH_CSV, len(_truth))
        except Exception as exc:
            log.warning("Could not read %s (%s); episode titles may be missing", TRUTH_CSV, exc)
    return _truth.get(episode_id)


def episode_title_from_db(cur, episode_id):
    try:
        row = cur.execute("SELECT title FROM episodes WHERE id = ?", (episode_id,)).fetchone()
    except sqlite3.Error:
        return None
    if not row or not row[0] or row[0] == episode_id:
        return None
    return row[0]


def collect_sources(blend):
    creators, episodes, episode_objects = set(), set(), []
    missing_titles = set()

    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.cursor()
        for step in blend:
            if step.get("type") != "speaker":
                continue

            slug = canonical_creator(step.get("podcast_title")) or creator_from_path(step.get("audio_file"))
            if slug:
                creators.add(slug)

            episode_id = step.get("episode_id") or ""
            title = step.get("episode_title")
            published = step.get("published") or ""
            if (not title or title == episode_id) and episode_id:
                title = episode_title_from_db(cur, episode_id)
            if (not title or title == episode_id) and episode_id:
                known = episode_from_truth(episode_id)
                if known:
                    title = known["title"]
                    published = published or known["published"]

            if title:
                episodes.add(title)
                episode_objects.append({
                    "episode_id": episode_id,
                    "episode_title": title,
                    "podcast_title": slug,
                    "published": published,
                })
            else:
                missing_titles.add(episode_id)

        if missing_titles:
            log.info("%d episode(s) in this blend have no title on record", len(missing_titles))

    return sorted(creators), sorted(episodes), dedupe_episodes(episode_objects)


def load_confidence_module():
    for name in ("podpal.intelligence.confidence", "podpal.confidence", "backend.confidence", "confidence"):
        try:
            return __import__(name, fromlist=["calculate_confidence"])
        except ImportError as exc:
            log.debug("confidence module %s not usable: %s", name, exc)
            continue
    return None


def compute_confidence(blend, creators, board):
    module = load_confidence_module()
    if module is None:
        log.warning("confidence.py not found; saving confidence as Pending")
        return {"score": 0, "label": "Pending", "corroboration_count": 0}

    podcast_count = len(creators)
    segment_count = sum(1 for s in blend if s.get("type") == "speaker")
    domain = module.domain_for_board(board)
    result = module.calculate_confidence([], podcast_count, segment_count, 0, domain)
    meta = module.confidence_metadata(result, podcast_count, segment_count, 0, domain)

    # With no outside sources checked, podcasts + clips alone top out at 0.45,
    # which is below "Emerging" (0.50).  Calling every blend "Unverified" would
    # be misleading, so it stays "Pending" until source matching is added
    # (or the Emerging threshold in confidence.py is lowered on purpose).
    if meta.get("label") == module.UNVERIFIED:
        meta["label"] = "Pending"
    return meta


def distinct_creators(blend):
    found = {
        canonical_creator(s.get("podcast_title")) or creator_from_path(s.get("audio_file"))
        for s in blend if s.get("type") == "speaker"
    }
    found.discard(None)
    return found


def clean_query(text):
    if not text:
        return ""
    text = text.strip()
    for old, new in {"Methaylation": "Methylation", "gen silencing": "Gene Silencing"}.items():
        text = text.replace(old, new)
    return text.rstrip(".")


def build_metadata(blend_id, query, blend, output_path, duration, speaker_clips, confidence=None, board=None):
    creators, episodes, episode_objects = collect_sources(blend)
    board = board or choose_board(query)
    log.info("Board: %s | creators: %s | episodes: %d", board, creators, len(episodes))

    return {
        "id": blend_id,
        "title": query,
        "summary": f"A PodBlendz conversation about {query}.",
        "description": f"Generated blend exploring {query}.",
        "board": board,
        "query": query,
        # forward slashes: the old backslash paths meant nothing on the Linux server
        "audio_file": str(output_path).replace("\\", "/"),
        "image": "default.jpg",
        "duration_ms": duration,
        "clip_count": speaker_clips,
        "creators": creators,
        "episodes": episodes,
        "podcasts": [],
        "episode_objects": episode_objects,
        "topics": [query],
        "confidence": confidence if confidence is not None else compute_confidence(blend, creators, board),
        # the cold-open clip, for reels and social posts (empty with --classic-open)
        "hook": dict(LAST_HOOK) if LAST_HOOK else None,
        "created_at": datetime.now(timezone.utc),
    }


def json_safe(metadata):
    def default(obj):
        if isinstance(obj, datetime):
            return obj.isoformat()
        raise TypeError(f"Type {type(obj)} not serializable")
    return json.loads(json.dumps(metadata, default=default))


# ---------------------------------------------------------------------------
# Duplicates, publishing, saving
# ---------------------------------------------------------------------------

def find_existing(query):
    """Look the topic up on the live site so a re-run doesn't create a twin."""
    want = normalize_query(query)
    try:
        response = requests.get(BLENDS_URL, timeout=20)
        response.raise_for_status()
        for blend in response.json():
            if normalize_query(base_title(blend.get("title", ""))) == want:
                return blend
    except Exception as exc:
        log.warning("Could not check for existing blends (%s); continuing", exc)
    return None


def upload_audio(blend_id, local_path):
    """Put final.mp3 where the players look for it: blends/<id>/final.mp3.
    Done BEFORE the blend is published, so the site never lists a blend with no audio."""
    if not local_path or not os.path.exists(local_path):
        log.error("Audio file not found: %s", local_path)
        return False
    try:
        import boto3
        boto3.client("s3").upload_file(
            local_path, AUDIO_BUCKET, f"blends/{blend_id}/final.mp3",
            ExtraArgs={"ContentType": "audio/mpeg"},
        )
        log.info("Uploaded audio to s3://%s/blends/%s/final.mp3", AUDIO_BUCKET, blend_id)
        return True
    except Exception as exc:
        log.error("Audio upload failed (%s: %s)", type(exc).__name__, str(exc)[:200])
        return False


SITE_BUCKET = os.environ.get("PODBLENDZ_SITE_BUCKET", "podblendz-ui-346871994277-us-east-1-an")


# Boards where most statements are advice or opinion, not research claims.
# PubMed (medical research) can't confirm them, so we label them honestly instead.
OPINION_BOARDS = {"finance", "business"}
OPINION_STATUS = "Advice / opinion, not a research claim"
OPINION_EXPLANATION = ("Most of what's said here is advice and opinion from the hosts and guests. "
                       "We list it so you can see who said what; it isn't checked against research.")


def is_opinion_board(board):
    return str(board or "").strip().lower() in OPINION_BOARDS


def apply_board_rules(payload):
    """On opinion boards, a blend that isn't backed by research gets the Perspectives badge."""
    if not is_opinion_board(payload.get("board")):
        return payload
    conf = payload.get("confidence")
    if isinstance(conf, dict) and conf.get("label") != "Supported":
        conf["label"] = "Perspectives"
        conf["explanation"] = OPINION_EXPLANATION
    if payload.get("confidence_label") not in (None, "Supported"):
        payload["confidence_label"] = "Perspectives"
    return payload


_STATUS_WORDS = {
    "supported": "supported", "support": "supported", "supports": "supported",
    "other_shows_only": "other_shows_only", "other shows only": "other_shows_only",
    "no_source": "no_source", "no source": "no_source", "unsupported": "no_source",
    "disputed": "disputed", "contradicted": "disputed", "contested": "disputed",
    "unchecked": "unchecked", "not checked": "unchecked", "error": "unchecked",
}


def _status_of(item):
    raw = str(item.get("status") or item.get("verdict") or item.get("result") or "").strip().lower()
    if raw in _STATUS_WORDS:
        return _STATUS_WORDS[raw]
    papers = item.get("papers") or []
    if any(str(p.get("relation", "supports")).startswith("contra") for p in papers):
        return "disputed"
    if papers:
        return "supported"
    if item.get("other_shows"):
        return "other_shows_only"
    return "no_source"


# statistics and research findings are facts, not opinions: never relabel those
_FACT_KINDS = {"statistic", "research_finding", "study", "number", "data"}


def _is_factual(item):
    return str(item.get("kind") or "").strip().lower() in _FACT_KINDS


def public_claims(blend_id, report, board=None):
    """Turn the raw claim report into the shape community-feed.html reads:
    blend_id, label, score, explanation, checked_at, method, statements[]."""
    opinion = is_opinion_board(board)
    if "statements" in report:                     # already public
        report = dict(report)
        statements = report.get("statements") or []
    else:
        statements = None
    conf = report.get("confidence") or {}
    if statements is not None:
        if opinion:
            for st in statements:
                if st.get("status") in ("no_source", "unchecked", "other_shows_only"):
                    st["status"] = OPINION_STATUS
            if report.get("label") != "Supported":
                report["label"] = "Perspectives"
                report["explanation"] = OPINION_EXPLANATION
        return report
    statements = []
    for item in report.get("claims") or []:
        statements.append({
            "statement": item.get("claim") or item.get("statement") or "",
            "show": pretty_show(item.get("show") or ""),
            "quote": item.get("quote") or "",
            "status": (OPINION_STATUS if opinion and not _is_factual(item) and _status_of(item) in
                       ("no_source", "unchecked", "other_shows_only") else _status_of(item)),
            "papers": [{
                "relation": p.get("relation") or "supports",
                "title": p.get("title") or "",
                "url": p.get("url") or (f"https://pubmed.ncbi.nlm.nih.gov/{p['pmid']}/" if p.get("pmid") else ""),
                "journal": p.get("journal") or "",
                "year": p.get("year") or "",
                "evidence": p.get("evidence") or "",
            } for p in (item.get("papers") or [])],
            "other_shows": [{
                "relation": o.get("relation") or "supports",
                "show": pretty_show(o.get("show") or ""),
                "evidence": o.get("evidence") or o.get("quote") or "",
            } for o in (item.get("other_shows") or [])],
        })
    label, explanation = conf.get("label"), conf.get("explanation") or ""
    if opinion and label != "Supported":
        label = "Perspectives"
        if any(st["status"] == OPINION_STATUS for st in statements):
            explanation = OPINION_EXPLANATION
        else:   # only statistics here: say so plainly
            explanation = ("These are the specific numbers and findings mentioned in the clips. "
                           "We couldn't match them to a published study automatically, so check them before quoting.")
    return {
        "blend_id": blend_id,
        "label": label,
        "score": conf.get("score"),
        "explanation": explanation,
        "checked_at": report.get("checked_at") or conf.get("checked_at") or "",
        "method": report.get("method") or "",
        "statements": statements,
    }


def upload_claims(blend_id, board=None):
    """The "What we checked" panel reads /claims/<id>.json from the site bucket.
    Send the public version of the claim report there whenever a blend goes live."""
    local = os.path.join("media", f"{blend_id}_claims.json")
    if not os.path.exists(local):
        return
    try:
        if board is None:
            try:
                with open(metadata_path(blend_id), encoding="utf-8") as f:
                    board = json.load(f).get("board")
            except Exception:
                board = None
        with open(local, encoding="utf-8") as f:
            data = public_claims(blend_id, json.load(f), board)
        body = json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")
        import boto3
        boto3.client("s3").put_object(
            Bucket=SITE_BUCKET, Key=f"claims/{blend_id}.json", Body=body,
            ContentType="application/json", CacheControl="no-cache",
        )
        log.info("Uploaded claim report (%d statements) to s3://%s/claims/%s.json",
                 len(data.get("statements") or []), SITE_BUCKET, blend_id)
    except Exception as exc:          # the blend is already live; the panel is a bonus
        log.warning("Claim report upload failed (%s: %s). Retry with:\n"
                    "  python generate_blend.py --upload-claims %s",
                    type(exc).__name__, str(exc)[:200], blend_id)


def api_key():
    key = os.environ.get("PODBLENDZ_API_KEY", "").strip()
    if not key or key == "change-me":
        return None
    return key


def publish(payload, key, retries=3):
    for attempt in range(1, retries + 1):
        try:
            response = requests.post(
                PUBLISH_URL, headers={"x-api-key": key}, json=payload, timeout=60
            )
        except requests.RequestException as exc:
            log.warning("Publish attempt %d failed: %s", attempt, exc)
        else:
            if response.ok:
                log.info("Published (%s)", response.status_code)
                return True
            log.error("Publish rejected: %s %s", response.status_code, response.text[:300])
            if response.status_code < 500:
                return False        # retrying a 4xx won't change the answer
        time.sleep(2 ** attempt)
    return False


def save_local(metadata):
    data = dict(metadata)
    if isinstance(data.get("created_at"), str):
        data["created_at"] = datetime.fromisoformat(data["created_at"])
    db = SessionLocal()
    try:
        create_blend(db, data)
    finally:
        db.close()


def metadata_path(blend_id):
    return f"media/{blend_id}_metadata.json"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_args(argv):
    p = argparse.ArgumentParser(description="Generate and publish a PodBlendz blend")
    p.add_argument("query", nargs="?", help="the question or topic")
    p.add_argument("--force", action="store_true", help="make it even if the topic already exists")
    p.add_argument("--skip-publish", action="store_true", help="build and save locally only")
    p.add_argument("--dedupe", action="store_true", help="drop repeated clip text")
    p.add_argument("--min-creators", type=int, default=3,
                   help="refuse blends with fewer distinct shows (default 3)")
    p.add_argument("--allow-no-narration", action="store_true",
                   help="build even if the narration voice is not working")
    p.add_argument("--allow-thin", action="store_true",
                   help="build it even if it has fewer shows than --min-creators")
    p.add_argument("--check-claims", action="store_true",
                   help="check the factual statements against PubMed and the other shows, "
                        "then score the blend (saves a report in media/)")
    p.add_argument("--feature", action="append", metavar="SHOW_ID",
                   help="require this show in the blend (repeatable); stops before any audio is made if it's missing")
    p.add_argument("--board", metavar="NAME",
                   help='set the board yourself, e.g. --board "Brain Health" (skips the automatic pick)')
    p.add_argument("--no-refine", action="store_true",
                   help="skip re-cutting clips on complete thoughts (old fixed padding)")
    p.add_argument("--classic-open", action="store_true",
                   help="start with the narrator's introduction instead of a cold open")
    p.add_argument("--republish", metavar="JSON", help="re-send a saved metadata file")
    p.add_argument("--upload-claims", metavar="BLEND_ID",
                   help="send just the What-we-checked report for a published blend")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )

    if args.upload_claims:
        upload_claims(args.upload_claims.strip())
        return 0

    if args.republish:
        key = api_key()
        if not key:
            log.error("Set PODBLENDZ_API_KEY to a real key first.")
            return 1
        with open(args.republish, encoding="utf-8") as f:
            payload = apply_board_rules(json.load(f))
        with open(args.republish, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        local_audio = os.path.join("media", "blends", str(payload.get("id")), "final.mp3")
        if os.path.exists(local_audio) and not upload_audio(payload.get("id"), local_audio):
            return 6
        if not publish(payload, key):
            return 2
        upload_claims(payload.get("id"), payload.get("board"))
        record_opening(payload)
        try:
            save_local(payload)
        except Exception as exc:
            log.info("Local database already has this blend (%s); that is fine.", exc.__class__.__name__)
        log.info("Republished: %s", payload.get("id"))
        return 0

    if not args.query:
        log.error('Give a topic, e.g.  python generate_blend.py "How does sleep affect memory?"')
        return 1

    query = clean_query(args.query)

    key = None
    if not args.skip_publish:
        key = api_key()
        if not key:
            log.error("PODBLENDZ_API_KEY is missing (or still 'change-me'). "
                      "Set it, or use --skip-publish.")
            return 1

    if not args.force:
        existing = find_existing(query)
        if existing:
            log.error("Already published: %s (%s). Use --force to make another.",
                      existing.get("title"), existing.get("id"))
            return 3

    log.info("Building a blend for: %s", query)
    from scripts.build_blend import build_blend   # loads the search index, so only when building
    blend = build_blend(query, featured=args.feature, refine=not args.no_refine)
    if not blend:
        log.error("No blend generated.")
        return 1
    log.info("Blend steps: %d", len(blend))

    # A "shared perspectives" blend needs more than one voice.
    shows = distinct_creators(blend)
    log.info("Shows in this blend (%d): %s", len(shows), ", ".join(sorted(str(x) for x in shows if x)))
    if args.feature:
        def has_show(slug):
            for st in blend:
                if st.get("type") != "speaker":
                    continue
                hay = " ".join(str(st.get(k) or "") for k in
                               ("podcast_id", "podcast_title", "audio_file", "source_file")).lower()
                if slug.lower() in hay:
                    return True
            return False
        missing = [f for f in args.feature if f not in shows and not has_show(f)]
        if missing:
            log.error("Featured show(s) not found in this blend: %s. Nothing was built or published. "
                      "Check that their chunks are in the search index (add_chunks_to_faiss.py).",
                      ", ".join(missing))
            return 7
        log.info("Featured show(s) present: %s", ", ".join(args.feature))

    if len(shows) < args.min_creators and not args.allow_thin:
        log.error("Only %d show(s) found, fewer than --min-creators %d. "
                  "Nothing was built or published. Use --allow-thin to override.",
                  len(shows), args.min_creators)
        return 4

    blend_id = str(uuid.uuid4())
    partners = load_partners()
    if partners:
        log.info("Partner shows on file: %d (%s)", len(partners), PARTNERS_FILE)
    clips, speaker_clips = build_timeline(blend, query, dedupe=args.dedupe,
                                          cold_open=not args.classic_open,
                                          partners=partners, featured=args.feature)
    log.info("Timeline segments: %d (speaker clips: %d)", len(clips), speaker_clips)
    log.info("Narration lines recorded: %d, failed: %d", TTS_STATS["ok"], TTS_STATS["failed"])

    if TTS_STATS["failed"] and TTS_STATS["ok"] and not args.allow_no_narration:
        log.error("%d of %d narration lines could not be recorded, so some clips would play with "
                  "no introduction. Nothing was built or published. Run it again (the voice service "
                  "usually recovers), or use --allow-no-narration to build it anyway.",
                  TTS_STATS["failed"], TTS_STATS["ok"] + TTS_STATS["failed"])
        return 5

    if TTS_STATS["ok"] == 0 and not args.allow_no_narration:
        log.error("None of the narration could be recorded, so this blend would have no "
                  "introduction, no clip introductions and no conclusion. Nothing was built "
                  "or published. Fix the voice service, or use --allow-no-narration to override.")
        return 5

    output_path, duration = AudioBuilder().build(
        blend_id=blend_id, clips=clips, options=AudioOptions()
    )
    log.info("Audio: %s (exists: %s)", output_path, os.path.exists(output_path))
    if duration > WARN_MINUTES * 60000:
        log.warning("This blend is %.1f minutes long (over %d). Check the clips.",
                    duration / 60000, WARN_MINUTES)

    confidence, board = None, args.board
    if args.check_claims:
        try:
            import claim_check
            board = board or choose_board(query)
            pending = compute_confidence(blend, collect_sources(blend)[0], board)
            confidence, claim_report = claim_check.check_blend(blend, board, query, pending)
            report_file = claim_check.save_report(claim_report, blend_id)
            log.info("Claim check: %s (score %s). Report: %s",
                     confidence.get("label"), confidence.get("score"), report_file)
            if claim_report.get("error"):
                log.warning("Claim check problem: %s", claim_report["error"])
        except Exception as exc:          # a failed check must never lose the blend
            log.warning("Claim check failed (%s: %s). The blend keeps its Pending label.",
                        exc.__class__.__name__, exc)
            confidence = None

    metadata = build_metadata(blend_id, query, blend, output_path, duration, speaker_clips,
                              confidence=confidence, board=board)
    payload = apply_board_rules(json_safe(metadata))

    with open(metadata_path(blend_id), "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)

    if args.skip_publish:
        save_local(metadata)
        log.info("Saved locally only. Metadata: %s", metadata_path(blend_id))
    elif not upload_audio(blend_id, output_path):
        log.error("Nothing was published, because the audio did not reach S3.\n"
                  "Fix the upload (check your AWS settings), then run:\n"
                  "  python generate_blend.py --republish %s", metadata_path(blend_id))
        return 6
    elif publish(payload, key):
        upload_claims(blend_id, payload.get("board"))
        record_opening(payload)
        save_local(metadata)
        log.info("Published and saved: %s", blend_id)
    else:
        log.error("Publish FAILED. Nothing was saved locally.\n"
                  "Retry without rebuilding the audio:\n"
                  "  python generate_blend.py --republish %s", metadata_path(blend_id))
        return 2

    log.info("Done. %s | %.1f seconds | %s", payload["title"], duration / 1000, payload["board"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
