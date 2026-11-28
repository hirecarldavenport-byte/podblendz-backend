"""
claim_check.py  -  check the factual statements in a blend, then score it.

Run through generate_blend.py:

    python generate_blend.py "Your question" --check-claims

What it does, in plain terms:

  1. Reads the clips that made it into the blend and picks out up to 8 statements
     that assert something checkable (a research finding, a statistic, a
     cause-and-effect claim).  Opinions, stories and jokes are skipped.  Every
     statement must be a real quote from a clip, so nothing is invented.
  2. For each statement, looks for published research on PubMed (the US National
     Library of Medicine) and reads the abstracts it finds.
  3. Also asks: do the OTHER shows in this blend back the statement up, or
     disagree with it?
  4. Marks each statement  Supported  /  Backed by other shows only  /
     No source found  /  Disputed,  and feeds the results into the confidence
     score for the whole blend.

How the score is worked out (the "claim score"):
  Every checked statement earns points for the evidence behind it, and counts
  more or less depending on what kind of statement it is.

      evidence points                      statement weight
      research supports it    0.6 - 1.0    cause-and-effect claim   3
      other shows back it     0.4          statistic                2
      no source found         0            research finding         2
      other show disagrees   -0.4          definition               1
      research conflicts     -1.0
      research is mixed       0

  Score = sum(weight x points) / sum(weight), kept between 0 and 1.
  Cause-and-effect claims weigh most because they are the ones that mislead
  people when wrong.  Statements that could not be checked are left out.
  The numbers are judgement calls in one place near the top of this file,
  so you can change them as you review real blends.

What it can NOT do:
  * It reads abstracts, not full papers.  "Supported" means a published study
    reports something consistent, not that the statement is proven.
  * It only searches PubMed, so it suits health, brain and science topics best.
    Business, AI and economics claims will mostly come back "No source found".
  * A person should look at every "Disputed" and "No source found" line before
    anyone relies on the blend.  The report is written to help with that.

It never stops a blend from being built: if anything fails, the blend keeps the
old "Pending" label and the report says what went wrong.

Cost: one language-model call to pick the statements and one per statement to
judge it (about 9 small calls), plus up to 2 PubMed lookups per statement.
Optional: set PODBLENDZ_CONTACT_EMAIL so PubMed can reach you if there is a
problem (they ask for this).
"""

import json
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone

import requests

from blend_helpers import canonical_creator, creator_from_path

log = logging.getLogger("claim_check")

MODEL = "gpt-4o-mini"
VERIFY_MODEL = "gpt-4o"      # a stronger model double-checks every match before it counts
MAX_CLAIMS = 8
MAX_CLIP_CHARS = 1200
OTHER_CLIP_CHARS = 500
MAX_OTHER_CLIPS = 10
ABSTRACT_CHARS = 1400
PUBMED_RESULTS = 8
WIDE_RESULTS = 15             # studies pulled per query in the wider search
WIDE_MAX = 18                # most new studies judged in the wider search
POOL_MAX = 12                # studies found for other statements that get a second look
MIN_RELEVANCE = 0.85         # a paper must be at least this relevant to count (real matches score 1.0; near-misses about 0.8)
POOL_MIN_RELEVANCE = 0.90    # support found only through the second look must clear a higher bar
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
CONTACT = os.environ.get("PODBLENDZ_CONTACT_EMAIL", "").strip()
PAUSE = 0.4                  # PubMed allows 3 requests a second without a key

KIND_WEIGHT = {"causal_claim": 3, "statistic": 2, "research_finding": 2, "definition": 1}
DEFAULT_KIND = "research_finding"
POINTS_OTHER_SHOWS = 0.4         # other shows in the blend back it, no study found
POINTS_OTHER_DISAGREE = -0.4     # another show disagrees, no study either way
POINTS_RESEARCH_CONFLICT = -1.0  # a study conflicts with it
MIN_CHECKED_FOR_TOP = 3          # need this many checked statements to earn "Corroborated"
ONE_PAPER_FACTOR = 0.85          # a statement backed by a single paper earns a little less
CAP_ONE_SUPPORTED = 0.60         # blend score cap when only 1 statement has real research behind it
CAP_TWO_SUPPORTED = 0.75         # ... and when only 2 do
NO_SCORE_LABEL = "Perspectives"  # used when too few statements are testable to give a fair score
SKIP_KINDS = {"opinion", "personal_story", "advice", "general_remark"}

STATUS_TEXT = {
    "supported": "Supported by published research",
    "other_shows_only": "Backed by other shows only (no study found)",
    "no_source": "No source found - check by hand",
    "disputed": "Disputed - check by hand",
    "unchecked": "Could not be checked",
}


# ---------------------------------------------------------------------------
# Language-model helper
# ---------------------------------------------------------------------------

_client = None


