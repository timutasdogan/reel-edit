"""faceplace.py: keep captions off the speaker's face.

For each caption chunk: grab the source frame at the chunk's middle, find the largest
face with Apple Vision (bin/facebox, built from facebox.swift), map the face box through
the cover crop and the zoom active at that moment, then choose a caption centre:
  1. below the chin, inside the strict safe zone (bottom 35% free), else
  2. above the head, below the top UI band, else
  3. below the chin in the extended band down to `caption_y_max_ext` (Reels-safe per the
     saved reel ig-DHlmz7kgmta, caption strip 62-71%; TikTok UI may cover it), else
  4. the lowest allowed spot in that band (covers the chin, not the mouth; logged).
The previous choice is kept while it still fits, so captions do not jump around.
"""
import os
import subprocess
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
FACEBOX = os.path.join(HERE, "bin", "facebox")
SRC = os.path.join(HERE, "facebox.swift")


def ensure_facebox():
    """Compile the Swift helper once (swiftc ships with the Xcode command line tools)."""
    if os.path.exists(FACEBOX) and os.path.getmtime(FACEBOX) >= os.path.getmtime(SRC):
        return True
    os.makedirs(os.path.dirname(FACEBOX), exist_ok=True)
    r = subprocess.run(["swiftc", "-O", SRC, "-o", FACEBOX], capture_output=True, text=True)
    return r.returncode == 0


def cover_map(sw, sh, W, H, ay):
    """Source fraction (x, y) -> output fraction after scale-to-cover + crop at y anchor."""
    s = max(W / sw, H / sh)
    ox, oy = (sw * s - W) / 2, (sh * s - H) * ay
    return lambda x, y: ((x * sw * s - ox) / W, (y * sh * s - oy) / H)


def zoom_at(t, seg, zooms):
    """Total zoom at timeline time t: jump-cut base x keyword punch-in (if active)."""
    z = seg.get("scale", 1.0)
    for zz in zooms:
        if zz["start"] <= t < zz["end"]:
            z *= zz.get("scale", 1.0)
    return z


def place(edl, work):
    """Set chunk['y'] for every caption; return a short log dict."""
    P = edl["preset"]
    cs = P["captions"]
    caps = edl.get("captions") or []
    segs = edl.get("keep_ranges") or []
    if not caps or not segs or not ensure_facebox():
        return {"placed": 0, "note": "skipped (no captions, no segments or no facebox)"}
    clips = {c["id"]: c for c in edl["clips"]}
    W, H = P["render"]["width"], P["render"]["height"]
    ax, ayz = P["zoom_anchor"]
    sz = P["safe_zone"]
    y_ext = P.get("caption_y_max_ext", 0.75)
    gap = 0.02
    h = 2 * cs["size"] / 100 * 1.3  # two lines, conservative
    tmp = tempfile.mkdtemp(prefix="faces_", dir=work)
    jobs = []
    for k, ch in enumerate(caps):
        t = (ch["start"] + ch["end"]) / 2
        seg = next((s for s in segs if s["t0"] <= t < s["t1"]), segs[-1])
        src_t = seg["in"] + (t - seg["t0"])
        c = clips[seg["clip"]]
        img = os.path.join(tmp, f"c{k:04d}.jpg")
        subprocess.run(["ffmpeg", "-nostdin", "-ss", f"{src_t:.3f}", "-i", c["path"], "-frames:v", "1",
                        "-vf", "scale=360:-2", img, "-y", "-loglevel", "error"])
        jobs.append((k, t, seg, c, img))
    out = subprocess.run([FACEBOX] + [j[4] for j in jobs], capture_output=True, text=True).stdout
    boxes = {}
    for line in out.splitlines():
        p = line.split("\t")
        if len(p) == 5:
            boxes[p[0]] = tuple(float(v) for v in p[1:])
    stats = {"below": 0, "above": 0, "below_ext": 0, "overlap": 0, "no_face": 0}
    prev = None
    for k, t, seg, c, img in jobs:
        b = boxes.get(img)
        if not b:
            caps[k]["y"] = cs["y"]
            stats["no_face"] += 1
            continue
        m = cover_map(c["width"], c["height"], W, H, P["crop_anchor_y"])
        z = zoom_at(t, seg, edl.get("zooms") or [])
        _, top = m(b[0], b[1])
        _, chin = m(b[2], b[3])
        top, chin = ayz + (top - ayz) * z, ayz + (chin - ayz) * z
        top -= 0.35 * (chin - top)  # Vision boxes brows-to-chin; add forehead, hair or a hat
        cand = {
            "below": chin + gap + h / 2 if chin + gap + h <= sz["y1"] else None,
            "above": top - gap - h / 2 if top - gap - h >= sz["y0"] + 0.06 else None,
            "below_ext": chin + gap + h / 2 if chin + gap + h <= y_ext else None,
        }
        hook_on = any(cd["kind"] == "hook" and cd["start"] <= t < cd["end"] for cd in edl.get("cards", []))
        if hook_on and top - gap - h < 0.31:
            cand["above"] = None  # no room between the hook card (top band) and the head
        if prev and cand.get(prev) is not None:
            choice = prev
        else:
            choice = next((n for n in ("below", "above", "below_ext") if cand[n] is not None), "overlap")
        # overlap fallback: lowest allowed spot, so the text covers the chin, not the mouth
        caps[k]["y"] = round(cand[choice], 4) if choice != "overlap" else round(y_ext - h / 2, 4)
        caps[k]["face"] = [round(top, 3), round(chin, 3)]
        caps[k]["placement"] = choice
        stats[choice] += 1
        prev = choice if choice != "overlap" else None
    if stats["below_ext"] or stats["overlap"]:
        P["safe_zone"] = dict(sz, y1=max(sz["y1"], y_ext))
        edl.setdefault("warnings", []).append(
            f"{stats['below_ext']} captions sit in the 65-{int(y_ext * 100)}% band to clear the face: "
            "safe on Reels (saved reel ig-DHlmz7kgmta), TikTok UI may cover them")
    if stats["overlap"]:
        edl.setdefault("warnings", []).append(f"{stats['overlap']} captions could not clear the face: placed at the lowest allowed spot (over the chin)")
    return stats
