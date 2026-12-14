"""B-roll: cutaway placement over A-roll (L-cuts), montage shots, beat detection."""
import os
import re
import subprocess

import numpy as np

from common import FFMPEG, fr, norm_word


def name_tokens(path, lang):
    """Words in a b-roll file name (e.g. 'street walk.mov' -> ['street', 'walk'])."""
    stem = os.path.splitext(os.path.basename(path))[0]
    return [norm_word(t, lang) for t in re.split(r"[^\w]+|_", stem) if len(t) >= 3 and not t.isdigit()]


def sentence_starts(tl_words):
    """Timeline times where a sentence starts."""
    out = []
    for k, w in enumerate(tl_words):
        if k == 0 or tl_words[k - 1]["w"].rstrip().endswith((".", "?", "!", "…")):
            out.append(w["s"])
    return out


def place_cutaways(brolls, tl_words, total, preset, lang):
    """Cutaways over the A-roll picture: name matches first, then about every broll_every_s.

    Returns inserts [{clip, src_in, src_out, start, end, reason}] in timeline seconds.
    """
    fps = preset["render"]["fps"]
    lo_s, hi_s = preset["broll_min_s"], preset["broll_max_s"]
    t_min = preset["broll_not_before_s"]
    inserts = []

    def free(a, b):
        return all(b + 0.5 <= x["start"] or a >= x["end"] + 0.5 for x in inserts)

    def add(clip, start, reason):
        d = min(hi_s, max(lo_s, 2.0), clip["duration"])
        start = fr(start, fps)
        end = fr(min(start + d, total - 0.4), fps)
        if end - start < min(lo_s, clip["duration"]) - 1e-6 or start < t_min or not free(start, end):
            return False
        mid = clip["duration"] / 2
        a = max(0.0, mid - (end - start) / 2)
        inserts.append({"clip": clip["id"], "src_in": round(a, 3), "src_out": round(a + end - start, 3),
                        "start": start, "end": end, "reason": reason})
        return True

    used = set()
    for b in brolls:
        toks = set(name_tokens(b["path"], lang))
        for w in tl_words:
            if w["role"] == "hook":
                continue
            if w["n"] and any(w["n"] == t or (len(t) >= 4 and w["n"].startswith(t)) for t in toks):
                if add(b, w["s"], f"name match: '{w['w']}'"):
                    used.add(b["id"])
                    break
    starts = [t for t in sentence_starts(tl_words) if t >= t_min]
    pool = [b for b in brolls if b["id"] not in used] + [b for b in brolls if b["id"] in used]
    every = preset["broll_every_s"]
    target, k = t_min + every / 2, 0
    while pool and starts:
        cands = [t for t in starts if t >= target - every / 2]
        if not cands:
            break
        t = min(cands, key=lambda x: abs(x - target))
        b = pool[k % len(pool)]
        if add(b, t, f"cadence ~every {every}s at a sentence boundary"):
            k += 1
        starts = [s for s in starts if s > t]
        target = t + every
    inserts.sort(key=lambda x: x["start"])
    return inserts


# ---------------------------------------------------------------- montage

def montage_cuts(total, preset, beats=None):
    """Cut times for a b-roll-only montage: every N beats when beats are given, else fixed shots."""
    fps = preset["render"]["fps"]
    if beats is not None and len(beats) > 1:
        n = preset["beats_per_cut"]
        cuts = [0.0] + [fr(b, fps) for b in beats[n::n] if b < total - 0.2]
        if cuts[-1] < total:
            cuts.append(fr(total, fps))
        return cuts
    step = preset["montage_shot_s"]
    cuts = [fr(i * step, fps) for i in range(int(total / step) + 1)]
    if total - cuts[-1] > 0.2:
        cuts.append(fr(total, fps))
    else:
        cuts[-1] = fr(total, fps)
    return cuts


