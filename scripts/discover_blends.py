"""
scripts/discover_blends.py

Finds blend ideas in the transcripts you already have, without you choosing the topics.

    python scripts\\discover_blends.py                 # first run: about 10-20 minutes
    python scripts\\discover_blends.py --top 80        # more ideas
    python scripts\\discover_blends.py --recluster     # after adding many new transcripts

Run it from the project folder (the one with chunk_index.faiss).

How it works
  1. Reads every chunk's embedding straight out of chunk_index.faiss (no new embedding cost).
  2. Groups the chunks by meaning (k-means), so each group is one thing podcasters talk about.
  3. Scores each group: how many different shows talk about it, how many different
     categories those shows come from (the "surprising" signal), how tightly the
     clips agree, and how different it is from blends already on the site.
  4. For the best groups, gpt-4o-mini reads a few sample clips and writes one blend
     question in plain words (about 1 cent for the whole run).
  5. Tests each question the way generate_blend.py would search it, and counts how
     many shows really answer it, so the list favors blends that will come out full.

Output: discovered_blends.csv (opens in Excel), best first, with a ready-to-run
generate_blend.py command on every row.  Results are cached in discover_cache/,
so a second run takes a minute or two.
"""

import argparse
import csv
import json
import os
import random
import re
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

import faiss
import numpy as np
from openai import OpenAI

INDEX_FILE = "chunk_index.faiss"
ID_MAP_FILE = "chunk_id_map.json"
CACHE_DIR = Path("discover_cache")
OUT_FILE = "discovered_blends.csv"
EXCLUDE_FILE = "excluded_shows.txt"
BLENDS_URL = "https://api.podblendz.com/blends"

EMBED_MODEL = "text-embedding-3-small"
CHAT_MODEL = "gpt-4o-mini"

# the same search rules build_blend.py uses, so "predicted shows" means what you think it means
SEARCH_K = 500
SIMILARITY_FLOOR = 0.40
TOP_BAND = 0.15
MAX_PER_SOURCE = 2

SAMPLES_PER_GROUP = 8

# questions about the medium itself (credits, "support the show") are noise: every podcast has them
_META = re.compile(r"\b(podcast|podcasts|episode|episodes|listeners?|our show|this show|producers? and|editors?)\b",
                   re.IGNORECASE)

_AD = re.compile(
    r"\b(sponsor|sponsored by|brought to you by|promo code|discount code|use code|free trial|"
    r"subscribe|wherever you get (your )?podcasts|betterhelp|athletic greens|ag1|squarespace|"
    r"shopify|expressvpn|nordvpn|masterclass|eight sleep|insidetracker|hellofresh|"
    r"ziprecruiter|rocket money|cash app|mint mobile|manscaped|netsuite)\b|\.com\b|\bwww\.",
    re.IGNORECASE)

STYLE_EXAMPLES = [
    "What changes when you turn 30, and how do you stop living for other people's approval?",
    "How do trauma and isolation shape the brain, and can it still heal in adulthood?",
    "Are we addicted to our phones, work and busyness, and why don't we call it addiction?",
    "What does the science actually say about marijuana's health benefits and risks?",
]

client = OpenAI(api_key=os.environ.get("OPENAI_API_KEY"))


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# ---------------------------------------------------------------------------
# Chunk names -> show and category (straight from the path, no file reads)
#   chunked_segments/<category>/<show>/<episode>.json_<n>
# ---------------------------------------------------------------------------

def show_and_category(chunk_id):
    parts = chunk_id.replace("\\", "/").split("/")
    if len(parts) >= 4:
        return parts[2], parts[1]
    if len(parts) == 3:
        return parts[1], parts[1]
    return "unknown", "unknown"


def pretty(slug):
    return " ".join(w.capitalize() for w in (slug or "").split("_") if w)


def load_excluded():
    out = set()
    try:
        for line in open(EXCLUDE_FILE, encoding="utf-8"):
            line = line.split("#", 1)[0].strip().lower().replace(" ", "_")
            if line:
                out.add(line)
    except FileNotFoundError:
        pass
    return out


_files = {}


def chunk_text(chunk_id):
    try:
        path, n = chunk_id.rsplit("_", 1)
        if path not in _files:
            with open(path, encoding="utf-8") as f:
                _files[path] = json.load(f)
        return (_files[path].get("chunks") or [])[int(n)].get("text", "") or ""
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# 1-2. Vectors and groups (cached)
# ---------------------------------------------------------------------------

