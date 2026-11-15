"""
Small, dependency-free helpers for generate_blend.py.

Kept separate so they can be tested without OpenAI, pydub, edge_tts, etc.
"""

import re
from typing import Iterable, Optional

BOARDS = [
    "Brain Health", "AI", "Science", "Relationships", "Parenting",
    "Finance", "Business", "Politics", "World Affairs", "Media",
]

# Order matters: the first rule that matches wins.
# Every pattern is whole-word (\b) so "raising" no longer matches "ai".
BOARD_RULES = [
    ("Brain Health", r"\b(brain|sleep|memory|dementia|alzheimer\w*|parkinson\w*|"
                     r"mental|cognitive|meditat\w*|resilien\w*|grief|adversity|"
                     r"longevity|aging|anxiety|depression|stress)\b"),
    ("Parenting",    r"\b(parent\w*|children|child|kids?|fathers?|mothers?|"
                     r"teen\w*|toddlers?|babies|baby)\b"),
    ("AI",           r"\b(ai|a\.i\.|artificial intelligence|automation|robots?|"
                     r"chatgpt|llms?|machine learning)\b"),
    ("Finance",      r"\b(money|wealth|retirement|invest\w*|finance|financial|"
                     r"savings?|stocks?|inflation|debt|taxes)\b"),
    ("Business",     r"\b(business|startups?|entrepreneur\w*|leadership|careers?|"
                     r"management|marketing|founders?)\b"),
    ("Relationships",r"\b(relationships?|marriage|dating|love|couples?|friendships?|"
                     r"divorce|family)\b"),
    ("Politics",     r"\b(politic\w*|president\w*|congress|election\w*|senate|"
                     r"democrat\w*|republican\w*|vaccine mandates?|mandatory)\b"),
    ("World Affairs",r"\b(war|iran|ukraine|russia|china|israel|nato|"
                     r"geopolitic\w*|foreign policy|immigration)\b"),
    ("Science",      r"\b(science|genetics?|genome|dna|physics|space|climate|"
                     r"microplastics?|methylation|biology|astronomy)\b"),
    ("Media",        r"\b(books?|reading|movies?|films?|music|culture|"
                     r"journalism|media|art)\b"),
]

_COMPILED = [(board, re.compile(p, re.IGNORECASE)) for board, p in BOARD_RULES]


def classify_board(query: str) -> Optional[str]:
    """Board name, or None when no rule matches (caller decides what to do)."""
    q = query or ""
    for board, pattern in _COMPILED:
        if pattern.search(q):
            return board
    return None


# ---------------------------------------------------------------------------
# Creator names
# ---------------------------------------------------------------------------

def canonical_creator(name: Optional[str]) -> Optional[str]:
    """
    One slug per show, so 'lex_fridman' and 'lex_fridman_podcast' merge.
    Returns None for empty values.
    """
    if not name:
        return None
    slug = re.sub(r"[^a-z0-9]+", "_", str(name).strip().lower()).strip("_")
    if not slug:
        return None
    for suffix in ("_podcast", "_show"):
        if slug.endswith(suffix) and len(slug) > len(suffix):
            slug = slug[: -len(suffix)]
    return slug


def creator_from_path(audio_file: Optional[str]) -> Optional[str]:
    """
    Fallback when a step has no podcast_title.  The show is the folder name,
    the same assumption the source-narration code already makes.
    """
    if not audio_file:
        return None
    parts = str(audio_file).replace("\\", "/").split("/")
    if len(parts) > 2:
        return canonical_creator(parts[-2])
    return None


# ---------------------------------------------------------------------------
# Episodes
# ---------------------------------------------------------------------------

def dedupe_episodes(episode_objects: Iterable[dict]) -> list[dict]:
    """Keep the first entry per episode (by id, else by title)."""
    seen: set[str] = set()
    out: list[dict] = []
    for ep in episode_objects:
        key = str(ep.get("episode_id") or ep.get("episode_title") or "")
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(ep)
    return out


# ---------------------------------------------------------------------------
# Duplicate-query detection
# ---------------------------------------------------------------------------

_SUFFIX = re.compile(r":\s*shared perspectives\s*$", re.IGNORECASE)


def base_title(title: str) -> str:
    return _SUFFIX.sub("", title or "").strip()


def normalize_query(text: str) -> str:
    """Lowercase, drop punctuation and quote styles, collapse spaces."""
    t = (text or "").lower().replace("’", "'").replace("‘", "'")
    t = re.sub(r"[^a-z0-9' ]+", " ", t)
    return " ".join(t.split())
