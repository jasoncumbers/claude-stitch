---
name: stitch
description: Finish a screen or camera recording. Stitch takes together at the cut the user names ("take 1 at 4:10 with take 2"), trim the head to the first word and the tail to the last, fade to black, open on a one-frame black instant, and end on a frame where the speaker faces the camera; and clean a recording up (fillers, stumbles, word searches, restarts and dead air cut in real quiet, wordless noises listed to confirm by ear, every cut on a cut sheet for review). Use when the user says "stitch take 1 at 4:10 with take 2", "stitch these takes", "join my recordings", "finish the recording", "trim the intro and outro", "fade it to black", "cut the ums", "clean up the fillers and stumbles", "take out the dead air", or "the cleanup pass". NOT for on-screen graphics, thumbnails, color grading, captions, or publishing.
---

# stitch: finish a recording

**Tools (in this skill's folder):** `stitch.py` (the build), `cleanup.py` (the cleanup pass), `settings.py` (the
numbers), `gaze.py` + `gaze.swift` (the face check, macOS only). The full reference, with the reasons behind each
rule, is `README.md` beside this file. Run everything with the full path to this folder.

The user's sentence is the whole brief. Every timing (lead-in, cut point, fade, black hold, picture offset, audio
delay) is a setting with a default: don't ask about them. Change one only when the user asks, for one build with a
flag (`--fade`, `--hold`, `--audio-delay-ms`), or for good in their settings file (`python3 settings.py` shows where it
is and what's in effect).

## Translate the sentence

| The user says | Run |
|---|---|
| *"stitch take 1 at 4:10 with take 2"* | `python3 stitch.py --take "<take 1>" --take "<take 2>" --cut 1@4:10 --title "<name>"` |
| one take: *"trim and finish this"* | `python3 stitch.py --take "<take>" --title "<name>"` |
| three takes | `--take a --take b --take c --cut 1@mm:ss --cut 2@mm:ss` |
| takes in a folder | `--src <folder>` with bare names, or absolute paths in `--take` |
| *"cut the ums"*, *"clean it up"*, dead air, flubs, word searches | the **cleanup** flow below |
| many cuts already decided (a list of times) | an **edit list**: write the spans to keep as JSON, then `--edl spans.json` (README: "Many cuts") |

Ask in one line for the finished file's name if the user gave none (`--title`); without it the file is
`<first take> stitched.mov`. Never guess which file is take 1: if the names don't make the order plain, ask.

Takes must be ProRes 422 (Proxy, LT, Standard or HQ) + PCM in a `.mov`, all takes of one build the same profile and
size (OBS on a Mac can record this). Anything else, ProRes 4444 included, is refused with the one-line ffmpeg command
that converts it; offer to run that conversion (it writes a new, large file and leaves the
original alone).

## Do

1. `--dry` first and read the plan: first word, the pause each cut lands in, last word, and the `CLOSE` line (did the
   close move earlier because the speaker looked away). If a take reports *no pause* after the cut time, the stated
   minute may be a second early or late: say so and ask, or look a few seconds either side.
2. Run for real. It refuses an existing output; never delete or rename a take or an output to get past that.
3. **Look at the joins and the tail:** pull still frames just before and after each join and through the tail
   (`ffmpeg -ss <t> -i <file> -frames:v 1 <png>`), and read them. The checks read timing and brightness; only an eye
   sees a jump or a wrong take. What frames can't show (motion across a join) is reported as not yet seen.
4. Report in plain words: where the file is, each join as mm:ss, the length, and any `CLOSE FLAG` line in plain
   English (flagged: the last frames show the speaker looking away; unchecked: nobody could tell where they look).

## Cleanup (fillers, stumbles, dead air)

Needs an Apple Silicon Mac and the cleanup Python (`setup-cleanup.sh`, once; README: "Cleanup setup"). If
`$STITCH_VENV/bin/python` (default `STITCH_VENV=~/.local/share/stitch/venv`) is missing, tell the user and offer to run the setup: it installs numpy and
mlx-whisper into that private folder and downloads a ~1.6 GB model on first use. Ask before running it.

`PY=${STITCH_VENV:-~/.local/share/stitch/venv}/bin/python`, `C=<this folder>/cleanup.py`:

1. Write `story.json` beside the work: the stretches to keep, `[{"take": "a.mov", "from": null, "to": null}]`
   (null = the whole take). The story cut is the user's call; don't invent one.
2. `$PY $C map story.json --src <takes folder> --out <work>/cleanup`
3. The reading pass: read `<work>/cleanup/read.txt` per `cleanup-brief.md` (this folder) and write
   `<work>/cleanup/stumbles.json` (`[]` if nothing). Over ~15 minutes: `$PY $C chunks <dir>`, one helper per chunk.
4. `$PY $C propose <work>/cleanup`, then read `proposal.txt` (its `LEFT IN, READ AGAIN` list especially).
5. `python3 stitch.py --title "<name>" --src <takes folder> --edl <work>/cleanup/edl.json`
6. `$PY $C sheet <work>/cleanup <master>` and `$PY $C listen <work>/cleanup <master>`.

Cleanup is a proposal, never final: hand the user the cut sheet. Wordless noises (burps, coughs, thumps) are never
cut on your judgment; they're listed for the user's ear.

## Do not

- Re-encode the body, add an audio delay, or change a timing the user didn't ask to change.
- Touch the source takes, or overwrite any finished file.
- Report a PASS as a viewing.
