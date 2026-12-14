#!/opt/homebrew/opt/python@3.10/bin/python3.10
"""reel-edit: raw phone clips -> finished vertical reel (plan -> review -> render), local and free.

Usage:
  python3.10 reel_edit.py --in <folder> --goal growth|brand|sales|shitpost --lang en|tr|de
      [--platforms tiktok,reels,shorts] [--music <licensed audio>] [--hook-text "..."] [--cta "..."]
      [--out <dir>] [--plan-only] [--from-edl <edl.json>] [--verify]
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import argparse  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import time  # noqa: E402

import audio  # noqa: E402
import broll  # noqa: E402
import captions
import faceplace  # noqa: E402
import plan  # noqa: E402
import render  # noqa: E402
import review  # noqa: E402
from common import PRESETS, list_clips, load_json, load_preset, log, probe, save_json  # noqa: E402
from transcribe import transcribe_clip  # noqa: E402


def parse_args(argv=None):
    """CLI arguments."""
    ap = argparse.ArgumentParser(description="Edit a folder of raw clips into a vertical reel.")
    ap.add_argument("--in", dest="inp", help="folder with the raw clips")
    ap.add_argument("--goal", choices=["growth", "brand", "sales", "shitpost"])
    ap.add_argument("--lang", choices=["en", "tr", "de"])
    ap.add_argument("--platforms", default="reels", help="comma list of tiktok,reels,shorts")
    ap.add_argument("--music", help="licensed music file (the skill never fetches music)")
    ap.add_argument("--hook-text", help="hook title card text (default: hook sentence, <= 7 words)")
    ap.add_argument("--cta", help="call-to-action end card text")
    ap.add_argument("--out", help="output folder (default <in>/reel_out)")
    ap.add_argument("--plan-only", action="store_true", help="write edl.json + edl.md and stop")
    ap.add_argument("--from-edl", help="render from a reviewed or hand-edited edl.json")
    ap.add_argument("--verify", action="store_true", help="re-transcribe the final and diff the words")
    a = ap.parse_args(argv)
    if not a.from_edl and not (a.inp and a.goal and a.lang):
        ap.error("--in, --goal and --lang are required unless --from-edl is given")
    return a


# ---------------------------------------------------------------- ingest + classify

HDR_TRC = ("arib-std-b67", "smpte2084")  # HLG (iPhone Dolby Vision 8.4) and PQ


def sdr_proxy(path, work):
    """iPhone HDR (HLG/PQ, 10-bit) looks grey and flat when cut as SDR, and this ffmpeg
    has no zscale for a proper tone map. macOS `avconvert` tone-maps with Apple's own
    pipeline and writes a 1080p H.264 SDR proxy (orientation kept). Returns the proxy
    path, or the original path when the clip is SDR or avconvert is missing/fails."""
    import shutil, subprocess
    p = subprocess.run([shutil.which("ffprobe") or "ffprobe", "-v", "error", "-select_streams", "v:0",
                        "-show_entries", "stream=color_transfer", "-of", "csv=p=0", path],
                       capture_output=True, text=True)
    trc = p.stdout.strip().strip(",").strip()
    if trc not in HDR_TRC or not shutil.which("avconvert"):
        return path, None
    out = os.path.join(work, "proxy", os.path.splitext(os.path.basename(path))[0] + "_sdr.mov")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    if not (os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(path)):
        r = subprocess.run(["avconvert", "-s", path, "-p", "Preset1920x1080", "-o", out, "--replace"],
                           capture_output=True, text=True)
        if r.returncode != 0 or not os.path.exists(out):
            return path, f"HDR source {os.path.basename(path)}: avconvert failed, cut as-is (colours will look flat)"
    return out, f"HDR source {os.path.basename(path)} ({trc}): tone-mapped to SDR with avconvert"


def ingest(folder, lang, work, preset, timings):
    """Probe and transcribe every clip; classify A-roll vs b-roll."""
    clips = []
    t0 = time.time()
    for k, src in enumerate(list_clips(folder)):
        path, hdr_note = sdr_proxy(src, work)
        if hdr_note:
            print(hdr_note)
        info = probe(path)
        if not info["has_video"]:
            continue
        c = {"id": f"c{k + 1}", "path": os.path.abspath(path), "name": os.path.basename(src),
             "source_path": os.path.abspath(src), "hdr_note": hdr_note, **info,
             "words": [], "dropped": [], "timing_fixes": [], "islands": []}
        if info["has_audio"]:
            tr = transcribe_clip(path, lang, work)
            c.update(words=tr["words"], dropped=tr["dropped"], timing_fixes=tr.get("timing_fixes", []),
                     islands=tr["islands"], threshold_db=tr["threshold_db"])
        cover = sum(w["e"] - w["s"] for w in c["words"]) / max(info["duration"], 1e-6)
        c["words_cover"] = round(cover, 3)
        c["kind"] = "aroll" if cover >= preset["aroll_min_coverage"] else "broll"
        clips.append(c)
    timings["ingest_transcribe_s"] = round(time.time() - t0, 2)
    if not clips:
        raise SystemExit(f"no .mp4/.mov/.m4v clips in {folder}")
    return clips


def lang_lists(lang):
    """Fillers and hook word lists for a language."""
    fill = load_json(os.path.join(PRESETS, "fillers.json"))[lang]
    hw_all = load_json(os.path.join(PRESETS, "hook_words.json"))
    return fill, {"lang": hw_all[lang], "weights": hw_all["weights"], "code": lang}


# ---------------------------------------------------------------- A-roll plan

def plan_aroll(aroll, preset, lang, fillers, hw, hook_text):
    """Cuts, retakes, fillers, hook decision, punchlines, speech guard -> segments + logs."""
    fps = preset["render"]["fps"]
    words_by_clip, retakes, notes = {}, [], []
    for c in aroll:
        ws = plan.prep_words(c, lang)
        retakes += plan.mark_retakes(ws, preset)
        notes += plan.mark_fillers(ws, fillers, preset)
        words_by_clip[c["id"]] = ws

    def ranges(punch=frozenset()):
        out = {}
        for c in aroll:
            idx = {i for (cid, i) in punch if cid == c["id"]}
            out[c["id"]] = plan.keep_ranges_for_clip(words_by_clip[c["id"]], c, preset, idx)
        return out

    rb = ranges()
    kept = [w for c in aroll for w in words_by_clip[c["id"]] if w["del"] is None]
    sents = plan.sentences(kept)
    hook = plan.decide_hook(sents, rb, hw, preset, hook_text)
    punch = set()
    if preset.get("punchline"):
        punch = plan.punchline_words(sents, hook.get("chosen"), hw)
        rb = ranges(frozenset(punch))
    guard, dels = [], []
    for c in aroll:
        r, g = plan.speech_guard(rb[c["id"]], words_by_clip[c["id"]], c, preset)
        guard += g
        rb[c["id"]] = plan.quantize(r, fps, c["duration"])
        dels += plan.delete_ranges(rb[c["id"]], words_by_clip[c["id"]], c)
    segs = plan.build_timeline(hook, sents, rb, [c["id"] for c in aroll], preset)
    return {"words_by_clip": words_by_clip, "retakes": retakes, "notes": notes, "hook": hook,
            "punch": sorted(punch), "speech_guard": guard, "delete_ranges": dels, "segments": segs}


def fingerprint(segs):
    """Hash of the keep ranges (to detect hand edits in --from-edl)."""
    key = json.dumps([[s["clip"], round(s["in"], 4), round(s["out"], 4), s.get("role", "body")] for s in segs])
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def derive(edl, hw):
    """Timeline layers that follow from keep ranges: words, captions, b-roll, zooms, cards, sfx."""
    P, lang = edl["preset"], edl["lang"]
    clips = {c["id"]: c for c in edl["clips"]}
    segs = plan.retime(edl["keep_ranges"], P)
    total = segs[-1]["t1"] if segs else 0.0
    edl["timeline_duration"] = round(total, 6)
    wbc = {cid: c["plan_words"] for cid, c in clips.items() if c.get("plan_words")}
    tl = plan.map_words(segs, wbc)
    edl["timeline_words"] = tl
    brolls = [c for c in edl["clips"] if c["kind"] == "broll"]
    edl["broll"] = broll.place_cutaways(brolls, tl, total, P, lang) if brolls else []
    spans = [(b["start"], b["end"]) for b in edl["broll"]]
    edl["zooms"] = plan.plan_zooms(tl, segs, hw, P, spans)
    punch = {tuple(p) for p in edl.get("punchlines", [])}
    edl["captions"] = captions.chunk_words(tl, P, set(hw["lang"]["stopwords"]), hw["lang"]["numbers"], punch)
    edl["cards"] = cards_for(edl, total)
    work = os.path.join(edl.get("input_dir", ""), "reel_out", "work")
    if not os.path.isdir(work):
        import tempfile
        work = tempfile.mkdtemp(prefix="reel_faces_")
    edl["caption_placement"] = faceplace.place(edl, work)
    log(f"caption placement: {edl['caption_placement']}")
    edl["sfx"] = audio.plan_sfx(P, any(c["kind"] == "hook" for c in edl["cards"]), edl["broll"], edl["zooms"])
    edl["fingerprint"] = fingerprint(segs)


def cards_for(edl, total):
    """Hook title card (0-2.5 s) and CTA end card."""
    P = edl["preset"]
    cards = []
    title = (edl.get("hook") or {}).get("title")
    if title:
        cards.append({"kind": "hook", "text": title, "start": 0.0, "end": round(min(P["hook_card_s"], total), 3)})
    if edl.get("cta"):
        cards.append({"kind": "cta", "text": edl["cta"], "start": round(max(0.0, total - P["cta_card_s"]), 3),
                      "end": round(total, 3)})
    return cards


# ---------------------------------------------------------------- montage

def plan_montage(edl, brolls):
    """B-roll-only reel: shots cut on beats (with --music) or every montage_shot_s."""
    P = edl["preset"]
    material = sum(b["duration"] for b in brolls)
    total = min(P["target_len"][0], material)
    beats = None
    if edl.get("music"):
        beats, bpm = broll.detect_beats(edl["music"])
        mdur = probe(edl["music"])["duration"]
        total = min(total, mdur)
        edl["beats"] = {"bpm": bpm, "times": beats[:400], "beats_per_cut": P["beats_per_cut"]}
        n = P["beats_per_cut"]
        grid = [b for b in beats[::n] if b <= total + 1e-6]
        if len(grid) > 1:
            total = grid[-1]
    cuts = broll.montage_cuts(total, P, beats)
    edl["montage_shots"] = broll.montage_shots(brolls, cuts)
    edl["timeline_duration"] = round(cuts[-1], 6)
    edl["keep_ranges"], edl["delete_ranges"], edl["timeline_words"] = [], [], []
    edl["broll"], edl["zooms"], edl["captions"] = [], [], []
    edl["hook"] = {"mode": "montage", "decision": "no speech: montage mode",
                   "title": edl.get("hook_text"), "title_source": "--hook-text" if edl.get("hook_text") else "none",
                   "candidates": []}
    edl["cards"] = cards_for(edl, edl["timeline_duration"])
    edl["sfx"] = audio.plan_sfx(P, any(c["kind"] == "hook" for c in edl["cards"]), [], [], montage=True)


# ---------------------------------------------------------------- EDL

def make_edl(a, out, work, timings):
    """Full planning pass -> EDL dict."""
    P = load_preset(a.goal)
    fillers, hw = lang_lists(a.lang)
    clips = ingest(a.inp, a.lang, work, P, timings)
    t0 = time.time()
    edl = {"version": 1, "created": time.strftime("%Y-%m-%d %H:%M:%S"), "input_dir": os.path.abspath(a.inp),
           "goal": a.goal, "lang": a.lang, "platforms": a.platforms.split(","),
           "music": os.path.abspath(a.music) if a.music else None, "hook_text": a.hook_text, "cta": a.cta,
           "preset": P, "clips": clips, "warnings": [],
           "source_duration": round(sum(c["duration"] for c in clips if c["kind"] == "aroll") or
                                    sum(c["duration"] for c in clips), 3)}
    edl["hallucination_guard"] = [dict(d, clip=c["id"]) for c in clips for d in c["dropped"]]
    edl["timing_fixes"] = [dict(t, clip=c["id"]) for c in clips for t in c["timing_fixes"]]
    aroll = [c for c in clips if c["kind"] == "aroll"]
    brolls = [c for c in clips if c["kind"] == "broll"]
    if aroll:
        edl["mode"] = "aroll"
        pr = plan_aroll(aroll, P, a.lang, fillers, hw, a.hook_text)
        for c in aroll:
            c["plan_words"] = pr["words_by_clip"][c["id"]]
        edl.update(keep_ranges=pr["segments"], delete_ranges=pr["delete_ranges"], hook=pr["hook"],
                   retakes=pr["retakes"], kept_notes=pr["notes"], speech_guard=pr["speech_guard"],
                   punchlines=[list(p) for p in pr["punch"]])
        derive(edl, hw)
    else:
        edl["mode"] = "montage"
        if not brolls:
            raise SystemExit("no usable clips")
        plan_montage(edl, brolls)
        if not a.music:
            edl["warnings"].append("montage without --music: the reel is silent apart from SFX")
    timings["plan_s"] = round(time.time() - t0, 2)
    finish_edl(edl)
    return edl


def finish_edl(edl):
    """Edited duration and warnings (target length, platform caps, missing CTA)."""
    P = edl["preset"]
    sp = P.get("speed", 1.0)
    edl["edited_duration"] = round(edl["timeline_duration"] / sp, 3)
    w = [x for x in edl["warnings"] if not x.startswith(("edit is", "over the", "sales preset"))]
    d = edl["edited_duration"]
    lo, hi = P["target_len"]
    if d < lo or d > hi:
        w.append(f"edit is {d:.1f} s; the {edl['goal']} preset targets {lo}-{hi} s")
    for p in edl["platforms"]:
        cap = P["platform_caps_s"].get(p)
        if cap and d > cap:
            w.append(f"over the {p} cap of {cap} s ({d:.1f} s); content was not cut")
    if P.get("end_card_cta") and not edl.get("cta"):
        w.append("sales preset expects an end card: pass --cta \"...\"")
    edl["warnings"] = w


def load_for_render(path):
    """Load an EDL for --from-edl; rebuild derived layers if keep ranges were edited."""
    edl = load_json(path)
    _, hw = lang_lists(edl["lang"])
    if edl["mode"] == "aroll":
        if fingerprint(edl["keep_ranges"]) != edl.get("fingerprint"):
            log("keep_ranges were edited: rebuilding captions, b-roll, zooms and sfx")
            derive(edl, hw)
            edl["warnings"].append("keep_ranges edited by hand: derived layers rebuilt")
        else:
            plan.retime(edl["keep_ranges"], edl["preset"])
    finish_edl(edl)
    return edl


# ---------------------------------------------------------------- main

def main(argv=None):
    """Plan, write review files, render, self-check, report."""
    a = parse_args(argv)
    T0 = time.time()
    timings = {}
    if a.from_edl:
        src = os.path.abspath(a.from_edl)
        out = os.path.abspath(a.out or os.path.dirname(src))
    else:
        out = os.path.abspath(a.out or os.path.join(a.inp, "reel_out"))
    work = os.path.join(out, "work")
    os.makedirs(work, exist_ok=True)
    if a.from_edl:
        edl = load_for_render(src)
    else:
        edl = make_edl(a, out, work, timings)
    save_json(os.path.join(out, "edl.json"), edl)
    review.write_edl_md(edl, os.path.join(out, "edl.md"))
    if edl["mode"] == "aroll":
        captions.write_srt(edl["captions"], os.path.join(out, "captions.srt"), edl["preset"].get("speed", 1.0))
    if a.plan_only:
        log(f"plan written: {out}/edl.json, {out}/edl.md")
        print(json.dumps({"edl": os.path.join(out, "edl.json"), "review": os.path.join(out, "edl.md"),
                          "edited_duration": edl["edited_duration"], "warnings": edl["warnings"]}, indent=1))
        return 0
    t = time.time()
    ov = captions.build_overlay(edl["captions"], edl["cards"], edl["preset"], edl["lang"],
                                edl["timeline_duration"], work)
    timings["overlay_s"] = round(time.time() - t, 2)
    edl["caption_notes"] = ov["notes"]
    edl["warnings"] += [n for n in ov["notes"] if n not in edl["warnings"]]
    sfx_files = audio.make_sfx(work)
    clips = {c["id"]: c for c in edl["clips"]}
    final = os.path.join(out, "final.mp4")
    rinfo = render.render(edl, clips, sfx_files, ov["list"], final, work)
    timings["audio_passes_s"] = rinfo.pop("t_audio_passes")
    timings["render_s"] = rinfo.pop("t_render")
    plats = [p for p in edl["platforms"] if p]
    render.platform_copies(out, final, plats)
    t = time.time()
    review.contact_sheet(final, os.path.join(out, "contact_sheet.jpg"), work)
    timings["contact_sheet_s"] = round(time.time() - t, 2)
    t = time.time()
    chk = review.self_check(final, edl, ov, work, verify=a.verify)
    timings["self_check_s"] = round(time.time() - t, 2)
    edl["render"] = {**edl["preset"]["render"], **rinfo}
    save_json(os.path.join(out, "edl.json"), edl)
    review.write_edl_md(edl, os.path.join(out, "edl.md"))
    timings["total_s"] = round(time.time() - T0, 2)
    rep = report(edl, chk, timings, out, plats)
    save_json(os.path.join(out, "report.json"), rep)
    print(json.dumps({"final": final, "duration": rep["durations"]["final"], "lufs": rep["loudness"],
                      "checks_ok": rep["checks_ok"], "warnings": rep["warnings"], "total_s": timings["total_s"]},
                     indent=1, ensure_ascii=False))
    return 0 if rep["checks_ok"] else 2


def report(edl, chk, timings, out, plats):
    """report.json content."""
    segs = edl["keep_ranges"] or edl.get("montage_shots", [])
    edit_points = max(0, len(segs) - 1) + 2 * len(edl["broll"])
    dur = chk["duration_check"]["final"]
    oks = [chk["duration_check"]["ok"], chk["format"]["ok"], chk["safe_zone"]["ok"]]
    if chk["loudness"]["ok"] is not None:
        oks.append(chk["loudness"]["ok"])
    return {
        "outputs": {"final": os.path.join(out, "final.mp4"),
                    "platforms": [os.path.join(out, f"final_{p}.mp4") for p in plats],
                    "edl": os.path.join(out, "edl.json"), "review": os.path.join(out, "edl.md"),
                    "contact_sheet": os.path.join(out, "contact_sheet.jpg"),
                    "srt": os.path.join(out, "captions.srt") if edl["mode"] == "aroll" else None},
        "goal": edl["goal"], "lang": edl["lang"], "mode": edl["mode"],
        "durations": {"source": edl["source_duration"], "edl": edl["edited_duration"], "final": dur},
        "cuts": {"delete_ranges": len(edl["delete_ranges"]), "edit_points": edit_points,
                 "cuts_per_10s": round(edit_points / max(dur, 1e-6) * 10, 2)},
        "loudness": chk["loudness"], "captions": len(edl["captions"]), "broll_inserts": len(edl["broll"]),
        "punch_ins": len(edl["zooms"]), "sfx": len(edl["sfx"]),
        "timing_fixes": len(edl.get("timing_fixes", [])),
        "hallucination_guard_drops": len(edl.get("hallucination_guard", [])),
        "speech_guard_keeps": len(edl.get("speech_guard", [])),
        "hook": {"decision": (edl.get("hook") or {}).get("decision"), "title": (edl.get("hook") or {}).get("title")},
        "self_check": chk, "checks_ok": all(oks), "warnings": edl["warnings"], "timings": timings,
    }


if __name__ == "__main__":
    sys.exit(main())
