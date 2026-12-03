#!/usr/bin/env python3
"""stitch: finish a recording. Stitch the takes at the cut you name, trim the head to the first word and the tail to
the last, fade to black, and open on a one-frame black instant.

    python3 stitch.py --take a.mov --take b.mov --cut 1@4:10 --title "My video"   # two takes, one cut
    python3 stitch.py --take a.mov --take b.mov --cut 1@4:10 --dry                # plan only, build nothing
    python3 stitch.py --take talk.mov                                             # one take: trim and close
    python3 stitch.py --title "My video" --edl cuts.json --src <takes folder>     # many cuts: an edit list (plan_edl)
    python3 stitch.py --selftest                                                  # synthetic takes + controls

THE TREATMENT (every number is a setting, see settings.py; these are the defaults):
  * open on picture HEAD_LEAD (0.20 s) before the first word, with the picture PICTURE_OFFSET (1) frame behind the
    sound, so a player shows black for the first instant and the speaker is talking the moment the picture appears.
  * a cut point "take N at mm:ss" ends take N CUT_INTO_PAUSE (0.20 s) into the first pause AFTER that moment, so no
    word is clipped, and the next take enters JOIN_LEAD (0.28 s) before its first word.
  * close FADE_DELAY + FADE (0.60 s) after the last word: the last FADE (0.5 s) fades to black, then HOLD (0.3 s) of
    black holds. The close ends while the speaker faces the camera: when they look away inside that window (down, to
    stop the recorder), the close moves earlier so the fade is black by the first frame they look away, its fade never
    starting sooner than FADE_DELAY after the sound of the last word ends (then it is FLAGGED: they're seen looking
    away). Every build prints a CLOSE line and records the close in its joins file (close_on_camera; gaze.py reads the
    face, macOS only).
  * the body is STREAM-COPIED: no re-encode, the pixels recorded are the pixels shipped. Only the fade tail is
    re-encoded, in the takes' own ProRes 422 profile (Proxy, LT, Standard or HQ), Rec.709.
  * no audio delay unless AUDIO_DELAY_MS is set (for a recording made without a mic sync offset in the recorder).
  * output is <title>.mov beside the takes; an existing output is REFUSED, never replaced. Takes are never modified.

Standard library + ffmpeg/ffprobe only.
"""
import argparse, json, math, operator, os, re, shutil, statistics, subprocess, sys, tempfile
from array import array
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import settings as _settings

BLACK_MAX, PICTURE_MIN = 20, 40
SILENCE_MIN = 0.4


def apply(s):
    """Set the treatment's numbers from a settings dict (settings.load(), or settings.DEFAULTS for the selftest)."""
    global HEAD_LEAD, JOIN_LEAD, CUT_INTO_PAUSE, FADE_DELAY, TAIL_AFTER, FADE, HOLD, PICTURE_OFFSET, AUDIO_DELAY_MS
    global SILENCE_DB, CUT_SEARCH, FACE_CHECK, TAKES_FOLDER
    HEAD_LEAD, JOIN_LEAD, CUT_INTO_PAUSE = float(s["head_lead"]), float(s["join_lead"]), float(s["cut_into_pause"])
    FADE_DELAY, FADE, HOLD = float(s["fade_delay"]), float(s["fade"]), float(s["hold"])
    TAIL_AFTER = round(FADE_DELAY + FADE, 6)        # the close: the fade starts FADE_DELAY after the last word
    PICTURE_OFFSET, AUDIO_DELAY_MS = int(s["picture_offset_frames"]), int(s["audio_delay_ms"])
    SILENCE_DB, CUT_SEARCH = float(s["silence_db"]), float(s["cut_search"])     # CUT_SEARCH: s after a stated cut time
    FACE_CHECK, TAKES_FOLDER = s["face_check"], s["takes_folder"]


apply(_settings.DEFAULTS)


def sh(*a, check=True):
    return subprocess.run([str(x) for x in a], check=check, capture_output=True, text=True)


def probe(p):
    o = sh("ffprobe", "-v", "error", "-count_packets", "-show_entries",
           "format=duration:stream=codec_type,codec_name,profile,codec_tag_string,pix_fmt,width,height,"
           "r_frame_rate,sample_rate,channels,start_time,nb_read_packets", "-of", "json", p).stdout
    d = json.loads(o)
    v = next(s for s in d["streams"] if s["codec_type"] == "video")
    a = next(s for s in d["streams"] if s["codec_type"] == "audio")
    num, den = v["r_frame_rate"].split("/")
    return {"dur": float(d["format"]["duration"]), "fps": int(num) / int(den), "v": v, "a": a}


def silences(p, start, length, min_d=SILENCE_MIN):
    """[(silence_start, silence_end)] in FILE seconds within [start, start+length]. An open silence at the
    window's end is returned with end = start+length."""
    r = sh("ffmpeg", "-hide_banner", "-nostats", "-ss", start, "-t", length, "-i", p, "-vn",
           "-af", f"silencedetect=n={SILENCE_DB}dB:d={min_d}", "-f", "null", "-", check=False)
    out, cur = [], None
    for m in re.finditer(r"silence_(start|end): ([\d.]+)", r.stderr):
        t = float(m.group(2)) + start
        if m.group(1) == "start":
            cur = t
        elif cur is not None:
            out.append((cur, t)); cur = None
    if cur is not None:
        out.append((cur, start + length))
    return out


# An edit list's span edges (resolve_in, resolve_out) are found from the room, the way cleanup.py finds every pause:
# each take's 16 kHz mono mix in 10 ms levels, sound at its own floor (10th percentile) + 20 dB, a pause 0.10 s or more
# under that. The fixed SILENCE_DB line stays for --cut (the first and last word). Why: on a weak mic a fixed -35 dB
# line splits a soft word in two (a soft middle syllable reads as a pause), and a span would enter
# inside the word, its first syllable clipped. A line set from the recording's own floor holds the whole word as one
# sound.
ROOM_SR, ROOM_OVER, ROOM_MIN, ROOM_TICK = 16000, 20, 0.10, 0.08
_room = {}