def _chat_json(system, user, model=None):
    global _client
    if _client is None:
        from openai import OpenAI
        _client = OpenAI()
    response = _client.chat.completions.create(
        model=model or MODEL,
        temperature=0,
        response_format={"type": "json_object"},
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
    )
    return json.loads(response.choices[0].message.content)


# ---------------------------------------------------------------------------
# Step 1: the clips and the statements in them
# ---------------------------------------------------------------------------

def pretty(slug):
    return str(slug or "unknown").replace("_", " ").title()


def speaker_clips(blend):
    out = []
    for step in blend:
        if step.get("type") != "speaker":
            continue
        text = (step.get("text") or "").strip()
        if not text:
            continue
        show = canonical_creator(step.get("podcast_title")) or creator_from_path(step.get("audio_file")) or "unknown"
        out.append({"n": len(out) + 1, "show": show, "text": text[:MAX_CLIP_CHARS]})
    return out


def _squash(text):
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def extract_claims(clips, query):
    numbered = "\n\n".join(f"[Clip {c['n']}] ({pretty(c['show'])})\n{c['text']}" for c in clips)
    system = (
        "You find checkable factual statements in podcast transcript clips. "
        "A checkable statement is a SPECIFIC factual assertion that a scientific study could confirm or refute: "
        "a research finding, a statistic, or a cause-and-effect claim about health, the brain, behavior or society. "
        "Also SKIP statements that only define a social idea or value (for example what 'embracing neurodiversity' means) or that restate common sense. "
        "SKIP: personal stories and anecdotes (one person's experience), opinions, advice, general remarks "
        "(for example 'empathy is important', 'communication takes effort'), jokes, and anything vague. "
        "ALSO SKIP: metaphors and analogies (for example 'it is like a muscle'), universal truisms (for example "
        "'most relationships have conflict'), coaching tips and how-to techniques about what to say or do, and guesses or "
        "predictions the speaker hedges ('might', 'potentially', 'I think'). "
        "BUT a statement of what something does to the body, brain or health IS checkable, even when the speaker names no study "
        "and even when it says 'can' or 'tends to' (for example 'cold exposure increases dopamine', 'exercise lowers dementia risk'): "
        "the check is whether research supports it, not whether the speaker cited it. "
        "ALSO SKIP forecasts and predictions about the future (what 'might', 'could' or 'will' happen), and a speaker's own coined "
        "terms or frameworks (for example 'what I call the era of ...'). "
        "Label all of these advice, general_remark or opinion. "
        "SKIP fragments that only make sense with missing context (for example 'you will see a big reduction' without saying "
        "what causes it). "
        "The quote must include the thing being measured and any condition the speaker attaches (for example 'if you are highly fit'), "
        "so choose the 25 words that carry them. "
        "Never make a statement broader than what the speaker said: if the speaker describes their own experience, "
        "do not turn it into a claim about 'individuals' or 'people' in general. "
        "The standalone sentence must say no more than the quote says: one idea per statement, and never add a fact, cause or example that is not in the quote (do not join two claims with 'and'). "
        "Return JSON: {\"claims\": [{\"clip\": <clip number>, \"claim\": <the statement as one "
        "standalone sentence, no broader than the quote>, \"quote\": <up to 25 words copied EXACTLY from that clip>, "
        "\"kind\": <one of causal_claim (the speaker says X causes or prevents Y), statistic (a number or rate), "
        "research_finding (the speaker reports what studies or experts found), definition, "
        "or opinion / personal_story / advice / general_remark for anything that should be skipped>, "
        "\"search\": <3 to 6 plain keywords a medical librarian would search for, always including the disease or outcome the statement is about>}]}. "
        f"Return at most {MAX_CLAIMS} claims, the most specific and important first. "
        "Do not pad with weak items, but include every statement that fits the rules above. Return an empty list only if truly nothing qualifies."
    )
    data = _chat_json(system, f"Topic of the blend: {query}\n\n{numbered}")
    returned = data.get("claims") or []
    log.info("Statement finder looked at %d clip(s) and returned %d item(s).", len(clips), len(returned))
    if not returned:
        for c in clips:
            log.info("  Clip %d (%s, %d characters): %s", c["n"], pretty(c["show"]), len(c["text"]),
                     c["text"][:140].replace("\n", " "))
    by_n = {c["n"]: c for c in clips}
    claims, seen, skipped = [], set(), 0
    for item in (data.get("claims") or []):
        try:
            n = int(item.get("clip"))
        except (TypeError, ValueError):
            continue
        clip = by_n.get(n)
        claim = str(item.get("claim") or "").strip()
        quote = str(item.get("quote") or "").strip()
        search = str(item.get("search") or "").strip()[:100]
        if not clip or not claim or not quote or not search:
            continue
        if _squash(quote) not in _squash(clip["text"]):
            log.info("Dropped a statement whose quote is not in the clip: %s", quote[:60])
            continue
        key = _squash(claim)
        if key in seen:
            continue
        seen.add(key)
        kind = str(item.get("kind") or "").strip()
        if kind in SKIP_KINDS:
            log.info("Skipped (%s): %s", kind, claim[:60])
            skipped += 1
            continue
        if kind not in KIND_WEIGHT:
            kind = DEFAULT_KIND
        claims.append({"clip": n, "show": clip["show"], "claim": claim, "quote": quote,
                       "kind": kind, "weight": KIND_WEIGHT[kind], "search": search, "topic": query})
        if len(claims) >= MAX_CLAIMS:
            break
    return tighten_claims(claims, by_n), skipped


