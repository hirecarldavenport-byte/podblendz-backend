"""
Keep blends in English.

Transcription runs with language="en", so when an episode has a Spanish ad or a guest
speaking another language, Whisper writes an English translation of it. That text can
match a blend question perfectly while the audio itself isn't English.

keep_english() listens to each chosen clip (a few seconds at its start, middle and end),
asks a small multilingual Whisper model which language it hears, drops any clip that
isn't English, and fills the gap with the next-best clips that pass.

Needs:  pip install faster-whisper
The first run downloads the "tiny" model (about 75 MB). After that a clip takes about a
second on a normal PC, and every answer is remembered in media/language_cache.json so a
clip is only ever checked once. If faster-whisper isn't installed, blends build exactly
as before (with a warning).

Settings (environment variables, optional)
  LANG_CHECK=off             skip the check
  LANG_CHECK_MODEL=tiny      or base, for a slower but sharper ear
  LANG_CHECK_MIN_PROB=0.6    how sure the model must be that a window is NOT English
"""
import json
import logging
import os

import requests

log = logging.getLogger("build_blend")

MEDIA_ROOT = "media"
CACHE_DIR = os.path.join(MEDIA_ROOT, "cache")            # same folder AudioBuilder uses
RESULTS = os.path.join(MEDIA_ROOT, "language_cache.json")
WINDOW_SECONDS = 8
MIN_PROB = float(os.getenv("LANG_CHECK_MIN_PROB", "0.6"))
MAX_REPLACEMENT_CHECKS = 8

_model = None
_results = None


def _load_model():
    global _model
    if _model is None:
        from faster_whisper import WhisperModel          # raises ImportError if not installed
        _model = WhisperModel(os.getenv("LANG_CHECK_MODEL", "tiny"), device="cpu", compute_type="int8")
    return _model


def _cache():
    global _results
    if _results is None:
        try:
            with open(RESULTS, encoding="utf-8") as f:
                _results = json.load(f)
        except Exception:
            _results = {}
    return _results


def _save_cache():
    try:
        os.makedirs(MEDIA_ROOT, exist_ok=True)
        with open(RESULTS, "w", encoding="utf-8") as f:
            json.dump(_results or {}, f)
    except Exception:
        pass


def _local_audio(source):
    """the episode audio on disk, downloading it into the shared cache if needed"""
    if not source.startswith("http"):
        return source if os.path.exists(source) else None
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, source.split("?")[0].split("/")[-1])
    if not os.path.exists(path):
        print(f"⬇️ Downloading {os.path.basename(path)}")
        tmp = path + ".part"
        with requests.get(source, stream=True, timeout=60) as r:
            r.raise_for_status()
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(65536):
                    if chunk:
                        f.write(chunk)
        os.replace(tmp, path)
    return path


_episode_audio = {}


def _episode(path):
    from pydub import AudioSegment
    if path not in _episode_audio:
        if len(_episode_audio) > 6:
            _episode_audio.clear()
        _episode_audio[path] = AudioSegment.from_file(path).set_channels(1).set_frame_rate(16000)
    return _episode_audio[path]


def _windows(start, end):
    """up to three short windows: start, middle, end of the clip"""
    length = end - start
    if length <= WINDOW_SECONDS * 1.5:
        return [(start, end)]
    mid = start + length / 2
    spots = [start + 0.5, mid - WINDOW_SECONDS / 2, end - WINDOW_SECONDS - 0.5]
    return [(s, s + WINDOW_SECONDS) for s in spots]


def clip_language(clip):
    """('en', 0.97) style answer for the least-English window of a clip, or None if it can't tell"""
    import numpy as np
    key = f'{clip.get("audio_file")}|{round(clip["start"], 1)}|{round(clip["end"], 1)}'
    hit = _cache().get(key)
    if hit:
        return tuple(hit)
    path = _local_audio(clip["audio_file"])
    if not path:
        return None
    audio = _episode(path)
    model = _load_model()
    worst = ("en", 1.0)
    for s, e in _windows(float(clip["start"]), float(clip["end"])):
        seg = audio[int(s * 1000):int(e * 1000)]
        if len(seg) < 1500:
            continue
        samples = np.array(seg.get_array_of_samples()).astype(np.float32) / float(1 << (8 * seg.sample_width - 1))
        _, info = model.transcribe(samples, language=None, beam_size=1, without_timestamps=True)
        lang, prob = info.language, float(info.language_probability)
        if lang != "en" and prob >= MIN_PROB:
            worst = (lang, prob)
            break
    _results[key] = list(worst)
    return worst


def is_english(clip):
    try:
        ans = clip_language(clip)
    except Exception as exc:
        log.warning("Language check skipped for one clip (%s)", exc)
        return True
    if not ans:
        return True
    lang, prob = ans
    if lang != "en":
        log.info("Dropped a clip that isn't English (%s, %.0f%% sure): %s %.0f-%.0fs",
                 lang, prob * 100, clip.get("podcast_title") or clip.get("podcast_id") or "",
                 clip["start"], clip["end"])
        return False
    return True


def _overlaps(c, kept, threshold=0.25):
    for k in kept:
        if (k.get("source_file") or k.get("audio_file")) != (c.get("source_file") or c.get("audio_file")):
            continue
        overlap = max(0, min(c["end"], k["end"]) - max(c["start"], k["start"]))
        if overlap > threshold * min(c["end"] - c["start"], k["end"] - k["start"]):
            return True
    return False


def keep_english(selected, scored, max_total_seconds, is_ad=None, min_relevance=0):
    """drop non-English clips from `selected`, then refill from `scored` (best first)"""
    if os.getenv("LANG_CHECK", "on").lower() in ("off", "0", "no"):
        return selected, sum(c["end"] - c["start"] for c in selected)
    try:
        _load_model()
    except ImportError:
        log.warning("Language check is off: run  pip install faster-whisper  to turn it on")
        return selected, sum(c["end"] - c["start"] for c in selected)

    kept = [c for c in selected if is_english(c)]
    dropped = len(selected) - len(kept)
    total = sum(c["end"] - c["start"] for c in kept)

    if dropped:
        checks, added = 0, 0
        for c in scored:
            if added >= dropped or checks >= MAX_REPLACEMENT_CHECKS:
                break
            if c in selected or _overlaps(c, kept):
                continue
            if (c.get("relevance") or 0) < min_relevance:
                continue
            if is_ad and is_ad(c.get("text")):
                continue
            length = c["end"] - c["start"]
            if total + length > max_total_seconds:
                continue
            checks += 1
            if is_english(c):
                kept.append(c)
                total += length
                added += 1
        log.info("Language check: dropped %d non-English clip(s), added %d replacement(s)", dropped, added)
    else:
        log.info("Language check: all %d clips are English", len(kept))
    _save_cache()
    return kept, total
