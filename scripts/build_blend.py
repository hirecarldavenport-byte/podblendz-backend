"""
scripts/build_blend.py  (improved)

build_blend(query) -> list of steps, same shape as before:
    {"type": "narration", "text": ...}
    {"type": "speaker", "audio_file", "start", "end", "text", episode/podcast fields...}

Run from the project root so `blend_helpers` can be imported.

What changed from the old version, in short:
  * `return blend` was inside a loop; it now sits at the end of the function.
  * Cheap filters (ads, length, repeats, overlaps) run BEFORE the paid GPT
    relevance check, and scoring stops once there are enough good clips.
  * Relevance is scored in parallel, the number is parsed safely, and the
    prompt uses concepts generated for THIS topic (the old prompt carried a
    "mental toughness" list into every topic).
  * Minimum relevance 50 (was 30), with a relaxed fallback for thin topics.
  * Per-clip and total length caps (some old blends ran over an hour).
  * Per-show limit now keeps each show's BEST clips, not its first four.
"""

import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor

from openai import OpenAI

from scripts.search_chunks import search
from blend_helpers import canonical_creator, classify_board, creator_from_path

log = logging.getLogger("build_blend")

# ---- tuning knobs ----------------------------------------------------------
MIN_RELEVANCE = 50          # clips below this are dropped (old code: 30)
RELAXED_RELEVANCE = 35      # used only when fewer than MIN_POOL clips pass
MIN_POOL = 8
MAX_PER_SOURCE = 2          # clips allowed from one show, so no single show takes over a blend
FEATURED_MAX_PER_SOURCE = 4 # a featured Partner show may have up to this many
MIN_CLIP_SECONDS = 7
MAX_CLIP_SECONDS = 90       # longer segments are trimmed to this
MAX_TOTAL_SECONDS = 600     # total source audio, before narration and padding
CANDIDATE_LIMIT = 160       # most clips ever sent to GPT for scoring
SIMILARITY_FLOOR = 0.40     # search score below this is off-topic (measured on the real index)
TOP_BAND = 0.15             # ...and so is anything this far below the best match
BRIDGE_AFTER_SECONDS = 150  # insert a short transition after this much audio with no narration
SIMILAR_TEXT = 0.5          # clips whose wording overlaps this much count as repeats
FEATURED_SEARCH_K = 3000    # with --feature, search deeper so the featured show's clips are found
FEATURED_CANDIDATES = 12    # featured clips sent for scoring, ahead of everything else
FEATURED_MIN = 3            # featured clips guaranteed a place (if they reach RELAXED_RELEVANCE)
SCORE_WORKERS = 8
SCORE_BATCH = 24

EXCLUDE_FILE = "excluded_shows.txt"   # one show per line; they are never used in a blend

_client = None


def load_excluded(path=EXCLUDE_FILE):
    """Shows that must not appear in any blend (a creator who left, a prospect's
    sample, a rights problem).  Read fresh on every build, so editing the file
    takes effect on the next run.  Lines starting with # are notes."""
    out = set()
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                slug = canonical_creator(line)
                if slug:
                    out.add(slug)
    except FileNotFoundError:
        pass
    return out


_FILLER = {"with", "the", "a", "of", "podcast", "show", "and"}


def _tokens(slug):
    return {t for t in (slug or "").split("_") if t and t not in _FILLER}


def matches_featured(clip, featured):
    """True when the clip comes from one of the featured shows.  Checks every name
    and path the clip carries, so a new show works before blend_helpers knows it."""
    if not featured:
        return False
    hay = " ".join(str(clip.get(k) or "") for k in
                   ("podcast_id", "podcast_title", "audio_file", "source_file")).lower()
    return any(f.lower() in hay for f in featured)


def is_excluded(clip, excluded):
    """True when the clip's show is on the exclusion list.  The same show shows up
    under several spellings ('Not My Best Moment with KevOnStage' and
    'kevonstage_not_my_best_moment'), so each of the clip's names is compared by
    its words, not its exact slug."""
    if not excluded:
        return False
    names = {
        canonical_creator(clip.get("podcast_id")),
        canonical_creator(clip.get("podcast_title")),
        creator_from_path(clip.get("audio_file")),
        creator_from_path(clip.get("source_file")),
    }
    names.discard(None)
    for ex in excluded:
        want = _tokens(ex)
        if not want:
            continue
        for name in names:
            have = _tokens(name)
            if name == ex or have == want or want <= have:
                return True
    return False


