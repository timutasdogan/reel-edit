"""Captions: chunking, PIL-rendered RGBA states (one PNG per state), overlay concat list, SRT.

ffmpeg here has no libass/drawtext, so every text graphic (captions, hook card, CTA card) is
drawn with PIL. Each distinct on-screen state becomes one full-frame PNG; an ffconcat list with
`duration` lines turns them into one transparent stream that is overlaid once in the render graph.
"""
import os

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from common import BREAK_AFTER, clean_display, fmt_ts, font_path, fr, is_number, upper_lang

POP_SCALES = (0.88, 1.06)


# ---------------------------------------------------------------- chunking

def chunk_words(tl_words, preset, stop, numbers, punch_keys=()):
    """Group timeline words into caption chunks per preset (max words, max chars, punctuation)."""
    cs = preset["captions"]
    linger = preset["caption_linger_s"]
    hold = preset.get("punchline_hold_s", linger)
    chunks, cur = [], []
    for k, w in enumerate(tl_words):
        prev = tl_words[k - 1] if k else None
        is_punch = (w["clip"], w["i"]) in punch_keys
        brk = False
        if cur:
            text_len = len(" ".join(x["w"] for x in cur + [w]))
            brk = (len(cur) >= cs["max_words"] or text_len > cs["max_chars"]
                   or prev["w"].rstrip().endswith(BREAK_AFTER) or w["s"] - prev["e"] > linger
                   or w["seg"] != prev["seg"] and w["role"] != prev["role"]
                   or is_punch or cur[-1].get("punch"))
        if brk:
            chunks.append(cur)
            cur = []
        cur.append(dict(w, punch=is_punch))
    if cur:
        chunks.append(cur)
    out = []
    for k, ch in enumerate(chunks):
        nxt = chunks[k + 1][0]["s"] if k + 1 < len(chunks) else None
        lg = hold if ch[-1].get("punch") else linger
        end = ch[-1]["e"] + lg
        if nxt is not None:
            end = min(end, nxt)
        out.append({"start": ch[0]["s"], "end": round(max(end, ch[-1]["e"]), 3),
                    "words": [{"w": w["w"], "s": w["s"], "e": w["e"]} for w in ch],
                    "text": " ".join(clean_display(w["w"]) for w in ch),
                    "keyword": pick_keyword(ch, stop, numbers),
                    "punchline": bool(ch[-1].get("punch")) and len(ch) == 1})
    return out


def pick_keyword(ch, stop, numbers):
    """Index of the accent word: a number first, else the longest non-stopword (>= 4 letters)."""
    for k, w in enumerate(ch):
        if is_number(w["n"], numbers):
            return k
    best = None
    for k, w in enumerate(ch):
        if w["n"] in stop or len(w["n"]) < 4:
            continue
        if best is None or len(w["n"]) > len(ch[best]["n"]):
            best = k
    return best


def caption_states(chunks, preset, fps):
    """Time-sliced caption states: (t0, t1, chunk index, active word, scale)."""
    cs = preset["captions"]
    st = []
    for ci, ch in enumerate(chunks):
        times = []
        if cs["mode"] == "word":
            for k, w in enumerate(ch["words"]):
                t0 = ch["start"] if k == 0 else w["s"]
                t1 = ch["words"][k + 1]["s"] if k + 1 < len(ch["words"]) else ch["end"]
                times.append((t0, t1, k))
        else:
            times.append((ch["start"], ch["end"], None))
        for j, (t0, t1, act) in enumerate(times):
            a, b = fr(t0, fps), fr(t1, fps)
            if j == 0 and cs.get("pop"):
                for sc in POP_SCALES:
                    if b - a > 1.5 / fps:
                        st.append((a, a + 1.0 / fps, ci, act, sc))
                        a = round(a + 1.0 / fps, 6)
            if b > a:
                st.append((a, b, ci, act, 1.0))
    return st


# ---------------------------------------------------------------- layout and drawing

def hexcol(h, alpha=1.0):
    """'#RRGGBB' -> RGBA tuple."""
    h = h.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), int(round(alpha * 255)))


class _Fonts(dict):
    def get_font(self, path, size):
        key = (path, int(size))
        if key not in self:
            self[key] = ImageFont.truetype(path, int(size))
        return self[key]