def room(t):
    """A take's sound as the cleanup engine hears it: the level (dB) of every 10 ms of its 16 kHz mono mix, and the
    room's floor, the 10th percentile of those levels. Standard library only (the same numbers as numpy's, to 1e-5 dB)."""
    t = Path(t).resolve()
    if t not in _room:
        raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(t), "-vn", "-ac", "1", "-ar", str(ROOM_SR),
                              "-f", "f32le", "-"], capture_output=True, check=True).stdout
        a = array("f"); a.frombytes(raw[:len(raw) // 4 * 4])
        lv = [10 * math.log10(sum(map(operator.mul, c, c)) / 160 + 1e-12)
              for c in (a[i:i + 160] for i in range(0, len(a) // 160 * 160, 160))]
        _room[t] = (lv, statistics.quantiles(lv, n=10, method="inclusive")[0])
    return _room[t]


def room_pauses(t, start, length, min_d=ROOM_MIN):
    """silences() measured from the room: [(start, end)] of every pause of min_d s or more in FILE seconds within
    [start, start+length] (one still open at the window's end ends there). Sounds are runs of 10 ms levels at the
    floor + 20 dB or over, quiet under 0.10 s staying inside a sound, and a sound under 0.08 s is a tick that holds no
    word and doesn't break a pause: the same measure as cleanup.py's map."""
    lv, fl = room(t)
    a, b = max(0, round(start * 100)), min(len(lv), round((start + length) * 100))
    lo, hi = max(0, a - 50), min(len(lv), b + 50)        # a sound crossing the window's edge is measured whole
    sounds, i = [], lo
    while i < hi:
        if lv[i] < fl + ROOM_OVER:
            i += 1
            continue
        j = i
        while True:
            while j < hi and lv[j] >= fl + ROOM_OVER:
                j += 1
            k = j
            while k < hi and lv[k] < fl + ROOM_OVER:
                k += 1
            if k < hi and k - j < ROOM_MIN * 100:
                j = k
                continue
            break
        if j - i >= ROOM_TICK * 100 or i == lo or j == hi:
            sounds.append((i, j))
        i = j
    edges = [lo] + [x for s_ in sounds for x in s_] + [hi]
    out = []
    for p0, p1 in zip(edges[::2], edges[1::2]):      # the quiet between sounds
        p0, p1 = max(p0, a), min(p1, b)
        if p1 > p0 and (p1 - p0) / 100 >= min_d - 1e-9:
            out.append((p0 / 100, p1 / 100))
    return out


def first_sound(p):
    s = silences(p, 0, 20, 0.1)          # the lead-in can be short; 0.1 s is enough to see it
    return s[0][1] if s and s[0][0] <= 0.05 else 0.0   # seeking reports the head one audio packet late (~21 ms)


def last_sound(p, dur):
    w = min(40.0, dur)
    s = silences(p, max(0.0, dur - w), w)
    if s and abs(s[-1][1] - dur) < 0.06:
        return s[-1][0]
    return None                                   # no trailing pause: the file ends on sound


def mean_luma(p, t):
    o = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", str(t), "-i", str(p),
                        "-frames:v", "1", "-vf", "scale=64:36,format=gray", "-f", "rawvideo", "-"],
                       capture_output=True).stdout
    return sum(o) / len(o) if o else -1


def parse_clock(s):
    parts = [float(x) for x in s.split(":")]
    return sum(v * 60 ** i for i, v in enumerate(reversed(parts)))


# The ProRes 422 profiles the fade tail can be re-encoded to match (ffprobe's profile name: prores_ks profile, tag)
PRORES = {"Proxy": (0, "apco"), "LT": (1, "apcs"), "Standard": (2, "apcn"), "HQ": (3, "apch")}


def convert_line(t):
    return (f"  ffmpeg -i \"{t}\" -c:v prores_ks -profile:v 2 -pix_fmt yuv422p10le -c:a pcm_s16le -ar 48000 "
            f"-af asetnsamples=n=800 \"{t.with_suffix('')}-prores.mov\"")


def refuse_codec(t, p, first=None):
    """The body is stream-copied and cut on any frame, to the sample: that needs every frame a keyframe (ProRes) and
    uncompressed sound (PCM). The fade tail is re-encoded to the takes' own ProRes 422 profile, so it joins the copied
    body seamlessly: 4444, XQ or anything not 10-bit 4:2:2 can't be matched, and takes that differ can't be joined.
    Anything else is refused, never silently transcoded, with the one-line conversion. Returns the ProRes profile."""
    v, a = p["v"], p["a"]
    if v["codec_name"] != "prores" or not a["codec_name"].startswith("pcm_"):
        sys.exit(f"REFUSED: {t.name} is {v['codec_name']}/{a['codec_name']}, not ProRes + PCM. Convert it once "
                 f"(a large file, nothing lost that matters):\n{convert_line(t)}")
    if v.get("profile") not in PRORES or v.get("pix_fmt") != "yuv422p10le":
        sys.exit(f"REFUSED: {t.name} is ProRes {v.get('profile')} ({v.get('pix_fmt')}); stitch joins ProRes 422 "
                 f"(Proxy, LT, Standard or HQ, 10-bit 4:2:2). Convert it once to 422 Standard:\n{convert_line(t)}")
    if first is not None:
        f = first[1]["v"]
        if (v["profile"], v["width"], v["height"]) != (f["profile"], f["width"], f["height"]):
            sys.exit(f"REFUSED: {t.name} is ProRes {v['profile']} {v['width']}x{v['height']}, but {first[0].name} is "
                     f"ProRes {f['profile']} {f['width']}x{f['height']}: every take must match to be joined without "
                     f"re-encoding. Convert the odd one out:\n{convert_line(t)}")
    return v["profile"]


def plan(takes, cuts):
    """takes: [Path]; cuts: {take_index(1-based): seconds}. Returns the segment list and the numbers."""
    P = [probe(t) for t in takes]
    fps = P[0]["fps"]
    for t, p in zip(takes, P):
        prores = refuse_codec(t, p, (takes[0], P[0]))
        if p["fps"] != fps:
            sys.exit(f"REFUSED: {t.name} is {p['fps']} fps, take 1 is {fps}")
    segs = []
    for i, (t, p) in enumerate(zip(takes, P), 1):
        if i == 1:
            fs = first_sound(t); inp = max(0.0, fs - HEAD_LEAD)
        else:
            fs = first_sound(t); inp = max(0.0, fs - JOIN_LEAD)
        if i < len(takes):
            if i not in cuts:
                sys.exit(f"REFUSED: take {i} is followed by take {i + 1} but no --cut {i}@mm:ss was given")
            want = cuts[i]
            pauses = [s for s in silences(t, max(0.0, want - 1.0), CUT_SEARCH + 1.0) if s[0] >= want - 0.5]
            if not pauses:
                sys.exit(f"REFUSED: no pause begins within {CUT_SEARCH:.0f}s after {want:.2f}s in take {i}")
            ps, pe = pauses[0]
            outp = min(ps + CUT_INTO_PAUSE, pe - 0.05)
            segs.append({"take": t, "in": inp, "out": outp, "first_sound": fs, "pause": (ps, pe), "kind": "body"})
        else:
            ls = last_sound(t, p["dur"])
            outp = p["dur"] if ls is None else min(p["dur"], ls + TAIL_AFTER)
            segs.append({"take": t, "in": inp, "out": outp, "first_sound": fs, "last_sound": ls, "kind": "last"})
    return {"fps": fps, "segs": segs, "probe": P, "prores": prores}


def resolve_out(t, want, min_d=SILENCE_MIN):
    """'cut at want' = 0.20 s into the first pause that begins after want (never clips a word)."""
    # the room's pauses, not the fixed line (see room()): on a weak mic a fixed -35 dB line calls a soft trailing word,
    # well over the room's own floor, a pause, and the span would end inside it
    pauses = [x for x in room_pauses(t, max(0.0, want - 1.0), CUT_SEARCH + 1.0, min_d) if x[0] >= want - 0.5]
    if not pauses:
        sys.exit(f"REFUSED: no pause begins within {CUT_SEARCH:.0f}s after {want:.2f}s in {t.name}")
    ps, pe = pauses[0]
    return min(ps + CUT_INTO_PAUSE, pe - 0.05), (ps, pe)


EDL_MIN_PAUSE = 0.25        # an edit list may cut around a noise sitting in a short pause


def resolve_in(t, frm, lead):
    """Enter `lead` before the word at frm — but never reach back past the pause the word sits in, so the
    lead never carries a noise that was cut out."""
    # from the room, not the fixed line (see room()), and far enough ahead to find the word: with a short window
    # (0.8 s), a "from" set early in a long pause snapped to that window's edge and the span opened on the pause
    end = frm + CUT_SEARCH
    sil = room_pauses(t, max(0.0, frm - 2.0), end - max(0.0, frm - 2.0))
    # a transcript's word onset can sit 0.3 s early, inside the pause before the word: snap to where the
    # sound really starts (the end of a pause that contains frm, or begins within 0.15 s after it; never the edge of
    # the window, which is no sound at all)
    at = [x for x in sil if x[0] - 0.15 <= frm < x[1] < end - 0.005]
    if at:
        frm = at[-1][1]
    inp = max(0.0, frm - lead)
    # the pause the word sits in starts at or before its onset (reading `frm + 0.1` here would pick a short gap INSIDE
    # the word just begun, a soft middle syllable)
    before = [x for x in sil if x[0] <= frm]
    if before:
        ss, se = before[-1]
        if se >= frm - 0.6:            # the word does sit at the end of that pause
            inp = max(inp, ss + 0.03)
    return inp, frm


def plan_edl(spans, src):
    """An edit list: the spans to KEEP, in order, as [{"take": "a.mov", "from": t|null, "to": t|null}, ...].
    Times are seconds or "mm:ss.ss". "from" is the first word to keep (the span enters JOIN_LEAD before it;
    HEAD_LEAD for the very first span; null = the take's first word). "to" is the last word to keep (the span
    ends CUT_INTO_PAUSE into the first pause after it; null on the final span = TAIL_AFTER after the take's
    last word). Every rule of the treatment is unchanged — this only allows many cuts per take, which is how
    dead air and noises inside a take are removed: end the span at the word before, start the next at the
    word after, and the join carries the same ~0.5 s pause every stitch does."""
    def T(v):
        return None if v is None else (parse_clock(v) if isinstance(v, str) else float(v))
    takes = {}
    for sp in spans:
        t = Path(sp["take"]).expanduser()
        t = t if t.is_absolute() else src / t
        if not t.exists():
            sys.exit(f"REFUSED: {t} does not exist")
        sp["_take"] = t
        if t not in takes:
            takes[t] = probe(t)
    fps = next(iter(takes.values()))["fps"]
    first = next(iter(takes.items()))
    for t, p in takes.items():
        prores = refuse_codec(t, p, first)
        if p["fps"] != fps:
            sys.exit(f"REFUSED: {t.name} is {p['fps']} fps, the first take is {fps}")
    segs = []
    for i, sp in enumerate(spans, 1):
        t, p = sp["_take"], takes[sp["_take"]]
        lead = float(sp["lead"]) if sp.get("lead") is not None else (HEAD_LEAD if i == 1 else JOIN_LEAD)
        frm, to = T(sp.get("from")), T(sp.get("to"))
        hard, hard_in = bool(sp.get("hard")), bool(sp.get("hard_in"))
        fs = first_sound(t) if frm is None else frm
        if frm is None:
            inp = max(0.0, fs - lead)
        elif hard_in:
            inp = frm
        else:
            inp, fs = resolve_in(t, frm, lead)
        if i < len(spans) or to is not None:
            if to is None:
                sys.exit(f"REFUSED: span {i} ({t.name}) is not the last but has no 'to'")
            if hard:
                outp, pause = to, (to, to)
            else:
                outp, pause = resolve_out(t, to, EDL_MIN_PAUSE)
            segs.append({"take": t, "in": inp, "out": outp, "first_sound": fs, "pause": pause, "kind": "body", "hard": hard, "hard_in": hard_in, "note": sp.get("note", "")})
        else:
            ls = last_sound(t, p["dur"])
            outp = p["dur"] if ls is None else min(p["dur"], ls + TAIL_AFTER)
            segs.append({"take": t, "in": inp, "out": outp, "first_sound": fs, "last_sound": ls, "kind": "last", "hard_in": hard_in, "note": sp.get("note", "")})
        if outp <= inp:
            sys.exit(f"REFUSED: span {i} ({t.name}) ends ({outp:.2f}s) before it starts ({inp:.2f}s)")
    segs[-1]["kind"] = "last"
    if "last_sound" not in segs[-1]:
        segs[-1]["last_sound"] = None
    if spans[-1].get("last_word") is not None:          # the end of the last word, when the edit list knows it
        segs[-1]["last_word"] = T(spans[-1]["last_word"])
    return {"fps": fps, "segs": segs, "probe": list(takes.values()), "prores": prores}


UNPLACED = "nowhere: the room hears sound to the span's end"   # last_word_end's `how` when it can't place the word
LIT = 0.15          # a frame of the fade is lit (seen) while it keeps this share of the picture's brightness.
#                     build()'s fade is linear: frame j of an nF-frame fade keeps 1 - j / nF of it, so a 0.5 s fade's
#                     last 4 frames are dark to the eye


def _map_word(seg, mp):
    """The end of the last speech phrase (with words) the cleanup map `mp` holds inside this span of its take, or None."""
    try:
        ph = [p for p in json.loads(Path(mp).read_text())["phrases"]
              if Path(p["take"]).name == seg["take"].name and p.get("kind") == "speech" and p.get("words")
              and seg["in"] <= p["e"] <= seg["out"] + 0.05]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return max(p["e"] for p in ph) if ph else None


def last_word_end(seg, edl_dir=None):
    """Where the last word ends in the last span's take (s), and how that was found. In order: the edit list's own
    "last_word"; the cleanup map beside the edit list (map.json: its last speech phrase in this span, the engine's own
    word-bearing sound: a last span can run a second past the last word into the noise of a hand reaching for the
    recorder, which the room hears as sound); a cleanup map in the edit list's cleanup*/ folders (an edit list kept in
    work/ with its map in work/cleanup-vN/; when several place the word differently, none is trusted); the --cut
    close's last word (SILENCE_DB); else the end of the last sound the room hears in the span (late at worst, which only
    keeps more of the close). When the room hears sound to the span's very end, the word can't be placed: (the span's
    end, UNPLACED), and close_on_camera records the close unchecked, never unchanged."""
    if seg.get("last_word") is not None:
        return float(seg["last_word"]), "the edit list's last_word"
    if edl_dir is not None:
        d = Path(edl_dir)
        w = _map_word(seg, d / "map.json") if (d / "map.json").is_file() else None
        if w is not None:
            return w, "the cleanup map's last speech"
        got = {}
        for mp in sorted(d.glob("cleanup*/map.json")):
            w = _map_word(seg, mp)
            if w is not None:
                got[mp.parent.name] = w
        if got and max(got.values()) - min(got.values()) < 0.5 / 60:
            return max(got.values()), f"the cleanup map's last speech ({', '.join(sorted(got))})"
    if seg.get("last_sound") is not None:
        return float(seg["last_sound"]), "the last sound (fixed line)"
    q = room_pauses(seg["take"], seg["in"], seg["out"] - seg["in"], ROOM_MIN)
    if q and q[-1][1] >= seg["out"] - 0.011:            # the span ends in a pause: the last sound ends where it starts
        return q[-1][0], "the room's last sound"
    return seg["out"], UNPLACED


def word_real_end(seg, word):
    """Where the sound the last word sits in really ends, by the room (room_pauses, the cleanup engine's measure),
    whatever told us the word: the cleanup map's speech end, an edit list's last_word or the --cut close's fixed line
    (which ends inside a soft tail: the selftest's soft.mov, a -45 dB tail to 5.25 after a word the -35 dB line ends at
    4.9). The first room pause still running after `word`: where it starts, if that's later than `word`; `word` itself
    if it sits in that pause; and if the room hears sound to the end of what it reads, that end (late at worst: the
    close then can't move, and is flagged)."""
    a, b = max(seg["in"], word - 0.5), max(seg["out"], word) + 1.0
    for p0, p1 in room_pauses(seg["take"], a, b - a, ROOM_MIN):
        if p1 > word + 1e-6:
            return max(word, p0)
    return b


def face_check_on():
    """(on, why not): FACE_CHECK "auto" reads the face on macOS only (gaze.swift uses Apple's Vision framework)."""
    if FACE_CHECK is False:
        return False, "the face check is off in settings"
    if FACE_CHECK == "auto" and sys.platform != "darwin":
        return False, "the face check needs macOS (Apple's Vision framework)"
    return True, ""


def close_on_camera(pl, edl_dir=None, reader=None):
    """The close ends while the speaker faces the camera. The fade's first black frame must come no later than the first
    frame of the first look-away after the last word (gaze.look_away: a run of frames not facing the camera, a blink
    isn't one, begun LEAD frames early), so the last span's out moves earlier when they look away before the standard
    close's first dark frame (one that starts in its dark frames, under LIT, or on its black isn't seen, and the close
    is left exactly as it was). It never moves the fade's start earlier than the treatment allows: FADE_DELAY after the
    end of the sound the last word sits in (word_real_end, by the room). When that's too late to beat the look-away,
    the close is as early as that allows (or left standard, if that's no earlier) and FLAGGED: they're seen looking
    away. When they face the camera through the close, the plan is left exactly as it was, so the build is byte for
    byte the standard close. Every frame number here is build()'s own: the fade starts on floor((out - FADE) * fps),
    its first black frame FADE * fps frames later.

    Records what it decided in last["close"] and returns it: "state" is "unchanged", "moved", "flagged" (they're seen
    looking away: the report must say so), "unchecked" (no face to read, or the reader failed: the close is the
    standard one and nobody knows where they look; the report must say so too) or "off" (the face check is off, or
    this isn't macOS: the standard close). "flag" is set for flagged and unchecked, a line for the report.
    reader(take, t0, t1, anchor=) -> judged frames, default gaze.read."""
    fps, last = pl["fps"], pl["segs"][-1]
    nF = round(FADE * fps)
    black = lambda out: math.floor((out - FADE) * fps) + nF      # noqa: E731  (build(): the fade's first black frame)
    gap = TAIL_AFTER - FADE                                      # the treatment's 0.10 s from the last word to the fade
    out0 = last["out"]
    kb0 = black(out0)
    word, how = last_word_end(last, edl_dir)
    rec = {"state": "unchanged", "out": round(out0, 4), "standard_out": round(out0, 4), "last_word": round(word, 4),
           "last_word_from": how, "fade": FADE, "hold": HOLD, "moved_frames": 0, "flag": None}

    def done(state, why, flag=None):
        rec.update(state=state, why=why, flag=flag)
        last["close"] = rec
        return rec
    on, why_off = face_check_on() if reader is None else (True, "")
    if not on:
        return done("off", why_off + ": the standard close")
    if how == UNPLACED:            # never "unchanged" on a word nobody placed
        return done("unchecked", "the last word can't be placed (no last_word, no cleanup map, and the room hears sound "
                                 "to the span's end): the close is the standard one, unchecked",
                    "the close wasn't checked for where the speaker looks: the last word can't be placed (no last_word in the "
                    "edit list, no cleanup map beside it or in its cleanup*/ folders, and sound to the span's end)")
    if word >= out0 - 1 / fps:
        return done("unchanged", "nothing after the last word to read")
    take = last["take"]
    t1 = out0 + 33 / fps
    try:
        import gaze
        reader, look = reader or gaze.read, gaze.look_away
        t1 = out0 + (gaze.RUN + gaze.LEAD + 1) / fps            # far enough past the close to tell a look-away from a blink
        frames = reader(take, max(last["in"], word - 1.0), t1, anchor=word)
    except Exception as e:     # never a crash and never a silent pass: the close is the standard one, and it says so
        rec["error"] = f"{type(e).__name__}: {e}"[:4000]     # the whole of it, for the log (CLOSE ERROR) and the joins
        return done("unchecked", "the face reader failed: the close is the standard one, unchecked",
                    "the close wasn't checked for where the speaker looks: the face reader failed (why: the CLOSE ERROR line)")
    after = [f for f in frames if f["t"] >= word - 1e-6]
    if not any(f["facing"] is not None for f in after):
        return done("unchecked", "no face to read after the last word: the close is the standard one, unchecked",
                    "the close wasn't checked for where the speaker looks: no face is read after the last word")
    ended = not frames or frames[-1]["t"] < t1 - 1.5 / fps     # the take ends before that: a dip into its end counts
    L = look(frames, after=word, open_end=ended)
    kL = None if L is None else round(L * fps)
    dark0 = kb0 - nF + math.floor(nF * (1 - LIT) + 1e-9) + 1    # the standard close's first fade frame under LIT
    if kL is None or kL >= dark0:  # a look-away only in the standard close's dark frames isn't seen: no move
        if kL is not None:
            rec.update(look_away=round(L, 4), seen=0)
        return done("unchanged", "the speaker faces the camera through the close" if kL is None or kL >= kb0 else
                    f"the speaker looks away {L - word:.2f} s after the last word, only in the standard close's dark frames "
                    f"(from frame {kL}, the fade under {LIT:.0%} from {dark0}): not seen, the standard close")
    try:
        real = word_real_end(last, word)
    except Exception:              # the room can't be heard: assume the word runs to the standard close (no move, flagged)
        real = max(word, out0)
    kb_min = math.ceil((real + gap) * fps - 1e-6) + nF          # the earliest black the treatment allows
    kb = max(kL, kb_min)
    kb_end = min(kb, kb0)                                       # the close's first black frame, as it will be built
    lit_end = kb_end - nF + math.floor(nF * (1 - LIT) + 1e-9) + 1   # its first fade frame darker than LIT (verify: dark)
    seen = sum(1 for f in after if L - 1e-6 <= f["t"] < lit_end / fps - 1e-6)
    rec.update(look_away=round(L, 4), word_end_room=round(real, 4), seen=seen)
    flag = None if seen == 0 else (    # only lit frames count; a look-away inside the fade's dark frames isn't seen
        f"the speaker looks away {max(0.0, L - real):.2f} s after the last word ends ({how}; the room hears it end at "
        f"{real:.2f} s), sooner than the treatment's {gap:.2f} s and {FADE:g} s fade allow: the close ends as early as it "
        f"may, and {seen} lit frames of it show them looking away")
    if kb >= kb0:                  # no earlier than the standard close: leave it, byte for byte, flagged when it's seen
        return done("flagged" if flag else "unchanged",
                    f"the speaker looks away {L - word:.2f} s after the last word, but the close can't end sooner: the "
                    "standard close, " + ("flagged" if flag else "unflagged (they look away only in the fade's dark frames)"),
                    flag)
    new = (kb - nF) / fps + FADE + 0.25 / fps                   # black(new) == kb, a quarter frame clear of the floor
    if black(new) != kb:           # never a crash on the frame arithmetic: the standard close, unchecked, flagged
        return done("unchecked", f"the moved close's frame arithmetic didn't land (out {new:.4f} gives black frame "
                                 f"{black(new)}, not {kb}): the standard close, unchecked",
                    "the close wasn't checked for where the speaker looks: moving it earlier didn't land on its frame")
    last["out"] = new
    rec.update(out=round(new, 4), moved_frames=kb0 - kb)
    return done("flagged" if flag else "moved",
                f"the speaker looks away {L - word:.2f} s after the last word, {(kb0 - kL) / fps:.2f} s before the standard "
                f"close's black: the close moved {kb0 - kb} frames earlier", flag)


def plan_step(spans=None, src=None, takes=None, cuts=None, edl_dir=None, reader=None):
    """The plan every build is made from: an edit list's (plan_edl, `spans` read from `src`) or takes and cut points'
    (plan), then the close placed where the speaker still faces the camera (close_on_camera). Every build plans
    through here, so none skips the close. Returns (plan, close record)."""
    pl = plan_edl(spans, src) if spans is not None else plan(takes, cuts)
    return pl, close_on_camera(pl, edl_dir, reader=reader)


def cq(p):
    """A path quoted for an ffmpeg concat list (a name with an apostrophe would end the quote)."""
    return "'" + str(p).replace("'", "'\\''") + "'"


def build(pl, out, audio_delay_ms=0):
    """Frame-exact, sample-exact assembly.

    The concat demuxer alone is NOT enough: with -c copy it passes the whole audio packet that
    straddles each cut, so each join adds a small audio delay that builds up over many cuts.
    Now every in/out point is snapped to a frame boundary; the PICTURE is stream-copied through the concat
    demuxer with an explicit per-span duration (so the emitted frames equal the timeline slot exactly), and
    the SOUND is cut per span to the sample (PCM decoded and re-written — bit-identical samples, no codec
    involved) and joined with the concat filter. At 60 fps / 48 kHz a frame is exactly 800 samples, so the
    two tracks agree to the sample at every join."""
    from concurrent.futures import ThreadPoolExecutor
    fps, segs = pl["fps"], pl["segs"]
    last = segs[-1]
    frame = 1.0 / fps
    fs = math.floor((last["out"] - FADE) * fps) / fps      # fade start on a frame boundary
    spans = []                                              # (take, n_in, n_out) in frames
    for s in segs:
        n_in = round(s["in"] * fps)
        n_out = round((fs if s is last else s["out"]) * fps)
        spans.append((s["take"], n_in, n_out, bool(s.get("hard")), bool(s.get("hard_in"))))
    tmp = Path(tempfile.mkdtemp(prefix="stitch-"))
    a, b, v, aw, lst = tmp / "A.mov", tmp / "B.mov", tmp / "V.mov", tmp / "A.wav", tmp / "list.txt"
    try:
        # picture: frame-exact stream copy. outpoint sits half a frame before the first excluded frame so the
        # straddling frame is never emitted; duration pins the timeline slot to exactly the frames emitted.
        lst.write_text("".join(f"file {cq(t)}\ninpoint {n0 / fps:.6f}\noutpoint {(n1 - 0.5) / fps:.6f}\nduration {(n1 - n0) / fps:.6f}\n"
                               for t, n0, n1, _, _ in spans))
        sh("ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst,
           "-map", "0:v:0", "-an", "-c:v", "copy", v)
        # sound: each span cut to the sample, in parallel, then joined losslessly
        def cut(k):
            t, n0, n1, hard, hard_in = spans[k]
            w = tmp / f"a{k:03d}.wav"
            dur = (n1 - n0) / fps
            fades = ([f"afade=t=out:st={dur - 0.02:.6f}:d=0.02"] if hard else []) + (["afade=t=in:st=0:d=0.02"] if hard_in else [])
            fade = ["-af", ",".join(fades)] if fades else []
            sh("ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{n0 / fps:.6f}", "-i", t,
               "-t", f"{dur:.6f}", "-vn", *fade, "-c:a", "pcm_f32le", "-ar", "48000", "-ac", "2", w)
            return w
        with ThreadPoolExecutor(8) as ex:
            wavs = list(ex.map(cut, range(len(spans))))
        ins = [x for w in wavs for x in ("-i", str(w))]
        graph = "".join(f"[{i}:a]" for i in range(len(wavs))) + f"concat=n={len(wavs)}:v=0:a=1[a]"
        if audio_delay_ms:
            graph += f";[a]adelay={audio_delay_ms}|{audio_delay_ms}[a]"
        sh("ffmpeg", "-hide_banner", "-loglevel", "error", *ins, "-filter_complex", graph, "-map", "[a]",
           "-c:a", "pcm_f32le", aw)
        sh("ffmpeg", "-hide_banner", "-loglevel", "error", "-i", v, "-i", aw, "-map", "0:v:0", "-map", "1:a:0",
           "-c", "copy", a)
        # the tail: from the fade start to the end, faded to black and held, re-encoded to match
        sh("ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", fs, "-to", last["out"], "-i", last["take"],
           "-vf", f"tpad=stop_mode=add:stop_duration={HOLD}:color=black,fade=t=out:st=0:d={FADE}",
           "-af", f"afade=t=out:st=0:d={FADE},apad=pad_dur={HOLD}",
           "-c:v", "prores_ks", "-profile:v", PRORES[pl.get("prores", "Standard")][0], "-pix_fmt", "yuv422p10le",
           "-vendor", "apl0", "-r", fps,
           "-color_range", "tv", "-colorspace", "bt709", "-color_trc", "bt709", "-color_primaries", "bt709",
           "-c:a", "pcm_f32le", "-ar", "48000", "-ac", "2", b)
        lst.write_text(f"file {cq(a)}\nfile {cq(b)}\n")
        # the join, with the PICTURE PICTURE_OFFSET frames behind the SOUND: the black instant the file opens on
        sh("ffmpeg", "-hide_banner", "-loglevel", "error",
           "-itsoffset", f"{PICTURE_OFFSET * frame:.6f}", "-f", "concat", "-safe", "0", "-i", lst,
           "-f", "concat", "-safe", "0", "-i", lst,
           "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return fs


def verify(pl, out, fs):
    fps, segs = pl["fps"], pl["segs"]
    want_p = pl.get("prores", "Standard")
    last = segs[-1]
    P = probe(out); v, a = P["v"], P["a"]
    dur = P["dur"]
    body = sum((fs if s is last else s["out"]) - s["in"] for s in segs)
    exp = body + FADE + HOLD
    frames = int(v["nb_read_packets"])
    expf = sum(round((fs if s is last else s["out"]) * fps) - round(s["in"] * fps) for s in segs) + round((FADE + HOLD) * fps)
    samples = int(sh("ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=duration_ts",
                     "-of", "csv=p=0", out).stdout.strip() or 0)
    # join times from the frame-rounded spans the build actually used (unrounded times drift over many cuts)
    joins, t = [], 0.0
    for s in segs[:-1]:
        t += (round(s["out"] * fps) - round(s["in"] * fps)) / fps; joins.append(t)
    vstart, astart = float(v.get("start_time", 0)), float(a.get("start_time", 0))
    # the expected length from the frame-rounded spans the build used, plus the picture's black open. Summing
    # unrounded span times drifts over many spans and fails a good build
    exp = expf / fps + vstart
    head = silences(out, 0, 5, 0.1)
    first = head[0][1] if head and head[0][0] <= 0.05 else 0.0
    slack = 2                                   # the fade boundary and the muxer's rounding — never per cut
    checks = {
        f"duration ≈ expected (±{slack} frames)": abs(dur - exp) < slack / fps + 0.02,
        f"frames == expected (±{slack})": abs(frames - expf) <= slack,
        "sound and picture are the same length to within a frame": abs(samples / float(a["sample_rate"]) - frames / fps) < 1.5 / fps,
        f"prores 422 {want_p}, {PRORES[want_p][1]}, 10-bit (the takes' own)": (v["codec_name"], v.get("profile"),
            v["codec_tag_string"], v["pix_fmt"]) == ("prores", want_p, PRORES[want_p][1], "yuv422p10le"),
        "PCM audio at 48 kHz": a["codec_name"].startswith("pcm_") and a["sample_rate"] == "48000",
        (f"picture starts {PICTURE_OFFSET} frame(s) after the sound (the black instant)" if PICTURE_OFFSET else
         "picture starts with the sound"): (PICTURE_OFFSET - 0.5) / fps < vstart < (PICTURE_OFFSET + 1.0) / fps
        and astart == 0.0,
        f"first word within {HEAD_LEAD + 0.1:.2f}s of the start": 0.0 < first < HEAD_LEAD + 0.1,
        "last frame is black": 0 <= mean_luma(out, dur - 0.05) < BLACK_MAX,
        "frame before the fade is a picture": mean_luma(out, dur - FADE - HOLD - 0.5) > PICTURE_MIN,
    }
    for i, j in enumerate(joins, 1):
        a_, b_ = segs[i - 1], segs[i]
        if a_.get("hard") and b_.get("hard_in"):
            # a tight join (a filler or stumble cut out of running speech): both sides were cut in the quiet
            # between words, so the join sits in a short quiet stretch rather than a full pause
            win = silences(out, max(0.0, j - 1.0), 2.0, 0.08)
            checks[f"join {i} at {j:.2f}s (tight) falls in the quiet between words"] = any(ss - 0.04 <= j <= se + 0.04 for ss, se in win)
        else:
            win = silences(out, max(0.0, j - 1.0), 2.0, 0.2)     # a join's own pause can be as short as ~0.25 s
            checks[f"join {i} at {j:.2f}s falls inside a pause"] = any(ss - 0.03 <= j <= se + 0.03 for ss, se in win)
        checks[f"join {i}: neither side is black"] = mean_luma(out, j - 0.05) > BLACK_MAX and mean_luma(out, j + 0.05) > BLACK_MAX
    print(f"\n== {Path(out).name}")
    for s in segs:
        m, sec = divmod(s["in"], 60)
        print(f"   {s['take'].name}: in {s['in']:.2f}s → out {s['out']:.2f}s" + (f"   (pause {s['pause'][0]:.2f}–{s['pause'][1]:.2f}s)" if "pause" in s else f"   (last word ends {s['last_sound']}s)"))
    print(f"   fade at {fs:.3f}s of the last take · duration {dur:.3f}s (expected {exp:.3f}) · frames {frames} (expected {expf})"
          f" · picture starts {vstart * 1000:.1f} ms after the sound · first word at {first:.2f}s"
          + "".join(f" · join at {int(j // 60)}:{j % 60:05.2f}" for j in joins))
    fails = [k for k, ok in checks.items() if not ok]
    for k, ok in checks.items():
        print(f"   {'PASS' if ok else 'FAIL'}  {k}")
    return fails


def run(args):
    # where a take named without a folder is found: --src, else the takes_folder setting, else (an edit list) the edit
    # list's own folder, else the current folder. Absolute, always: the picture is joined through a concat list written
    # in a temp folder, which would read a relative take path from there and fail
    edl_p = Path(args.edl).expanduser().resolve() if args.edl else None
    src = Path(args.src or TAKES_FOLDER or (edl_p.parent if edl_p else ".")).expanduser().resolve()
    if args.edl:
        spans = json.load(open(edl_p))
        if not isinstance(spans, list) or not spans:
            sys.exit(f"REFUSED: {edl_p} must be a JSON list of spans")
        takes = []
        first = Path(spans[0]["take"]).expanduser()
        first = first if first.is_absolute() else src / first
    elif args.take:
        takes = [(Path(t).expanduser() if Path(t).expanduser().is_absolute() else src / t).resolve() for t in args.take]
        first = takes[0]
    else:
        sys.exit("REFUSED: name the takes in order with --take (or give an edit list with --edl)")
    for t in takes:
        if not t.exists():
            sys.exit(f"REFUSED: {t} does not exist")
    cuts = {}
    for c in args.cut or []:
        if "@" not in c:
            sys.exit(f"REFUSED: --cut {c}: write it as <take number>@<mm:ss>, e.g. 1@4:10")
        n, clock = c.split("@", 1)
        cuts[int(n)] = parse_clock(clock)
    # the finished file: <title>.mov (or "<first take> stitched.mov"), beside the takes, never over an existing file
    name = (args.title.replace("/", "-") if args.title else f"{first.stem} stitched") + ".mov"
    out = Path(args.out).expanduser() if args.out else first.parent / name
    if out.exists():
        sys.exit(f"REFUSED: {out} already exists: outputs are write-once; rename or move it first")
    if any(out.resolve() == t.resolve() for t in takes):
        sys.exit(f"REFUSED: {out} is one of the takes")
    pl, cl = plan_step(spans, src, edl_dir=Path(args.edl).expanduser().parent) if args.edl else \
        plan_step(takes=takes, cuts=cuts)
    n = len({s["take"] for s in pl["segs"]})
    print(f"PLAN  {out.name}  ({n} take{'s' if n > 1 else ''}, {len(pl['segs'])} span{'s' if len(pl['segs']) > 1 else ''}, {pl['fps']:g} fps)")
    for s in pl["segs"]:
        extra = ("  HARD CUT" if s.get("hard") else f"  pause {s['pause'][0]:.2f}–{s['pause'][1]:.2f}s") if "pause" in s else f"  last word ends {s['last_sound']}s"
        print(f"   {s['take'].name}: first word {s['first_sound']:.2f}s → in {s['in']:.2f}s{' (HARD IN)' if s.get('hard_in') else ''}, out {s['out']:.2f}s{extra}")
    print(close_lines(cl))
    if args.dry:
        print("DRY: nothing built"); return 0
    fs = build(pl, out, AUDIO_DELAY_MS)
    fails = verify(pl, out, fs)
    write_joins(pl, out, fs)
    print("\nALL PASS" if not fails else f"\nFAILURES: {fails}")
    return 1 if fails else 0


def close_lines(cl):
    """The plan's CLOSE line, and a CLOSE FLAG line when the close is flagged or unchecked (a caller collects those
    for its report): one short plain line, never a reader's output. When the face reader failed, a CLOSE ERROR line after it holds the whole error, on one line with its spaces
    single (so no "FAIL  " a caller counts can appear in it), for the log."""
    return (f"CLOSE  {cl['state']}: last word ends {cl['last_word']:.2f}s ({cl['last_word_from']}): {cl['why']}"
            + (f"\nCLOSE FLAG  {cl['flag']}" if cl["flag"] else "")
            + ("\nCLOSE ERROR  " + " | ".join(" ".join(x.split()) for x in cl["error"].splitlines() if x.strip())
               if cl.get("error") else ""))


def write_joins(pl, out, fs):
    """<output>.joins.json beside the file: where every span of every take landed in the finished file, so later
    tools (an edit, clips) can map finished time to take time and know where the jump cuts are."""
    fps, rows, t = pl["fps"], [], 0.0
    for s in pl["segs"]:
        n0, n1 = round(s["in"] * fps), round((fs if s is pl["segs"][-1] else s["out"]) * fps)
        d = (n1 - n0) / fps
        rows.append({"take": s["take"].name, "take_from": round(n0 / fps, 4), "master_from": round(t, 4), "master_to": round(t + d, 4),
                     "tight_out": bool(s.get("hard")), "tight_in": bool(s.get("hard_in")), "note": s.get("note", "")})
        t += d
    p = Path(out).with_name(Path(out).stem + ".joins.json")
    doc = {"fps": fps, "spans": rows}
    cl = pl["segs"][-1].get("close")
    if cl:      # every close is recorded: unchanged, moved, flagged, unchecked or off, and why; with its times in the
        r = rows[-1]                     # finished file's clock, for checks that read the finished file
        to_m = lambda t: round(r["master_from"] + t - r["take_from"], 4)   # noqa: E731
        doc["close"] = dict(cl, last_word_master=to_m(cl["last_word"]),
                            **({"look_away_master": to_m(cl["look_away"])} if cl.get("look_away") is not None else {}))
    if not p.exists():
        p.write_text(json.dumps(doc, indent=1))
        print(f"   joins map → {p.name} ({len(rows)} spans)")


def close_selftest(d, t1, t2, t3, built, results):
    """The close. A stub stands in for gaze.read (frames judged facing or not on the take's own 60 fps grid): this
    tests the rule and the frame arithmetic; gaze.py's own selftest tests the reading, the face tracking and the lines.
    Every word end below is known by construction, never read back from the code under test: take 2's sound ends 4.5;
    t4's word ends 4.5 with a noise at 5.5-5.6 (the standard close follows the noise: a hand reaching for the
    recorder); soft.mov's
    word ends at 5.25 after a -45 dB tail the -35 dB line calls quiet from 4.9."""
    import hashlib
    import gaze
    fps, nF, gap = 60, round(FADE * 60), TAIL_AFTER - FADE
    fs_k = lambda out: math.floor((out - FADE) * fps)          # noqa: E731  build()'s fade start frame
    seen = {}

    def stub(away=(), noface=False, fail=None):
        """away: [(from, to)] take seconds the speaker doesn't face the camera; fail: an exception the reader raises."""
        def reader(tk, t0, t1_, anchor=None):
            seen["take"] = tk
            if fail:
                raise fail
            fr, k = [], math.ceil(t0 * 60 - 1e-9)
            while k / 60 < t1_ - 1e-9:
                t = k / 60
                f = None if noface else not any(a - 1e-9 <= t < b - 1e-9 for a, b in away)
                fr.append({"t": t, "luma": 120.0, "face": None if noface else {}, "facing": f})
                k += 1
            return fr
        return reader

    def cut(**kw):                              # --take/--cut: take 2's -35 dB last word, the standard close 0.6 past it
        pl = plan([t1, t2], {1: 3.0})
        return pl, close_on_camera(pl, reader=stub(**kw))
    pl0 = plan([t1, t2], {1: 3.0})
    out0 = pl0["segs"][-1]["out"]
    pl, rec = cut()
    results["close: the speaker faces the camera through the close → untouched (same out), 'unchanged', 0 frames"] = \
        pl["segs"][-1]["out"] == out0 and rec["state"] == "unchanged" and rec["moved_frames"] == 0 and not rec["flag"]
    pl, rec = cut(noface=True)
    results["close: no face to read → untouched, recorded 'unchecked' with a flag line (it reaches the report)"] = \
        pl["segs"][-1]["out"] == out0 and rec["state"] == "unchecked" and "no face" in rec["flag"]
    for e in (RuntimeError("gaze didn't finish reading x within 9 s"), ValueError("bad output"), OSError("gone")):
        pl, rec = cut(fail=e)
        results[f"close: the reader fails ({type(e).__name__}) → no crash, the standard close, 'unchecked' and flagged"] = \
            pl["segs"][-1]["out"] == out0 and rec["state"] == "unchecked" and "failed" in rec["flag"]
    swiftc = RuntimeError("gaze.swift didn't compile:\n" + "\n".join(
        f"/x/gaze.swift:{i}:5: error: cannot find 'VNDetectFaceLandmarksRequest' in scope" for i in range(40)))
    pl, rec = cut(fail=swiftc)
    fl = close_lines(rec).splitlines()
    results["nit: the reader fails with a compiler's 40 lines → its CLOSE FLAG is one short plain line (no compiler "
            "output), the whole error on one CLOSE ERROR line for the log"] = \
        rec["state"] == "unchecked" and len(rec["flag"]) <= 120 and "\n" not in rec["flag"] and \
        "error:" not in rec["flag"] and [x for x in fl if x.startswith("CLOSE FLAG  ")] == ["CLOSE FLAG  " + rec["flag"]] \
        and sum(x.startswith("CLOSE ERROR  ") for x in fl) == 1 and fl[-1].count("cannot find") == 40 and len(fl) == 3
    pl, rec = cut(away=[(4.8, 4.8 + (gaze.RUN - 1) / 60)])
    results[f"close: a blink ({gaze.RUN - 1} frames) after the last word → untouched"] = \
        pl["segs"][-1]["out"] == out0 and rec["state"] == "unchanged"
    pl, rec = cut(away=[(5.3, 99)])
    results["close: the speaker looks away only after the standard close's black → untouched"] = \
        pl["segs"][-1]["out"] == out0 and rec["state"] == "unchanged"
    pl, rec = cut(away=[(4.6, 99)])
    k = fs_k(pl["segs"][-1]["out"])
    results[f"PLANTED: a look-away 0.10 s after the last word (its sound ends 4.5) → the fade starts no sooner than "
            f"4.5 + {gap:.2f} (frame {k}: {k / 60:.3f} s), the standard close kept, FLAGGED"] = \
        k / 60 >= 4.5 + gap - 1e-9 and pl["segs"][-1]["out"] == out0 and rec["state"] == "flagged" and rec["flag"]
    results["CONTROL — a floor of the word + the fade would start the fade on the word, frame "
            f"{fs_k(rec['last_word'] + FADE)}, never 0.10 s after it"] = fs_k(rec["last_word"] + FADE) / 60 < 4.5 + gap - 1e-9
    # an edit list whose standard close follows a later noise (t4): the close can move, by build()'s frame numbers
    t4 = d / "t4.mov"                           # sound gated to the sample (take()'s volume gate moves by audio frame)
    sh("ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=0x909090:s=320x180:r=60:d=8",
       "-f", "lavfi", "-i", "aevalsrc='0.5*sin(2*PI*440*t)*(between(t,0.9,4.5)+between(t,5.5,5.6))':s=48000:d=8",
       "-af", "aformat=channel_layouts=stereo", "-c:v", "prores_ks", "-profile:v", "2", "-pix_fmt", "yuv422p10le",
       "-vendor", "apl0", "-c:a", "pcm_f32le", "-ar", "48000", "-ac", "2", "-shortest", t4)

    def edl(last_word=4.5, **kw):
        pl = plan_edl([{"take": str(t4), "from": None, "to": None, "last_word": last_word}], d)
        return pl, close_on_camera(pl, reader=stub(**kw))
    plE = plan_edl([{"take": str(t4), "from": None, "to": None, "last_word": 4.5}], d)
    oE = plE["segs"][-1]["out"]
    kb0 = fs_k(oE) + nF
    pl, rec = edl(away=[((kb0 + gaze.LEAD) / 60, 99)])
    results[f"close: a look-away that begins on the standard close's own black frame ({kb0}) → untouched, 0 frames "
            "(never 'moved 1' on a byte-identical build)"] = pl["segs"][-1]["out"] == oE and rec["moved_frames"] == 0 \
        and rec["state"] == "unchanged"
    # a look-away that starts in the standard close's dark frames (under LIT) isn't seen, so the close is left as it
    # is, on the --edl path and the --cut path alike (never "moved 1 frame, 0 frames seen")
    dkE = kb0 - nF + math.floor(nF * (1 - LIT) + 1e-9) + 1        # the standard close's first dark frame (kb0 - 4)
    kbC = fs_k(out0) + nF
    agree = []
    for j in range(nF - (dkE - (kb0 - nF)) + 1):                 # j frames before the black: every dark frame, and kb0
        pE, rE = edl(away=[((kb0 - j + gaze.LEAD) / 60, 99)])
        pC, rC = cut(away=[((kbC - j + gaze.LEAD) / 60, 99)])
        agree.append(pE["segs"][-1]["out"] == oE and rE["state"] == "unchanged" and rE["moved_frames"] == 0 and
                     not rE["flag"] and pC["segs"][-1]["out"] == out0 and rC["state"] == "unchanged" and not rC["flag"])
    results[f"PLANTED: a look-away from any of the standard close's dark frames ({dkE}-{kb0 - 1}, under "
            f"{LIT:.0%}) or its black → the close untouched (same out: a byte-identical build), 'unchanged', unflagged, "
            f"on the --edl path and the --cut path alike ({sum(agree)}/{len(agree)})"] = all(agree) and len(agree) == 5
    pl, rec = edl(away=[((dkE - 1 + gaze.LEAD) / 60, 99)])
    results[f"CONTROL: from the close's last lit frame ({dkE - 1}) → moved {kb0 - dkE + 1} frames, its black on "
            f"that frame, unflagged"] = rec["moved_frames"] == kb0 - dkE + 1 and \
        fs_k(pl["segs"][-1]["out"]) + nF == dkE - 1 and rec["state"] == "moved" and not rec["flag"]
    eyes = 5.3                                  # the eyes cross the line at 5.3; the lids drop from 2 frames before
    pl, rec = edl(away=[(eyes, 99)])
    plM, kM = pl, fs_k(pl["segs"][-1]["out"])
    want = round(eyes * 60) - gaze.LEAD
    results[f"PLANTED: a look-away 0.8 s after the last word → moved {kb0 - want} frames, the fade black on frame "
            f"{want} (the lids start to drop), unflagged, the fade starting at {kM / 60:.3f} s, after 4.5 + {gap:.2f}"] = \
        rec["state"] == "moved" and not rec["flag"] and kM + nF == want and rec["moved_frames"] == kb0 - want and \
        kM / 60 >= 4.5 + gap - 1e-9
    pl, rec = edl(away=[(4.8, 99)])
    k = fs_k(pl["segs"][-1]["out"])
    results[f"PLANTED: a look-away 0.3 s after the last word → the close as early as the treatment allows (fade from "
            f"{k / 60:.3f} s, after 4.5 + {gap:.2f}), moved {rec['moved_frames']} frames, FLAGGED"] = \
        rec["state"] == "flagged" and rec["flag"] and k / 60 >= 4.5 + gap - 1e-9 and \
        abs(rec["word_end_room"] - 4.5) <= 0.02 and k == math.ceil((rec["word_end_room"] + gap) * 60 - 1e-6)
    pl, rec = edl(last_word=4.3, away=[(4.8, 99)])
    k = fs_k(pl["segs"][-1]["out"])
    results[f"PLANTED: the edit list says the word ends 4.3 but its sound runs to 4.5 → the fade still starts after 4.5 + "
            f"{gap:.2f} ({k / 60:.3f} s; the room says {rec.get('word_end_room')})"] = \
        k / 60 >= 4.5 + gap - 1e-9 and rec["state"] == "flagged"
    results["CONTROL — a floor of 4.3 + the fade would start that fade at 4.3, inside the word"] = \
        fs_k(4.3 + FADE) / 60 < 4.5
    # --take/--cut with a soft tail: the fixed line's last word (4.9) ends inside it; the room hears it to 5.25
    plS = plan([t3], {})
    oS = plS["segs"][-1]["out"]
    rec = close_on_camera(plS, reader=stub(away=[(5.0, 99)]))
    k = fs_k(plS["segs"][-1]["out"])
    results[f"PLANTED: --cut, a soft tail (word {rec['last_word']:.2f} by the fixed line, the room hears it to "
            f"{rec.get('word_end_room')}), a look-away at 5.0 → never moved into the tail: the standard close (fade "
            f"{k / 60:.3f} s) kept, FLAGGED"] = plS["segs"][-1]["out"] == oS and rec["state"] == "flagged" and \
        abs(rec.get("word_end_room", 0) - 5.25) < 0.02 and k == fs_k(oS)
    results["CONTROL — a floor of 4.9 + the fade would start that fade at 4.9, inside the tail (to 5.25)"] = \
        fs_k(min(oS, rec["last_word"] + FADE)) / 60 < 5.25
    # build the moved close: every stitch check passes, it is that many frames shorter, the black lands on its frame
    o2, oStd = d / "close-moved.mov", d / "close-standard.mov"
    fails = verify(plM, o2, build(plM, o2, 0))
    build(plE, oStd, 0)
    n, nS = int(probe(o2)["v"]["nb_read_packets"]), int(probe(oStd)["v"]["nb_read_packets"])
    first_black = n - round(HOLD * 60) - 1                  # the tail is fs..out: its last frame is the fade's black one
    vs = float(probe(o2)["v"].get("start_time", 0))
    lum = lambda k: mean_luma(o2, vs + (k - 0.25) / 60)     # noqa: E731  (frame k: seek a quarter frame before it)
    lb, lh, lp = lum(first_black), lum(first_black + 1), lum(first_black - 1)
    results[f"PLANTED build: every stitch check passes, {nS - n} frames shorter than the standard close, the fade's "
            f"first black frame black ({lb:.1f} = the hold's {lh:.1f}; the frame before still lit, {lp:.1f})"] = \
        not fails and lb < BLACK_MAX and abs(lb - lh) < 0.5 and lp > lb + 2 and nS - n == kb0 - want
    # the last word: the edit list's own, then the cleanup map beside it (the room hears a reach for the recorder)
    m = d / "cleanup"; m.mkdir()
    (m / "map.json").write_text(json.dumps({"phrases": [
        {"take": t2.name, "kind": "speech", "s": 0.9, "e": 4.2, "words": [{"w": "video"}]},
        {"take": t2.name, "kind": "noise", "s": 4.4, "e": 4.5, "words": []}]}))
    seg = plan([t1, t2], {1: 3.0})["segs"][-1]
    w_map, w_none = last_word_end(seg, m)[0], last_word_end(seg)[0]
    seg["last_word"] = 4.1
    results["close: the last word comes from the edit list's last_word, else the cleanup map's last speech, else the "
            "sound"] = last_word_end(seg, m)[0] == 4.1 and w_map == 4.2 and abs(w_none - 4.5) < 0.06
    # the edit list in work/ and its map in work/cleanup-vN/
    wk = d / "work"; (wk / "cleanup-v1").mkdir(parents=True)
    seg = plan([t1, t2], {1: 3.0})["segs"][-1]
    (wk / "cleanup-v1/map.json").write_text((m / "map.json").read_text())
    w_im = last_word_end(seg, wk)
    (wk / "cleanup-v2").mkdir()
    (wk / "cleanup-v2/map.json").write_text(json.dumps({"phrases": [
        {"take": t2.name, "kind": "speech", "s": 0.9, "e": 3.9, "words": [{"w": "earlier"}]}]}))
    w_two = last_word_end(seg, wk)
    results[f"close: the map in the edit list's cleanup*/ folder places the word ({w_im[0]}, {w_im[1]}); two maps that "
            f"disagree aren't trusted (the fixed-line word, {w_two[0]:.2f})"] = \
        w_im[0] == 4.2 and "cleanup-v1" in w_im[1] and w_two[1] == "the last sound (fixed line)"
    spans_on = [{"take": str(t4), "from": None, "to": 3.0, "hard": True}]   # t4 speaks 0.9-4.5: the span ends on sound
    plU = plan_edl([dict(x) for x in spans_on], d)
    oU = plU["segs"][-1]["out"]
    rec = close_on_camera(plU, edl_dir=d / "no-map-here", reader=stub())
    results[f"PLANTED: no last_word, no map anywhere, sound to the span's end → the word can't be placed: "
            f"'{rec['state']}' with a CLOSE FLAG, the standard close, never 'unchanged'"] = \
        rec["state"] == "unchecked" and rec["flag"] and "can't be placed" in rec["flag"] and plU["segs"][-1]["out"] == oU \
        and "CLOSE FLAG  " in close_lines(rec)
    wk4 = d / "work4"; (wk4 / "cleanup-v1").mkdir(parents=True)
    (wk4 / "cleanup-v1/map.json").write_text(json.dumps({"phrases": [
        {"take": t4.name, "kind": "speech", "s": 0.9, "e": 2.9, "words": [{"w": "said"}]}]}))
    rec = close_on_camera(plan_edl([dict(x) for x in spans_on], d), edl_dir=wk4, reader=stub())
    results["CONTROL: the same span with its map in cleanup-v1/ is placed and read (unchanged: facing the camera)"] = \
        rec["state"] == "unchanged" and rec["last_word"] == 2.9 and "cleanup-v1" in rec["last_word_from"]
    # only lit frames count as seen (LIT): a look-away inside the fade's last, dark frames isn't one
    dark0 = kbC - nF + math.floor(nF * (1 - LIT) + 1e-9) + 1      # the fade's first frame under LIT
    pl, rec = cut(away=[((dark0 + gaze.LEAD) / 60, 99)])
    results[f"PLANTED: a look-away from the fade's first dark frame ({dark0}, under {LIT:.0%}) → 0 lit frames "
            f"seen: the standard close, unflagged ('{rec['state']}')"] = \
        rec["state"] == "unchanged" and not rec["flag"] and rec["seen"] == 0 and pl["segs"][-1]["out"] == out0
    pl, rec = cut(away=[((dark0 - 1 + gaze.LEAD) / 60, 99)])
    results[f"CONTROL: one frame sooner, on the fade's last lit frame → 1 lit frame seen, FLAGGED"] = \
        rec["state"] == "flagged" and rec["flag"] and rec["seen"] == 1
    pl, rec = plan_step(takes=[t1, t2], cuts={1: 3.0}, reader=stub())
    results["plan_step: plans and places the close in one step, reading the last take"] = \
        rec["state"] == "unchanged" and seen["take"] == t2 and pl["segs"][-1].get("close") is rec
    global FACE_CHECK
    keep_fc, FACE_CHECK = FACE_CHECK, False
    pl, rec = plan_step(takes=[t1, t2], cuts={1: 3.0})
    FACE_CHECK = keep_fc
    results["close: the face check off in settings → the standard close, recorded 'off', no flag"] = \
        rec["state"] == "off" and not rec["flag"] and pl["segs"][-1]["out"] == out0
    # the joins file records every close, in the finished file's clock too
    pl, rec = cut(away=[(4.6, 99)])
    write_joins(pl, d / "close-flag.mov", fs_k(pl["segs"][-1]["out"]) / 60)
    J = json.loads((d / "close-flag.joins.json").read_text())
    r = J["spans"][-1]
    results["joins: the close is recorded (state, flag, the lit frames seen and the look-away and last word in the "
            "finished file's clock)"] = \
        J["close"]["state"] == "flagged" and J["close"]["flag"] and J["close"]["seen"] == rec["seen"] > 0 and \
        abs(J["close"]["look_away_master"] - (r["master_from"] + J["close"]["look_away"] - r["take_from"])) < 1e-3 and \
        abs(J["close"]["last_word_master"] - (r["master_from"] + J["close"]["last_word"] - r["take_from"])) < 1e-3
    # byte for byte: a close faced through builds the very file the standard close built
    pl, rec = cut()
    o3 = d / "close-same.mov"
    build(pl, o3, 0)
    h = lambda p: hashlib.md5(Path(p).read_bytes()).hexdigest()   # noqa: E731
    results["close: facing the camera, the output is byte for byte the standard close's"] = h(o3) == h(built)


def selftest():
    """Two synthetic ProRes takes with known speech spans; the pipeline must land on the derived numbers,
    and each control must FAIL where it is built to."""
    apply(_settings.DEFAULTS)           # the selftest checks the default numbers, whatever the settings file says
    d = Path(tempfile.mkdtemp(prefix="stitch-selftest-"))
    def take(name, dur, spans, color):
        expr = "+".join(f"between(t,{a},{b})" for a, b in spans)
        sh("ffmpeg", "-hide_banner", "-loglevel", "error",
           "-f", "lavfi", "-i", f"color=c={color}:s=320x180:r=60:d={dur}",
           "-f", "lavfi", "-i", f"sine=f=440:r=48000:d={dur}",
           "-af", f"volume='if({expr},0.5,0)':eval=frame,aformat=channel_layouts=stereo",
           "-c:v", "prores_ks", "-profile:v", "2", "-pix_fmt", "yuv422p10le", "-vendor", "apl0",
           "-c:a", "pcm_f32le", "-ar", "48000", "-ac", "2", "-shortest", d / name)
        return d / name
    t1 = take("take 1.mov", 8, [(1.0, 3.0), (4.0, 6.0)], "0x808080")
    t2 = take("take 2.mov", 6, [(0.9, 4.5)], "0x909090")
    results = {}
    # the run: cut take 1 "at 0:03" → the pause at 3.0 → out 3.2; take 2 in 0.62; last word 4.5 → out 5.1
    pl = plan([t1, t2], {1: 3.0})
    s1, s2 = pl["segs"]
    tol = 0.06
    results["take 1 in = first word − 0.20"] = abs(s1["in"] - 0.80) < tol
    results["take 1 out = 0.20 into the pause after 0:03"] = abs(s1["out"] - 3.20) < tol
    results["take 2 in = first word − 0.28"] = abs(s2["in"] - 0.62) < tol
    results["take 2 out = last word + 0.60"] = abs(s2["out"] - 5.10) < tol
    out = d / "selftest.mov"
    fs = build(pl, out, 0)
    fails = verify(pl, out, fs)
    results["built file passes every check"] = not fails
    # controls — each must FAIL
    raw_fails = verify(pl, t1, fs)   # the untouched take: no fade, no offset, wrong length
    results["CONTROL — the raw take FAILS the black tail"] = "last frame is black" in raw_fails
    results["CONTROL — the raw take FAILS the one-frame picture offset"] = any("black instant" in f for f in raw_fails)
    results["CONTROL — the raw take FAILS the duration"] = any(f.startswith("duration") for f in raw_fails)
    env = dict(os.environ, STITCH_CONFIG=str(d / "no-settings.json"))       # the children run on the defaults too
    two = ["--take", t1.name, "--take", t2.name, "--src", d]
    r = subprocess.run([sys.executable, __file__, "--title", "selftest", *two, "--cut", "1@0:03"],
                       capture_output=True, text=True, env=env)
    results["CONTROL — an existing output is REFUSED"] = r.returncode != 0 and "already exists" in (r.stdout + r.stderr)
    # 0:07 has no pause beginning after it: the take is 8 s and its last pause (6.0-8.0) begins before 7 - 0.5
    r2 = subprocess.run([sys.executable, __file__, *two, "--cut", "1@0:07", "--out", d / "y.mov", "--dry"],
                        capture_output=True, text=True, env=env)
    results["CONTROL — a cut with no pause after it is REFUSED"] = r2.returncode != 0 and "no pause" in (r2.stdout + r2.stderr)
    r3 = subprocess.run([sys.executable, __file__, *two, "--out", d / "z.mov", "--dry"],
                        capture_output=True, text=True, env=env)
    results["CONTROL — the takes are untouched by the build"] = all(t.stat().st_size > 0 for t in (t1, t2)) and \
        probe(t1)["dur"] > 7.9 and probe(t2)["dur"] > 5.9
    # a ProRes 422 HQ take: the fade tail is re-encoded as HQ too, and the built file passes every check
    def other(name, prof, pix):
        sh("ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=0x808080:s=320x180:r=60:d=6",
           "-f", "lavfi", "-i", "aevalsrc='0.5*sin(2*PI*440*t)*between(t,0.9,4.5)':s=48000:d=6",
           "-af", "aformat=channel_layouts=stereo", "-c:v", "prores_ks", "-profile:v", prof, "-pix_fmt", pix,
           "-vendor", "apl0", "-c:a", "pcm_f32le", "-ar", "48000", "-ac", "2", "-shortest", d / name)
        return d / name
    hq = other("hq.mov", "3", "yuv422p10le")
    plH = plan([hq], {})
    fH = verify(plH, d / "hq-out.mov", build(plH, d / "hq-out.mov", 0))
    results["a ProRes 422 HQ take builds as HQ (the fade matches the body) and passes every check"] = \
        plH["prores"] == "HQ" and not fH and probe(d / "hq-out.mov")["v"]["profile"] == "HQ"
    r4 = subprocess.run([sys.executable, __file__, "--take", other("p4444.mov", "4", "yuv444p10le"), "--dry"],
                        capture_output=True, text=True, env=env)
    r5 = subprocess.run([sys.executable, __file__, "--take", t1, "--take", hq, "--cut", "1@0:03", "--dry"],
                        capture_output=True, text=True, env=env)
    results["CONTROL — a ProRes 4444 take, and takes of two different profiles, are REFUSED with a conversion line"] = \
        r4.returncode != 0 and "ProRes 4444" in r4.stdout + r4.stderr and "prores_ks" in r4.stdout + r4.stderr and \
        r5.returncode != 0 and "every take must match" in r5.stdout + r5.stderr
    results["CONTROL — two takes without a --cut is REFUSED"] = r3.returncode != 0 and "no --cut" in (r3.stdout + r3.stderr)
    # an edit list's span edges, from the room: a take with a -70 dB room, a tick at 1.0, a word at 3.0 whose middle is
    # soft (-45 dB for 0.15 s), and a word ending 4.9 with a soft 0.35 s tail
    import random, wave
    rng, R = random.Random(3), 48000
    def lvl(t):
        on = lambda a, b: a <= t < b
        return -30 if on(1.0, 1.01) else -20 if on(3.0, 3.1) or on(3.25, 3.6) or on(4.5, 4.9) else \
            -45 if on(3.1, 3.25) or on(4.9, 5.25) else None
    pcm = array("h")
    for i in range(int(6.0 * R)):
        t, v = i / R, rng.gauss(0, 10 ** (-70 / 20))
        if lvl(t) is not None:
            v += 10 ** (lvl(t) / 20) * math.sqrt(2) * math.sin(2 * math.pi * 200 * t)
        pcm.append(max(-32767, min(32767, int(v * 32767))))
    with wave.open(str(d / "soft.wav"), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(R); w.writeframes(pcm.tobytes())
    t3 = d / "soft.mov"
    sh("ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=0x808080:s=320x180:r=60:d=6",
       "-i", d / "soft.wav", "-c:v", "prores_ks", "-profile:v", "2", "-pix_fmt", "yuv422p10le", "-vendor", "apl0",
       "-c:a", "pcm_f32le", "-ar", "48000", "-ac", "2", "-shortest", t3)
    def old_in(frm, lead):       # a naive resolve_in: -35 dB pauses, a 0.8 s window, the frm + 0.1 clamp
        sil = silences(t3, max(0.0, frm - 2.0), 2.8, 0.1)
        at = [x for x in sil if x[0] - 0.15 <= frm < x[1]]
        frm = at[-1][1] if at else frm
        inp, before = max(0.0, frm - lead), [x for x in sil if x[0] <= frm + 0.1]
        return max(inp, before[-1][0] + 0.03) if before and before[-1][1] >= frm - 0.6 else inp
    results["edit list: a span enters before a word with a soft middle (from the room)"] = resolve_in(t3, 2.85, 0.28)[0] < 2.99
    results["CONTROL — the -35 dB line enters INSIDE that word"] = old_in(2.85, 0.28) > 3.0
    results["edit list: a 'from' 2.5 s early in a pause finds the word, past the tick"] = abs(resolve_in(t3, 0.5, 0.28)[0] - 2.72) < 0.03
    results["CONTROL — a 0.8 s window opens on the pause, a second or more before the word"] = old_in(0.5, 0.28) < 2.0
    results["edit list: a span ends after a word's soft tail"] = resolve_out(t3, 4.85, EDL_MIN_PAUSE)[0] > 5.3
    results["CONTROL — the -35 dB line ends inside that tail"] = [x for x in silences(t3, 3.85, 9.0, EDL_MIN_PAUSE) if x[0] >= 4.35][0][0] + CUT_INTO_PAUSE < 5.25
    close_selftest(d, t1, t2, t3, out, results)
    shutil.rmtree(d, ignore_errors=True)
    print("\n== selftest")
    for k, ok in results.items():
        print(f"   {'PASS' if ok else 'FAIL'}  {k}")
    bad = [k for k, ok in results.items() if not ok]
    print(f"\n{len(results) - len(bad)}/{len(results)} " + ("ALL PASS" if not bad else f"FAILURES: {bad}"))
    return 1 if bad else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--take", action="append", help="a take, in order (repeat for each take)")
    ap.add_argument("--cut", action="append", help="'<take>@<mm:ss>': end that take at the first pause after mm:ss")
    ap.add_argument("--title", help="the finished file's name, without .mov (default: '<first take> stitched')")
    ap.add_argument("--edl", help="an edit list (JSON) of spans to keep, for many cuts per take: see plan_edl")
    ap.add_argument("--src", help="the folder takes named without a folder are in (default: the takes_folder "
                                  "setting, else the current folder; for --edl, the edit list's folder)")
    ap.add_argument("--out", help="the finished file (default: <title>.mov beside the first take)")
    ap.add_argument("--dry", action="store_true", help="print the plan, build nothing")
    ap.add_argument("--fade", type=float, help="this build's fade to black, in seconds (setting: fade)")
    ap.add_argument("--hold", type=float, help="this build's black after the fade, in seconds (setting: hold)")
    ap.add_argument("--audio-delay-ms", type=int, help="this build's sound delay in ms (setting: audio_delay_ms)")
    ap.add_argument("--selftest", action="store_true", help="synthetic takes through the whole build, with controls")
    A = ap.parse_args()
    if A.selftest:
        sys.exit(selftest())
    S = _settings.load()
    for k, v in (("fade", A.fade), ("hold", A.hold), ("audio_delay_ms", A.audio_delay_ms)):
        if v is not None:
            S[k] = v                  # one build only; the settings file is untouched
    apply(_settings.check(S))
    sys.exit(run(A))
