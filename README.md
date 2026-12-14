# reel-edit

A Claude Code skill that turns a folder of raw phone clips into a finished vertical reel (1080x1920). It runs on your Mac and makes no network calls.

It transcribes the clips, cuts pauses, fillers and retakes, picks the hook, burns in captions, adds punch-in zooms and b-roll, mixes the sound and exports the video. It also writes a table with each cut and its reason.

## Requirements

- macOS on Apple Silicon
- Python 3.10 with `pillow` and `numpy`
- Homebrew `ffmpeg`, `imagemagick` and `whisper-cpp`
- The whisper model `ggml-large-v3-turbo-q5_0.bin` in `~/.cache/whisper-models/`
- Xcode command line tools (the face detector compiles on first use)

Tool paths are set at the top of `scripts/common.py` and `scripts/transcribe.py`.

## Install

```bash
git clone https://github.com/timutasdogan/reel-edit.git ~/.claude/skills/reel-edit
```

## Use

In Claude Code: "make a reel from these clips", with the folder, a goal (`growth`, `brand`, `sales`, `shitpost`) and a language (`en`, `tr`, `de`).

From a shell:

```bash
python3.10 scripts/reel_edit.py --in <folder> --goal growth --lang en
```

See `SKILL.md` for the workflow and `scripts/README.md` for the engine.

## Status

Tested on synthetic clips in 3 languages and on 1 real English clip. Real Turkish and German clips are not tested.

## License

MIT, see `LICENSE`.
