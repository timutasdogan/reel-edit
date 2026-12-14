"""Transcription with whisper.cpp + word re-alignment to real audio energy + speech guard.

whisper-cli JSON (`-ojf`, verified on whisper.cpp in this machine, Dec 2026):
  top level keys: systeminfo, model, params, result, transcription
  transcription[i] = {
     "timestamps": {"from": "00:00:01,300", "to": "..."},
     "offsets":    {"from": 1300, "to": 1860},          # milliseconds
     "text": " Most",                                    # leading space = new word
     "tokens": [{"text": " Most", "timestamps": {...}, "offsets": {"from","to"},
                 "id": 4534, "p": 0.98, "t_dtw": 266}]   # t_dtw in centiseconds, -1 if DTW off
  }
  With `-ml 1 -sow` each entry is about one word. An entry whose text does not start with a
  space continues the previous word. Tokens whose text starts with "[_" (e.g. [_BEG_],
  [_TT_65]) are special and skipped.

Finding: whisper's own offsets are contiguous (each word's "to" equals the next word's "from")
and swallow pauses, often by 0.5-1 s. DTW token times (`-nfa --dtw large.v3.turbo`; DTW is
silently disabled while flash attention is on) are close to word onsets. So word edges are
rebuilt from the audio: voiced islands from an RMS envelope; DTW anchors decide which island
each word belongs to; island edges become word edges. Every pause is therefore real silence.
"""
import hashlib
import os
import re
import wave

import numpy as np

from common import FFMPEG, load_json, log, norm_word, run, save_json

MODEL = os.path.expanduser("~/.cache/whisper-models/ggml-large-v3-turbo-q5_0.bin")
DTW_PRESET = "large.v3.turbo"
FILLER_PROMPTS = {
    "en": "Um, so, uh, I mean, like, um, you know, uh, okay.",
    "de": "Ähm, also, äh, halt, ähm, ja, äh, sozusagen.",
    "tr": "Şey, ııı, yani, eee, işte, ıı, hani, yani.",
}
# Known whisper hallucinations (subtitle credits and outros learned from YouTube data).
HALLUCINATIONS = {
    "en": ["thank you for watching", "thanks for watching", "i'll see you next time",
           "see you next time", "please subscribe", "subtitles by the amara.org community"],
    "tr": ["altyazı m.k.", "altyazı m.k", "izlediğiniz için teşekkürler", "abone olmayı unutmayın"],
    "de": ["untertitel im auftrag des zdf", "untertitel der amara.org-community",
           "untertitelung des zdf", "vielen dank fürs zuschauen", "bis zum nächsten mal"],
}
MIN_WORD_P = 0.15          # mean token probability below this = dropped
MAX_SHIFT = 4.0            # a word in silence may move to speech at most this far
FIX_MIN = 0.15             # log a timing_fix when an edge moves more than this
HOP = 0.01                 # envelope hop, seconds


def extract_wav(src, dst, sr=16000):
    """Decode the first audio stream to mono 16-bit PCM WAV."""
    run([FFMPEG, "-y", "-v", "error", "-i", src, "-map", "0:a:0", "-ac", "1", "-ar", str(sr),
         "-c:a", "pcm_s16le", dst])


def read_wav(path):
    """Return (float32 mono samples in -1..1, sample rate)."""
    with wave.open(path, "rb") as w:
        sr = w.getframerate()
        n = w.getnframes()
        ch = w.getnchannels()
        raw = w.readframes(n)
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return x, sr


def envelope_db(x, sr, hop=HOP):
    """RMS envelope in dB with one value per `hop` seconds."""
    h = max(1, int(sr * hop))
    n = len(x) // h
    if n == 0:
        return np.array([-120.0])
    fr = x[: n * h].reshape(n, h)
    rms = np.sqrt(np.mean(fr * fr, axis=1))
    return 20 * np.log10(rms + 1e-7)


def voiced_islands(db, fill_gap=0.08, min_island=0.03):
    """Speech-energy islands [(start, end)] in seconds, plus the threshold used."""
    p95 = float(np.percentile(db, 95))
    p10 = float(np.percentile(db, 10))
    thr = max(p10 + 9.0, p95 - 30.0, -60.0)
    v = db > thr
    runs = []
    i, n = 0, len(v)
    while i < n:
        if v[i]:
            j = i
            while j < n and v[j]:
                j += 1
            runs.append([i * HOP, j * HOP])
            i = j
        else:
            i += 1
    merged = []
    for r in runs:
        if merged and r[0] - merged[-1][1] < fill_gap:
            merged[-1][1] = r[1]
        else:
            merged.append(r)
    return [r for r in merged if r[1] - r[0] >= min_island], thr


