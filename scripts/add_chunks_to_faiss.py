"""
add_chunks_to_faiss.py

Adds NEW chunk files to the existing search index (chunk_index.faiss + chunk_id_map.json)
without re-embedding the chunks already in it. Backs both files up first.

    python scripts\\add_chunks_to_faiss.py chunked_segments\\core_blendz\\creating_a_life_worth_living --dry-run
    python scripts\\add_chunks_to_faiss.py chunked_segments\\core_blendz\\creating_a_life_worth_living

Uses the same rules as embed_chunks_to_faiss.py: data["chunks"][i]["text"], skips text
under 40 characters or 8 words, id = "<file path>_<i>", text-embedding-3-small, normalized.
"""

import argparse
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

import faiss
import numpy as np
from openai import OpenAI

INDEX_FILE = "chunk_index.faiss"
ID_MAP_FILE = "chunk_id_map.json"
MODEL = "text-embedding-3-small"
DIM = 1536
BATCH_SIZE = 100


def load_new_chunks(folder, known_ids):
    texts, ids, files = [], [], 0
    for file in sorted(Path(folder).rglob("*.json")):
        files += 1
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"⚠️ Could not read {file}: {exc}")
            continue
        chunks = data.get("chunks")
        if not isinstance(chunks, list):
            print(f"⚠️ {file} has no 'chunks' list (keys: {list(data.keys())[:8]}). Skipped.")
            continue
        for i, chunk in enumerate(chunks):
            text = (chunk.get("text") or "").strip()
            if not text or len(text) < 40 or len(text.split()) < 8:
                continue
            chunk_id = f"{file.as_posix()}_{i}"
            if chunk_id in known_ids:
                continue
            texts.append(text)
            ids.append(chunk_id)
    return files, texts, ids


def main():
    p = argparse.ArgumentParser()
    p.add_argument("folder", help="folder of chunk files to add")
    p.add_argument("--dry-run", action="store_true", help="count what would be added; change nothing")
    args = p.parse_args()

    if not Path(INDEX_FILE).exists() or not Path(ID_MAP_FILE).exists():
        print(f"❌ {INDEX_FILE} or {ID_MAP_FILE} not found. Run this from the backend folder.")
        return 1

    index = faiss.read_index(INDEX_FILE)
    id_map = json.loads(Path(ID_MAP_FILE).read_text(encoding="utf-8"))
    if index.ntotal != len(id_map):
        print(f"❌ Index has {index.ntotal} vectors but the id map has {len(id_map)} ids. Stopping.")
        return 1
    print(f"✅ Current index: {index.ntotal} chunks")

    files, texts, ids = load_new_chunks(args.folder, set(id_map))
    print(f"✅ {files} file(s) in {args.folder}; {len(texts)} new chunk(s) to add")
    if ids:
        print(f"   first id: {ids[0]}")
    if args.dry_run or not texts:
        print("[DRY] Nothing changed." if args.dry_run else "Nothing to add.")
        return 0

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for f in (INDEX_FILE, ID_MAP_FILE):
        shutil.copy2(f, f"{f}.bak-{stamp}")
    print(f"💾 Backups saved with suffix .bak-{stamp}")

    client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    for start in range(0, len(texts), BATCH_SIZE):
        batch = texts[start:start + BATCH_SIZE]
        response = client.embeddings.create(model=MODEL, input=batch)
        vectors = np.array([e.embedding for e in response.data]).astype("float32")
        faiss.normalize_L2(vectors)
        index.add(vectors)
        id_map.extend(ids[start:start + BATCH_SIZE])
        print(f"🔄 Added {min(start + BATCH_SIZE, len(texts))}/{len(texts)}")

    faiss.write_index(index, INDEX_FILE)
    Path(ID_MAP_FILE).write_text(json.dumps(id_map), encoding="utf-8")
    print(f"✅ Done. Index now has {index.ntotal} chunks.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
