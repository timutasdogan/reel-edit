# reel-edit engine

This engine turns a folder of raw phone clips into a finished vertical reel (1080x1920, 30 fps, H.264, AAC). It runs locally on Apple Silicon with Python 3.10 (stdlib, PIL, numpy), ffmpeg, ImageMagick and whisper.cpp. It makes no network calls and uses no paid service.

## Usage

```
PY=/opt/homebrew/opt/python@3.10/bin/python3.10
$PY scripts/reel_edit.py --in <folder> --goal growth|brand|sales|shitpost --lang en|tr|de \
    [--platforms tiktok,reels,shorts] [--music <licensed audio>] [--hook-text "..."] [--cta "..."] \
    [--out <dir>] [--plan-only] [--from-edl <edl.json>] [--verify]
```

- The default `--out` is `<in>/reel_out/`. Intermediate files (transcript cache, text-state PNGs, filter graphs) go in `<out>/work/`.
- `--plan-only` writes `edl.json`, `edl.md` and `captions.srt`, then stops. Review `edl.md` before you render.
- `--from-edl <edl.json>` renders a reviewed plan. If you hand-edit `keep_ranges`, the engine sees the fingerprint change and rebuilds the captions, b-roll, zooms and SFX from your ranges. If `keep_ranges` are unchanged, it keeps your other edits (caption text, zoom list, b-roll inserts, `sfx`, `preset` knobs) exactly as written.
- `--verify` transcribes the final again and compares its words with the kept words. The result goes in `report.json`.
- Exit codes: 0 when every self-check passes, 2 when a self-check fails (the outputs are still written), 1 on errors.

## Outputs (`<out>/`)

`final.mp4`, `final_<platform>.mp4` (hard links to the same encode), `edl.json`, `edl.md`, `captions.srt`, `contact_sheet.jpg`, `report.json`.

## Pipeline and module map

| step               | module          | what it does                                                                                                                                                                                                                                                                                                   |
| ------------------ | --------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| CLI, orchestration | `reel_edit.py`  | Ingests and classifies clips (A-roll when words cover at least 20% of the clip), builds the EDL, derives the timeline layers, runs the render, review and report. Montage mode runs when there is no A-roll.                                                                                                   |
| transcription      | `transcribe.py` | Runs whisper-cli with DTW token times (`-nfa --dtw large.v3.turbo`) and a filler-laden prompt. It then rebuilds word edges from the audio energy (see below), applies the speech guard (`hallucination_guard`) and logs every `timing_fix`.                                                                    |
| cut plan           | `plan.py`       | Head and tail trim, pauses over `max_pause`, fillers (`always` / `context` tiers), retakes (keeps the last take), the speech guard on gaps (`speech_guard`), frame-grid quantising, hook scoring (`keep` / `flash_forward` / `problem_first`), shitpost punchlines, the timeline and punch-in zooms.           |
| captions           | `captions.py`   | Chunking (max words, max chars, punctuation, 0.6 s linger, solo punchline chunks), PIL rendering of one PNG per on-screen state (captions, hook card, CTA card), the safe-zone fit (shrink and shift), the ffconcat overlay list and the SRT file.                                                             |
| b-roll             | `broll.py`      | L-cut cutaways (file-name match first, then about every `broll_every_s` at sentence starts, never in the first 3 s), montage shots, and beat detection (spectral-flux onsets, autocorrelation tempo, least-squares beat grid).                                                                                 |
| sound              | `audio.py`      | Loudness measurement, synthetic SFX (numpy whoosh and pop, no third-party assets), SFX placement and the audio half of the filter graph (highpass, compressor, sidechain ducking, speed, loudnorm).                                                                                                            |
| render             | `render.py`     | Builds one ffmpeg filter graph: each kept range is its own `-ss/-t` input, with trim, cover-crop and zoom per range, then concat v+a, b-roll overlays, the text overlay and the speed change. Encoding happens once. Loudness runs in two passes, with an audio-only dry run and a gain plus limiter fallback. |
| review             | `review.py`     | `edl.md`, the contact sheet (ImageMagick), self-checks (stereo loudness of the final, duration against the EDL, format, text inside the safe zone, optional re-transcription) and the report.                                                                                                                  |
| story order        | `story.py`      | `sentences` prints numbered timed sentences; `apply` writes keep_ranges in a chosen order from story.json (fillers dropped, pauses cut). |
| caption placement  | `faceplace.py` + `facebox.swift` | Apple Vision face box per caption, mapped through crop and zoom; caption goes below the chin, above the head, or into the 65–75% band. |
| HDR                | `reel_edit.sdr_proxy` | HLG/PQ sources are tone-mapped to a 1080p SDR proxy with macOS `avconvert`. |
| helpers            | `common.py`     | Subprocess calls, probing, preset loading, language-safe upper and lower case (Turkish i/İ ı/I, German ß to SS), time helpers.                                                                                                                                                                                  |

## Word timing (important)

whisper.cpp's own word offsets join end to end, so they swallow pauses, often by 0.5 to 1 s and in real reels by up to 4 s. The engine never cuts on them:

1. It builds an RMS envelope with a 10 ms hop. The threshold is `max(p10 + 9 dB, p95 - 30 dB)`, and voiced islands are kept when they are separated by at least 80 ms of quiet.
2. Each word's DTW onset decides which island it belongs to. A word up to 4 s away is moved onto speech; a word farther away is dropped.
3. Island edges become word edges, so every gap between words is real silence. Inside an island, word boundaries snap to the quietest 10 ms frame near the DTW time.
4. When a gap that is about to be cut holds more than 120 ms of energy that no deliberate cut (filler or retake) covers, the engine keeps it and logs it as `speech_guard`.

whisper-cli JSON fields: see the docstring at the top of `transcribe.py`.

## Presets

Every knob lives in `presets/goals.json` (`_common` plus one block per goal), together with `fillers.json` and `hook_words.json`. Some conventions:

- `captions.size` and the card sizes are a percentage of frame height.
- `y` is a fraction of frame height.
- `zoom.scale` is relative to the current jump-cut base.
- `music_db` is the loudness of the music bed (LUFS) before ducking.
- `sfx_db` is the SFX peak level.
- `punchline` and `punchline_hold_s` (on for shitpost only) give the last word of a sentence ending in `?` or `!`, and the strongest hook word, its own caption chunk. Up to 1.0 s of silence after that word is kept.

## Limits

- Captions are drawn as PIL images, because this ffmpeg has no libass or drawtext.
- The engine never fetches music. Montage without `--music` is silent apart from SFX, and that case skips the loudness target.
- When the voice sits on constant background noise or music that is not far below the speech, the energy threshold cannot find pauses. Such clips get few or no pause cuts, which is safe but under-edited.
