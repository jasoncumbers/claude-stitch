#!/usr/bin/env python3
"""Is the speaker facing the camera? Per frame, from macOS Vision's face pose and eye landmarks (gaze.swift), for
stitch's close: a finished video ends with the speaker looking at the camera, not down at the stop button.

macOS only (Apple's Vision framework), and it needs swiftc (the Xcode command line tools: xcode-select --install).
Anywhere else, or without swiftc, stitch builds the standard close and says the face wasn't checked.

    python3 gaze.py read <video> <from s> <to s>       every frame's reading and verdict, as a table
    python3 gaze.py --selftest                          the rule on synthetic readings (planted look-downs + controls)

    import gaze
    fr = gaze.read(video, t0, t1, anchor=t)   # [{"t": pts s, "luma", "face": {...} or None, "facing": True/False/None}]
    gaze.look_away(fr, after=t)          # the first frame of a sustained look-away at or after t (its pts), or None

The rule (see THE LINES below): a frame faces the camera when Vision finds the face and the head is level
enough (pitch) and turned little enough (yaw), and the eyes are open enough. A blink (eyes shut a few frames, head
level) is not a look-away. A look-away is a run of at least RUN frames that don't face the camera (or show no face).
The face judged is the speaker's: the one found at `anchor` (the last word), followed frame to frame by position
(judge), never simply the largest on each frame. A sideways glance with the head level isn't caught.

Compiles gaze.swift once into a cache keyed by the source, the macOS build and the Swift compiler
(~/Library/Caches/stitch-gaze/). Every failure (no swiftc, a compile or read past its time limit, an unreadable file) is
a RuntimeError saying why. Standard library only.
"""
import hashlib, json, math, os, platform, subprocess, sys, tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "gaze.swift"
CACHE = Path.home() / "Library/Caches/stitch-gaze"

# THE LINES were tuned on a small set of real recordings; adjust them here if closes misfire on your footage.
# - Looking down to stop the recorder shows first in the EYES: the lids drop well under the open level and stay down
#   for a second or more; head pitch follows a few frames later. So the eyes carry the rule; pitch and yaw are
#   backstops for a head turned far.
# - Talking to the camera, open eyes stay over EYES_MIN on nearly every frame, and pitch and yaw stay well inside
#   PITCH_MAX and YAW_MAX (the camera's height sets the level).
# - Blinks and glances while talking recover within about a third of a second; a look-down to stop the recorder lasts
#   longer. RUN sits between them.
# - The lids start to drop a frame or two before the eyes cross EYES_MIN: LEAD moves the look-away's start back by that.
EYES_MIN = 0.24       # eye-contour height/width under this = looking down (or a blink)
PITCH_MAX = 25.0      # degrees: the head tipped down past this = not facing
YAW_MAX = 25.0        # degrees: turned aside past this = not facing
RUN = 30              # frames (0.5 s at 60): a look-away; any dip shorter is a blink or glance
OPEN_RUN = 15         # frames: a dip still running where the frames end (the picture goes dark) counts at this length
LEAD = 2              # frames: the lids start to drop this much before the eyes cross EYES_MIN
MIN_FACE = 0.04       # a face narrower than this share of the frame width is not read (too small to judge)


COMPILE_TIMEOUT = 600          # s: swiftc -O on gaze.swift takes seconds; a hung compiler is a failure, never a wait
READ_TIMEOUT = (120, 30)       # s: a read may take 120 s + 30 s per second of video read (Vision is slow on large
#                                frames, so the limit is generous; a close of a few seconds reads well inside it)


def _key():
    try:
        r = subprocess.run(["swiftc", "--version"], capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        raise RuntimeError("swiftc isn't installed (the Xcode command line tools): the face reader can't be built")
    except subprocess.TimeoutExpired:
        raise RuntimeError("swiftc --version didn't answer in 60 s: the face reader can't be built")
    h = hashlib.sha256(SRC.read_bytes() + platform.mac_ver()[0].encode() + platform.machine().encode()
                       + (r.stdout + r.stderr).encode())
    return h.hexdigest()[:16]


def binary():
    """The compiled reader, built once per source + macOS + compiler (built to a temp name, then renamed: a reader
    killed mid-build leaves nothing half-written). Any failure is a RuntimeError saying why."""
    exe = CACHE / f"gaze-{_key()}"
    if not exe.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        tmp = CACHE / f".gaze-{os.getpid()}-{os.urandom(4).hex()}"
        try:
            r = subprocess.run(["swiftc", "-O", str(SRC), "-o", str(tmp)], capture_output=True, text=True,
                               timeout=COMPILE_TIMEOUT)
        except subprocess.TimeoutExpired:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"gaze.swift didn't compile within {COMPILE_TIMEOUT} s")
        except FileNotFoundError:
            raise RuntimeError("swiftc isn't installed (the Xcode command line tools): the face reader can't be built")
        if r.returncode != 0:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"gaze.swift didn't compile: {r.stderr[-800:]}")
        os.replace(tmp, exe)
    return exe


