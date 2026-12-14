"""Cut plan for A-roll: head/tail, pauses, fillers, retakes, speech guard, hook, timeline, zooms."""
import math

from common import BREAK_AFTER, SENT_END, fr, is_number, norm_word, upper_lang


# ---------------------------------------------------------------- words

def prep_words(clip, lang):
    """Plan-ready word list for one clip: adds index, normalised text and delete slot."""
    out = []
    for i, w in enumerate(clip["words"]):
        out.append({"clip": clip["id"], "i": i, "w": w["w"], "s": w["s"], "e": w["e"],
                    "n": norm_word(w["w"], lang), "del": None})
    return out


def gap_before(ws, i):
    """Silence before word i (inf at clip start)."""
    return ws[i]["s"] - ws[i - 1]["e"] if i > 0 else math.inf


def gap_after(ws, i):
    """Silence after word i (inf at clip end)."""
    return ws[i + 1]["s"] - ws[i]["e"] if i + 1 < len(ws) else math.inf


def phrase_start(ws, i):
    """True if word i starts a phrase: clip start, after punctuation or after a 0.15 s pause."""
    if i == 0:
        return True
    return ws[i - 1]["w"].rstrip().endswith(BREAK_AFTER) or gap_before(ws, i) >= 0.15


# ---------------------------------------------------------------- retakes and fillers

def mark_retakes(ws, preset):
    """Keep the last take: when a 3+ word n-gram repeats within the window, cut the earlier take."""
    n, win = preset["retake_ngram"], preset["retake_window_s"]
    toks = [w["n"] for w in ws]
    found = []
    for j in range(len(ws)):
        if j + n > len(ws) or not phrase_start(ws, j):
            continue
        for i in range(j - n, -1, -1):
            if ws[j]["s"] - ws[i]["s"] > win:
                break
            if toks[i:i + n] == toks[j:j + n] and phrase_start(ws, i) and all(toks[i:i + n]):
                for k in range(i, j):
                    if ws[k]["del"] is None:
                        ws[k]["del"] = "retake"
                found.append({"clip": ws[j]["clip"], "earlier_take": [ws[i]["s"], ws[j - 1]["e"]],
                              "kept_take_starts": ws[j]["s"], "ngram": " ".join(toks[j:j + n])})
                break
    return found


def mark_fillers(ws, fillers, preset):
    """Cut 'always' fillers; cut 'context' fillers only when isolated by pauses on both sides."""
    notes = []
    gap = preset["context_filler_gap"]
    toks = [w["n"] for w in ws]
    for tier in ("always", "context"):
        for ph in sorted(fillers.get(tier, []), key=lambda p: -len(p.split())):
            p = ph.split()
            k = len(p)
            for i in range(len(ws) - k + 1):
                if toks[i:i + k] != p or any(ws[j]["del"] for j in range(i, i + k)):
                    continue
                if tier == "always":
                    for j in range(i, i + k):
                        ws[j]["del"] = f"filler: {ph}"
                elif gap_before(ws, i) >= gap and gap_after(ws, i + k - 1) >= gap:
                    for j in range(i, i + k):
                        ws[j]["del"] = f"context filler: {ph}"
                else:
                    notes.append({"clip": ws[i]["clip"], "t": ws[i]["s"], "word": ph,
                                  "note": "kept: context filler"})
    return notes


# ---------------------------------------------------------------- keep ranges

def keep_ranges_for_clip(ws, clip, preset, punch_idx=()):
    """Source keep ranges [(in, out)] for one clip from its kept words."""
    kept = [w for w in ws if w["del"] is None]
    if not kept:
        return []
    pb, pa, mp = preset["pad_before"], preset["pad_after"], preset["max_pause"]
    hold = preset.get("punchline_hold_s", 0.0)
    runs = [[kept[0]]]
    for prev, w in zip(kept, kept[1:]):
        deleted_between = any(x["del"] for x in ws[prev["i"] + 1:w["i"]])
        g = w["s"] - prev["e"]
        allowed = max(mp, hold) if prev["i"] in punch_idx else mp
        if deleted_between or (g > allowed and g > pb + pa + 0.02):
            runs.append([w])
        else:
            runs[-1].append(w)
    out = []
    for r_i, run_ in enumerate(runs):
        first, last = run_[0], run_[-1]
        lo = ws[first["i"] - 1]["e"] if first["i"] > 0 else 0.0
        hi = ws[last["i"] + 1]["s"] if last["i"] + 1 < len(ws) else clip["duration"]
        pad_in = preset["head_pad"] if r_i == 0 else pb
        tail = preset["tail_pad"] if r_i == len(runs) - 1 else pa
        if last["i"] in punch_idx and r_i < len(runs) - 1:
            tail = max(tail, hold - pb)  # total silence kept after a punchline = hold
        a = max(lo, first["s"] - pad_in, 0.0)
        b = min(hi, last["e"] + tail, clip["duration"])
        out.append([a, b])
    return out


