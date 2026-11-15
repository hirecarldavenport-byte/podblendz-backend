"""
check_index.py  -  run from the project root:

    python check_index.py

Shows what kind of search index you have and where the results stop being
relevant, so we can set a sensible similarity cutoff.
"""

import logging

from scripts.search_chunks import search, index

logging.basicConfig(level=logging.WARNING)

kind = {0: "inner product (higher score = better match)",
        1: "L2 distance (LOWER score = better match)"}
print("Index type  :", type(index).__name__)
print("Metric      :", kind.get(index.metric_type, index.metric_type))
print("Vectors     :", index.ntotal)
print()

query = input("Type a topic to test (for example: How does sleep affect memory?): ").strip()
results = search(query, k=500)

print(f"\nGot {len(results)} results. Reading down the ranking:\n")
for rank in (1, 5, 10, 20, 50, 100, 200, 300, 500):
    if rank <= len(results):
        r = results[rank - 1]
        text = (r.get("text") or "").replace("\n", " ")[:110]
        print(f"#{rank:<4} score={r['score']:.4f}  {str(r.get('podcast_title')):<22} {text}")

print("\nLook for the rank where the text stops being about your topic.")
print("Send me this output and I'll pick the cutoff.")