def facing(face):
    """True / False for one face reading; None when there's no face to judge."""
    if not face:
        return None
    if abs(face.get("yaw", 0.0)) > YAW_MAX:
        return False
    if face.get("pitch", 0.0) > PITCH_MAX:
        return False
    if face.get("eyes") is not None and face["eyes"] < EYES_MIN:
        return False
    return True


TRACK_STEP = 0.5     # a face continues the speaker's track when its centre is within this share of the last box's
#                      width of where the face was last seen (a look-down moves the centre ~0.1 of it; another face sits far)


def _centre(f):
    x, y, w, h = f["box"]
    return x + w / 2, y + h / 2


def _follow(sized, i0, seed):
    """The speaker's track: the face `seed` on frame i0, then frame by frame both ways, each frame's face nearest where
    the face was last seen and within TRACK_STEP of its width (None on a frame with no such face)."""
    track = [None] * len(sized)
    track[i0] = seed
    for order in (range(i0 + 1, len(sized)), range(i0 - 1, -1, -1)):
        last = seed
        for i in order:
            cx, cy = _centre(last)
            near = [(math.hypot(_centre(f)[0] - cx, _centre(f)[1] - cy), k) for k, f in enumerate(sized[i])]
            near = [(d, k) for d, k in near if d <= TRACK_STEP * last["box"][2]]
            if near:
                track[i] = last = sized[i][min(near)[1]]
    return track


def _spread(track):
    """How much the head moves along a track (the spread of yaw and pitch, degrees): a face that talks moves, a still
    picture of a face on a screen share doesn't."""
    ys = [f.get("yaw", 0.0) for f in track if f]
    ps = [f.get("pitch", 0.0) for f in track if f]
    return (max(ys) - min(ys) + max(ps) - min(ps)) if ys else 0.0


def judge(lines, anchor=None):
    """Readings (gaze.swift's JSON lines, parsed) -> frames with their verdict, each judged on the SPEAKER's face: the
    face read on the first frame at or after `anchor` (the last word; default the first frame) that has one, followed
    from there by position (_follow), never simply the largest face on each frame (a larger face on a screen share would
    stand in). When that frame holds several faces, the speaker's is the one whose track moves most (_spread: they're
    talking; a picture on a screen is still), then the largest."""
    sized = [[f for f in L["faces"] if f["box"][2] >= MIN_FACE * L["w"]] for L in lines]
    at = [i for i, L in enumerate(lines) if (anchor is None or L["pts"] >= anchor - 1e-6) and sized[i]] or \
         [i for i, L in reversed(list(enumerate(lines))) if sized[i]]
    track = [None] * len(lines)
    if at:
        i0 = at[0]
        tracks = [_follow(sized, i0, f) for f in sized[i0]]
        track = max(zip(tracks, sized[i0]), key=lambda tf: (round(_spread(tf[0]), 1), tf[1]["box"][2]))[0]
    return [{"t": L["pts"], "luma": L.get("luma"), "face": f, "facing": facing(f)} for L, f in zip(lines, track)]


def read(video, t0, t1, anchor=None):
    """Every frame of video in [t0, t1) of its own clock, judged on the speaker's face as found at `anchor` (judge). Any failure
    (no compiler, a timeout, an unreadable file, output that isn't the reader's) is a RuntimeError saying why."""
    limit = READ_TIMEOUT[0] + READ_TIMEOUT[1] * max(0.0, t1 - t0)
    try:
        r = subprocess.run([str(binary()), str(video), f"{t0:.6f}", f"{t1:.6f}"], capture_output=True, text=True,
                           timeout=limit)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"gaze didn't finish reading {video} ({t0:.2f}-{t1:.2f} s) within {limit:.0f} s")
    except OSError as e:
        raise RuntimeError(f"gaze couldn't run: {e}")
    if r.returncode != 0:
        raise RuntimeError(f"gaze couldn't read {video}: {r.stderr.strip()[-400:]}")
    try:
        lines = [json.loads(x) for x in r.stdout.splitlines() if x.strip()]
    except ValueError as e:
        raise RuntimeError(f"gaze's output isn't its readings ({e})")
    return judge(lines, anchor)


