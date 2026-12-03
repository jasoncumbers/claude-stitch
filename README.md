# stitch: finish your recordings in one sentence

Tell Claude Code "stitch take 1 at 4:10 with take 2" and get a finished video: the takes joined inside a natural
pause, the dead air at the start and end trimmed to the first and last word, and a clean fade to black. Say "cut the
ums" and it proposes every filler, stumble, restart and long pause to remove, with a cut sheet for you to check.

Made for people who record talking-head videos, courses and screen walkthroughs, and are tired of scrubbing timelines
for the same three edits.

- **No re-encode:** the body of the video is copied, not recompressed, so it ships exactly as recorded, and a build
  takes seconds.
- **Never clips a word:** you name the minute roughly; the tool finds the pause after it. Sound and picture stay in
  sync to the sample at every join, and every build checks itself.
- **Ends on eye contact (Mac):** if you look down to stop recording before the fade, the close moves earlier so the
  last frame shows you facing the camera.
- **Cleanup you can trust:** cuts land in real quiet and are double-checked by listening. Coughs and noises are never
  cut on a guess; they're listed for your ear.
- **Never overwrites:** your takes are never touched, and a finished file is never replaced.

Built by Jason Cumbers.

## Install

Requires [Claude Code](https://claude.com/claude-code). macOS or Linux.

```bash
git clone https://github.com/jasoncumbers/claude-stitch.git
cd claude-stitch
./install.sh
```

This copies one folder: `~/.claude/skills/stitch/` (or into `$CLAUDE_CONFIG_DIR` if you set it).

Then the tools it uses. The stitch needs only ffmpeg and Python 3:

```bash
brew install ffmpeg            # macOS; on Linux, ffmpeg from your package manager
```

The cleanup pass (cutting ums and stumbles) also needs an Apple Silicon Mac, for local transcription with
[mlx-whisper](https://github.com/ml-explore/mlx-examples/tree/main/whisper):

```bash
~/.claude/skills/stitch/setup-cleanup.sh   # numpy + mlx-whisper in a private folder; the model (~1.6 GB) downloads on first use
```

The eye-contact check needs macOS and the Xcode command line tools (`xcode-select --install`). Without them the
stitch still works and says the check was skipped. You can also ask Claude to set things up; it will ask before
installing anything.

**Your recordings must be ProRes 422 video (Proxy, LT, Standard or HQ) with PCM sound, in a `.mov`** (OBS on a Mac can
record this), all takes of one video in the same profile. That is what
lets the body be cut on any frame without re-encoding. Anything else is refused with the one ffmpeg command that
converts it, which Claude can run for you.

## Use

In a new Claude Code session:

```
stitch take 1 at 4:10 with take 2
stitch ~/Videos/intro-a.mov at 2:35 with intro-b.mov, call it "Welcome"
trim and finish ~/Videos/demo.mov
stitch take 1 at 4:10 with take 2, then cut the ums and the dead air
```

Claude runs a dry plan first, builds, then checks still frames at every join before telling you it's done. The
finished file lands beside your takes as `<title>.mov`.

Every flag, the edit-list format for many cuts, and the reasons behind each rule:
[`skill/stitch/README.md`](skill/stitch/README.md).

## Settings

Every timing is a setting. The defaults are what the tool was tuned with; change any of them in
`~/.config/stitch/config.json` (just the keys you want; `python3 ~/.claude/skills/stitch/settings.py --init` writes
the full file, and `settings.py` alone shows what's in effect). `fade`, `hold` and `audio_delay_ms` can also be set
for one build with `--fade`, `--hold` and `--audio-delay-ms`.

| Setting | Default | What it does |
|---|---|---|
| `takes_folder` | `null` | Where takes named without a folder are found. `null`: the current folder. The finished file always goes beside the takes. |
| `head_lead` | `0.20` | Seconds of picture before the first word. |
| `join_lead` | `0.28` | Seconds before the first word where the next take enters. |
| `cut_into_pause` | `0.20` | How far into the pause after your cut time the take ends. |
| `fade_delay` | `0.10` | Seconds after the last word before the fade starts. |
| `fade` | `0.5` | Length of the fade to black. Shorten it for short vertical clips. |
| `hold` | `0.3` | Seconds of black after the fade. |
| `picture_offset_frames` | `1` | Frames the picture starts after the sound, so players open on a black instant, not a frozen frame. `0` turns it off. |
| `audio_delay_ms` | `0` | Delays the sound. Better fixed once in your recorder (OBS: Sync Offset); this is for recordings made without it. |
| `silence_db` | `-35` | Loudness under which a stitch counts silence, for the first and last word and the cut points. Raise it (e.g. `-30`) for a noisy room. |
| `cut_search` | `8.0` | Seconds after your cut time in which a pause must start. |
| `face_check` | `"auto"` | The eye-contact check: `"auto"` (on, on macOS), `true` or `false`. Set `false` for screen recordings with no face. |
| `dead_air` | `1.5` | Cleanup: a pause longer than this is cut down to a breath. |
| `filler_pause` | `1.0` | Cleanup: an "um" is cut only when a pause this long sits beside it. Quick ones inside a flowing sentence stay. |
| `whisper_model` | `"mlx-community/whisper-large-v3-turbo"` | Cleanup: the transcription model. |

## Uninstall

```bash
./uninstall.sh
```

Also delete, if you made them: `~/.config/stitch/` (your settings), `~/.local/share/stitch/` (the cleanup's Python, or wherever you pointed `STITCH_VENV`),
and `~/Library/Caches/stitch-gaze/` (the compiled face reader). The whisper model lives in the Hugging Face cache
(`~/.cache/huggingface/`) and may be shared with other tools.

## License

MIT. See [LICENSE](LICENSE).