def tighten_claims(claims, by_n=None):
    """Make each statement say only what its quote says (no extra facts joined on)."""
    if not claims:
        return claims
    system = (
        "For each item, compare the STATEMENT with the QUOTE. If the statement contains any fact, cause or example "
        "that the quote does not say, rewrite the statement so it says only what the quote says (keep the quote's "
        "hedging, such as 'can' or 'is associated with'). Never drop the subject or a condition: the statement must say WHAT is "
        "reduced, increased or measured (for example 'the risk of dementia', not just 'the risk') and for WHOM or under what "
        "condition (for example 'people with high fitness'). Take them from the CLIP, never from outside knowledge. "
        "If the quote says nothing checkable, set keep to false. "
        "Also, if two items state the same finding, keep only the one with the clearer quote and set keep to false for the other. "
        "Return JSON: {\"items\": [{\"id\": <number>, \"statement\": \"<rewritten or original>\", \"keep\": true|false}]}."
    )
    def _clip_text(c):
        clip = (by_n or {}).get(c.get("clip"))
        return (clip["text"][:700] if clip else "")
    listing = "\n".join(f"- id {i} | STATEMENT: {c['claim']} | QUOTE: {c['quote']} | CLIP: {_clip_text(c)}"
                        for i, c in enumerate(claims))
    try:
        data = _chat_json(system, listing, model=VERIFY_MODEL)
    except Exception as exc:
        log.warning("Could not tighten statements (%s); keeping them as written.", exc)
        return claims
    out = []
    by_id = {}
    for it in (data.get("items") or []):
        try:
            by_id[int(it.get("id"))] = it
        except (TypeError, ValueError):
            pass
    for i, c in enumerate(claims):
        it = by_id.get(i)
        if it is None:
            out.append(c)
        elif it.get("keep") is not False:
            new = str(it.get("statement") or "").strip()
            if new and new != c["claim"]:
                log.info("Narrowed a statement to match its quote: %s", new[:70])
                c = dict(c, claim=new)
            out.append(c)
    return out


# ---------------------------------------------------------------------------
# Step 2: PubMed
# ---------------------------------------------------------------------------

def _params(extra):
    params = {"tool": "podblendz"}
    if CONTACT:
        params["email"] = CONTACT
    params.update(extra)
    return params


def pubmed_search(term, limit=None):
    r = requests.get(f"{EUTILS}/esearch.fcgi", timeout=20, params=_params(
        {"db": "pubmed", "term": term, "retmax": limit or PUBMED_RESULTS, "retmode": "json", "sort": "relevance"}))
    r.raise_for_status()
    ids = (r.json().get("esearchresult") or {}).get("idlist") or []
    time.sleep(PAUSE)
    if not ids:
        return []

    r = requests.get(f"{EUTILS}/efetch.fcgi", timeout=30, params=_params(
        {"db": "pubmed", "id": ",".join(ids), "retmode": "xml"}))
    r.raise_for_status()
    time.sleep(PAUSE)

    papers = []
    for art in ET.fromstring(r.content).findall(".//PubmedArticle"):
        pmid = (art.findtext(".//MedlineCitation/PMID") or art.findtext(".//PMID") or "").strip()
        title_node = art.find(".//ArticleTitle")
        title = "".join(title_node.itertext()).strip() if title_node is not None else ""
        abstract = " ".join("".join(t.itertext()).strip() for t in art.findall(".//Abstract/AbstractText")).strip()
        year = (art.findtext(".//JournalIssue/PubDate/Year") or
                (art.findtext(".//JournalIssue/PubDate/MedlineDate") or "")[:4]).strip()
        journal = (art.findtext(".//Journal/Title") or "").strip()
        if pmid and title and abstract:          # no abstract, nothing to judge
            papers.append({"pmid": pmid, "title": title, "journal": journal, "year": year,
                           "abstract": abstract[:ABSTRACT_CHARS],
                           "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"})
    return papers


# ---------------------------------------------------------------------------
# Step 3: judge one statement
# ---------------------------------------------------------------------------