def look_away(frames, after=None, open_end=False):
    """The time (pts) where the first look-away at or after `after` begins: RUN or more frames in a row that don't face
    the camera (no face counts as away), begun LEAD frames before its first such frame (the lids start to drop then),
    never before `after`. A shorter dip (a blink) is not one, except with open_end: a dip of OPEN_RUN frames or more
    still running at the last frame given (the picture went dark before it could end) counts. None if the speaker faces the
    camera throughout."""
    fr = [f for f in frames if after is None or f["t"] >= after - 1e-6]
    run = 0
    for i, f in enumerate(fr):
        if f["facing"] is True:
            run = 0
            continue
        run += 1
        if run >= RUN or (open_end and i == len(fr) - 1 and run >= OPEN_RUN):
            return fr[max(0, i - run + 1 - LEAD)]["t"]
    return None


def table(frames):
    for fr in frames:
        f = fr["face"] or {}
        v = {True: "facing", False: "AWAY", None: "no face"}[fr["facing"]]
        print(f"{fr['t']:12.4f}  luma {fr['luma'] or 0:5.1f}  pitch {f.get('pitch', float('nan')):6.1f}  yaw "
              f"{f.get('yaw', float('nan')):6.1f}  eyes {f.get('eyes', float('nan')):5.3f}  pupil {f.get('pupil', float('nan')):5.3f}  pupil_x {f.get('pupil_x', float('nan')):5.3f}  {v}")


# a photo of a face looking at the camera, for the selftest's end-to-end Vision read: named by the caller with
# GAZE_TEST_PHOTO, skipped with a note when none is
PHOTO = Path(os.environ["GAZE_TEST_PHOTO"]).expanduser() if os.environ.get("GAZE_TEST_PHOTO") else None


def _frames(rows, t0=0.0):
    """Judged frames from (pitch, yaw, eyes) rows, 60 fps from t0 (None = no face)."""
    return judge([{"pts": t0 + k / 60, "w": 1920, "h": 1080, "luma": 100.0,
                   "faces": [] if r is None else [{"box": [760, 240, 380, 380], "conf": 1.0, "pitch": r[0], "yaw": r[1],
                                                   "eyes": r[2]}]} for k, r in enumerate(rows)])


# Synthetic readings (pitch, yaw, eyes per frame, 60 fps), invented for this test: the speaker talks to the camera,
# then looks down to stop the recorder. The eyes drop under EYES_MIN on frame CROSS and the head pitch climbs after,
# so the look-away starts LEAD frames earlier, on LOOK_FRAME: T0 + LOOK_FRAME / 60.
T0 = 3.0
CROSS = 40
LOOK_FRAME = CROSS - LEAD
FACING_SPAN = 28            # frames from T0 that are all plain talking to the camera


def _talk_then_look_down(n=72):
    rows = []
    for k in range(n):
        if k < CROSS - 2:                           # talking to the camera: eyes wide, head level, small movements
            rows.append([round(4.0 + 0.5 * math.sin(k / 4), 1), round(-2.0 + 0.3 * math.cos(k / 6), 1),
                         round(0.36 + 0.01 * math.sin(k / 2.5), 3)])
        elif k < CROSS:                             # the lids start to drop, still over the line
            rows.append([3.6, -1.8, 0.33])
        else:                                       # looking down: eyes well under the line, pitch climbing toward 17
            rows.append([round(min(17.0, 5.0 + 0.8 * (k - CROSS)), 1), round(-2.0 + 0.15 * (k % 4), 2),
                         round(0.11 + 0.025 * math.sin(k / 3), 3)])
    return rows