FONTS = _Fonts()


def measure(words, font, space):
    """Width of a line of words."""
    return sum(font.getlength(w) for w in words) + space * (len(words) - 1)


def split_lines(words, font, space, maxw, max_lines):
    """One line if it fits; else the most balanced 2-line split. Returns list of word lists."""
    if measure(words, font, space) <= maxw or len(words) < 2 or max_lines < 2:
        return [words]
    best = None
    for k in range(1, len(words)):
        w = max(measure(words[:k], font, space), measure(words[k:], font, space))
        if best is None or w < best[0]:
            best = (w, k)
    return [words[:best[1]], words[best[1]:]]


def fit_block(words, style, preset, W, H, max_scale=1.0, max_lines=2):
    """Font size and line split that keep the block inside the safe zone. Logs shrinks."""
    sz = preset["safe_zone"]
    path = font_path(preset, style["font"])
    size = style["size"] / 100.0 * H
    zone_w = (sz["x1"] - sz["x0"]) * W
    zone_h = (sz["y1"] - sz["y0"]) * H
    shrunk = False
    for _ in range(40):
        f = FONTS.get_font(path, size * max_scale)
        pad_x, pad_y = block_pads(style, size * max_scale)
        space = f.getlength(" ")
        lines = split_lines(words, f, space, zone_w - 2 * pad_x, max_lines)
        bw = max(measure(l, f, space) for l in lines) + 2 * pad_x
        bh = line_h(size * max_scale) * len(lines) + 2 * pad_y
        if bw <= zone_w and bh <= zone_h:
            return {"size": size, "lines_idx": line_index(lines), "shrunk": shrunk, "font": path}
        size *= 0.95
        shrunk = True
    return {"size": size, "lines_idx": line_index(lines), "shrunk": True, "font": path}


def line_index(lines):
    """Line split as word-count list (so it can be re-applied to other casing)."""
    return [len(l) for l in lines]


def line_h(size):
    """Line height for a font size."""
    return size * 1.12


def block_pads(style, size):
    """Extra pixels around glyphs: stroke, shadow, box padding."""
    px = py = style.get("stroke", 0) + 2
    if style.get("shadow"):
        px, py = px + size * 0.06, py + size * 0.1
    if style.get("box"):
        px, py = px + size * 0.35, py + size * 0.22
    return px, py


def draw_block(words, colours, style, layout, preset, W, H, scale=1.0, y_frac=None):
    """Draw a centred text block (optionally boxed/stroked/shadowed) on a new RGBA layer.

    Returns (layer, bbox in pixels).
    """
    sz = preset["safe_zone"]
    size = layout["size"] * scale
    f = FONTS.get_font(layout["font"], size)
    space = f.getlength(" ")
    lines, k = [], 0
    for n in layout["lines_idx"]:
        lines.append(list(range(k, k + n)))
        k += n
    lh = line_h(size)
    pad_x, pad_y = block_pads(style, size)
    bw = max(measure([words[i] for i in l], f, space) for l in lines)
    bh = lh * len(lines)
    cx = (sz["x0"] + sz["x1"]) / 2 * W
    cy = (y_frac if y_frac is not None else style["y"]) * H
    top = cy - bh / 2
    y_lo, y_hi = sz["y0"] * H + pad_y, sz["y1"] * H - pad_y
    if top < y_lo:
        top = y_lo
    if top + bh > y_hi:
        top = y_hi - bh
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    x0 = cx - bw / 2
    box = (int(x0 - pad_x), int(top - pad_y), int(x0 + bw + pad_x), int(top + bh + pad_y))
    if style.get("box"):
        d = ImageDraw.Draw(layer)
        r = style.get("radius", int(size * 0.3))
        d.rounded_rectangle(box, radius=r, fill=hexcol(style["box"], style.get("box_alpha", 0.65)))
    asc = f.getmetrics()[0]
    text = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dt = ImageDraw.Draw(text)
    for li, l in enumerate(lines):
        lw = measure([words[i] for i in l], f, space)
        x = cx - lw / 2
        y = top + li * lh + (lh - size) / 2 + size - asc
        for i in l:
            sw = int(style.get("stroke", 0) * scale)
            dt.text((x, y), words[i], font=f, fill=colours[i],
                    stroke_width=sw, stroke_fill=(0, 0, 0, 255) if sw else None)
            x += f.getlength(words[i]) + space
    if style.get("shadow"):
        # work on a crop around the text only (full-frame blurs made overlay building slow)
        m = int(size * 0.5)
        r = (max(0, box[0] - m), max(0, box[1] - m), min(W, box[2] + m), min(H, box[3] + m))
        a = text.crop(r).getchannel("A")
        cw, ch = a.size
        # two passes: a tight dark halo for contrast on bright footage + a soft drop shadow
        halo = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        halo.putalpha(a.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.GaussianBlur(size * 0.05))
                      .point(lambda v: min(255, int(v * 1.6))))
        sh = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        sh.putalpha(a.point(lambda v: int(v * 0.75)))
        sh = sh.transform((cw, ch), Image.AFFINE, (1, 0, -size * 0.03, 0, 1, -size * 0.06))
        sh = sh.filter(ImageFilter.GaussianBlur(size * 0.05))
        region = Image.alpha_composite(Image.alpha_composite(layer.crop(r), halo), sh)
        layer.paste(region, r[:2])
    layer = Image.alpha_composite(layer, text)
    return keep_inside(layer, box, sz, W, H)