def client():
    global _client
    if _client is None:
        _client = OpenAI()
    return _client


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def shorten(text, max_words=40):
    return " ".join(text.split()[:max_words])


def safe_content(response):
    try:
        content = response.choices[0].message.content
        return content.strip() if content else ""
    except Exception as exc:
        log.warning("safe_content error: %s", exc)
        return ""


def ask(prompt):
    response = client().chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": prompt}],
    )
    return safe_content(response)


# ---------------------------------------------------------------------------
# Ads
# ---------------------------------------------------------------------------

_AD_PHRASES = [
    "sponsor", "sponsored by", "this episode is sponsored", "brought to you by",
    "support for this podcast", "our sponsor", "thanks to our sponsor",
    "promo code", "discount code", "use code", "limited time offer",
    "special offer", "free trial", "sign up", "visit our sponsor", "visit today",
    "youtube", "suscribe", "subscribe", "follow me", "follow us", "instagram",
    "facebook", "twitter", "linkedin", "wherever you get your podcasts",
    "wherever you get podcasts", "app store", "google play", "download now",
    "available now", "local dealer", "dealership", "test drive", "home depot",
    "betterhelp", "athletic greens", "shopify", "squarespace", "rocket money",
    "ziprecruiter",
]
# Sponsors that Lex Fridman, Huberman and other big shows read often.
# Whole-word match, so "hims" does not catch "himself".
_SPONSOR_NAMES = [
    "insidetracker", "inside tracker", "insight tracker", "inside-tracker", "eight sleep", "8 sleep", "masterclass",
    "expressvpn", "express vpn", "nordvpn", "magic spoon", "helix sleep",
    "netsuite", "linode", "blinkist", "manscaped", "mint mobile", "cash app",
    "hellofresh", "hello fresh", "factor meals", "liquid i.v.", "lmnt",
    "roka", "thesis nootropics", "notion ai",
    "babbel", "indeed.com", "hims", "ritual vitamins", "ag one",
]

# word-start match, so "ag1" no longer hides inside other words
_AD_RE = re.compile(
    r"(?:\b(?:" + "|".join(re.escape(p) for p in _AD_PHRASES) + r")"
    r"|\b(?:" + "|".join(re.escape(n) for n in _SPONSOR_NAMES) + r")(?!\w)"
    r"|\bag1\b|\.com\b|\bwww\.)",
    re.IGNORECASE,
)


def is_ad(text):
    return bool(_AD_RE.search(text or ""))


# ---------------------------------------------------------------------------
# Tone (now driven by the same board rules the pipeline uses)
# ---------------------------------------------------------------------------

_TONES = {
    "Brain Health":  "warm, thoughtful, hopeful, human",
    "Business":      "confident, practical, insightful",
    "Finance":       "confident, practical, insightful",
    "AI":            "curious, futuristic, innovative",
    "Relationships": "reflective, conversational, relatable",
    "Parenting":     "reflective, conversational, relatable",
}


def get_tone(query):
    return _TONES.get(classify_board(query), "engaging, intelligent, conversational")


# ---------------------------------------------------------------------------
# Narration
# ---------------------------------------------------------------------------

def generate_dateline_line(context, text=None, query="", stage="middle"):
    tone = get_tone(query)

    if stage == "intro":
        prompt = f"""
Topic: {query}
Tone: {tone}

Create a compelling opening.
Do not sound academic. Do not sound like a documentary.
Sound natural and engaging.
Maximum 22 words.
"""
    elif stage == "bridge":
        prompt = f"""
Previous: "{context}"
Next: "{text}"

Build curiosity.
Max 18 words.
"""
    elif stage == "outro":
        prompt = f"""
Topic: {query}
Key ideas discussed:
{context}

Create a final takeaway.
Do not summarize mechanically.
End with a memorable insight.
Maximum 45 words.
Sound human.
"""
    else:
        prompt = f"""
Topic: {query}
Tone: {tone}

Create a short observation that helps the listener connect ideas.
Do not summarize. Do not sound academic.
Maximum 18 words.

Content:
{text}
"""
    try:
        return ask(prompt)
    except Exception as exc:
        log.warning("GPT narration error: %s", exc)
        return ""


# ---------------------------------------------------------------------------
# Relevance
# ---------------------------------------------------------------------------

_concept_cache = {}


