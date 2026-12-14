"""Render: one ffmpeg filter graph for cuts, zooms, b-roll, text overlay, speed and the audio mix.

Every kept range gets its own input (`-ss in -t dur -i file`, frame-accurate input seeking) so the
decoder never has to buffer frames for out-of-order segments (the flash-forward cold open).
Video and audio of each range are concatenated together (concat v=1:a=1), which re-aligns A/V at
every segment boundary; everything is encoded once.
"""
import os
import shutil
import time

from audio import audio_chain, measure, parse_loudnorm
from common import FFMPEG, log, run


def cover(preset):
    """Scale-to-cover 1080x1920 with a centre crop at the y anchor."""
    W, H = preset["render"]["width"], preset["render"]["height"]
    ay = preset["crop_anchor_y"]
    return (f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={W}:{H}:(iw-{W})/2:(ih-{H})*{ay},setsar=1")


def zoom_filter(seg, zooms, preset):
    """Static jump-cut scale and/or keyword punch-ins for one segment (local time)."""
    W, H, fps = preset["render"]["width"], preset["render"]["height"], preset["render"]["fps"]
    ax, ay = preset["zoom_anchor"]
    base = seg["scale"]
    mine = [z for z in zooms if z["seg"] == seg["index"]]
    if not mine:
        if abs(base - 1.0) < 1e-4:
            return ""
        return (f",crop=w=iw/{base}:h=ih/{base}:x=(iw-iw/{base})*{ax}:y=(ih-ih/{base})*{ay},"
                f"scale={W}:{H}:flags=lanczos,setsar=1")
    expr = f"{base}"
    for z in reversed(mine):
        t0 = z["start"] - seg["t0"]
        t1 = z["end"] - seg["t0"]
        r = z["ramp_frames"] / fps
        top = base * z["scale"]
        if r > 0:
            val = f"{base}+({top}-{base})*min(1,(it-{t0:.4f})/{r:.4f})"
        else:
            val = f"{top}"
        expr = f"if(between(it,{t0:.4f},{t1:.4f}),{val},{expr})"
    return (f",zoompan=z='{expr}':x='(iw-iw/zoom)*{ax}':y='(ih-ih/zoom)*{ay}':d=1:s={W}x{H}:fps={fps},setsar=1")


class Inputs:
    """Ordered ffmpeg input list with index lookup."""

    def __init__(self):
        self.args, self.n = [], 0

    def add(self, path, ss=None, t=None, pre=()):
        args = list(pre)
        if ss is not None:
            args += ["-ss", f"{ss:.6f}"]
        if t is not None:
            args += ["-t", f"{t:.6f}"]
        self.args += args + ["-i", path]
        self.n += 1
        return self.n - 1


def build(edl, clips_by_id, sfx_files, overlay_list, with_video=True, gains=(0.0, 0.0), loud=None,
          measure_only=False, voice_only=False):
    """Assemble inputs and the filter graph. Returns (input args, graph lines, maps, total)."""
    P = edl["preset"]
    fps = P["render"]["fps"]
    total = edl["timeline_duration"]
    inp = Inputs()
    L = []
    montage = edl["mode"] == "montage"
    segs = edl["montage_shots"] if montage else edl["keep_ranges"]
    vlabels, alabels = [], []
    for k, sg in enumerate(segs):
        c = clips_by_id[sg["clip"]]
        a, b = (sg["src_in"], sg["src_out"]) if montage else (sg["in"], sg["out"])
        d = b - a
        dur = (sg["end"] - sg["start"]) if montage else d
        idx = inp.add(c["path"], ss=a, t=dur + 0.25)
        if with_video:
            z = "" if montage else zoom_filter(sg, edl["zooms"], P)
            L.append(f"[{idx}:v]trim=duration={dur:.6f},setpts=PTS-STARTPTS,fps={fps},{cover(P)}{z},"
                     f"format=yuv420p[v{k}]")
            vlabels.append(f"v{k}")
        if not montage:
            if c["has_audio"]:
                L.append(f"[{idx}:a]atrim=duration={dur:.6f},asetpts=PTS-STARTPTS,"
                         f"aresample=48000,aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
                         f"apad=whole_dur={dur:.6f}[a{k}]")
            else:
                L.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={dur:.6f}[a{k}]")
            alabels.append(f"a{k}")
    voice = None
    if montage:
        if with_video:
            L.append("".join(f"[{v}]" for v in vlabels) + f"concat=n={len(vlabels)}:v=1:a=0[vcat]")
    else:
        if with_video:
            L.append("".join(f"[{v}][{a}]" for v, a in zip(vlabels, alabels)) +
                     f"concat=n={len(segs)}:v=1:a=1[vcat][voicecat]")
        else:
            L.append("".join(f"[{a}]" for a in alabels) + f"concat=n={len(segs)}:v=0:a=1[voicecat]")
        voice = "voicecat"
    vcur = "vcat"
    if with_video:
        for j, ins in enumerate(edl["broll"]):
            c = clips_by_id[ins["clip"]]
            d = ins["end"] - ins["start"]
            idx = inp.add(c["path"], ss=ins["src_in"], t=d + 0.25)
            L.append(f"[{idx}:v]trim=duration={d:.6f},setpts=PTS-STARTPTS,fps={fps},{cover(P)},format=yuv420p,"
                     f"setpts=PTS+{ins['start']:.6f}/TB[b{j}]")
            L.append(f"[{vcur}][b{j}]overlay=eof_action=pass:enable='between(t,{ins['start']:.4f},{ins['end']:.4f})'[vb{j}]")
            vcur = f"vb{j}"
    music_idx = None
    if edl.get("music") and not voice_only:
        music_idx = inp.add(edl["music"], pre=("-stream_loop", "-1"))
    sfx_inputs = []
    if not voice_only:
        for ev in edl["sfx"]:
            sfx_inputs.append((inp.add(sfx_files[ev["kind"]]), ev["t"], P["sfx_db"]))
    if with_video:
        oi = inp.add(overlay_list, pre=("-f", "concat", "-safe", "0"))
        L.append(f"[{oi}:v]fps={fps},format=rgba[cap]")
        L.append(f"[{vcur}][cap]overlay=0:0:eof_action=pass:format=auto[vcap]")
        sp = P.get("speed", 1.0)
        sp_f = f"setpts=PTS/{sp},fps={fps}," if abs(sp - 1) > 1e-3 else ""
        L.append(f"[vcap]{sp_f}format=yuv420p[vout]")
    al, alab = audio_chain(voice, total, P, music_idx, sfx_inputs, gains[0], gains[1], loud, measure_only)
    L += al
    maps = (["-map", "[vout]"] if with_video else []) + ["-map", f"[{alab}]"]
    return inp.args, L, maps, total / P.get("speed", 1.0)


def run_graph(inputs, lines, maps, out_args, work, name):
    """Write the graph to a script file and run ffmpeg."""
    gp = os.path.join(work, f"{name}.filtergraph.txt")
    with open(gp, "w", encoding="utf-8") as f:
        f.write(";\n".join(lines))
    cmd = [FFMPEG, "-hide_banner", "-nostats", "-y"] + inputs + ["-/filter_complex", gp] + maps + out_args
    return run(cmd)


def audio_pass(edl, clips_by_id, sfx_files, work, gains, voice_only=False):
    """Audio-only pass that prints loudnorm stats for the mix (two-pass loudnorm, pass 1)."""
    inputs, lines, maps, _ = build(edl, clips_by_id, sfx_files, None, with_video=False, gains=gains,
                                   measure_only=True, voice_only=voice_only)
    p = run_graph(inputs, lines, maps, ["-f", "null", "-"], work, "pass1_voice" if voice_only else "pass1")
    return parse_loudnorm(p.stderr)


def mix_check(edl, clips_by_id, sfx_files, work, gains, loud):
    """Render only the final audio chain to a WAV and measure it (cheap dry run)."""
    inputs, lines, maps, dur = build(edl, clips_by_id, sfx_files, None, with_video=False, gains=gains, loud=loud)
    wav = os.path.join(work, "mix_check.wav")
    run_graph(inputs, lines, maps, ["-t", f"{dur:.6f}", "-c:a", "pcm_s16le", wav], work, "mix_check")
    return measure(wav)


def settle_loudness(edl, clips_by_id, sfx_files, work, gains, pass1):
    """Two-pass loudnorm; if the dry run misses I by >0.5 LU or TP, fall back to gain + limiter.

    Peaky material (clicks, transients) can stop linear loudnorm from reaching the target.
    """
    ld = edl["preset"]["loudness"]
    m = mix_check(edl, clips_by_id, sfx_files, work, gains, pass1)
    if abs(m["input_i"] - ld["I"]) <= 0.5 and m["input_tp"] <= ld["TP"] + 0.3:
        return pass1, "loudnorm two-pass (linear)", m
    loud = {"mode": "limiter", "gain_db": ld["I"] - pass1["input_i"]}
    for _ in range(8):
        m = mix_check(edl, clips_by_id, sfx_files, work, gains, loud)
        err = ld["I"] - m["input_i"]
        if abs(err) <= 0.25 or loud["gain_db"] > 40:
            break
        loud["gain_db"] += err * (2.0 if err > 0 else 1.0)  # limiting eats gain: overshoot upwards
    log(f"loudnorm missed the target; using gain {loud['gain_db']:.1f} dB + limiter (dry run I={m['input_i']})")
    return loud, "gain + limiter (loudnorm fallback)", m


def render(edl, clips_by_id, sfx_files, overlay_list, out_path, work):
    """Two-pass loudness + the single full render. Returns timing and loudness info."""
    P = edl["preset"]
    t0 = time.time()
    info = {"voice_gain_db": 0.0, "music_gain_db": 0.0}
    has_voice = edl["mode"] != "montage"
    if edl.get("music"):
        mus = measure(edl["music"], t=edl["timeline_duration"] + 1)
        info["music_measured_I"] = mus["input_i"]
        info["music_gain_db"] = round(P["music_db"] - mus["input_i"], 2)
        if has_voice:
            v = audio_pass(edl, clips_by_id, sfx_files, work, (0.0, 0.0), voice_only=True)
            info["voice_measured_I"] = v["input_i"]
            info["voice_gain_db"] = round(P["loudness"]["I"] - v["input_i"], 2)
    gains = (info["voice_gain_db"], info["music_gain_db"])
    loud = None
    if has_voice or edl.get("music"):
        loud = audio_pass(edl, clips_by_id, sfx_files, work, gains)
        info["pass1"] = loud
        loud, info["loudness_mode"], info["mix_check"] = settle_loudness(edl, clips_by_id, sfx_files, work, gains, loud)
    else:
        info["loudnorm"] = "skipped: no voice and no music (silent montage)"
    info["t_audio_passes"] = round(time.time() - t0, 2)
    R = P["render"]
    inputs, lines, maps, final_dur = build(edl, clips_by_id, sfx_files, overlay_list, True, gains, loud)
    out_args = ["-c:v", "libx264", "-preset", R["x264_preset"], "-crf", str(R["crf"]), "-profile:v", "high",
                "-pix_fmt", "yuv420p", "-r", str(R["fps"]), "-c:a", "aac", "-b:a", R["audio_bitrate"],
                "-ar", str(R["sample_rate"]), "-ac", "2", "-movflags", "+faststart",
                "-t", f"{final_dur:.6f}", out_path]
    t1 = time.time()
    run_graph(inputs, lines, maps, out_args, work, "render")
    info["t_render"] = round(time.time() - t1, 2)
    log(f"rendered {os.path.basename(out_path)} in {info['t_render']} s")
    return info


def platform_copies(out_dir, final, platforms):
    """final_<platform>.mp4 for every platform (same encode; hard link when possible)."""
    out = []
    for p in platforms:
        dst = os.path.join(out_dir, f"final_{p}.mp4")
        if os.path.exists(dst):
            os.remove(dst)
        try:
            os.link(final, dst)
        except OSError:
            shutil.copy2(final, dst)
        out.append(dst)
    return out