def keep_inside(layer, box, sz, W, H, alpha_min=24):
    """Shift a drawn layer so its visible pixels (stroke, shadow, descenders) sit in the safe zone."""
    bb = layer.getchannel("A").point(lambda a: 255 if a > alpha_min else 0).getbbox()
    if not bb:
        return layer, box
    x0, y0, x1, y1 = sz["x0"] * W, sz["y0"] * H, sz["x1"] * W, sz["y1"] * H
    dx = (x0 - bb[0]) if bb[0] < x0 else (x1 - bb[2]) if bb[2] > x1 else 0
    dy = (y0 - bb[1]) if bb[1] < y0 else (y1 - bb[3]) if bb[3] > y1 else 0
    dx, dy = int(dx + (1 if dx > 0 else -1 if dx < 0 else 0)), int(dy + (1 if dy > 0 else -1 if dy < 0 else 0))
    if dx or dy:
        moved = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        moved.paste(layer, (dx, dy))
        layer = moved
        bb = (bb[0] + dx, bb[1] + dy, bb[2] + dx, bb[3] + dy)
    return layer, bb


def display_words(words, style, lang):
    """Caption words as displayed (cleaned, optionally language-safe uppercase)."""
    out = [clean_display(w) for w in words]
    if style.get("upper"):
        out = [upper_lang(w, lang) for w in out]
    return out


def chunk_style(preset):
    """Caption style dict with box colour resolved."""
    cs = dict(preset["captions"])
    if cs.get("box"):
        cs["box"] = cs.get("box_color", "#000000")
    else:
        cs["box"] = False
    return cs


def card_style(preset, key):
    """Hook/CTA card style dict (always boxed)."""
    st = dict(preset[key])
    st["stroke"] = 0
    st["shadow"] = False
    return st


# ---------------------------------------------------------------- state images