def expand_topic(query):
    """Related ideas for THIS topic, asked once and reused for every clip."""
    if query in _concept_cache:
        return _concept_cache[query]
    concepts = []
    try:
        raw = ask(
            "List up to 12 short concepts, synonyms or closely related ideas that a "
            "podcast transcript might discuss instead of using the exact words of "
            f"this topic: {query}\nReply with a JSON array of strings only."
        )
        match = re.search(r"\[.*\]", raw, re.DOTALL)
        if match:
            concepts = [str(c) for c in json.loads(match.group())][:12]
    except Exception as exc:
        log.warning("Topic expansion failed: %s", exc)
    _concept_cache[query] = concepts
    return concepts


def parse_score(raw):
    """First number in the reply, clamped to 0-100.  None if there isn't one."""
    match = re.search(r"\d{1,3}(?:\.\d+)?", raw or "")
    if not match:
        return None
    return max(0, min(100, int(float(match.group()))))


def relevance_score(query, text, concepts=None):
    related = ", ".join(concepts or []) or "none listed"
    prompt = f"""
Topic:
{query}

Related ideas that count as relevant:
{related}

Transcript:
{text}

Rate from 0 to 100 how directly this transcript discusses the topic.

It can be relevant if it directly mentions the topic, describes the same
underlying concept, uses synonymous language, or gives examples of it.

If the topic names a specific substance, product, disease, technology,
company, person or method, heavily prioritize segments that discuss that
subject. Do not score on general health, wellness, business or lifestyle
themes alone.

Respond ONLY with a number.
"""
    try:
        score = parse_score(ask(prompt))
        if score is None:
            log.debug("Unparseable relevance reply")
            return 0
        return score
    except Exception as exc:
        log.warning("Relevance scoring error: %s", exc)
        return 0


# ---------------------------------------------------------------------------
# Candidate filtering (all free, runs before any GPT scoring)
# ---------------------------------------------------------------------------

def source_of(clip):
    """Which show a clip is from.  Falls back to the folder name when the
    metadata is empty, so untitled clips don't all pile into one 'unknown'."""
    raw = (
        clip.get("podcast_id")
        or clip.get("podcast_title")
        or creator_from_path(clip.get("audio_file"))
        or creator_from_path(clip.get("source_file"))
    )
    # 'lex_fridman' and 'lex_fridman_podcast' are one show, so they share one cap
    return canonical_creator(raw) or "unknown"


def identity(clip):
    """Stable id for the episode file (signed URLs change on every call)."""
    return clip.get("source_file") or clip.get("audio_file")


def overlaps_existing(candidate, kept, threshold=0.25):
    c_start, c_end = candidate["start"], candidate["end"]
    for clip in kept:
        if identity(clip) != identity(candidate):
            continue
        overlap = max(0, min(c_end, clip["end"]) - max(c_start, clip["start"]))
        shorter = min(c_end - c_start, clip["end"] - clip["start"])
        if shorter > 0 and overlap / shorter >= threshold:
            return True
    return False


def prefilter(results, limit=CANDIDATE_LIMIT, max_clip=MAX_CLIP_SECONDS):
    stats = {"missing": 0, "short": 0, "ads": 0, "repeat": 0, "overlap": 0, "trimmed": 0, "weak": 0}
    kept, seen = [], set()

    # results arrive best-first; keep only clips close enough to the best match
    top = max((r.get("score") or 0 for r in results), default=0)
    cutoff = max(SIMILARITY_FLOOR, top - TOP_BAND)

    for raw in results:
        if len(kept) >= limit:
            break

        if (raw.get("score") or 0) < cutoff:
            stats["weak"] += 1
            continue

        text = (raw.get("text") or "").strip()
        start, end = raw.get("start"), raw.get("end")

        if not raw.get("audio_file") or start is None or end is None:
            stats["missing"] += 1
            continue
        if not text or end - start < MIN_CLIP_SECONDS:
            stats["short"] += 1
            continue
        if is_ad(text):
            stats["ads"] += 1
            continue

        key = (raw.get("episode_id"), round(start), round(end),
               raw.get("episode_title"), text[:100])
        if key in seen:
            stats["repeat"] += 1
            continue
        seen.add(key)

        clip = dict(raw)
        clip["text"] = text
        if end - start > max_clip:
            clip["end"] = start + max_clip
            stats["trimmed"] += 1

        if overlaps_existing(clip, kept):
            stats["overlap"] += 1
            continue

        kept.append(clip)

    return kept, stats


