"""Review outputs: edl.md, contact sheet, self-check and report.json."""
import difflib
import os

from PIL import Image

from audio import measure
from common import FFMPEG, MAGICK, log, norm_word, probe, run


def fmt(t):
    """Seconds as 0.00."""
    return f"{t:.2f}"


def write_edl_md(edl, path):
    """Human review table: source clip, source in/out, output in/out, action, reason."""
    names = {c["id"]: c["name"] for c in edl["clips"]}
    sp = edl["preset"].get("speed", 1.0)
    rows = []
    for k in edl["keep_ranges"]:
        rows.append((k["t0"], names[k["clip"]], k["in"], k["out"], k["t0"] / sp, k["t1"] / sp,
                     "keep (cold open copy)" if k["role"] == "hook" else "keep",
                     f"jump-cut scale {k['scale']}"))
    for d in edl["delete_ranges"]:
        rows.append((None, names[d["clip"]], d["in"], d["out"], None, None, "delete",
                     d["reason"] + (f" — \"{d['words']}\"" if d.get("words") else "")))
    for b in edl["broll"]:
        rows.append((b["start"], names[b["clip"]], b["src_in"], b["src_out"], b["start"] / sp, b["end"] / sp,
                     "b-roll cutaway (A-roll audio continues)", b["reason"]))
    for m in edl.get("montage_shots", []):
        rows.append((m["start"], names[m["clip"]], m["src_in"], m["src_out"], m["start"] / sp, m["end"] / sp,
                     "montage shot", m["reason"]))
    L = [f"# Edit decision list — {edl['goal']} / {edl['lang']}", "",
         f"- Input: `{edl['input_dir']}`",
         f"- Mode: {edl['mode']}; source {fmt(edl['source_duration'])} s -> edited {fmt(edl['edited_duration'])} s"
         + (f" (speed {sp}x)" if sp != 1 else ""),
         f"- Cuts: {len(edl['delete_ranges'])} delete ranges, {len(edl['keep_ranges'])} kept ranges, "
         f"{len(edl['broll'])} b-roll inserts, {len(edl['zooms'])} punch-ins, {len(edl['captions'])} captions", "",
         "## Timeline", "",
         "| source clip | src in | src out | out in | out out | action | reason |",
         "|---|---|---|---|---|---|---|"]
    order = sorted(rows, key=lambda r: (r[1], r[2]))
    for r in order:
        L.append(f"| {r[1]} | {fmt(r[2])} | {fmt(r[3])} | {fmt(r[4]) if r[4] is not None else '—'} | "
                 f"{fmt(r[5]) if r[5] is not None else '—'} | {r[6]} | {r[7]} |")
    h = edl.get("hook") or {}
    L += ["", "## Hook", "", f"- Mode: {h.get('mode')}; decision: {h.get('decision')}",
          f"- Title card: \"{h.get('title', '')}\" ({h.get('title_source', 'none')})", ""]
    cands = sorted(h.get("candidates", []), key=lambda c: -c["score"])[:3]
    if cands:
        L += ["| rank | sentence | score | parts | dur |", "|---|---|---|---|---|"]
        for i, c in enumerate(cands, 1):
            parts = ", ".join(f"{k} {v:+g}" for k, v in c["parts"].items())
            L.append(f"| {i} | {c['text']} | {c['score']} | {parts} | {c['duration']} |")
    if edl.get("zooms"):
        L += ["", "## Punch-ins", ""] + [f"- {fmt(z['start'] / sp)}–{fmt(z['end'] / sp)} s on \"{z['word']}\" ({z['reason']})"
                                         for z in edl["zooms"]]
    guard = edl.get("speech_guard", []) + edl.get("hallucination_guard", [])
    if guard:
        L += ["", "## Guards", ""] + [f"- {g['reason']}: {g.get('w', '')} {g.get('s', '')}–{g.get('e', '')} "
                                       f"{g.get('detail', g.get('note', ''))}" for g in guard]
    if edl.get("timing_fixes"):
        L += ["", f"## Timing fixes ({len(edl['timing_fixes'])})", "",
              "Whisper placed these words in silence or off their speech; moved onto real speech energy.", ""]
        for t in edl["timing_fixes"][:40]:
            L.append(f"- \"{t['w']}\" whisper {fmt(t['whisper_s'])}–{fmt(t['whisper_e'])} -> {fmt(t['s'])}–{fmt(t['e'])}")
    if edl.get("kept_notes"):
        L += ["", "## Kept context fillers", ""] + [f"- \"{n['word']}\" at {fmt(n['t'])} s: {n['note']}" for n in edl["kept_notes"]]
    L += ["", "## Warnings", ""] + ([f"- {w}" for w in edl["warnings"]] or ["- none"])
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")