def judge(claim, clips, papers):
    others = [c for c in clips if c["show"] != claim["show"]][:MAX_OTHER_CLIPS]
    other_text = "\n\n".join(f"[Clip {c['n']}] ({pretty(c['show'])})\n{c['text'][:OTHER_CLIP_CHARS]}" for c in others) or "(none)"
    paper_text = "\n\n".join(
        f"[PMID {p['pmid']}] {p['title']} ({p['journal']}, {p['year']})\n{p['abstract']}" for p in papers) or "(none)"

    system = (
        "You are a strict fact-checking assistant. Judge ONLY from the texts given, never from memory. "
        "'supports' means the text reports substantially the same specific finding about the same kind of "
        "people or things. Sharing a topic, a keyword or a general theme is NOT support: answer 'unrelated' "
        "(papers) or 'silent' (clips). A study of a different population, setting or question is 'unrelated'. "
        "'contradicts' means the text reports a clearly conflicting finding. "
        "For every 'supports' or 'contradicts' you MUST copy the exact words (at most 25) from that text that "
        "justify it into \"evidence\"; if you cannot, answer unrelated or silent. "
        "Return JSON: {\"other_clips\": [{\"clip\": <number>, \"relation\": \"supports|contradicts|silent\", "
        "\"evidence\": \"<exact words>\"}], "
        "\"papers\": [{\"pmid\": \"<id>\", \"relation\": \"supports|contradicts|unrelated\", "
        "\"relevance\": <0 to 1>, \"evidence\": \"<exact words from the abstract>\"}]}."
    )
    user = (f"STATEMENT TO CHECK:\n{claim['claim']}\n\nOTHER CLIPS IN THE BLEND:\n{other_text}\n\n"
            f"PUBLISHED ABSTRACTS:\n{paper_text}")
    data = _chat_json(system, user)

    valid_clips = {c["n"]: c["show"] for c in others}
    clip_text = {c["n"]: c["text"][:OTHER_CLIP_CHARS] for c in others}
    by_pmid = {p["pmid"]: p for p in papers}

    clip_results = []
    for item in (data.get("other_clips") or []):
        try:
            n = int(item.get("clip"))
        except (TypeError, ValueError):
            continue
        rel = item.get("relation")
        ev = str(item.get("evidence") or "").strip()
        if n in valid_clips and rel in ("supports", "contradicts"):
            if not ev or _squash(ev) not in _squash(clip_text[n]):
                continue                      # no real quote to back the judgement, so ignore it
            clip_results.append({"clip": n, "show": valid_clips[n], "relation": rel, "evidence": ev, "full": clip_text[n]})

    paper_results = []
    for item in (data.get("papers") or []):
        pmid = str(item.get("pmid") or "").strip()
        rel = item.get("relation")
        try:
            relevance = max(0.0, min(1.0, float(item.get("relevance"))))
        except (TypeError, ValueError):
            relevance = 0.0
        paper = by_pmid.get(pmid)
        ev = str(item.get("evidence") or "").strip()
        if paper and rel in ("supports", "contradicts") and relevance >= MIN_RELEVANCE:
            if not ev or _squash(ev) not in _squash(paper["abstract"]):
                continue                      # the quoted words are not in the abstract: do not count it
            paper_results.append({"evidence": ev, "abstract": paper["abstract"], "pmid": pmid, "title": paper["title"], "journal": paper["journal"],
                                  "year": paper["year"], "url": paper["url"],
                                  "relation": rel, "relevance": round(relevance, 2)})
    return clip_results, paper_results