def speech_guard(ranges, ws, clip, preset):
    """Never cut a gap holding >120 ms of speech energy that no deliberate cut covers.

    Returns (new ranges, log entries).
    """
    islands = clip.get("islands", [])
    dels = [(w["s"], w["e"]) for w in ws if w["del"]]
    logs, add = [], []
    edges = [[0.0, 0.0]] + ranges + [[clip["duration"], clip["duration"]]]
    for (a0, a1), (b0, b1) in zip(edges, edges[1:]):
        g0, g1 = a1, b0
        for s, e in islands:
            s2, e2 = max(s, g0), min(e, g1)
            if e2 - s2 <= 0:
                continue
            free = e2 - s2 - sum(max(0.0, min(e2, de) - max(s2, ds)) for ds, de in dels)
            if free > 0.12:
                add.append([max(g0, s2 - preset["pad_before"]), min(g1, e2 + preset["pad_after"])])
                logs.append({"clip": clip["id"], "s": round(s2, 3), "e": round(e2, 3),
                             "reason": "speech_guard",
                             "note": "speech energy in a transcript gap; kept, not cut"})
    if not add:
        return ranges, logs
    return merge_ranges(ranges + add), logs


def merge_ranges(rs, tol=0.0):
    """Sort and merge overlapping/touching ranges."""
    rs = sorted([list(r) for r in rs if r[1] > r[0]])
    out = []
    for r in rs:
        if out and r[0] <= out[-1][1] + tol:
            out[-1][1] = max(out[-1][1], r[1])
        else:
            out.append(r)
    return out


def quantize(ranges, fps, dur):
    """Snap ranges to the frame grid so audio and video segment lengths match."""
    out = []
    for a, b in ranges:
        a, b = fr(a, fps), min(fr(b, fps), math.floor(dur * fps) / fps)
        if out and a < out[-1][1]:
            a = out[-1][1]
        if b - a >= 1.0 / fps:
            out.append([round(a, 6), round(b, 6)])
    return out


def delete_ranges(ranges, ws, clip):
    """Complement of keep ranges with a reason for each removed interval."""
    out = []
    edges = [[0.0, 0.0]] + ranges + [[clip["duration"], clip["duration"]]]
    for k, ((_, a1), (b0, _)) in enumerate(zip(edges, edges[1:])):
        if b0 - a1 < 0.034:
            continue
        reasons = []
        for w in ws:
            if w["del"] and w["e"] > a1 and w["s"] < b0 and w["del"] not in reasons:
                reasons.append(w["del"])
        spoken = [w for w in ws if w["e"] > a1 and w["s"] < b0]
        if k == 0:
            reasons.insert(0, "head")
        elif k == len(edges) - 2:
            reasons.insert(0, "tail")
        elif not reasons or len(spoken) < 1:
            reasons.append(f"pause {b0 - a1:.2f}s")
        elif any(w2["s"] - w1["e"] > 0.2 for w1, w2 in zip(spoken, spoken[1:])):
            reasons.append("pause")
        out.append({"clip": clip["id"], "in": round(a1, 3), "out": round(b0, 3),
                    "reason": " + ".join(reasons),
                    "words": " ".join(w["w"] for w in spoken)})
    return out


# ---------------------------------------------------------------- sentences and hook

def sentences(all_words):
    """Split kept words (ordered across clips) into sentences."""
    out, cur = [], []
    for k, w in enumerate(all_words):
        cur.append(w)
        nxt = all_words[k + 1] if k + 1 < len(all_words) else None
        if w["w"].rstrip().endswith(SENT_END) or nxt is None or nxt["clip"] != w["clip"]:
            out.append(cur)
            cur = []
    return out


def _has(words_n, text, lst):
    """Count list entries present as words (single) or as phrases (multi-word)."""
    n = 0
    for item in lst:
        if " " in item:
            n += item in text
        else:
            n += item in words_n
    return n


def word_feature_score(n, hw, weights):
    """Hook weight of a single normalised word (used for punchlines and zoom keywords)."""
    sc = 0.0
    if is_number(n, hw["numbers"]):
        sc += weights["number"]
    if n in hw["contrast"]:
        sc += weights["contrast"]
    if n in hw["second_person"]:
        sc += weights["second_person"] - 0.01  # ties go to numbers/contrast words
    if n in hw["problem"]:
        sc += weights["problem"]
    return sc


