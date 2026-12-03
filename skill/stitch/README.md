# stitch: the reference

Every flag, every setting, and the reason behind each rule. The front door is [`SKILL.md`](SKILL.md); the numbers live
in [`settings.py`](settings.py).

## The treatment

| | Rule (default) | Why |
|---|---|---|
| **Open** | Picture from `head_lead` (0.20 s) before the first word, and the picture starts `picture_offset_frames` (1) frame after the sound, so a player shows black for the first instant | The video opens on the speaker already talking: no dead air, and no frozen first frame sitting in a thumbnail or autoplay preview. |
| **Stitch** | *"take N at mm:ss"* ends take N `cut_into_pause` (0.20 s) into the first pause after that moment; the next take enters `join_lead` (0.28 s) before its first word | No word is ever clipped, and the join lands inside a natural pause of about half a second. You only need to know the minute roughly: the tool finds the pause. |
| **Close** | `fade_delay` (0.10 s) after the last word the picture fades to black over `fade` (0.5 s), then `hold` (0.3 s) of black | Ends on the last word, not on the reach for the stop button. Short vertical clips may want a quicker close: lower `--fade` and `--hold`. |
| **Facing the camera** | When the speaker looks away inside that window, the close moves earlier so the fade is black by the frame they look away | People look down to stop the recorder right after the last word. See "The close faces the camera". |
| **Pixels** | The body is **stream-copied**, never re-encoded. Only the fade tail is re-encoded, in the takes' own ProRes 422 profile (Proxy, LT, Standard or HQ), Rec.709 | What was recorded is what ships, with no generation loss, and the build takes seconds, not minutes. |
| **Joins** | Every cut lands on a frame boundary; the picture is stream-copied with an explicit per-span duration, and the sound is cut to the sample per span (PCM rewritten bit for bit) and joined losslessly | Joining with ffmpeg's concat alone carries the whole audio packet that straddles each cut, so each join adds a small audio delay that builds up over many cuts. Cutting the sound to the sample keeps sound and picture within a frame at every join, and the build checks it. |
| **Sync** | No audio delay (`audio_delay_ms` 0) | Fix sync once, in the recorder (OBS: Advanced Audio Properties, Sync Offset; find the value by watching the lips against the sound), not in every build. The setting is for recordings made without that offset: check the lips before using it. |
| **Files** | Output is write-once: `<title>.mov` beside the first take, **refused if it exists**. Takes are never modified or deleted | Finished files are never silently replaced, and you delete your takes yourself when you're happy. |

**Recording format.** Takes must be ProRes 422 (Proxy, LT, Standard or HQ, 10-bit 4:2:2) with PCM sound in a `.mov`,
and every take in one build must share the same profile and size. The body is cut on any frame with no re-encode,
which needs every frame to be a keyframe (ProRes) and uncompressed sound (PCM), and the fade tail is re-encoded to the
takes' own profile so it joins seamlessly. ProRes 4444 and XQ can't be matched and are refused. OBS on a Mac can record this directly
(Settings, Output, Output Mode Advanced, Recording: format `mov`, a ProRes video encoder, a PCM audio encoder). Anything else is refused, with the ffmpeg
command that converts it:

```bash
ffmpeg -i in.mp4 -c:v prores_ks -profile:v 2 -pix_fmt yuv422p10le -c:a pcm_s16le -ar 48000 -af asetnsamples=n=800 in-prores.mov
```