def verify(claim, clip_results, paper_results):
    """Second opinion from a stronger model.  Each match is shown ONLY the quoted words
    and must prove it states the same thing.  Anything that fails is dropped."""
    items = []
    for c in clip_results:
        items.append({"id": f"c{c['clip']}", "relation": c["relation"], "quote": c.get("evidence", ""),
                      "full": c.get("full", "")})
    for p in paper_results:
        items.append({"id": f"p{p['pmid']}", "relation": p["relation"], "quote": p.get("evidence", ""),
                      "full": p.get("abstract", "")})
    if not items:
        return clip_results, paper_results
    system = (
        "You are a fair but careful reviewer. For each item you get a STATEMENT, a quoted passage, and the full text "
        "it came from. Answer holds=true if the full text reports a finding that supports the statement "
        "(relation=supports) or conflicts with it (relation=contradicts), at about the strength the statement claims. "
        "A hedged statement ('is associated with', 'can increase', 'may') is supported by a finding of association. "
        "If the statement names a kind of evidence (clinical trials, randomized trials, a meta-analysis), the text must report that "
        "kind of evidence or a synthesis of it; an observational follow-up of one patient group does not support 'clinical trials show'. "
        "The text must also be about the blend's topic: a finding about a different disease or outcome (for example diabetes, "
        "when the topic is dementia) does not support the statement, even if the numbers match. "
        "The text must report the same outcome as the statement: a paper on mental disorders does not support a statement about dementia, "
        "and a paper on one disease does not support a statement about another. "
        "For a statistic or a trend (a number, a percentage, something rising or shrinking), the text must report that same measure "
        "or direction for the same group; a text about a related problem, cause or consequence (for example a staff shortage, "
        "when the statement is about headcount) does not support it. "
        "If the statement is about living people, a study of dead bodies, tissue samples, animals or cells does not support it, "
        "and neither does a text that mentions the topic only in passing without testing it. "
        "Answer holds=false if the text only shares the topic, is about a different group or setting, is background "
        "or a general remark rather than a finding, or if the statement is clearly stronger than the text "
        "(the statement says 'causes', 'always' or 'dictates' but the text reports only a link or a modest effect). "
        "Return JSON: {\"items\": [{\"id\": \"<id>\", \"holds\": true|false}]}."
    )
    listing = "\n".join(
        f"- id {i['id']} | relation: {i['relation']} | quote: \"{i['quote']}\" | full text: {i['full'][:ABSTRACT_CHARS]}"
        for i in items)
    try:
        topic_line = f"BLEND TOPIC (what the speaker was discussing): {claim.get('topic', '')}\n\n" if claim.get("topic") else ""
        data = _chat_json(system, f"{topic_line}STATEMENT:\n{claim['claim']}\n\nITEMS:\n{listing}", model=VERIFY_MODEL)
    except Exception as exc:
        log.warning("Verification failed (%s); keeping nothing unverified.", exc)
        return [], []
    ok = {str(i.get("id")) for i in (data.get("items") or []) if i.get("holds") is True}
    return ([c for c in clip_results if f"c{c['clip']}" in ok],
            [p for p in paper_results if f"p{p['pmid']}" in ok])


def check_one(claim, clips):
    entry = dict(claim)
    entry.update({"papers": [], "other_shows": [], "status": "unchecked", "note": "", "pubmed_ok": False})
    try:
        papers = pubmed_search(claim["search"])
        words = claim["search"].split()
        while not papers and len(words) > 2:     # PubMed wants every word to match; drop the last one and try again
            words = words[:-1]
            papers = pubmed_search(" ".join(words))
    except Exception as exc:                     # network down, PubMed busy...
        log.warning("PubMed lookup failed for %r: %s", claim["search"], exc)
        entry["note"] = f"PubMed lookup failed: {exc.__class__.__name__}"
        papers = []
        pubmed_failed = True
    else:
        pubmed_failed = False
        entry["pubmed_ok"] = True

    try:
        clip_results, paper_results = judge(claim, clips, papers)
        clip_results, paper_results = verify(claim, clip_results, paper_results)
        for c in clip_results:
            c.pop("full", None)
        for p in paper_results:
            p.pop("abstract", None)
    except Exception as exc:
        log.warning("Judging failed for %r: %s", claim["claim"][:60], exc)
        entry["note"] = (entry["note"] + " " if entry["note"] else "") + f"Judging failed: {exc.__class__.__name__}"
        return entry

    entry["papers"] = paper_results
    entry["other_shows"] = clip_results
    entry["_papers"] = papers
    entry["_pubmed_failed"] = pubmed_failed
    _grade(entry)
    return entry


def _grade(entry):
    """Set the status and points from the papers and other-show matches on the entry."""
    supports_p = [p for p in entry["papers"] if p["relation"] == "supports"]
    contra_p = [p for p in entry["papers"] if p["relation"] == "contradicts"]
    supports_s = [c for c in entry["other_shows"] if c["relation"] == "supports"]
    contra_s = [c for c in entry["other_shows"] if c["relation"] == "contradicts"]
    entry.pop("disputed_by", None)

    if contra_p:
        entry["status"] = "disputed"
        entry["disputed_by"] = "research"
        if supports_p:
            entry["note"] = "Mixed evidence: some studies support it and some conflict."
    elif supports_p:
        entry["status"] = "supported"
        if contra_s:
            entry["note"] = (entry.get("note", "") + " Another show in the blend disagrees.").strip()
    elif contra_s:
        entry["status"] = "disputed"
        entry["disputed_by"] = "other shows"
    elif supports_s:
        entry["status"] = "other_shows_only"
    elif entry.get("_pubmed_failed"):
        entry["status"] = "unchecked"          # we could not look, so do not say "none found"
    else:
        entry["status"] = "no_source"
        if not entry.get("_papers"):
            entry["note"] = "PubMed returned no papers with an abstract for this search."
    entry["points"] = claim_points(entry)