def score_sentence(idx, sent, dur, hw, weights, mode, preset):
    """Score one sentence as a hook candidate; returns (score, parts)."""
    ns = [w["n"] for w in sent]
    text = " ".join(ns)
    parts = {}
    if sent[-1]["w"].rstrip().endswith("?"):
        parts["question"] = weights["question"]
    if _has(ns, text, hw["second_person"]):
        parts["second_person"] = weights["second_person"]
    if any(is_number(n, hw["numbers"]) for n in ns):
        parts["number"] = weights["number"]
    if _has(ns, text, hw["contrast"]):
        parts["contrast"] = weights["contrast"]
    if _has(ns, text, hw["problem"]):
        boost = weights["problem_first_boost"] if mode == "problem_first" else 1.0
        parts["problem"] = weights["problem"] * boost
    ok = preset["hook_words_min"] <= len(sent) <= preset["hook_words_max"] and dur <= preset["hook_max_s"]
    parts["length"] = weights["length_ok"] if ok else weights["length_bad"]
    if idx == 0:
        parts["first_sentence"] = weights["first_sentence"]
    return round(sum(parts.values()), 2), parts, ok


def kept_duration(sent, ranges_by_clip):
    """Duration a sentence occupies after cuts (span intersected with keep ranges)."""
    return sum(b - a for a, b in hook_ranges(sent, ranges_by_clip))


def hook_ranges(sent, ranges_by_clip, pad=0.0):
    """Keep ranges covering one sentence (for the cold-open copy)."""
    clip = sent[0]["clip"]
    s0, s1 = sent[0]["s"] - pad, sent[-1]["e"] + pad
    out = []
    for a, b in ranges_by_clip.get(clip, []):
        lo, hi = max(a, s0), min(b, s1)
        if hi > lo:
            out.append([lo, hi])
    return out


def decide_hook(sents, ranges_by_clip, hw, preset, hook_text=None):
    """Pick the hook per hook_mode; return the decision dict (with every candidate's score)."""
    mode = preset["hook_mode"]
    weights = hw["weights"]
    cands = []
    for i, s in enumerate(sents):
        dur = kept_duration(s, ranges_by_clip)
        sc, parts, ok = score_sentence(i, s, dur, hw["lang"], weights, mode, preset)
        cands.append({"index": i, "text": " ".join(w["w"] for w in s), "score": sc, "parts": parts,
                      "duration": round(dur, 2), "fits": ok, "clip": s[0]["clip"],
                      "src": [s[0]["s"], s[-1]["e"]]})
    dec = {"mode": mode, "margin": preset.get("hook_margin", 0), "candidates": cands,
           "chosen": 0 if cands else None, "cold_open": False, "decision": "no speech"}
    if not cands:
        return dec
    dec["decision"] = "keep: sentence 1 is the hook"
    if mode in ("flash_forward", "problem_first") and len(cands) > 1:
        later = [c for c in cands[1:] if c["fits"]]
        if later:
            best = max(later, key=lambda c: (c["score"], -c["index"]))
            if best["score"] >= cands[0]["score"] + dec["margin"]:
                dec.update(chosen=best["index"], cold_open=True,
                           decision=f"{mode}: sentence {best['index'] + 1} beats sentence 1 by "
                                    f"{best['score'] - cands[0]['score']:.1f} (margin {dec['margin']}); copied to the front")
            else:
                dec["decision"] = (f"keep: best later sentence {best['index'] + 1} scored {best['score']} "
                                   f"vs {cands[0]['score']} (margin {dec['margin']} not met)")
    ch = sents[dec["chosen"]]
    title = hook_text or title_window(ch, preset["hook_card_max_words"], hw)
    dec["title"] = title
    dec["title_source"] = "--hook-text" if hook_text else "hook sentence"
    return dec


def title_window(sent, k, hw):
    """Hook title: the sentence if <= k words, else the strongest contiguous window of <= k words.

    Window score = hook-word features inside it, +1.5 if it reaches the sentence end (keeps the
    question mark), +0.5 if it starts the sentence, -0.1 per word (shorter wins ties).
    """
    words = [w["w"] for w in sent]
    code = hw.get("code", "")
    if len(words) <= k:
        txt = shorten(words, k)
        return upper_lang(txt[0], code) + txt[1:] if txt else txt
    stop = set(hw["lang"].get("stopwords", []))
    best = None
    for i in range(len(words)):
        for j in range(i + 3, min(len(words), i + k) + 1):
            if sent[i]["n"] in stop and i > 0:
                continue
            sc = sum(word_feature_score(w["n"], hw["lang"], hw["weights"]) for w in sent[i:j])
            sc += 1.5 * (j == len(words)) + 0.5 * (i == 0) - 0.1 * (j - i)
            if best is None or sc > best[0]:
                best = (sc, i, j)
    _, i, j = best
    txt = " ".join(words[i:j]).rstrip(",.;:…")
    return upper_lang(txt[0], code) + txt[1:] if txt else txt


