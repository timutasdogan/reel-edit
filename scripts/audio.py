"""Sound: loudness measurement, synthetic SFX, SFX placement, the audio half of the filter graph."""
import json
import os
import re
import wave

import numpy as np

from common import FFMPEG, run

SR = 48000
STEREO = "aresample=48000,aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo"


def measure(path, extra_af=None, t=None):
    """Integrated loudness, true peak, LRA and threshold of a file (stereo as delivered)."""
    af = "loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json"
    if extra_af:
        af = extra_af + "," + af
    cmd = [FFMPEG, "-hide_banner", "-nostats", "-i", path]
    if t:
        cmd += ["-t", str(t)]
    cmd += ["-vn", "-af", af, "-f", "null", "-"]
    p = run(cmd)
    return parse_loudnorm(p.stderr)


def parse_loudnorm(stderr):
    """Parse the JSON block loudnorm prints at the end of stderr."""
    m = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr, re.S)
    if not m:
        raise RuntimeError("loudnorm JSON not found:\n" + stderr[-1500:])
    d = json.loads(m[-1])
    return {k: float(v) if v not in ("-inf", "inf") else -99.0 for k, v in d.items() if k != "normalization_type"}


# ---------------------------------------------------------------- SFX synthesis (no third-party assets)

def write_wav(path, y):
    """Write a mono float array as 48 kHz 16-bit stereo WAV."""
    y = np.clip(y, -1, 1)
    pcm = (y * 32767).astype(np.int16)
    st = np.repeat(pcm[:, None], 2, axis=1)
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(st.tobytes())


def synth_whoosh(path, dur=0.45, f0=300.0, f1=4500.0, seed=7):
    """Noise through a sweeping band-pass (overlap-add FFT filter) with a swell envelope."""
    rng = np.random.default_rng(seed)
    n = int(SR * dur)
    noise = rng.standard_normal(n + 2048).astype(np.float64)
    blk, hop = 1024, 256
    out = np.zeros(n + 2048)
    win = np.hanning(blk)
    freqs = np.fft.rfftfreq(blk, 1 / SR)
    for start in range(0, n, hop):
        pos = start / n
        fc = f0 * (f1 / f0) ** pos
        band = np.exp(-0.5 * (np.log(np.maximum(freqs, 1) / fc) / 0.35) ** 2)
        seg = noise[start:start + blk] * win
        out[start:start + blk] += np.fft.irfft(np.fft.rfft(seg) * band, blk) * win
    y = out[:n]
    t = np.linspace(0, 1, n)
    env = np.sin(np.pi * np.minimum(1, t / 0.7) / 2) ** 2 * np.minimum(1, (1 - t) / 0.3)
    y = y * env
    write_wav(path, 0.9 * y / (np.abs(y).max() + 1e-9))


def synth_pop(path, dur=0.09):
    """Short sine blip with a falling pitch and fast decay."""
    n = int(SR * dur)
    t = np.arange(n) / SR
    f = 950 - 350 * t / dur
    y = np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t * 45) * np.minimum(1, t / 0.003)
    write_wav(path, 0.9 * y / np.abs(y).max())


def make_sfx(work):
    """Create the two SFX files once; return their paths."""
    w, p = os.path.join(work, "sfx_whoosh.wav"), os.path.join(work, "sfx_pop.wav")
    if not os.path.exists(w):
        synth_whoosh(w)
    if not os.path.exists(p):
        synth_pop(p)
    return {"whoosh": w, "pop": p}


def plan_sfx(preset, hook_card, inserts, zooms, montage=False):
    """SFX events: whoosh on hook-card entry and b-roll cuts, pop on punch-ins (when preset sfx)."""
    if not preset.get("sfx"):
        return []
    ev = []
    if hook_card:
        ev.append({"t": 0.0, "kind": "whoosh", "why": "hook card"})
    if not montage:
        for b in inserts:
            ev.append({"t": round(max(0.0, b["start"] - 0.2), 3), "kind": "whoosh", "why": "b-roll cut"})
        for z in zooms:
            ev.append({"t": z["start"], "kind": "pop", "why": f"punch-in on '{z['word']}'"})
    return sorted(ev, key=lambda e: e["t"])


# ---------------------------------------------------------------- audio graph

def audio_chain(voice_labels, total, preset, music_idx=None, sfx_inputs=(), voice_gain_db=0.0,
                music_gain_db=0.0, loud=None, measure_only=False):
    """Filter lines for the audio mix. voice_labels: concatenated voice label or None (montage).

    loud: measured loudnorm values for the second pass; measure_only prints pass-1 JSON.
    Returns (lines, out_label).
    """
    L = []
    T = f"{total:.6f}"
    if voice_labels:
        L.append(f"[{voice_labels}]highpass=f=80,acompressor=threshold=-21dB:ratio=3:attack=8:release=160:makeup=1,"
                 f"volume={voice_gain_db:.2f}dB,apad,atrim=duration={T}[voice]")
        base = "voice"
    else:
        L.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={T}[voice]")
        base = "voice"
    mix = [base]
    if music_idx is not None:
        L.append(f"[{music_idx}:a]atrim=duration={T},asetpts=PTS-STARTPTS,{STEREO},volume={music_gain_db:.2f}dB[mus]")
        if voice_labels:
            d = preset["duck"]
            L.append(f"[voice]asplit=2[vmix][vsc]")
            L.append(f"[mus][vsc]sidechaincompress=threshold={d['threshold']}:ratio={d['ratio']}:"
                     f"attack={d['attack']}:release={d['release']}[mduck]")
            mix = ["vmix", "mduck"]
        else:
            mix = ["voice", "mus"]
    for k, (idx, t, db) in enumerate(sfx_inputs):
        ms = int(round(t * 1000))
        L.append(f"[{idx}:a]{STEREO},volume={db:.1f}dB,adelay={ms}|{ms}[sfx{k}]")
        mix.append(f"sfx{k}")
    if len(mix) > 1:
        L.append("".join(f"[{m}]" for m in mix) +
                 f"amix=inputs={len(mix)}:normalize=0:duration=first:dropout_transition=0,atrim=duration={T}[mixed]")
    else:
        L.append(f"[{mix[0]}]anull[mixed]")
    sp = preset.get("speed", 1.0)
    cur = "mixed"
    if abs(sp - 1.0) > 1e-3:
        f = (f"asetrate={int(SR * sp)},aresample={SR}" if preset.get("pitch_follow") else f"atempo={sp}")
        L.append(f"[mixed]{f}[sped]")
        cur = "sped"
    ld = preset["loudness"]
    if measure_only:
        L.append(f"[{cur}]loudnorm=I={ld['I']}:TP={ld['TP']}:LRA={ld['LRA']}:print_format=json[aout]")
    elif loud is not None and loud.get("mode") == "limiter":
        lim = 10 ** ((ld["TP"] - 0.7) / 20)
        L.append(f"[{cur}]volume={loud['gain_db']:.2f}dB,alimiter=limit={lim:.4f}:level=false:attack=1:release=60,"
                 f"{STEREO}[aout]")
    elif loud is not None:
        L.append(f"[{cur}]loudnorm=I={ld['I']}:TP={ld['TP']}:LRA={ld['LRA']}:"
                 f"measured_I={loud['input_i']}:measured_TP={loud['input_tp']}:measured_LRA={loud['input_lra']}:"
                 f"measured_thresh={loud['input_thresh']}:offset={loud['target_offset']}:linear=true,{STEREO}[aout]")
    else:
        L.append(f"[{cur}]{STEREO}[aout]")
    return L, "aout"