def contact_sheet(final, path, work, fps=30):
    """Frames every 0.5 s for 0-3 s, then every 2 s; 4 columns; labelled with output seconds."""
    dur = probe(final)["duration"]
    times = [i * 0.5 for i in range(7)]
    t = 5.0
    while t < dur - 0.05:
        times.append(t)
        t += 2.0
    times = [x for x in times if x < dur - 0.02]
    fdir = os.path.join(work, "sheet")
    os.makedirs(fdir, exist_ok=True)
    for f in os.listdir(fdir):
        os.remove(os.path.join(fdir, f))
    sel = "+".join(f"eq(n\\,{int(round(x * fps))})" for x in times)
    run([FFMPEG, "-v", "error", "-y", "-i", final, "-vf", f"select='{sel}',scale=270:480",
         "-fps_mode", "passthrough", os.path.join(fdir, "f%03d.jpg")])
    files = sorted(os.listdir(fdir))
    args = [MAGICK, "montage", "-font", "/System/Library/Fonts/Supplemental/Arial.ttf", "-pointsize", "18",
            "-background", "#202020", "-fill", "white"]
    for x, f in zip(times, files):
        args += ["-label", f"{x:.1f}s", os.path.join(fdir, f)]
    args += ["-tile", "4x", "-geometry", "270x480+6+6", "-quality", "88", path]
    run(args)
    return times[: len(files)]


def check_safe_zone(states, zone, alpha_min=24):
    """Alpha bounding box of every rendered text state must sit inside the safe zone."""
    bad = []
    for p in states:
        im = Image.open(p)
        W, H = im.size
        bb = im.getchannel("A").point(lambda a: 255 if a > alpha_min else 0).getbbox()
        if not bb:
            continue
        fx = (bb[0] / W, bb[1] / H, bb[2] / W, bb[3] / H)
        if fx[0] < zone["x0"] - 1e-3 or fx[2] > zone["x1"] + 1e-3 or fx[1] < zone["y0"] - 1e-3 or fx[3] > zone["y1"] + 1e-3:
            bad.append({"state": os.path.basename(p), "box": [round(v, 4) for v in fx]})
    return bad


def verify_words(final, edl, work, lang):
    """Re-transcribe the final and diff its words against the kept words."""
    from transcribe import transcribe_clip
    res = transcribe_clip(final, lang, work)
    got = [norm_word(w["w"], lang) for w in res["words"]]
    sp = edl["preset"].get("speed", 1.0)
    want = [norm_word(w["w"], lang) for w in edl["timeline_words"]]
    sm = difflib.SequenceMatcher(a=want, b=got, autojunk=False)
    missing, extra = [], []
    for op, a0, a1, b0, b1 in sm.get_opcodes():
        if op in ("delete", "replace"):
            for k in range(a0, a1):
                missing.append({"word": edl["timeline_words"][k]["w"], "t": round(edl["timeline_words"][k]["s"] / sp, 2)})
        if op in ("insert", "replace"):
            extra += got[b0:b1]
    return {"kept_words": len(want), "final_words": len(got), "match_ratio": round(sm.ratio(), 3),
            "missing_or_clipped": missing, "extra_in_final": extra}


def self_check(final, edl, overlay, work, verify=False):
    """Loudness (stereo final), duration vs EDL, format, safe zone, optional re-transcription."""
    P = edl["preset"]
    pr = probe(final)
    v = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height,r_frame_rate,codec_name,profile,pix_fmt", "-of", "default=nw=1", final]).stdout
    a = run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
             "stream=codec_name,sample_rate,channels", "-of", "default=nw=1", final]).stdout
    loud = measure(final)
    exp = edl["edited_duration"]
    res = {
        "format": {"video": dict(l.split("=", 1) for l in v.split()), "audio": dict(l.split("=", 1) for l in a.split()),
                   "duration": round(pr["duration"], 3)},
        "loudness": {"integrated_lufs": loud["input_i"], "true_peak_db": loud["input_tp"], "lra": loud["input_lra"]},
        "duration_check": {"final": round(pr["duration"], 3), "edl": round(exp, 3),
                           "ok": abs(pr["duration"] - exp) <= 0.1},
    }
    fmt_ok = (pr["width"], pr["height"]) == (P["render"]["width"], P["render"]["height"]) and \
        res["format"]["video"].get("r_frame_rate") == f"{P['render']['fps']}/1"
    res["format"]["ok"] = fmt_ok
    target = P["loudness"]["I"]
    silent = edl["mode"] == "montage" and not edl.get("music")
    res["loudness"]["ok"] = None if silent else abs(loud["input_i"] - target) <= 1.0 and loud["input_tp"] <= P["loudness"]["TP"] + 0.6
    if silent:
        res["loudness"]["note"] = "silent montage (no voice, no music): loudness target not applicable"
    bad = check_safe_zone(overlay["states"], P["safe_zone"])
    res["safe_zone"] = {"states_checked": len(overlay["states"]), "outside": bad, "ok": not bad}
    if verify and edl["mode"] != "montage":
        log("verify: re-transcribing the final")
        res["verify"] = verify_words(final, edl, work, edl["lang"])
    return res