def broaden_search(entry, clips):
    """If the first search found nothing that backs a statement, try two other searches written the way a
    researcher would title the paper (no specific numbers), and judge only the new papers."""
    if entry["status"] not in ("no_source", "other_shows_only") or entry.get("_pubmed_failed"):
        return
    try:
        data = _chat_json(
            "You write PubMed searches. Given a statement from a podcast, write 2 different short searches (3 to 7 plain words each) "
            "that a researcher would use to find a published study on the same finding. Name the exposure and the outcome, and always include the disease or outcome from the blend topic. "
            "Do NOT include specific numbers, percentages or step counts. "
            "Return JSON: {\"queries\": [\"...\", \"...\"]}.",
            f"BLEND TOPIC: {entry.get('topic', '')}\nSTATEMENT: {entry['claim']}")
        queries = [str(q).strip() for q in (data.get("queries") or []) if str(q).strip()][:2]
        seen = {p["pmid"] for p in entry.get("_papers", [])}
        new = []
        for q in queries:
            for p in pubmed_search(q, limit=WIDE_RESULTS):
                if p["pmid"] not in seen:
                    seen.add(p["pmid"])
                    new.append(p)
        if not new:
            return
        entry["_papers"] = entry.get("_papers", []) + new
        _, found = judge(entry, [], new[:WIDE_MAX])
        _, found = verify(entry, [], found)
    except Exception as exc:
        log.warning("Wider search failed for %r: %s", entry["claim"][:60], exc)
        return
    if found:
        for p in found:
            p.pop("abstract", None)
        entry["papers"] = entry["papers"] + found
        entry["note"] = (entry.get("note", "") + " Support came from a wider search without the exact numbers.").strip()
        _grade(entry)
        log.info("Wider search found support for: %s", entry["claim"][:70])


def recheck_with_pool(entries):
    """Each statement was searched on its own, so the same finding can get a study in one search and
    none in another.  Give every unsupported statement a second look at the studies found for the others."""
    pool = {}
    for e in entries:
        for p in e.get("_papers", []):
            pool.setdefault(p["pmid"], p)
    for e in entries:
        if e["status"] not in ("no_source", "other_shows_only"):
            continue
        seen = {p["pmid"] for p in e.get("_papers", [])}
        candidates = [p for pm, p in pool.items() if pm not in seen][:POOL_MAX]
        if not candidates:
            continue
        try:
            _, found = judge(e, [], candidates)
            _, found = verify(e, [], found)
            found = [p for p in found if p.get("relevance", 0) >= POOL_MIN_RELEVANCE]
        except Exception as exc:
            log.warning("Second look failed for %r: %s", e["claim"][:60], exc)
            continue
        if found:
            for p in found:
                p.pop("abstract", None)
            e["papers"] = e["papers"] + found
            e["note"] = (e.get("note", "") + " Support came from studies found while checking other statements.").strip()
            _grade(e)
            log.info("Second look found support for: %s", e["claim"][:70])


# ---------------------------------------------------------------------------
# The claim score
# ---------------------------------------------------------------------------

def claim_points(entry):
    """Evidence points for one checked statement, from -1 to 1 (None = left out)."""
    status = entry.get("status")
    papers = entry.get("papers") or []
    support = [p["relevance"] for p in papers if p["relation"] == "supports"]
    conflict = [p for p in papers if p["relation"] == "contradicts"]

    if status == "unchecked":
        return None
    if conflict:
        return 0.0 if support else POINTS_RESEARCH_CONFLICT
    if support:
        factor = 1.0 if len(support) >= 2 else ONE_PAPER_FACTOR
        return round(max(support) * factor, 2)
    if status == "disputed":
        return POINTS_OTHER_DISAGREE
    if status == "other_shows_only":
        return POINTS_OTHER_SHOWS
    return 0.0


def claim_score(claims, skipped=0):
    """Weighted score for the whole blend, 0 to 1, and the label it earns."""
    rows = [c for c in claims if c.get("points") is not None]
    if not rows:
        return None

    total_weight = sum(c["weight"] for c in rows)
    raw = sum(c["weight"] * c["points"] for c in rows) / total_weight
    score = round(max(0.0, min(raw, 1.0)), 2)

    supported_n = sum(1 for c in rows if c["status"] == "supported")
    if supported_n <= 1:
        score = min(score, CAP_ONE_SUPPORTED)
    elif supported_n == 2:
        score = min(score, CAP_TWO_SUPPORTED)

    research_conflicts = sum(1 for c in rows if c.get("disputed_by") == "research")
    disputed = sum(1 for c in rows if c["status"] == "disputed")
    checked = len(rows)

    if research_conflicts >= 1 or disputed >= 2:
        label = "Contested"
    elif supported_n >= MIN_CHECKED_FOR_TOP and score >= 0.85 and disputed == 0:
        label = "Corroborated"
    elif supported_n >= 2 and score >= 0.70:
        label = "Supported"
    elif score >= 0.50:
        label = "Emerging"
    else:
        label = "Unverified"
    # "Perspectives" is for blends that are mostly lived experience: few checkable statements,
    # or more statements skipped as opinion than checked.  A blend with real claims that we
    # simply could not match to a study keeps its score and its honest label instead.
    if (label in ("Emerging", "Unverified") and supported_n < 2 and research_conflicts == 0 and disputed == 0
            and (checked <= 3 or skipped >= checked)):
        label = NO_SCORE_LABEL
    return {"score": score, "label": label, "checked": checked, "supported": supported_n,
            "research_conflicts": research_conflicts, "disputed": disputed}