def score_candidates(query, candidates, concepts, enough):
    """Score in parallel batches; stop early once `enough` clips are clearly good."""
    scored, good = [], 0
    with ThreadPoolExecutor(max_workers=SCORE_WORKERS) as pool:
        for i in range(0, len(candidates), SCORE_BATCH):
            batch = candidates[i:i + SCORE_BATCH]
            scores = list(pool.map(lambda c: relevance_score(query, c["text"], concepts), batch))
            for clip, score in zip(batch, scores):
                clip["relevance"] = score
                scored.append(clip)
                if score >= MIN_RELEVANCE:
                    good += 1
            if good >= enough:
                break
    return scored


def _shingles(text, n=4):
    words = re.findall(r"[a-z0-9']+", (text or "").lower())
    if len(words) < n:
        return {tuple(words)} if words else set()
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


def too_similar(text, chosen_shingles, threshold=SIMILAR_TEXT):
    """True when this clip says (nearly) the same words as one already chosen."""
    mine = _shingles(text)
    if not mine:
        return False
    for other in chosen_shingles:
        union = len(mine | other)
        if union and len(mine & other) / union >= threshold:
            return True
    return False


def select_clips(scored, max_segments, max_total_seconds, min_relevance, featured=None):
    ranked = sorted(scored, key=lambda c: c["relevance"], reverse=True)

    # Featured (Partner) shows first: their best clips get a guaranteed place
    seeded = []
    if featured:
        fpool = [c for c in ranked if matches_featured(c, featured) and c["relevance"] >= RELAXED_RELEVANCE]
        seeded = fpool[:min(FEATURED_MIN, FEATURED_MAX_PER_SOURCE)]
        log.info("Featured clips that reached %d: %d (guaranteed: %d)",
                 RELAXED_RELEVANCE, len(fpool), len(seeded))

    pool = [c for c in ranked if c["relevance"] >= min_relevance]
    if len(pool) < MIN_POOL:
        log.warning("Only %d clips reached %d; relaxing to %d",
                    len(pool), min_relevance, RELAXED_RELEVANCE)
        pool = [c for c in ranked if c["relevance"] >= RELAXED_RELEVANCE]

    selected, per_source, total = [], {}, 0.0
    chosen_shingles, repeats = [], 0
    for clip in seeded:
        selected.append(clip)
        chosen_shingles.append(_shingles(clip["text"]))
        src = source_of(clip)
        per_source[src] = per_source.get(src, 0) + 1
        total += clip["end"] - clip["start"]
    for clip in pool:
        if any(clip is c for c in selected):
            continue
        if len(selected) >= max_segments:
            break
        src = source_of(clip)
        cap = FEATURED_MAX_PER_SOURCE if (featured and matches_featured(clip, featured)) else MAX_PER_SOURCE
        if per_source.get(src, 0) >= cap:
            continue
        duration = clip["end"] - clip["start"]
        if selected and total + duration > max_total_seconds:
            continue                       # a shorter clip later may still fit
        if too_similar(clip["text"], chosen_shingles):
            repeats += 1                   # same words again (re-airs, repeated intros)
            continue
        selected.append(clip)
        chosen_shingles.append(_shingles(clip["text"]))
        per_source[src] = per_source.get(src, 0) + 1
        total += duration

    if repeats:
        log.info("Skipped %d clip(s) that repeated wording already in the blend", repeats)
    return selected, total


# ---------------------------------------------------------------------------
# Main builder
# ---------------------------------------------------------------------------

def speaker_step(clip):
    return {
        "type": "speaker",
        "audio_file": clip["audio_file"],
        "source_file": clip.get("source_file"),
        "start": clip["start"],
        "end": clip["end"],
        "text": clip["text"],
        "relevance": clip.get("relevance"),
        # metadata
        "episode_id": clip.get("episode_id"),
        "episode_title": clip.get("episode_title"),
        "episode_description": clip.get("episode_description"),
        "published": clip.get("published"),
        "podcast_id": clip.get("podcast_id"),
        "podcast_title": clip.get("podcast_title"),
        "podcast_description": clip.get("podcast_description"),
        "refined": clip.get("refined"),
    }