def build_groups(index, n_groups, recluster):
    CACHE_DIR.mkdir(exist_ok=True)
    cache = CACHE_DIR / f"groups_{n_groups}_{index.ntotal}.npz"
    if cache.exists() and not recluster:
        log(f"Using saved groups ({cache.name})")
        z = np.load(cache)
        return z["centroids"], z["assign"], z["sims"]

    log(f"Reading {index.ntotal:,} vectors from {INDEX_FILE} ...")
    x = index.reconstruct_n(0, index.ntotal).astype("float32")
    faiss.normalize_L2(x)

    log(f"Grouping into {n_groups} topics (this is the slow part, about 5-15 minutes) ...")
    km = faiss.Kmeans(x.shape[1], n_groups, niter=20, spherical=True, seed=7,
                      max_points_per_centroid=256, verbose=False)
    km.train(x)
    sims, assign = km.index.search(x, 1)
    centroids = km.centroids.copy()
    faiss.normalize_L2(centroids)
    np.savez_compressed(cache, centroids=centroids, assign=assign[:, 0].astype("int32"),
                        sims=sims[:, 0].astype("float32"))
    del x
    return centroids, assign[:, 0], sims[:, 0]


# ---------------------------------------------------------------------------
# 3. Scoring the groups
# ---------------------------------------------------------------------------

def existing_titles():
    try:
        with urllib.request.urlopen(BLENDS_URL, timeout=15) as r:
            data = json.load(r)
        items = data if isinstance(data, list) else data.get("blends") or data.get("items") or []
        return [b.get("title") for b in items if isinstance(b, dict) and b.get("title")]
    except Exception as exc:
        log(f"Could not read the blends already on the site ({exc}); skipping the novelty check")
        return []


def embed(texts):
    out = []
    for i in range(0, len(texts), 100):
        resp = client.embeddings.create(model=EMBED_MODEL, input=texts[i:i + 100])
        out.extend(d.embedding for d in resp.data)
    v = np.array(out, dtype="float32")
    faiss.normalize_L2(v)
    return v


def score_groups(id_map, n, centroids, assign, sims, excluded, title_vecs, min_shows):
    members = defaultdict(list)
    for i in range(n):
        members[int(assign[i])].append(i)

    groups = []
    for g, idxs in members.items():
        shows, cats = Counter(), set()
        for i in idxs:
            s, c = show_and_category(id_map[i])
            if s in excluded:
                continue
            shows[s] += 1
            cats.add(c)
        real = [s for s, k in shows.items() if k >= 2]        # a show that only grazes it once doesn't count
        if len(real) < min_shows:
            continue
        total = sum(shows.values())
        top_share = shows.most_common(1)[0][1] / total if total else 1
        cohesion = float(np.mean(sims[idxs]))
        novelty = 1.0
        if title_vecs is not None and len(title_vecs):
            novelty = float(1 - max(0.0, float((title_vecs @ centroids[g]).max())))
        groups.append({
            "group": g, "size": len(idxs), "shows": len(real),
            "categories": len({show_and_category(id_map[i])[1] for i in idxs
                               if show_and_category(id_map[i])[0] in real}),
            "top_share": top_share, "cohesion": cohesion, "novelty": novelty,
            "idxs": idxs,
        })

    for gr in groups:
        gr["pre_score"] = (min(gr["shows"], 20) * (1 - gr["top_share"]) *
                           (1 + 0.15 * min(gr["categories"] - 1, 5)) *
                           gr["cohesion"] * (0.4 + 0.6 * gr["novelty"]))
    groups.sort(key=lambda g: g["pre_score"], reverse=True)
    return groups


def samples_for(gr, id_map, sims):
    """The clip closest to the center of the group from each of several different shows."""
    order = sorted(gr["idxs"], key=lambda i: -sims[i])
    seen, out = set(), []
    for i in order:
        s, _ = show_and_category(id_map[i])
        if s in seen:
            continue
        text = chunk_text(id_map[i])
        if len(text.split()) < 25 or _AD.search(text):
            continue
        seen.add(s)
        out.append((s, " ".join(text.split()[:70])))
        if len(out) >= SAMPLES_PER_GROUP:
            break
    return out


# ---------------------------------------------------------------------------
# 4. A question for each group (cached)
# ---------------------------------------------------------------------------