def shorten(words, k):
    """Hook sentence cut to at most k words, trailing commas/periods dropped."""
    out = " ".join(words[:k]).strip()
    q = words[-1].rstrip().endswith("?") if words else False
    out = out.rstrip(",.;:…")
    if q and not out.endswith("?") and len(words) > k:
        out += "?"
    return out


def punchline_words(sents, hook_idx, hw):
    """Shitpost punchlines: last word of ?/! sentences + the top-scoring word of the hook."""
    keys = set()
    for s in sents:
        if s[-1]["w"].rstrip().endswith(("?", "!")):
            keys.add((s[-1]["clip"], s[-1]["i"]))
    if hook_idx is not None and sents:
        hs = sents[hook_idx]
        scored = [(word_feature_score(w["n"], hw["lang"], hw["weights"]), k, w) for k, w in enumerate(hs)]
        best = max(scored, key=lambda x: (x[0], x[1]))
        if best[0] > 0:
            keys.add((best[2]["clip"], best[2]["i"]))
    return keys


# ---------------------------------------------------------------- timeline

def build_timeline(hook, sents, ranges_by_clip, aroll_ids, preset):
    """Ordered output segments (cold open copy first, then every clip's keep ranges)."""
    fps = preset["render"]["fps"]
    segs = []
    if hook.get("cold_open"):
        s = sents[hook["chosen"]]
        for a, b in hook_ranges(s, ranges_by_clip, pad=preset["pad_before"]):
            segs.append({"clip": s[0]["clip"], "in": fr(a, fps), "out": fr(b, fps), "role": "hook"})
    for cid in aroll_ids:
        for a, b in ranges_by_clip.get(cid, []):
            segs.append({"clip": cid, "in": a, "out": b, "role": "body"})
    return retime(segs, preset)


def retime(segs, preset):
    """Assign timeline start/end, index and alternating jump-cut scale to ordered segments."""
    t = 0.0
    js = preset["jumpcut_scale"]
    for k, sg in enumerate(segs):
        sg["index"] = k
        sg["t0"] = round(t, 6)
        t += sg["out"] - sg["in"]
        sg["t1"] = round(t, 6)
        sg["scale"] = 1.0 if k % 2 == 0 else js
    return segs


def map_words(segs, words_by_clip):
    """Timeline words: every kept word placed in each segment that contains it."""
    out = []
    for sg in segs:
        for w in words_by_clip.get(sg["clip"], []):
            if w["del"] is None and w["s"] >= sg["in"] - 0.02 and w["s"] < sg["out"]:
                ts = sg["t0"] + max(0.0, w["s"] - sg["in"])
                te = sg["t0"] + min(sg["out"], w["e"]) - sg["in"]
                out.append({"w": w["w"], "n": w["n"], "s": round(ts, 3), "e": round(max(te, ts + 0.04), 3),
                            "clip": w["clip"], "i": w["i"], "seg": sg["index"], "role": sg["role"]})
    return out


# ---------------------------------------------------------------- zooms

def plan_zooms(tl_words, segs, hw, preset, broll_spans=()):
    """Punch-ins at keyword starts (numbers, contrast words, last word of a question)."""
    z = preset["zoom"]
    out = []
    for w in tl_words:
        n = w["n"]
        why = None
        if is_number(n, hw["lang"]["numbers"]):
            why = "number"
        elif n in hw["lang"]["contrast"]:
            why = "contrast"
        elif w["w"].rstrip().endswith("?"):
            why = "question end"
        if not why:
            continue
        t = w["s"]
        if any(a - 0.1 <= t <= b + 0.1 for a, b in broll_spans):
            continue
        if sum(1 for o in out if t - o["start"] < 10.0) >= z["max_per_10s"]:
            continue
        if out and t < out[-1]["end"] + 0.3:
            continue
        sg = segs[w["seg"]]
        end = min(sg["t1"], t + preset["zoom_hold_s"])
        if end - t < 0.25:
            continue
        out.append({"start": round(t, 3), "end": round(end, 3), "seg": sg["index"],
                    "scale": z["scale"], "ramp_frames": z["ramp_frames"], "word": w["w"], "reason": why})
    return out