TALK = _talk_then_look_down()
# A synthetic blink while talking (from 1.5 s): eyes under the line for BLINK_LEN frames, then open again.
BLINK_DIP = (0.22, 0.15, 0.09, 0.07, 0.08, 0.12, 0.17, 0.21, 0.23)
BLINK_LEN = len(BLINK_DIP)
BLINK = [[5.0, -1.0, 0.36]] * 5 + [[5.0, -1.0, e] for e in BLINK_DIP] + \
        [[5.2, -1.2, round(0.27 + 0.01 * i, 3)] for i in range(10)]


def selftest():
    res = {}
    def check(name, ok):
        res[name] = bool(ok); print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    fr = _frames(TALK, T0)
    L = look_away(fr)
    want = T0 + LOOK_FRAME / 60
    check(f"PLANTED: the look-down to stop the recorder starts LEAD frames before the eyes cross the line, at "
          f"{want:.4f} (got {L})", L is not None and abs(L - want) < 0.5 / 60)
    check(f"CONTROL: the first {FACING_SPAN} frames (talking to the camera) face the camera",
          look_away(fr[:FACING_SPAN]) is None and all(f["facing"] is True for f in fr[:FACING_SPAN]))
    check(f"PLANTED: a look-down running into the dark counts from {OPEN_RUN} frames with open_end (not {OPEN_RUN - 1})",
          look_away(fr[:CROSS + OPEN_RUN], open_end=True) is not None and
          look_away(fr[:CROSS + OPEN_RUN - 1], open_end=True) is None)
    check("CONTROL: without open_end the same frames don't count (a blink could end there)",
          look_away(fr[:CROSS + OPEN_RUN]) is None)
    bl = _frames(BLINK, 1.5)
    check(f"a blink (eyes under the line {BLINK_LEN} frames, then open) is not a look-away",
          look_away(bl) is None and sum(1 for f in bl if f["facing"] is False) == BLINK_LEN)
    face = tuple(TALK[0])
    check(f"a dip of {RUN - 1} frames (eyes shut, head level) is not a look-away",
          look_away(_frames([face] * 20 + [(face[0], face[1], 0.05)] * (RUN - 1) + [face] * 20)) is None)
    check(f"CONTROL: the same dip held {RUN} frames is one, begun {LEAD} frames before it (the lids start to drop)",
          abs(look_away(_frames([face] * 20 + [(face[0], face[1], 0.05)] * RUN + [face] * 20)) - (20 - LEAD) / 60) < 1e-9)
    check("a head tipped far down (pitch over the line) or turned aside (yaw) with open eyes is not facing; level is",
          facing({"pitch": PITCH_MAX + 1, "yaw": 0, "eyes": 0.36}) is False and
          facing({"pitch": 4, "yaw": -(YAW_MAX + 1), "eyes": 0.36}) is False and facing({"pitch": 4, "yaw": 0, "eyes": 0.36}))
    check("no face counts as away (a sustained run of none)",
          abs(look_away(_frames([face] * 10 + [None] * RUN)) - (10 - LEAD) / 60) < 1e-9)
    check("look_away(after=t) ignores what comes before t, and never starts before t",
          look_away(_frames([None] * RUN + [face] * 30), after=RUN / 60) is None and
          abs(look_away(_frames([face] * 5 + [None] * (RUN + 5)), after=5 / 60) - 5 / 60) < 1e-9)
    # the speaker's face, not the largest: a larger face on a screen share must never stand in for theirs
    def two(rows, other, t0=T0, other_from=0):
        """The synthetic rows as the speaker's face (280 px, left), plus a larger still face facing the camera (560 px,
        right; Swift lists faces largest first) from frame other_from."""
        return [{"pts": t0 + k / 60, "w": 1920, "h": 1080, "luma": 100.0,
                 "faces": ([{"box": [1000, 150, 560, 560], "conf": 1.0, "pitch": 2.0, "yaw": 1.0, "eyes": 0.35}]
                           if other and k >= other_from else [])
                 + [{"box": [260, 320, 280, 280], "conf": 1.0, "pitch": r[0], "yaw": r[1], "eyes": r[2]}]}
                for k, r in enumerate(rows)]
    big = two(TALK, True)
    largest = [{"t": x["pts"], "facing": facing(x["faces"][0])} for x in big]
    check("CONTROL: with a larger still face beside the speaker (a screen share's), the largest face on each frame "
          "misses the look-down", look_away(largest) is None)
    L2 = look_away(judge(big, anchor=T0))
    check(f"PLANTED: the same frames judged on the speaker's face, found at the last word and followed by position, catch it "
          f"(got {L2})", L2 is not None and abs(L2 - want) < 0.5 / 60)
    L3 = look_away(judge(two(TALK, True, other_from=15), anchor=T0))
    check("PLANTED: a larger face that appears after the last word (frame 15) doesn't take over the speaker's track",
          L3 is not None and abs(L3 - want) < 0.5 / 60)
    still = [{"pts": x["pts"], "w": 1920, "h": 1080, "luma": 100.0,
              "faces": [x["faces"][0], dict(x["faces"][1], pitch=3.0, yaw=-1.0, eyes=0.35)]} for x in big]
    check("CONTROL: two still faces both facing: no look-away either way (the larger is taken on a tie)",
          look_away(judge(still, anchor=T0)) is None and judge(still, T0)[0]["face"]["box"][2] == 560)
    # failures say why, as a RuntimeError (stitch then records the close unchecked, with the reason)
    try:
        read(Path(tempfile.gettempdir()) / f"gaze-none-{os.getpid()}.mov", 0, 1)
        nofile = "no error"
    except RuntimeError as e:
        nofile = str(e)
    check(f"a file that isn't there is a RuntimeError naming it ({nofile[:60]}...)", "couldn't read" in nofile)
    keep = os.environ.get("PATH", "")
    try:
        os.environ["PATH"] = "/nonexistent"
        try:
            _key(); nocc = "no error"
        except RuntimeError as e:
            nocc = str(e)
    finally:
        os.environ["PATH"] = keep
    check(f"no swiftc on the PATH is a RuntimeError saying so ({nocc[:50]}...)", "swiftc isn't installed" in nocc)
    # Vision itself, end to end: a 1 s video of a photo of a face looking at the camera reads facing on every frame;
    # the same video with the face painted out reads no face (skipped when no photo is named)
    if PHOTO is not None and PHOTO.is_file():
        with tempfile.TemporaryDirectory(prefix="gaze-selftest-") as d:
            v, b = Path(d) / "face.mov", Path(d) / "noface.mov"
            base = ["ffmpeg", "-v", "error", "-loop", "1", "-framerate", "60", "-t", "1", "-i", str(PHOTO)]
            FIT = "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2"
            enc = ["-c:v", "prores_ks", "-profile:v", "2", "-pix_fmt", "yuv422p10le"]
            subprocess.run(base + ["-vf", FIT] + enc + [str(v)], check=True)
            subprocess.run(base + ["-vf", FIT + ",drawbox=x=0:y=0:w=1920:h=1080:color=black:t=fill"]
                           + enc + [str(b)], check=True)
            fv, fb = read(v, 0, 1), read(b, 0, 1)
            check(f"Vision: {len(fv)} frames of the photo all face the camera "
                  f"(pitch {fv[0]['face'] and fv[0]['face'].get('pitch')}, eyes {fv[0]['face'] and fv[0]['face'].get('eyes')})",
                  len(fv) == 60 and all(f["facing"] is True for f in fv) and look_away(fv) is None)
            check("CONTROL: painted out, no face on any frame, a look-away from the first",
                  len(fb) == 60 and all(f["facing"] is None for f in fb) and look_away(fb) == fb[0]["t"])
            global READ_TIMEOUT
            keep_t, READ_TIMEOUT = READ_TIMEOUT, (0.001, 0)
            try:
                read(v, 0, 1); slow = "no error"
            except RuntimeError as e:
                slow = str(e)
            finally:
                READ_TIMEOUT = keep_t
            check(f"a read that runs past its time limit is a RuntimeError ({slow[:50]}...)", "didn't finish" in slow)
    else:
        print("  (skipped Vision's end-to-end read: " + (f"GAZE_TEST_PHOTO names {PHOTO}, which isn't here)" if PHOTO else
              "set GAZE_TEST_PHOTO to a photo of a face looking at the camera to run it)"))
    bad = [k for k, ok in res.items() if not ok]
    print(f"gaze.py selftest: {len(res) - len(bad)}/{len(res)} pass")
    return 1 if bad else 0


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["--selftest"]:
        sys.exit(selftest())
    if len(a) == 4 and a[0] == "read":
        table(read(a[1], float(a[2]), float(a[3])))
        sys.exit(0)
    sys.exit(__doc__)