def montage_shots(brolls, cuts):
    """Assign b-roll clips to montage slots, cycling clips and advancing a pointer inside each."""
    ptr = {b["id"]: b["duration"] * 0.25 for b in brolls}
    shots = []
    for k, (a, b) in enumerate(zip(cuts, cuts[1:])):
        c = brolls[k % len(brolls)]
        d = b - a
        s = ptr[c["id"]]
        if s + d > c["duration"]:
            s = max(0.0, (c["duration"] - d) / 2)
        ptr[c["id"]] = s + d
        shots.append({"clip": c["id"], "src_in": round(s, 3), "src_out": round(min(s + d, c["duration"]), 3),
                      "start": a, "end": b, "reason": "montage shot"})
    return shots


# ---------------------------------------------------------------- beats

def load_mono(path, sr=22050, max_s=600):
    """Decode audio to mono float32 at sr."""
    raw = subprocess.run([FFMPEG, "-v", "error", "-t", str(max_s), "-i", path, "-ac", "1", "-ar", str(sr),
                          "-f", "f32le", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32), sr


def onset_envelope(x, sr, win=512, hop=128):
    """Spectral-flux onset strength (log magnitude, half-wave rectified), one value per hop."""
    n = 1 + (len(x) - win) // hop if len(x) >= win else 0
    if n < 4:
        return np.zeros(1), hop / sr
    idx = np.arange(win)[None, :] + hop * np.arange(n)[:, None]
    frames = x[idx] * np.hanning(win)[None, :]
    mag = np.log1p(10 * np.abs(np.fft.rfft(frames, axis=1)))
    flux = np.maximum(0, np.diff(mag, axis=0)).sum(axis=1)
    flux = np.concatenate([[0], flux])
    flux = flux - np.convolve(flux, np.ones(16) / 16, mode="same")
    return np.maximum(flux, 0), hop / sr


def detect_beats(path, bpm_range=(70, 180)):
    """Beat times (s) and tempo: autocorrelation tempo, comb phase, then least-squares refinement."""
    x, sr = load_mono(path)
    env, dt = onset_envelope(x, sr)
    if env.max() <= 0:
        return [], 0.0
    t_off = 512 / 2 / sr
    e = env - env.mean()
    ac = np.correlate(e, e, mode="full")[len(e) - 1:]
    lo, hi = int(60.0 / bpm_range[1] / dt), int(60.0 / bpm_range[0] / dt)
    lag = lo + int(np.argmax(ac[lo:hi + 1]))
    period = lag * dt
    phases = [env[p::lag].sum() for p in range(lag)]
    p0 = int(np.argmax(phases))
    dur = len(x) / sr
    pred = np.arange(p0 * dt, dur, period)
    hits = []
    for k, t in enumerate(pred):
        i0, i1 = int((t - 0.07) / dt), int((t + 0.07) / dt) + 1
        i0, i1 = max(i0, 0), min(i1, len(env))
        if i1 <= i0:
            continue
        j = i0 + int(np.argmax(env[i0:i1]))
        if env[j] > 0.3 * env.max():
            hits.append((k, j * dt))
    if len(hits) >= 4:
        ks, ts = np.array([h[0] for h in hits], float), np.array([h[1] for h in hits])
        period, t0 = np.polyfit(ks, ts, 1)
    else:
        t0 = p0 * dt
    t0 = t0 - t_off + onset_lead(x, sr, t0 - t_off)
    while t0 - period >= -0.02:
        t0 -= period
    beats = [round(float(max(0.0, t0 + k * period)), 4) for k in range(int((dur - t0) / period) + 1)]
    return beats, round(float(60.0 / period), 2)


def onset_lead(x, sr, t):
    """Fine correction: distance from t to the sample-accurate energy rise near t (+-40 ms)."""
    a, b = int(max(0, (t - 0.04) * sr)), int(min(len(x), (t + 0.04) * sr))
    if b - a < 64:
        return 0.0
    seg = np.abs(x[a:b])
    h = int(0.002 * sr)
    env = np.convolve(seg, np.ones(h) / h, mode="same")
    thr = env.min() + 0.3 * (env.max() - env.min())
    i = int(np.argmax(env > thr))
    return (a + i) / sr - t
