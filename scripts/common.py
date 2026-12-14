"""Shared helpers: subprocess, probing, presets, text normalisation, time maths."""
import json
import os
import re
import subprocess
import sys
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
PRESETS = os.path.join(SKILL, "presets")
FFMPEG = "/opt/homebrew/bin/ffmpeg"
FFPROBE = "/opt/homebrew/bin/ffprobe"
MAGICK = "/opt/homebrew/bin/magick"
VIDEO_EXT = (".mp4", ".mov", ".m4v")
SENT_END = (".", "?", "!", "…")
BREAK_AFTER = (",", ".", "?", "!", "…", ";", ":")


def log(msg):
    """Print a progress line to stderr."""
    print(f"[reel-edit] {msg}", file=sys.stderr, flush=True)


def run(cmd, check=True, capture=True):
    """Run a command list; return CompletedProcess. Raise with stderr tail on failure."""
    p = subprocess.run(cmd, capture_output=capture, text=True)
    if check and p.returncode != 0:
        tail = (p.stderr or "")[-3000:]
        raise RuntimeError(f"command failed ({p.returncode}): {' '.join(map(str, cmd))[:400]}\n{tail}")
    return p


def load_json(path):
    """Read a JSON file."""
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    """Write a JSON file (UTF-8, indented)."""
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def load_preset(goal):
    """Merge the common block with the goal block of presets/goals.json."""
    g = load_json(os.path.join(PRESETS, "goals.json"))
    if goal not in g:
        raise SystemExit(f"unknown goal {goal}; choose from growth, brand, sales, shitpost")
    p = dict(g["_common"])
    p.update(g[goal])
    p["goal"] = goal
    p["fonts"] = g["fonts"]
    return p


def font_path(preset, name):
    """Resolve a preset font name to an existing file path."""
    fonts = preset["fonts"]
    path = os.path.expanduser(fonts.get(name, name))
    if not os.path.exists(path):
        path = os.path.expanduser(fonts["_fallback"])
    return path


def probe(path):
    """Return duration, display width/height, rotation, fps and audio presence of a media file."""
    p = run([FFPROBE, "-v", "error", "-show_streams", "-show_format", "-of", "json", path])
    d = json.loads(p.stdout)
    v = next((s for s in d["streams"] if s.get("codec_type") == "video"), None)
    a = next((s for s in d["streams"] if s.get("codec_type") == "audio"), None)
    dur = float(d["format"].get("duration") or 0)
    info = {"duration": dur, "has_audio": a is not None, "has_video": v is not None,
            "width": 0, "height": 0, "rotation": 0, "fps": 0.0}
    if v:
        rot = 0
        for sd in v.get("side_data_list", []) or []:
            if "rotation" in sd:
                rot = int(float(sd["rotation"]))
        if "rotate" in (v.get("tags") or {}):
            rot = int(v["tags"]["rotate"])
        w, h = int(v["width"]), int(v["height"])
        if abs(rot) % 180 == 90:
            w, h = h, w
        num, den = (v.get("avg_frame_rate") or "0/1").split("/")
        fps = float(num) / float(den) if float(den) else 0.0
        info.update(width=w, height=h, rotation=rot, fps=round(fps, 3))
    return info


def lower_lang(s, lang):
    """Language-safe lowercase (Turkish I->ı, İ->i)."""
    if lang == "tr":
        s = s.replace("I", "ı").replace("İ", "i")
    return s.lower()


def upper_lang(s, lang):
    """Language-safe uppercase: Turkish i->İ, ı->I; German ß -> SS (Duden default;
    capital ẞ is also correct but many caption fonts lack the glyph)."""
    if lang == "tr":
        s = s.replace("i", "İ").replace("ı", "I")
    return s.upper()


def norm_word(w, lang):
    """Normalise a word for matching: language-safe lowercase, strip punctuation at the edges."""
    w = unicodedata.normalize("NFC", w.strip())
    w = lower_lang(w, lang)
    return re.sub(r"^[^\w]+|[^\w']+$", "", w)


def clean_display(w):
    """Word as shown in captions: drop trailing . , ; : (keep ? and !)."""
    return re.sub(r"[.,;:…]+$", "", w.strip())


def is_number(word_norm, number_words):
    """True if the normalised word is a digit string or a number word."""
    return bool(re.search(r"\d", word_norm)) or word_norm in number_words


def fr(t, fps=30):
    """Round a time to the nearest frame boundary."""
    return round(round(t * fps) / fps, 6)


def fmt_ts(t):
    """Seconds -> SRT timestamp."""
    t = max(0.0, t)
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def list_clips(folder):
    """Video files in a folder (case-insensitive extension), sorted by name."""
    names = [n for n in os.listdir(folder)
             if n.lower().endswith(VIDEO_EXT) and not n.startswith(".")]
    return [os.path.join(folder, n) for n in sorted(names, key=lambda x: x.lower())]