def add_bridges(selected, query):
    """Steps for the middle of the blend: the clips, with a short spoken
    transition whenever a long stretch would otherwise pass with no narration.

    A clip from a show the listener has not heard yet gets its own introduction
    (generate_blend adds it), which counts as narration for this purpose."""
    steps, heard, since, prev = [], set(), 0.0, None

    for clip in selected:
        key = identity(clip)
        gets_intro = key not in heard
        heard.add(key)

        if gets_intro:
            since = 0.0
        elif prev is not None and since >= BRIDGE_AFTER_SECONDS:
            text = generate_dateline_line(
                shorten(prev["text"], 25), text=shorten(clip["text"], 25),
                query=query, stage="bridge")
            if text:
                steps.append({"type": "narration", "text": text})
                since = 0.0

        steps.append(speaker_step(clip))
        since += clip["end"] - clip["start"]
        prev = clip

    return steps


def build_blend(query, max_segments=20, min_relevance=MIN_RELEVANCE,
                max_total_seconds=MAX_TOTAL_SECONDS, featured=None, refine=True):
    log.info("Building blend: %s", query)

    results = search(query, k=FEATURED_SEARCH_K if featured else 500) or []
    if not results:
        log.error("No search results.")
        return []

    excluded = load_excluded()
    if excluded:
        before = len(results)
        results = [r for r in results if not is_excluded(r, excluded)]
        log.info("Excluded shows %s: removed %d of %d search results",
                 sorted(excluded), before - len(results), before)
        if not results:
            log.error("Every search result came from an excluded show.")
            return []

    featured_candidates = []
    if featured:
        feat = [r for r in results if matches_featured(r, featured)]
        results = [r for r in results if not matches_featured(r, featured)][:500]
        best = max((r.get("score") or 0 for r in feat), default=0)
        featured_candidates, fstats = prefilter(feat, limit=FEATURED_CANDIDATES)
        log.info("Featured %s: %d search hits (best score %.3f) | candidates: %d | removed: %s",
                 featured, len(feat), best, len(featured_candidates), fstats)

    candidates, stats = prefilter(results)
    log.info("Search results: %d | candidates: %d | removed: %s",
             len(results), len(candidates), stats)
    candidates = featured_candidates + candidates
    if not candidates:
        return []

    concepts = expand_topic(query)
    scored = score_candidates(query, candidates, concepts, enough=max_segments * 3)
    log.info("Scored %d clips", len(scored))

    selected, total = select_clips(scored, max_segments, max_total_seconds, min_relevance,
                                   featured=featured)
    if not selected:
        log.error("No clips were relevant enough.")
        return []

    if refine:
        try:
            from scripts.refine_clips import refine_selected
            selected = refine_selected(query, selected, ask)
            # widening a clip to whole sentences can pull in a sponsor read that sat
            # next to it, so check the ad filter again on the refined text
            before = len(selected)
            selected = [c for c in selected
                        if matches_featured(c, featured) or not is_ad(c.get("text"))]
            if len(selected) < before:
                log.info("Removed %d clip(s) that became ads after refining", before - len(selected))
            total = sum(c["end"] - c["start"] for c in selected)
            # whole thoughts run longer; drop the weakest clips (last in the list,
            # never the featured ones at the front) until the blend fits the cap again
            dropped = 0
            while total > max_total_seconds and len(selected) > MIN_POOL:
                idx = next((k for k in range(len(selected) - 1, -1, -1)
                            if not matches_featured(selected[k], featured)), None)
                if idx is None:
                    break
                total -= selected[idx]["end"] - selected[idx]["start"]
                selected.pop(idx)
                dropped += 1
            if dropped:
                log.info("Dropped %d weakest clip(s) to keep the blend under %d seconds", dropped, max_total_seconds)
        except Exception as exc:
            log.warning("Clip refining failed (%s); using the original cuts", exc)

    # Spanish ads or guests get transcribed as English text; listen to each clip and keep English only
    try:
        from scripts.language_check import keep_english
        selected, total = keep_english(selected, scored, max_total_seconds, is_ad=is_ad,
                                       min_relevance=RELAXED_RELEVANCE)
    except Exception as exc:
        log.warning("Language check failed (%s); keeping the clips as they are", exc)

    shows = {source_of(c) for c in selected}
    log.info("Selected %d clips from %d shows, %.0f seconds of source audio",
             len(selected), len(shows), total)

    blend = [{"type": "narration",
              "text": generate_dateline_line("", query=query, stage="intro")}]

    blend.extend(add_bridges(selected, query))

    recent_context = "\n".join(shorten(c["text"], 20) for c in selected[-5:])
    blend.append({"type": "narration",
                  "text": generate_dateline_line(recent_context, query=query, stage="outro")})

    log.info("Built blend with %d steps", len(blend))
    return blend