(`asetnsamples=n=800` writes one sound packet per frame at 60 fps; at 30 fps use 1600. A file whose sound runs in
coarse chunks can lose a frame or two per span, and the build's checks flag it.)

## Run it

```bash
S=<skill folder>/stitch.py
python3 $S --take a.mov --take b.mov --cut 1@4:10 --title "My video"      # two takes, one cut
python3 $S --take a.mov --take b.mov --cut 1@4:10 --title "My video" --dry  # plan only: prints every number
python3 $S --take talk.mov --title "My video"                             # one take: trim and close
python3 $S --src ~/Videos --take a.mov --take b.mov --take c.mov --cut 1@4:10 --cut 2@9:02
python3 $S --selftest                                                     # synthetic takes, controls among them
python3 <skill folder>/gaze.py --selftest                                 # the face check's rule
python3 <skill folder>/settings.py                                        # the settings in effect, and the file
```

Takes named without a folder are found in `--src`, else the `takes_folder` setting, else the current folder (for
`--edl`, the edit list's own folder). The finished file goes beside the first take unless `--out` says otherwise.

**What it prints.** The plan (first word, in, out, and the pause each cut lands in), the `CLOSE` line, then the
verification: duration and frame count against what the plan predicts, codec, the picture offset, first word near the
start, a black last frame, a picture before the fade, and for each join that it sits inside a pause with a picture on
both sides. **A PASS is not a viewing:** pull still frames either side of each join and through the tail, and look.

Every build also writes `<output>.joins.json` beside the file: each span's take, take time and finished-file time
(so later tools can map times and find the jump cuts), and the close's record.

## Many cuts: the edit list (`--edl`)

`--cut` is one cut per take. To remove dead air, coughs or flubs *inside* takes, write the spans to keep, in order:

```json
[{"take": "a.mov", "from": null,    "to": 45.2},
 {"take": "a.mov", "from": 47.9,    "to": 96.4},
 {"take": "b.mov", "from": "1:02.75", "to": null}]
```

`from` is the first word to keep, `to` the last; `null` means the take's own first/last word. Optional keys per span:
`"hard": true` ends the span exactly at `to` (a cut inside continuous speech; the sound gets a 20 ms fade so it never
clicks); `"hard_in": true` starts it exactly at `from`; `"lead": 0.6` gives a span a longer breath before its first
word; `"last_word"` on the final span says where the last word ends. Every rule of the treatment still applies: a span
ends 0.20 s into the pause after `to`, the next enters 0.28 s before `from`, never reaching back past the pause the
word sits in (so a cut noise never leaks into the lead).

**Span edges come from the room, not a fixed loudness line.** Each take's level is measured in 10 ms steps; sound is
20 dB over the recording's own floor, a pause is 0.10 s or more under it. On a weak mic a fixed -35 dB line splits a
soft word in two and opens a span inside it, first syllable clipped. Set every `from` and `to` from the sound, never
from a transcript's word times, which can run early. (`--cut` keeps the fixed `silence_db` line for the first
and last word, which sit beside a full pause.)

A pair of spans with `"hard": true` on the first and `"hard_in": true` on the second is a **tight join**: both cut
points sit in the quiet between two words, so the join keeps only the natural breath there. The checks then look for
80 ms of quiet at the join instead of a full pause.

## The close faces the camera

The close is timed from the last word, but people look down to stop the recorder inside that window. So before
building, `gaze.py` reads the speaker's face on the last span, frame by frame, from a second before the last word to
just past the close (macOS Vision's face pose and eye landmarks, `gaze.swift`, compiled once into
`~/Library/Caches/stitch-gaze/`). If they look away after the last word and before the close's black, the close moves
earlier so the fade's first black frame is the frame their eyelids start to drop. The fade never starts sooner than
`fade_delay` after the sound of the last word ends; when the look-away comes sooner than that allows, the close is as
early as it may be and **flagged**.

- **The face judged is the speaker's:** the one found at the last word, followed frame to frame by position, never
  simply the largest (a larger face on a screen share would stand in). With several, the one that moves (talking).
- **The lines** (tuned on a small set of real recordings; adjust them in `gaze.py` if closes misfire): looking down
  shows first in the eyes, so the rule is eye height over width under 0.24. Blinks and glances recover quickly; a
  look-down to stop recording lasts longer, so a look-away is 30 frames (0.5 s at 60 fps) under the line. Head pitch
  and yaw past 25 degrees are backstops.
- **Only lit frames count:** a look-away that starts in the fade's last, dark frames (under 15% brightness) isn't
  seen, and the close is left as it was.
- **Sideways glances with the head level aren't caught.** Only a head turned past 25 degrees is.

Every run prints `CLOSE <state>`: `unchanged`, `moved`, `flagged` (the last lit frames show the speaker looking away),
`unchecked` (no face found, or the reader failed: the standard close, with a `CLOSE FLAG` line saying why) or `off`.
**macOS only:** elsewhere, or with `face_check` set to `false`, the close is always the standard one (`off`). It needs
`swiftc` (Xcode command line tools: `xcode-select --install`). For screen recordings with no face on screen, set
`face_check` to `false`, or every close reads `unchecked`.

## Cleanup: fillers, stumbles, word searches, dead air (`cleanup.py`)

It proposes the cuts *inside* your story cut (which takes, which stretches: your call) as an edit list, and
`stitch.py --edl` builds it unchanged. The steps are in `SKILL.md`; the reading pass is in
[`cleanup-brief.md`](cleanup-brief.md).

### Cleanup setup

Apple Silicon Macs only (the transcriber is [mlx-whisper](https://github.com/ml-explore/mlx-examples/tree/main/whisper)).
Once:

```bash
<skill folder>/setup-cleanup.sh       # a private venv with numpy + mlx-whisper
```

The venv goes in `~/.local/share/stitch/venv`, or wherever `STITCH_VENV` points (set it for both the setup and
cleanup runs; the error messages use it too). It needs a Python 3.10 to 3.13 (`brew install python@3.13`). The model (`whisper_model`, default large-v3-turbo,
~1.6 GB) downloads on the first map. Without the venv, cleanup stops with a message saying how to set it up.

### What it cuts, and why

- **What the reading pass marks:** word searches, restarts and abandoned sentences (a flub goes back to the last good
  sentence; a mark is cut whole or kept whole, since half an abandoned sentence reads worse than all of it).
- **Fillers** (um, uh, er, ah, hmm, mm) only where they stall the talk: a pause of `filler_pause` (1.0 s) or more
  right beside them. A quick "um" inside a flowing sentence stays; a pile of fillers around a long hesitation goes.
  The default was tuned on a small set of real recordings; adjust it in settings to your ear.
- **A word or up to three said twice** in a row (a backstop; a `"keep": true` mark protects words meant twice).
- **Dead air:** every gap over `dead_air` (1.5 s) is cut down to a breath (0.10-0.22 s kept beside each word).
- **Never a wordless sound** (burp, cough, chair, mic thump): a spectrogram can't tell a burp from an "mm-hmm", so it
  goes on the cut sheet to confirm by ear. A cut that would clip a word, or finds no quiet to sit in, is kept and
  listed.

### How it works

- **Sound first.** Whisper's word times stretch across pauses (one word can "last" several seconds), so every pause and sound
  comes from the audio's energy; words only label the sounds, each transcribed on its own with a prompt full of
  fillers so "um" and "uh" stay in the text.
- **Lines from the room, not fixed dB.** Sound is 20 dB over the recording's own floor; a cut point between words sits
  under 28 dB over it. A weak mic's soft trailing words stay words.
- **A voice has a pitch.** Whisper can hear words in a burst of noise; a "word" in a sound with almost no pitch (under
  8% voiced) is a noise. Real speech is far more voiced than that.
- **Repeatable.** Whisper runs at temperature 0, so the same inputs give the same edit list.
- **Two listening checks per cut:** the piece that goes holds only what should go, and across the splice the kept
  words either side are heard, in order. `listen` hears every join again in the built file.
- **Dead air placed by the sound.** On long footage whisper misses short words across a splice (a one-word sentence), so a cut
  that removes only quiet between two sounds is placed by the sound when that check fails: inside the settled quiet,
  keeping 0.15 s beside each sound. A gap with no settled quiet at both ends stays and is listed.
- **Stock phrases are flagged.** Whisper invents "let me start again", "thank you" or "see you" in quiet murmurs; when
  the span heard whole doesn't hold the phrase, it reads `[murmur]` and is never quoted as the speaker's words.
- **A re-map hears only what changed.** Every hearing is kept in `.cleanup-cache/` beside the cleanup folder, keyed by
  the take's decoded sound (not its path), the exact stretch, every whisper setting, the model's files, the versions
  and the machine. A warm re-map writes byte-identical files. Deleting the cache is always safe; `--no-cache` skips it.

### Its outputs

`map` writes `map.json`, `read.txt` and `context.txt`; `propose` writes `edl.json`, `report.json` and `proposal.txt`
(CUT, SPAN EDGES MOVED, CONFIRM BY EAR, KEPT, LEFT IN READ AGAIN); `sheet` writes `<master> - cut sheet.txt` beside
the finished file, every join with what was removed in finished-file time; `listen` re-hears every cleanup join.
