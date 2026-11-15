"""
scripts/search_chunks.py  (cleaned up)

search(query, k) -> list of chunk dicts, best match first.  Same fields as before,
plus `audio_key` (the stable S3 key).

Changes from the old version:
  * podcast_title was looked up and then thrown away, so any chunk whose show
    name lived in `podcast_title` instead of a `podcast` object came back as
    None.  That is where the null podcast names in published blends came from.
  * ~18 debug prints per result (9,000+ lines for one k=500 search) are now
    DEBUG-level logging.
  * `audio_key` is returned alongside the signed URL.
  * Signed links last 4 hours instead of 1, so a long run doesn't outlive them.
"""

import faiss
import json
import logging
import os
from pathlib import Path

import boto3
import numpy as np
from openai import OpenAI

log = logging.getLogger("search_chunks")

# =====================================================
# CONFIG
# =====================================================

INDEX_FILE = "chunk_index.faiss"
ID_MAP_FILE = "chunk_id_map.json"

CHUNK_DIR = Path("chunked_segments")

BUCKET = "podblendz-episode-audio"

MODEL = "text-embedding-3-small"

SIGNED_URL_SECONDS = 4 * 3600

# =====================================================
# CLIENTS
# =====================================================

client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])

s3 = boto3.client("s3")

# =====================================================
# LOAD INDEX
# =====================================================

log.info("Loading chunk FAISS index...")
index = faiss.read_index(INDEX_FILE)

with open(ID_MAP_FILE, "r", encoding="utf-8") as f:
    id_map = json.load(f)

log.info("Chunk index loaded: %d chunk ids", len(id_map))

# =====================================================
# CACHE
# =====================================================

chunk_cache = {}

# =====================================================
# HELPERS
# =====================================================


def generate_presigned_url(key, expiry=SIGNED_URL_SECONDS):
    try:
        return s3.generate_presigned_url(
            "get_object",
            Params={"Bucket": BUCKET, "Key": key},
            ExpiresIn=expiry,
        )
    except Exception as exc:
        log.warning("Failed signing URL for %s: %s", key, exc)
        return None


def normalize_podcast(podcast):
    if isinstance(podcast, dict):
        return podcast
    if isinstance(podcast, str):
        return {"title": podcast}
    return {}


# =====================================================
# LOAD FILE
# =====================================================


def load_chunk_file(file_path):
    if file_path in chunk_cache:
        return chunk_cache[file_path]

    try:
        with open(file_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        chunk_cache[file_path] = data
        return data
    except Exception as exc:
        log.warning("Failed loading %s: %s", file_path, exc)
        return None


# =====================================================
# FETCH CHUNK
# =====================================================


def fetch_chunk(chunk_id):
    try:
        file_path, idx_text = chunk_id.rsplit("_", 1)
        idx = int(idx_text)

        data = load_chunk_file(file_path)
        if not data:
            return None

        chunks = data.get("chunks", [])
        if idx >= len(chunks):
            return None

        chunk = chunks[idx]

        log.debug("chunk %s | keys=%s | episode_title=%r",
                  chunk_id, list(chunk.keys()), chunk.get("episode_title"))

        audio_key = (
            data.get("audio_file")
            or data.get("audio_s3_key")
            or data.get("audio_key")
        )
        audio_url = generate_presigned_url(audio_key) if audio_key else None

        # a plain-string title on the chunk or file, used when there is no
        # `podcast` object (the old code computed this and then ignored it)
        podcast_title = chunk.get("podcast_title") or data.get("podcast_title")

        podcast = normalize_podcast(chunk.get("podcast") or data.get("podcast"))

        return {
            # clip
            "text": chunk.get("text", ""),
            "start": chunk.get("start"),
            "end": chunk.get("end"),

            # chunk
            "duration": chunk.get("duration"),
            "segment_count": chunk.get("segment_count"),

            # audio
            "audio_file": audio_url,
            "audio_key": audio_key,
            "source": file_path,
            "source_file": file_path,

            # episode
            "episode_id": chunk.get("episode_id") or data.get("episode_id"),
            "episode_title": chunk.get("episode_title") or data.get("title"),
            "episode_description": data.get("description"),
            "published": data.get("published"),

            # podcast
            "podcast_id": podcast.get("id"),
            "podcast_title": podcast.get("title") or podcast_title,
            "podcast_description": podcast.get("description"),

            "category": chunk.get("category"),
        }

    except Exception as exc:
        log.warning("Failed chunk lookup %s: %s", chunk_id, exc)
        return None


# =====================================================
# SEARCH
# =====================================================


def search(query, k=20):
    log.info("Searching chunk index: %s", query)

    response = client.embeddings.create(model=MODEL, input=query)

    query_vector = np.array([response.data[0].embedding]).astype("float32")
    faiss.normalize_L2(query_vector)

    distances, indices = index.search(query_vector, k)

    results = []
    skipped = 0

    for i, idx in enumerate(indices[0]):
        if idx < 0 or idx >= len(id_map):
            skipped += 1
            continue

        chunk = fetch_chunk(id_map[idx])
        if not chunk:
            skipped += 1
            continue

        results.append({**chunk, "score": float(distances[0][i])})

    log.info("Retrieved %d chunks, skipped %d", len(results), skipped)

    if results:
        scores = [r["score"] for r in results]
        log.info("Score range: %.6f -> %.6f", min(scores), max(scores))
        log.debug("Sample: %s | %s",
                  results[0].get("podcast_title"), results[0].get("episode_title"))

    return results


# =====================================================
# QUICK TEST
# =====================================================

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    results = search("How do great leaders build trust?", k=20)

    print("\n===== TOP RESULTS =====\n")

    for i, result in enumerate(results, start=1):
        print(f"\n[{i}] score={result['score']:.4f}")
        print(f"podcast={result.get('podcast_title')}")
        print(f"episode={result.get('episode_title')}")
        print(f"duration={result.get('duration')}s")
        print(result["text"][:500])
        print("-" * 80)
