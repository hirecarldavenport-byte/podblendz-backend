"""One-time patch: turn on the language check in scripts/build_blend.py.
Run from the project root:  python scripts/add_language_check.py
Safe to run twice; it does nothing if the check is already in."""
import io, os, sys

PATH = os.path.join("scripts", "build_blend.py")
ANCHOR = '    shows = {source_of(c) for c in selected}\n    log.info("Selected %d clips'
BLOCK = '''    # Spanish ads or guests get transcribed as English text; listen to each clip and keep English only
    try:
        from scripts.language_check import keep_english
        selected, total = keep_english(selected, scored, max_total_seconds, is_ad=is_ad,
                                       min_relevance=RELAXED_RELEVANCE)
    except Exception as exc:
        log.warning("Language check failed (%s); keeping the clips as they are", exc)

'''
src = io.open(PATH, encoding="utf-8").read()
if "keep_english" in src:
    print("Already patched. Nothing to do."); sys.exit(0)
if src.count(ANCHOR) != 1:
    print("Couldn't find the spot to patch in", PATH, "- send it to Claude."); sys.exit(1)
io.open(PATH + ".before-langcheck", "w", encoding="utf-8").write(src)
io.open(PATH, "w", encoding="utf-8").write(src.replace(ANCHOR, BLOCK + ANCHOR))
print("Patched", PATH, "(backup saved as build_blend.py.before-langcheck)")