def music_like(db, s, e):
    """True when an island looks like sustained music rather than speech.

    Speech dips 15+ dB between syllables many times per second; sustained music rarely does.
    Only judged on islands of 2 s or longer.
    """
    seg = db[int(s / HOP): int(e / HOP)]
    if e - s < 2.0 or len(seg) < 50:
        return False
    p90 = np.percentile(seg, 90)
    dips = float(np.mean(seg < p90 - 15))
    return dips < 0.04 and float(np.std(seg)) < 5.0


def run_whisper(wav, base, lang, use_dtw=True):
    """Run whisper-cli; return the parsed JSON. Retries without DTW, then fails."""
    cmd = ["whisper-cli", "-m", MODEL, "-l", lang, "-ml", "1", "-sow", "-ojf", "-of", base,
           "-f", wav, "-np", "--prompt", FILLER_PROMPTS.get(lang, "")]
    if use_dtw:
        cmd += ["-nfa", "--dtw", DTW_PRESET]
    p = run(cmd, check=False)
    if p.returncode != 0 or not os.path.exists(base + ".json"):
        if use_dtw:
            return run_whisper(wav, base, lang, use_dtw=False)
        raise RuntimeError(f"whisper-cli failed: {(p.stderr or '')[-800:]}")
    return load_json(base + ".json")


def parse_whisper(js):
    """Whisper JSON -> raw words [{w, from, to, anchor, p}] (seconds)."""
    words = []
    for ent in js.get("transcription", []):
        text = ent.get("text", "")
        toks = [t for t in ent.get("tokens", []) if not t.get("text", "").startswith("[_")]
        if not text.strip() or not toks:
            continue
        f = ent["offsets"]["from"] / 1000.0
        t = ent["offsets"]["to"] / 1000.0
        dtw = [tk["t_dtw"] / 100.0 for tk in toks if tk.get("t_dtw", -1) >= 0]
        probs = [float(tk.get("p", 1.0)) for tk in toks if re.search(r"\w", tk.get("text", ""))]
        if text.startswith(" ") or not words:
            words.append({"w": text.strip(), "from": f, "to": t,
                          "anchor": dtw[0] if dtw else f + 0.1, "p": probs})
        else:
            words[-1]["w"] += text.strip()
            words[-1]["to"] = t
            words[-1]["p"] += probs
    for w in words:
        w["p"] = round(float(np.mean(w["p"])) if w["p"] else 1.0, 3)
    return words


def guard_known_strings(words, lang):
    """Mark words that form a known hallucination phrase. Returns set of indices."""
    norms = [norm_word(w["w"], lang) for w in words]
    bad = set()
    phrases = HALLUCINATIONS.get(lang, []) + HALLUCINATIONS["en"]
    for ph in phrases:
        toks = [norm_word(t, lang) for t in ph.split()]
        toks = [t for t in toks if t]
        k = len(toks)
        for i in range(len(norms) - k + 1):
            if norms[i:i + k] == toks:
                bad.update(range(i, i + k))
    return bad


def align_words(raw, islands, db, lang):
    """Assign words to voiced islands and rebuild word edges from real audio.

    Returns (words, dropped). Dropped words carry a guard reason.
    """
    dropped = []
    known = guard_known_strings(raw, lang)
    music = [music_like(db, s, e) for s, e in islands]
    kept = []
    for i, w in enumerate(raw):
        reason = None
        if i in known:
            reason = "known hallucination string"
        elif w["p"] < MIN_WORD_P:
            reason = f"low token probability {w['p']}"
        idx, dist = nearest_island(islands, w["anchor"])
        if reason is None and (idx is None or dist > MAX_SHIFT):
            reason = f"no speech energy within {MAX_SHIFT:.0f} s (silence)"
        if reason is None and music[idx]:
            reason = "music-like audio"
        if reason:
            dropped.append({"w": w["w"], "s": round(w["from"], 3), "e": round(w["to"], 3),
                            "reason": "hallucination_guard", "detail": reason})
            continue
        kept.append(dict(w, island=idx))
    # monotonic island order
    for j in range(1, len(kept)):
        if kept[j]["island"] < kept[j - 1]["island"]:
            kept[j]["island"] = kept[j - 1]["island"]
    words = []
    by_island = {}
    for w in kept:
        by_island.setdefault(w["island"], []).append(w)
    spans = island_spans(islands, by_island)
    for idx in sorted(by_island):
        ws = by_island[idx]
        a, b = spans[idx]
        edges = split_island(a, b, [w["anchor"] for w in ws], db)
        for w, (s, e) in zip(ws, edges):
            words.append({"w": w["w"], "s": round(s, 3), "e": round(e, 3),
                          "p": w["p"], "anchor": round(w["anchor"], 3),
                          "whisper": [round(w["from"], 3), round(w["to"], 3)]})
    return words, dropped