def explain(result, claims):
    n = result["checked"]
    sup = sum(1 for c in claims if c["status"] == "supported")
    text = f"{sup} of {n} checked statement{'' if n == 1 else 's'} supported by published research"
    if result["research_conflicts"]:
        k = result["research_conflicts"]
        text += f"; {k} conflict{'s' if k == 1 else ''} with research"
    elif result["disputed"]:
        text += f"; {result['disputed']} disputed by another show"
    if result.get("label") == NO_SCORE_LABEL:
        return ("Mostly personal experience and general remarks. Fewer than 2 testable statements have published "
                "research behind them, so no fact-check score is given.")
    unmatched = n - sup
    if result.get("label") in ("Unverified", "Emerging") and unmatched:
        text += f"; {unmatched} could not be matched to a study"
    if result.get("supported", 0) < 3:
        text += "; score is capped because fewer than 3 statements have research behind them"
    return text + ". Only specific, checkable statements are counted; opinions and personal stories are skipped."


# ---------------------------------------------------------------------------
# Step 4: the whole blend
# ---------------------------------------------------------------------------

@dataclass
class _Source:                                  # used only if the project's own class is not importable
    source: str
    title: str
    url: str
    score: float


def _load_confidence_module():
    for name in ("podpal.intelligence.confidence", "podpal.confidence", "backend.confidence", "confidence"):
        try:
            return __import__(name, fromlist=["calculate_confidence"])
        except ImportError:
            continue
    return None


def check_blend(blend, board, query, pending):
    """
    Returns (confidence, report).
      confidence: the dict that goes into the blend's metadata.
      report:     everything found, for the saved report files.
    `pending` is the confidence dict to fall back to if checking cannot be done.
    """
    clips = speaker_clips(blend)
    report = {"query": query, "checked_at": datetime.now(timezone.utc).isoformat(),
              "method": "claim_check v11: statements extracted from clips, checked against PubMed "
                        "abstracts and the other shows in the blend",
              "claims": [], "error": None}

    if not clips:
        report["error"] = "No speaker clips to check."
        return pending, report

    try:
        claims, skipped = extract_claims(clips, query)
    except Exception as exc:
        log.warning("Could not pick out statements: %s", exc)
        report["error"] = f"Could not pick out statements: {exc.__class__.__name__}: {exc}"
        return pending, report

    if not claims:
        # Nothing specific enough to test (advice, stories, metaphors).  That is a result, not a failure:
        # label it Perspectives instead of leaving it "Not yet checked".
        module = _load_confidence_module()
        if module is None:
            report["error"] = "confidence.py not found, so no score was calculated."
            return pending, report
        shows = {c["show"] for c in clips}
        domain = module.domain_for_board(board)
        result = module.calculate_confidence([], len(shows), len(clips), 0, domain)
        meta = module.confidence_metadata(result, len(shows), len(clips), 0, domain)
        meta["consensus_score"] = meta["score"]
        meta["score"] = 0.0
        meta["label"] = NO_SCORE_LABEL
        meta["score_method"] = "claim-weighted v11"
        meta["explanation"] = ("Mostly advice, personal experience and general remarks. No specific research claims "
                               "were found to check, so no fact-check score is given.")
        meta.update({"claims_found": 0, "claims_checked": 0, "claims_supported": 0,
                     "claims_other_shows_only": 0, "claims_no_source": 0, "claims_disputed": 0,
                     "claims_unchecked": 0,
                     "checked_with": ["PubMed abstracts", "other shows in the blend"],
                     "checked_at": report["checked_at"]})
        report["confidence"] = {k: v for k, v in meta.items() if k != "supporting_sources"}
        return meta, report

    log.info("Checking %d statement(s)...", len(claims))
    report["claims"] = [check_one(c, clips) for c in claims]
    for e in report["claims"]:
        broaden_search(e, clips)
    recheck_with_pool(report["claims"])
    for c in report["claims"]:
        for k in [k for k in c if k.startswith("_")]:
            del c[k]

    if report["claims"] and not any(c["pubmed_ok"] for c in report["claims"]):
        report["error"] = ("PubMed could not be reached, so nothing was checked against research. "
                           "The blend keeps its Pending label. Check your internet connection and run it again.")
        return pending, report

    done = [c for c in report["claims"] if c["status"] != "unchecked"]
    if not done:
        report["error"] = report["error"] or "No statement could be checked (see notes)."
        return pending, report

    if not report["claims"]:
        report["error"] = "No checkable factual statements were found in the clips."
        return pending, report

    module = _load_confidence_module()
    if module is None:
        report["error"] = "confidence.py not found, so no score was calculated."
        return pending, report

    Source = getattr(module, "SupportingSource", _Source)
    seen, sources = set(), []
    for c in report["claims"]:
        for p in c["papers"]:
            if p["relation"] == "supports" and p["url"] not in seen:
                seen.add(p["url"])
                sources.append(Source(source="PubMed", title=p["title"], url=p["url"], score=p["relevance"]))

    disputed = sum(1 for c in report["claims"] if c["status"] == "disputed")
    shows = {c["show"] for c in clips}
    domain = module.domain_for_board(board)
    result = module.calculate_confidence(sources, len(shows), len(clips), disputed, domain)
    meta = module.confidence_metadata(result, len(shows), len(clips), disputed, domain)

    graded = claim_score(report["claims"], skipped)
    if graded is None:
        report["error"] = "No statement could be scored (see notes)."
        return pending, report

    meta["consensus_score"] = meta["score"]          # the old number: how many shows and clips there are
    meta["score"] = graded["score"]                   # what the site shows: the claim-weighted score
    meta["label"] = graded["label"]
    meta["score_method"] = "claim-weighted v11"
    meta["explanation"] = explain(graded, report["claims"])

    counts = {k: sum(1 for c in report["claims"] if c["status"] == k) for k in STATUS_TEXT}
    meta.update({
        "claims_found": len(report["claims"]),
        "claims_checked": graded["checked"],
        "claims_supported": counts["supported"],
        "claims_other_shows_only": counts["other_shows_only"],
        "claims_no_source": counts["no_source"],
        "claims_disputed": counts["disputed"],
        "claims_unchecked": counts["unchecked"],
        "checked_with": ["PubMed abstracts", "other shows in the blend"],
        "checked_at": report["checked_at"],
    })
    report["confidence"] = {k: v for k, v in meta.items() if k != "supporting_sources"}
    return meta, report