def build_overlay(chunks, cards, preset, lang, total, work):
    """Render every distinct text state to PNG and write the ffconcat list.

    cards: [{"kind": "hook"|"cta", "text", "start", "end"}]. Returns dict with list path,
    state files, per-chunk layout notes (shrinks) and per-state boxes.
    """
    W, H, fps = preset["render"]["width"], preset["render"]["height"], preset["render"]["fps"]
    cs = chunk_style(preset)
    sdir = os.path.join(work, "states")
    os.makedirs(sdir, exist_ok=True)
    for f in os.listdir(sdir):
        os.remove(os.path.join(sdir, f))
    layouts, notes = [], []
    for ci, ch in enumerate(chunks):
        words = display_words([w["w"] for w in ch["words"]], cs, lang)
        lay = fit_block(words, cs, preset, W, H, max_scale=max(POP_SCALES) if cs.get("pop") else 1.0,
                        max_lines=2)
        layouts.append((words, lay))
        if lay["shrunk"]:
            notes.append(f"caption {ci + 1} '{ch['text']}' shrunk to {lay['size'] / H * 100:.2f}% to fit the safe zone")
    card_layers = []
    for c in cards:
        st = card_style(preset, "hook_card" if c["kind"] == "hook" else "cta_card")
        words = c["text"].split()
        if st.get("upper"):
            words = [upper_lang(w, lang) for w in words]
        lay = fit_block(words, st, preset, W, H, max_lines=st.get("max_lines", 2))
        if lay["shrunk"]:
            notes.append(f"{c['kind']} card shrunk to {lay['size'] / H * 100:.2f}% to fit the safe zone")
        layer, box = draw_block(words, [hexcol(st["fill"])] * len(words), st, lay, preset, W, H)
        card_layers.append((fr(c["start"], fps), fr(c["end"], fps), layer, box, c["kind"]))
    cstates = caption_states(chunks, preset, fps)
    cuts = {0.0, fr(total, fps)}
    for a, b, *_ in cstates:
        cuts.update((a, b))
    for a, b, *_ in card_layers:
        cuts.update((a, b))
    cuts = sorted(t for t in cuts if 0 <= t <= fr(total, fps))
    cache, entries, boxes = {}, [], []
    cap_cache = {}
    for a, b in zip(cuts, cuts[1:]):
        if b - a < 0.5 / fps:
            continue
        mid = (a + b) / 2
        cap = next((s for s in cstates if s[0] <= mid < s[1]), None)
        active_cards = [k for k, c in enumerate(card_layers) if c[0] <= mid < c[1]]
        key = (cap[2:] if cap else None, tuple(active_cards))
        if key not in cache:
            img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            for k in active_cards:
                img = Image.alpha_composite(img, card_layers[k][2])
                boxes.append({"what": card_layers[k][4], "box": frac_box(card_layers[k][3], W, H)})
            if cap:
                ck = cap[2:]
                if ck not in cap_cache:
                    ci, act, sc = ck
                    words, lay = layouts[ci]
                    cols = colours_for(chunks[ci], len(words), act, cs)
                    cap_cache[ck] = draw_block(words, cols, cs, lay, preset, W, H, scale=sc,
                                                  y_frac=chunks[ci].get("y"))
                layer, box = cap_cache[ck]
                img = Image.alpha_composite(img, layer)
                boxes.append({"what": f"caption {cap[2] + 1}", "box": frac_box(box, W, H)})
            path = os.path.join(sdir, f"state_{len(cache):04d}.png")
            img.save(path, compress_level=1)
            cache[key] = path
        entries.append((cache[key], b - a))
    lst = os.path.join(work, "overlay.ffconcat")
    with open(lst, "w", encoding="utf-8") as f:
        f.write("ffconcat version 1.0\n")
        for p, d in entries:
            f.write(f"file '{p}'\nduration {d:.6f}\n")
        if entries:
            f.write(f"file '{entries[-1][0]}'\n")
    return {"list": lst, "states": sorted(set(cache.values())), "notes": notes, "boxes": boxes,
            "n_states": len(cache)}


def frac_box(box, W, H):
    """Pixel box -> fractions of frame."""
    return [round(box[0] / W, 4), round(box[1] / H, 4), round(box[2] / W, 4), round(box[3] / H, 4)]


def colours_for(chunk, n, active, cs):
    """Per-word fill colours: base fill, accent keyword, active word (word mode)."""
    cols = [hexcol(cs["fill"])] * n
    kw = chunk.get("keyword")
    if kw is not None and cs.get("accent"):
        cols[kw] = hexcol(cs["accent"])
    if active is not None and cs.get("active") and cs["active"].upper() != cs["fill"].upper():
        cols[active] = hexcol(cs["active"])
    return cols


# ---------------------------------------------------------------- SRT

def write_srt(chunks, path, speed=1.0):
    """Plain SRT of the caption chunks (final-file times)."""
    with open(path, "w", encoding="utf-8") as f:
        for k, ch in enumerate(chunks, 1):
            f.write(f"{k}\n{fmt_ts(ch['start'] / speed)} --> {fmt_ts(ch['end'] / speed)}\n{ch['text']}\n\n")