def write_question(samples):
    clips = "\n".join(f"- [{pretty(s)}] {t}" for s, t in samples)
    prompt = f"""These are short clips from different podcasts that ended up in the same topic group:

{clips}

You write blend questions for PodBlendz, where clips from many podcasts answer one question.
Good questions sound like a curious person, not a textbook. Examples:
{chr(10).join('- ' + q for q in STYLE_EXAMPLES)}

Rules:
- One question, under 18 words, that most of these clips would actually answer.
- Use concrete words the speakers themselves use. Clever, abstract phrasing finds fewer clips.
- If the clips are ads, show intros or outros, credits (who produced or edited the show), requests to
  support, rate or review the show, small talk, or don't share a real subject, set "topic" to false.
- Never make the question about podcasts, episodes or listening; ask about the subject itself.

Reply with JSON only:
{{"topic": true, "theme": "2-4 words", "question": "...", "why_interesting": "one short sentence"}}"""
    resp = client.chat.completions.create(
        model=CHAT_MODEL, messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"}, temperature=0.4)
    try:
        return json.loads(resp.choices[0].message.content)
    except Exception:
        return {"topic": False}


# ---------------------------------------------------------------------------
# 5. Will it come out full?  Search each question like build_blend does.
# ---------------------------------------------------------------------------

def predicted_shows(index, id_map, qvec, excluded):
    D, I = index.search(qvec.reshape(1, -1), SEARCH_K)
    top = float(D[0][0]) if len(D[0]) else 0
    cutoff = max(SIMILARITY_FLOOR, top - TOP_BAND)
    per, cats = Counter(), set()
    for d, i in zip(D[0], I[0]):
        if i < 0 or i >= len(id_map) or d < cutoff:
            continue
        s, c = show_and_category(id_map[i])
        if s in excluded or per[s] >= MAX_PER_SOURCE * 3:
            continue
        per[s] += 1
        cats.add(c)
    return per, cats, top


# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Find blend ideas in your transcripts.")
    ap.add_argument("--groups", type=int, default=600, help="how many topic groups to make (default 600)")
    ap.add_argument("--top", type=int, default=50, help="how many ideas to write up (default 50)")
    ap.add_argument("--min-shows", type=int, default=4, help="skip groups with fewer shows than this")
    ap.add_argument("--recluster", action="store_true", help="regroup from scratch (after adding transcripts)")
    args = ap.parse_args()

    if not os.environ.get("OPENAI_API_KEY"):
        sys.exit("OPENAI_API_KEY is not set.")

    log("Loading index ...")
    index = faiss.read_index(INDEX_FILE)
    id_map = json.load(open(ID_MAP_FILE, encoding="utf-8"))
    n = min(index.ntotal, len(id_map))
    excluded = load_excluded()

    centroids, assign, sims = build_groups(index, args.groups, args.recluster)
    assign, sims = assign[:n], sims[:n]

    titles = existing_titles()
    title_vecs = embed(titles) if titles else None
    log(f"Blends already on the site: {len(titles)}")

    groups = score_groups(id_map, n, centroids, assign, sims, excluded, title_vecs, args.min_shows)
    log(f"Topic groups with at least {args.min_shows} shows: {len(groups)}")

    qcache_path = CACHE_DIR / "questions.json"
    qcache = json.load(open(qcache_path, encoding="utf-8")) if qcache_path.exists() else {}

    ideas, looked = [], 0
    for gr in groups:
        if len(ideas) >= args.top or looked >= args.top * 3:
            break
        looked += 1
        samples = samples_for(gr, id_map, sims)
        if len(samples) < 3:
            continue
        key = f"{gr['group']}:{len(gr['idxs'])}:{samples[0][1][:60]}"
        if key not in qcache:
            try:
                qcache[key] = write_question(samples)
            except Exception as exc:
                log(f"  question failed for group {gr['group']}: {exc}")
                continue
            json.dump(qcache, open(qcache_path, "w", encoding="utf-8"), indent=1)
        q = qcache[key]
        if not q.get("topic") or not q.get("question") or _META.search(q["question"]):
            continue
        ideas.append({**gr, **q, "samples": samples})
        log(f"  {len(ideas):>3}. {q['question']}")

    if not ideas:
        sys.exit("No ideas found. Try --min-shows 3.")

    log("Checking how many shows would answer each question ...")
    qvecs = embed([i["question"] for i in ideas])
    for idea, qv in zip(ideas, qvecs):
        per, cats, top = predicted_shows(index, id_map, qv, excluded)
        idea["pred_shows"] = len(per)
        idea["pred_categories"] = len(cats)
        idea["pred_show_names"] = ", ".join(pretty(s) for s, _ in per.most_common(8))
        idea["best_match"] = top
        # the final ranking: full blends first, a bonus for crossing categories,
        # and a nudge toward ideas the site doesn't have yet
        idea["score"] = round(min(len(per), 15) * (1 + 0.15 * min(len(cats) - 1, 5) if cats else 0)
                              * (0.5 + 0.5 * idea["novelty"]), 2)

    ideas.sort(key=lambda i: i["score"], reverse=True)

    with open(OUT_FILE, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["rank", "question", "theme", "score", "shows that would answer",
                    "categories crossed", "new vs. site (0-1)", "why it's interesting",
                    "sample shows", "sample clip", "command"])
        for r, i in enumerate(ideas, 1):
            s0 = i["samples"][0]
            cmd = f'python generate_blend.py "{i["question"]}" --check-claims --skip-publish'
            w.writerow([r, i["question"], i.get("theme", ""), i["score"], i["pred_shows"],
                        i["pred_categories"], round(i["novelty"], 2), i.get("why_interesting", ""),
                        i["pred_show_names"], f"[{pretty(s0[0])}] {s0[1]}", cmd])

    log(f"Done. {len(ideas)} ideas written to {OUT_FILE}")
    for r, i in enumerate(ideas[:10], 1):
        print(f"{r:>3}. ({i['pred_shows']} shows, {i['pred_categories']} categories)  {i['question']}")


if __name__ == "__main__":
    main()