def timing_fixes(words, islands):
    """List words whose whisper span was moved onto real speech energy (logged as timing_fix)."""
    fixes = []
    for w in words:
        f, t = w["whisper"]
        if abs(w["s"] - f) > FIX_MIN or abs(w["e"] - t) > FIX_MIN:
            fixes.append({"w": w["w"], "whisper_s": f, "whisper_e": t, "s": w["s"], "e": w["e"],
                          "shift": round(w["s"] - f, 3),
                          "whisper_span_silent": round(silent_fraction(f, t, islands), 2),
                          "reason": "timing_fix"})
    return fixes


def silent_fraction(s, e, islands):
    """Fraction of [s, e] that lies outside every voiced island."""
    if e <= s:
        return 1.0
    voiced = sum(max(0.0, min(e, b) - max(s, a)) for a, b in islands)
    return max(0.0, 1.0 - voiced / (e - s))


def nearest_island(islands, t):
    """Index of the island containing t (or nearest) and the distance."""
    best, bd = None, 1e9
    for i, (s, e) in enumerate(islands):
        d = 0.0 if s <= t <= e else min(abs(t - s), abs(t - e))
        if d < bd:
            best, bd = i, d
    return best, bd


def island_spans(islands, by_island):
    """Island spans, extended over nearby word-less islands (stop closures, split syllables)."""
    spans = {i: list(islands[i]) for i in by_island}
    worded = sorted(by_island)
    for i, (s, e) in enumerate(islands):
        if i in by_island:
            continue
        prev = max([k for k in worded if k < i], default=None)
        nxt = min([k for k in worded if k > i], default=None)
        gp = s - spans[prev][1] if prev is not None else 1e9
        gn = spans[nxt][0] - e if nxt is not None else 1e9
        if min(gp, gn) <= 0.25 and (e - s) < 1.0:
            if gp <= gn:
                spans[prev][1] = e
            else:
                spans[nxt][0] = s
    return spans


def split_island(a, b, anchors, db):
    """Split island [a, b] among words with the given DTW anchors; snap to energy minima."""
    k = len(anchors)
    if k == 1:
        return [(a, b)]
    bounds = [a]
    for j in range(1, k):
        lo = bounds[-1] + 0.04
        hi = b - 0.04 * (k - j)
        t = min(max(anchors[j] - 0.06, lo), hi)
        t = snap_quiet(db, t, 0.06, lo, hi)
        bounds.append(t)
    bounds.append(b)
    return [(bounds[j], bounds[j + 1]) for j in range(k)]


def snap_quiet(db, t, win, lo, hi):
    """Move t to the quietest envelope frame within +-win, kept inside [lo, hi]."""
    i0 = max(int((max(lo, t - win)) / HOP), 0)
    i1 = min(int((min(hi, t + win)) / HOP) + 1, len(db))
    if i1 <= i0:
        return t
    return (i0 + int(np.argmin(db[i0:i1]))) * HOP + HOP / 2


def cache_key(path, lang):
    """Cache key from file identity + language + model."""
    st = os.stat(path)
    return hashlib.sha1(f"{os.path.abspath(path)}|{st.st_size}|{st.st_mtime}|{lang}|{MODEL}|v4".encode()).hexdigest()[:16]


def transcribe_clip(path, lang, work):
    """Transcribe one clip (cached). Returns dict with words, dropped, islands, threshold."""
    key = cache_key(path, lang)
    stem = re.sub(r"[^\w.-]+", "_", os.path.basename(path))
    cache = os.path.join(work, f"{stem}.{key}.transcript.json")
    if os.path.exists(cache):
        return load_json(cache)
    wav = os.path.join(work, f"{stem}.{key}.wav")
    extract_wav(path, wav)
    x, sr = read_wav(wav)
    db = envelope_db(x, sr)
    islands, thr = voiced_islands(db)
    if float(np.max(db)) < -50 or not islands:
        res = {"words": [], "dropped": [], "timing_fixes": [], "islands": [], "threshold_db": thr, "engine": "none (silent)"}
    else:
        js = run_whisper(wav, os.path.join(work, f"{stem}.{key}"), lang)
        raw = parse_whisper(js)
        words, dropped = align_words(raw, islands, db, lang)
        res = {"words": words, "dropped": dropped, "timing_fixes": timing_fixes(words, islands), "islands": [[round(s, 3), round(e, 3)] for s, e in islands],
               "threshold_db": round(thr, 1), "engine": "whisper-cli + dtw + energy alignment",
               "raw": [{k: w[k] for k in ("w", "from", "to", "anchor", "p")} for w in raw]}
    save_json(cache, res)
    try:
        os.remove(wav)
    except OSError:
        pass
    log(f"transcribed {os.path.basename(path)}: {len(res['words'])} words, {len(res['dropped'])} dropped")
    return res