# ---------------------------------------------------------------------------
# Saving the report
# ---------------------------------------------------------------------------

def report_text(report):
    lines = [f"CLAIM CHECK: {report.get('query', '')}", f"Checked: {report.get('checked_at', '')}", ""]
    conf = report.get("confidence")
    if conf:
        lines.append(f"Confidence: {conf.get('label')} | claim score {round(float(conf.get('score') or 0) * 100)} / 100")
        if conf.get("explanation"):
            lines.append(conf["explanation"])
        lines.append(f"Statements found: {conf.get('claims_found')} | supported: {conf.get('claims_supported')} | "
                     f"other shows only: {conf.get('claims_other_shows_only')} | no source: {conf.get('claims_no_source')} | "
                     f"disputed: {conf.get('claims_disputed')} | not checked: {conf.get('claims_unchecked')}")
        lines.append("")
    if report.get("error"):
        lines += [f"PROBLEM: {report['error']}", ""]

    order = {"disputed": 0, "no_source": 1, "unchecked": 2, "other_shows_only": 3, "supported": 4}
    for n, c in enumerate(sorted(report.get("claims", []), key=lambda x: order.get(x["status"], 9)), 1):
        lines.append(f"{n}. [{STATUS_TEXT.get(c['status'], c['status'])}]")
        lines.append(f"   Statement: {c['claim']}")
        lines.append(f"   From: {pretty(c['show'])}, clip {c['clip']}")
        lines.append(f"   They said: \"{c['quote']}\"")
        if c.get("points") is not None:
            lines.append(f"   Counts as: {c.get('kind', '').replace('_', ' ')}, weight {c.get('weight')}, "
                         f"evidence points {c['points']:+.2f}")
        for p in c["papers"]:
            verb = "Supports" if p["relation"] == "supports" else "CONFLICTS"
            lines.append(f"   {verb}: {p['title']} ({p['journal']}, {p['year']}) {p['url']}")
            if p.get("evidence"):
                lines.append(f"      because the abstract says: \"{p['evidence']}\"")
        for o in c["other_shows"]:
            verb = "Backed by" if o["relation"] == "supports" else "Disagreed with by"
            lines.append(f"   {verb}: {pretty(o['show'])}, clip {o['clip']}")
            if o.get("evidence"):
                lines.append(f"      who said: \"{o['evidence']}\"")
        if c.get("note"):
            lines.append(f"   Note: {c['note']}")
        lines.append("")

    lines.append("Reminder: this compares wording with published abstracts. It is a first pass, "
                 "not proof. Check every Disputed and No-source line by hand.")
    return "\n".join(lines)


def save_report(report, blend_id, folder="media"):
    os.makedirs(folder, exist_ok=True)
    base = os.path.join(folder, f"{blend_id}_claims")
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    with open(base + ".txt", "w", encoding="utf-8") as f:
        f.write(report_text(report))
    return base + ".txt"
