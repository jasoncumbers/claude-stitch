#!/usr/bin/env python3
"""stitch's settings: every timing in the treatment, with its default, overridable in one JSON file.

    python3 settings.py            print the settings in effect, and where they were read from
    python3 settings.py --init     write the defaults to the settings file (refused if one exists)

The file is $STITCH_CONFIG if set, else $XDG_CONFIG_HOME/stitch/config.json, else ~/.config/stitch/config.json.
It holds only the keys you want to change; anything left out keeps its default. An unknown key is an error, so a
typo never silently does nothing. Standard library only.
"""
import json, os, sys
from pathlib import Path

DEFAULTS = {
    # where your takes live when you name them without a folder (null: the current folder)
    "takes_folder": None,
    # the open: picture starts this long before the first word
    "head_lead": 0.20,
    # a join: the next take (or span) enters this long before its first word
    "join_lead": 0.28,
    # a cut "at mm:ss" ends this far into the first pause after that moment
    "cut_into_pause": 0.20,
    # the close: the fade starts this long after the last word ...
    "fade_delay": 0.10,
    # ... fades to black over this long ...
    "fade": 0.5,
    # ... then holds black this long
    "hold": 0.3,
    # the picture starts this many frames after the sound, so a player opens on a black instant (0: no offset)
    "picture_offset_frames": 1,
    # delay the sound this much (ms) in the finished file; for recordings whose mic leads the picture
    "audio_delay_ms": 0,
    # loudness under which the stitch calls it a pause (dB), for the first/last word and the cut points
    "silence_db": -35,
    # a cut "at mm:ss" looks this many seconds ahead for a pause
    "cut_search": 8.0,
    # end on a frame where the speaker faces the camera: "auto" (macOS with Xcode tools), true, or false
    "face_check": "auto",
    # cleanup: a gap between words longer than this (s) is dead air, cut down to a breath
    "dead_air": 1.5,
    # cleanup: a filler (um, uh) is cut only when a pause at least this long (s) sits right beside it
    "filler_pause": 1.0,
    # cleanup: the mlx-whisper model (a Hugging Face repo id)
    "whisper_model": "mlx-community/whisper-large-v3-turbo",
}

RANGES = {"head_lead": (0, 2), "join_lead": (0, 2), "cut_into_pause": (0.02, 2), "fade_delay": (0, 2),
          "fade": (0.1, 2), "hold": (0, 2), "picture_offset_frames": (0, 10), "audio_delay_ms": (-1000, 1000),
          "silence_db": (-90, -10), "cut_search": (1, 60), "dead_air": (0.3, 30), "filler_pause": (0.1, 10)}


def path():
    if os.environ.get("STITCH_CONFIG"):
        return Path(os.environ["STITCH_CONFIG"]).expanduser()
    base = Path(os.environ["XDG_CONFIG_HOME"]).expanduser() if os.environ.get("XDG_CONFIG_HOME") else Path.home() / ".config"
    return base / "stitch" / "config.json"


def check(s):
    """The settings, checked: an unknown key, a wrong type or a value out of range is a SystemExit saying which."""
    for k, v in s.items():
        if k not in DEFAULTS:
            sys.exit(f"stitch settings: unknown key '{k}' in {path()} (known: {', '.join(DEFAULTS)})")
        if k in RANGES:
            lo, hi = RANGES[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
                sys.exit(f"stitch settings: '{k}' must be a number from {lo} to {hi} (got {v!r})")
        if k == "picture_offset_frames" and int(v) != v:
            sys.exit("stitch settings: 'picture_offset_frames' must be a whole number")
        if k == "face_check" and v not in ("auto", True, False):
            sys.exit(f"stitch settings: 'face_check' is \"auto\", true or false (got {v!r})")
        if k in ("takes_folder", "whisper_model") and v is not None and not isinstance(v, str):
            sys.exit(f"stitch settings: '{k}' must be a string or null (got {v!r})")
    return s


def load():
    """DEFAULTS, updated with the settings file if there is one."""
    s = dict(DEFAULTS)
    p = path()
    if p.is_file():
        try:
            mine = json.loads(p.read_text())
        except ValueError as e:
            sys.exit(f"stitch settings: {p} isn't valid JSON ({e})")
        if not isinstance(mine, dict):
            sys.exit(f"stitch settings: {p} must hold one JSON object")
        s.update(mine)
    return check(s)


if __name__ == "__main__":
    if sys.argv[1:] == ["--init"]:
        p = path()
        if p.exists():
            sys.exit(f"{p} already exists: edit it, or move it aside first")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(DEFAULTS, indent=2) + "\n")
        print(f"wrote the defaults to {p}")
    else:
        p = path()
        print(f"# settings file: {p} ({'found' if p.is_file() else 'not there: every value is the default'})")
        print(json.dumps(load(), indent=2))
