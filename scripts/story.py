#!/usr/bin/env python3
"""story.py: select and reorder spoken passages into a shorter, coherent reel.

Claude (or the user) reads the numbered transcript, writes a story spec, and this
script turns it into keep_ranges in the new order. The render step then rebuilds
captions, zooms, b-roll and sfx from the new ranges (`reel_edit.py --from-edl`).

Usage:
  python3.10 story.py sentences <edl.json>            # numbered sentences with times
  python3.10 story.py apply <edl.json> <story.json>   # write the reordered plan into edl.json

story.json:
  {"title": "optional hook card text (do not repeat the spoken hook)",
   "sections": [
     {"label": "hook", "spans": [[164.51, 167.29], [173.19, 179.38]]},
     {"label": "context", "spans": [[9.09, 16.91]]}, ...]}
Spans are source seconds on clip c1 unless a span carries a third item, the clip id.
Only transcribed words inside a span are kept. Words the planner already marked for
deletion (fillers, retakes) are dropped. Pauses inside a span longer than the preset
max_pause are cut. Section order is the output order; the first section is the hook.
"""
import json
import re
import sys


def load(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def sentences(edl):
    """Print numbered sentences (break on . ? ! or a pause > 1.2 s) with source times."""
    for c in edl["clips"]:
        ws = c.get("plan_words") or c.get("words") or []
        cur = []
        k = 0
        for i, w in enumerate(ws):
            cur.append(w)
            nxt = ws[i + 1] if i + 1 < len(ws) else None
            if re.search(r"[.?!]$", w["w"]) or nxt is None or nxt["s"] - w["e"] > 1.2:
                text = " ".join(x["w"] for x in cur)
                print(f"{c['id']} S{k:02d} {cur[0]['s']:7.2f}-{cur[-1]['e']:7.2f} | {text}")
                cur, k = [], k + 1


def ranges_for_span(words, a, b, P):
    """Kept words inside [a, b], grouped into ranges split at pauses > max_pause."""
    kept = [w for w in words if w["s"] >= a - 0.02 and w["e"] <= b + 0.02 and w.get("del") is None]
    out = []
    for w in kept:
        if out and w["s"] - out[-1]["last_e"] <= P["max_pause"]:
            out[-1]["last_e"] = w["e"]
            out[-1]["n"] += 1
        else:
            out.append({"first_s": w["s"], "last_e": w["e"], "n": 1})
    return out, len(kept)


def apply(edl, story):
    """Replace keep_ranges with the story order; force derived layers to rebuild."""
    P = edl["preset"]
    clips = {c["id"]: c for c in edl["clips"]}
    segs, log = [], []
    for si, sec in enumerate(story["sections"]):
        role = "hook" if si == 0 else "body"
        n_words = 0
        for sp in sec["spans"]:
            cid = sp[2] if len(sp) > 2 else "c1"
            words = clips[cid].get("plan_words") or clips[cid]["words"]
            rs, n = ranges_for_span(words, sp[0], sp[1], P)
            n_words += n
            for r in rs:
                segs.append({"clip": cid, "in": round(max(0.0, r["first_s"] - P["pad_before"]), 6),
                             "out": round(r["last_e"] + P["pad_after"], 6), "role": role})
        log.append({"section": sec.get("label", f"s{si}"), "spans": sec["spans"], "words": n_words})
    if not segs:
        raise SystemExit("story produced no ranges")
    edl["keep_ranges"] = segs
    edl["fingerprint"] = None  # forces --from-edl to rebuild captions, zooms, b-roll, sfx
    edl.setdefault("hook", {})
    edl["hook"]["mode"] = "story"
    edl["hook"]["title"] = story.get("title")
    edl["story"] = log
    edl["warnings"] = [w for w in edl.get("warnings", []) if "targets" not in w]
    edl["warnings"].append(f"story mode: {len(story['sections'])} sections, {len(segs)} ranges, order set by hand")
    return edl, sum(s["out"] - s["in"] for s in segs)


def main(argv):
    if len(argv) >= 2 and argv[0] == "sentences":
        sentences(load(argv[1]))
    elif len(argv) >= 3 and argv[0] == "apply":
        edl, dur = apply(load(argv[1]), load(argv[2]))
        with open(argv[1], "w", encoding="utf-8") as f:
            json.dump(edl, f, ensure_ascii=False, indent=1)
        for s in edl["story"]:
            print(f"{s['section']:>10}: {s['words']} words")
        print(f"story written: {len(edl['keep_ranges'])} ranges, about {dur:.1f} s before speed")
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
