#!/usr/bin/env python3
"""Cleanup for stitch: fillers, stumbles, word searches, noises and dead air inside the story cut, proposed as tight
cuts in a stitch edit list, with a cut sheet for a person to review.

Needs Apple Silicon (mlx-whisper) and a Python with numpy + mlx-whisper (README: "Cleanup setup"). Local and free.

    PY=${STITCH_VENV:-~/.local/share/stitch/venv}/bin/python   # the venv setup-cleanup.sh makes
    C=<skill folder>/cleanup.py
    $PY $C map <story.json> --src <takes> --out <dir>   1. the sound map: every pause and sound from the audio itself,
                                                           each sound heard on its own -> <dir>/map.json + read.txt
                                                           (every hearing kept in <dir>/../.cleanup-cache/, so a re-map
                                                           hears only what changed; --cache <dir> | --no-cache)
       the reading pass: Claude reads <dir>/read.txt per cleanup-brief.md and writes <dir>/stumbles.json ([] if none)
    $PY $C chunks <dir> [--minutes 8]                  over ~15 min: read.txt and context.txt split alike for helpers
    $PY $C propose <dir> [--dead-air 1.5]              2. every cut placed in real quiet and put through two listening
                                                           checks -> <dir>/edl.json + report.json + proposal.txt
    python3 <skill folder>/stitch.py --title "<name>" --src <takes> --edl <dir>/edl.json --out <master>
    $PY $C sheet <dir> <master>                        3. the cut sheet in finished-file time, beside the master
    $PY $C listen <dir> <master>                       4. every cleanup join heard again in the built master
    $PY $C selftest                                    a synthetic take through the whole flow (macOS `say`)

story.json is the story cut, the person's own call: the stitch edit list of stretches to keep ({"take", "from", "to"}).
This pass only cleans inside it.

Whisper runs at temperature 0 everywhere, so a proposal is repeatable (its random retries can flip a check).

Sound first: whisper's word times stretch across pauses (one word can "last" several seconds), so a finder that
measures the gaps between words misses a word search inside a long silence, or a breath plus "um" in a gap. Here every pause and sound
comes from the energy map; words only label the sounds, each transcribed on its own (with a disfluent prompt, so "um"
and "uh" stay in the text).

What gets cut (inside the story, never across it):
  stumbles  what the reading pass marks: word searches ("hang on, what's it called"), restarts, abandoned
            sentences (a flub goes back to the last good sentence), repeated phrases
  filler    um, uh, er, ah, hmm, mm, only where it stalls the talk: a pause of FILLER_PAUSE (1.0 s) or more right
            beside it. A quick filler inside a flowing sentence stays
  repeat    a word or run of up to 3 words said twice in a row: the first goes (a backstop to the reading pass).
            A stumbles.json entry with "keep": true protects words meant twice from this and the filler cut
            (a list like "red, red and blue" would lose an item otherwise)
  dead air  any gap over DEAD_AIR (1.5 s) between kept sounds, cut to a breath
  noise     a wordless sound (burp, cough, click, chair) is NEVER cut: it is listed to confirm by ear, and a confirmed
            one goes into stumbles.json like any stumble. Breaths and ticks (under 0.08 s) go with the gap they sit in.
Every cut sits in the quietest 60 ms of real quiet: under the sound line between two sounds, or in the dip
between two words (under 28 dB over the room) inside one. Next to the kept sounds it leaves a natural breath,
0.10-0.22 s a side in a wide gap, as tight as the quiet allows (at least 0.03 s) inside running speech. Then two
listening checks: the removed piece holds only what should go (the map heard every whole sound; a cut inside a
sound is heard afresh); and the splice, heard across the join, still has the kept words either side, in order.
A run that fails is shrunk (the longest part that passes is cut, the rest is KEPT and reported), and a gap left
over still loses its dead air.
"""
import difflib, hashlib, json, os, platform, re, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import settings as _settings

VENV = Path(os.environ.get("STITCH_VENV") or Path.home() / ".local/share/stitch/venv").expanduser()
SETUP_HINT = f"Set them up once with {HERE / 'setup-cleanup.sh'} and run cleanup with {VENV / 'bin/python'}"

try:
    import numpy as np
except ImportError:
    sys.exit("cleanup needs numpy and mlx-whisper in the Python that runs it. " + SETUP_HINT)

SR = 16000
VERBATIM_PROMPT = "Umm, so, uh, I was like, you know, um, thinking. Hmm. Uh, let me, let me start again. Um, okay."
FILLERS = {"um", "uh", "umm", "uhm", "uhh", "er", "erm", "ah", "ahh", "hmm", "mm", "mmm"}
# Loudness lines sit above each recording's own noise floor (its 10th-percentile 10 ms level), not at fixed dB:
# on a weak mic soft trailing words can fall under stitch's -35 dB pause line, so a fixed line would call the end of
# a sentence a pause.
SOUND_OVER = 20      # dB over the floor: sound (breaths included); below it, quiet
NOISE_OVER = 35      # dB over the floor for NOISE_MIN s: a wordless sound loud enough to confirm by ear
NOISE_MIN = 0.12
PAUSE_MIN = 0.10     # s: a quieter stretch shorter than this is inside a sound
PHRASE_GAP = 0.30    # s: sounds closer than this are one phrase, heard together
TICK = 0.08          # s: a sound this short holds no word (whisper invents one for a click)
DIP_OVER = 28        # dB over the floor: the most a cut point inside a sound (the dip between two words) may be
VOICED_MIN = 0.08    # share of a sound's loud frames with a pitch: speech and "um" sit well over it, noise and clicks ~0
CHECK_PROMPT = "Um, uh, hmm."   # for hearing a removed piece: fillers only, nothing whisper can echo into silence


def apply(s):
    """The settings cleanup reads: DEAD_AIR, FILLER_PAUSE and the whisper MODEL (settings.py)."""
    global DEAD_AIR, FILLER_PAUSE, MODEL
    DEAD_AIR, FILLER_PAUSE, MODEL = float(s["dead_air"]), float(s["filler_pause"]), s["whisper_model"]


# DEAD_AIR (s): a longer gap between kept sounds is cut to a breath.
# FILLER_PAUSE (s): a filler goes only when it stalls the talk: a pause this long or more sits right before or after
# it. A quick "um" inside a flowing sentence stays; a pile of fillers around a long hesitation goes. The default was
# tuned on a small set of real recordings and the line is thin: adjust it in settings to your own ear.
apply(_settings.load())
# Dead air placed by the sound. Listening check 2 asks whisper to hear the kept words across the splice, and on long
# footage it misses short ones (a one-word sentence), refusing cuts that remove long stretches of pure room tone. A cut
# that removes dead air only, between two sounds, can't take a word if both its edges sit in settled quiet, so when the check can't hear
# across it the cut is placed by the sound instead: the first and last SETTLE_RUN s in the gap whose every 10 ms frame
# is under floor + SETTLE_OVER, keeping SETTLE_KEEP s of that quiet beside each sound.
SETTLE_OVER, SETTLE_RUN, SETTLE_KEEP = 12, 0.4, 0.15
WIDE, TIGHT = (0.10, 0.22), (0.03, 0.20)   # breath kept beside each kept sound: in a wide gap / in running speech
# phrases the reading pass must look at (flags only; the reader decides)
SUSPECT = re.compile(r"what'?s the word|what am i (trying|going) to say|how do i (put|say)|let me (start|say that|rephrase|"
                     r"think|back up|try)|start (over|again)|scratch that|where was i|lost my (train|thought)|i forgot|"
                     r"hold on|what was i|you know what i mean|or rather|i mean,", re.I)

_whisper = None


def whisper():
    global _whisper
    if _whisper is None:
        try:
            import mlx_whisper
        except ImportError:
            sys.exit("cleanup needs mlx-whisper (Apple Silicon only) in the Python that runs it. " + SETUP_HINT)
        _whisper = mlx_whisper
    return _whisper


def norm(t):
    return re.sub(r"[^a-z0-9']", "", t.lower())


def load_audio(take, cache):
    if cache.exists():
        return np.fromfile(cache, np.float32)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(take), "-vn", "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    cache.write_bytes(raw)
    return np.frombuffer(raw, np.float32)


def env10(audio):
    """dB RMS per 10 ms frame."""
    n = len(audio) // 160
    return 10 * np.log10((audio[:n * 160].reshape(n, 160) ** 2).mean(axis=1) + 1e-12)


def db(audio, t, w=0.06):
    s = audio[int(max(0, t - w / 2) * SR):int((t + w / 2) * SR)]
    return 20 * np.log10(float(np.sqrt((s ** 2).mean())) + 1e-9) if len(s) else -120


def quietest(audio, a, b):
    """Center of the quietest 60 ms in [a, b] (s), or None if the window is shorter than 60 ms."""
    best, t = None, a
    while t + 0.06 <= b + 1e-9:
        s = audio[int(t * SR):int((t + 0.06) * SR)]
        v = float(np.sqrt((s ** 2).mean())) if len(s) else 1
        if best is None or v < best[0]:
            best = (v, t + 0.03)
        t += 0.01
    return best[1] if best else None


def settled(audio, fl, s, e):
    """(a, b): a dead-air cut inside the gap s..e placed by the sound alone, or (None, None) if the gap has no
    settled quiet at both ends. Each edge keeps SETTLE_KEEP s of quiet that has lasted SETTLE_RUN s."""
    if e - s < 2 * SETTLE_RUN:
        return None, None
    q = env10(audio[int(s * SR):int(e * SR)]) < fl + SETTLE_OVER
    W = int(SETTLE_RUN * 100)
    ok = [k for k in range(len(q) - W + 1) if q[k:k + W].all()]
    if not ok:
        return None, None
    a, b = s + (ok[0] + SETTLE_KEEP * 100) / 100, s + (ok[-1] + W - SETTLE_KEEP * 100) / 100
    return (round(a, 3), round(b, 3)) if b - a >= 0.15 else (None, None)


# ---------------------------------------------------------------- the hearing cache
# Re-mapping an hour-long story cut after changing one span takes minutes (about 1,200 whisper calls) though nearly
# every span is unchanged. So `map` keeps every hearing on disk and asks whisper only for one it hasn't made. A hearing is reused only when everything that decides it matches: the take's decoded sound (its SHA-256, not its
# path: takes move between drives), the exact stretch (a, b), every whisper argument (the prompt and the model's name
# among them), the model's files, the mlx-whisper and mlx versions, the Mac's chip and macOS, and CACHE_SCHEMA. What is
# kept is whisper's own answer, so every rule after it (the loop check, too many words, no pitch, murmurs) still runs
# fresh on each map. Bump CACHE_SCHEMA when the kept form changes (another field read from whisper's answer, say).
CACHE_SCHEMA = 1
CACHE_DIR = ".cleanup-cache"     # beside the cleanup folder, shared by sibling folders (cleanup, cleanup-2, ...)
SEG_KEEP, WORD_KEEP = ("start", "text", "compression_ratio", "words"), ("word", "start", "end")   # what this engine reads


def _reduce(r):
    """The part of whisper's answer this engine reads: each segment's start, text, compression ratio and words."""
    return {"segments": [{k: [{j: w[j] for j in WORD_KEEP if j in w} for w in v] if k == "words" else v
                          for k, v in sg.items() if k in SEG_KEEP} for sg in r["segments"]]}


def _freeze(x):
    """whisper's answer as JSON that _thaw reads back with the same values in the same number types. The type matters:
    word times are NumPy floats, and round() on a NumPy float can take a tie the other way from Python's round()
    (round(np.float64(0.0025), 3) is 0.002, round(0.0025, 3) is 0.003)."""
    if isinstance(x, np.generic):
        return {"__np__": x.dtype.str, "v": x.item()}
    if isinstance(x, dict):
        return {k: _freeze(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_freeze(v) for v in x]
    return x


def _thaw(x):
    if isinstance(x, dict):
        return np.dtype(x["__np__"]).type(x["v"]) if set(x) == {"__np__", "v"} else {k: _thaw(v) for k, v in x.items()}
    return [_thaw(v) for v in x] if isinstance(x, list) else x


def hearing_env():
    """What decides a hearing besides the sound, the stretch and whisper's arguments; read once a run."""
    from importlib.metadata import PackageNotFoundError, version

    def ver(dist):
        try:
            return version(dist)
        except PackageNotFoundError:
            return "?"
    files = {}
    try:     # the model's files as the local Hugging Face cache names them (by their content's hash), read offline
        from huggingface_hub import try_to_load_from_cache
        for name in ("config.json", "weights.safetensors", "weights.npz"):
            p = try_to_load_from_cache(MODEL, name)
            if isinstance(p, str):
                files[name] = os.path.basename(os.path.realpath(p))
    except Exception:
        pass
    try:
        chip = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True).stdout.strip()
    except OSError:
        chip = ""
    return {"schema": CACHE_SCHEMA, "sr": SR, "mlx_whisper": ver("mlx-whisper"), "mlx": ver("mlx"),
            "model_files": files or "?", "mac": f"{chip or platform.machine()} macOS {platform.mac_ver()[0]}"}


class Hearings:
    """Whisper's hearings kept on disk, one JSON file each in <root>/<take's fingerprint>/. Each file is written whole or
    not at all (a temp file renamed into place), so a run killed mid-map leaves nothing half-written; a file that can't
    be read anyway is heard again and rewritten. take(audio) gives one take's lookup, which hear() and the span heard
    whole call in place of whisper."""

    def __init__(self, root):
        self.root = Path(root).expanduser()
        self.hits = self.misses = self.unreadable = self.unsaved = 0
        self.log = []                  # (a, b, prompt, word_timestamps, hit) for every lookup, for the selftest
        self.env = None

    def take(self, audio):
        aid = hashlib.sha256(np.ascontiguousarray(audio).data).hexdigest()
        return lambda a, b, seg, kw: self.transcribe(aid, a, b, seg, kw)

    def transcribe(self, aid, a, b, seg, kw):
        """whisper().transcribe(seg, **kw) for the stretch a..b of the take whose decoded sound hashes to aid: from
        disk if heard before, else heard now and kept."""
        if self.env is None:
            self.env = hearing_env()
        about = {**self.env, "audio": aid, "a": repr(float(a)), "b": repr(float(b)), "transcribe": kw}
        key = hashlib.sha256(json.dumps(about, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        f, r = self.root / aid[:16] / f"{key}.json", None
        if f.exists():
            try:
                rec = json.loads(f.read_text())
                if rec["key"] == key and isinstance(rec["result"]["segments"], list):
                    r = _thaw(rec["result"])
            except (OSError, ValueError, KeyError, TypeError):
                pass
            self.unreadable += r is None
        self.log.append((float(a), float(b), kw.get("initial_prompt"), kw.get("word_timestamps", False), r is not None))
        if r is not None:
            self.hits += 1
            return r
        self.misses += 1
        text = json.dumps({"key": key, "about": about, "result": _freeze(_reduce(whisper().transcribe(seg, **kw)))})
        tmp = f.with_name(f".{key}.{os.getpid()}.{os.urandom(4).hex()}.tmp")
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(text)
            os.replace(tmp, f)
        except OSError as e:
            self.unsaved += 1
            if self.unsaved == 1:
                print(f"  cache: a hearing couldn't be kept ({e}); the map goes on", file=sys.stderr)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return _thaw(json.loads(text)["result"])     # exactly what a later run reads back

    def line(self):
        more = (f", {self.unreadable} unreadable (heard again)" if self.unreadable else "") + \
               (f", {self.unsaved} not kept" if self.unsaved else "")
        return f"cache: {self.hits} hits, {self.misses} misses{more} ({self.root})"


def hear(audio, a, b, prompt=VERBATIM_PROMPT, looped=None, cache=None):
    """What a stretch of the take says, heard on its own: [{"w", "text", "s", "e"}] in take time. `looped`, a list,
    gets True when whisper's transcription failed by looping (looped(), below). `cache`, the take's lookup from
    Hearings.take() (map only), answers in whisper's place when it has heard this stretch before."""
    seg = audio[int(max(0, a) * SR):int(b * SR)]
    if len(seg) < SR * 0.05:
        return []
    kw = {"initial_prompt": prompt} if prompt else {}
    kw = dict(path_or_hf_repo=MODEL, language="en", word_timestamps=True, temperature=0.0, condition_on_previous_text=False,
              **kw)
    r = cache(a, b, seg, kw) if cache else whisper().transcribe(seg, **kw)
    if looped is not None:
        looped.append(whisper_looped(r["segments"]))
    ws = [{"w": norm(w["word"]), "text": w["word"].strip(), "s": round(w["start"] + max(0, a), 3), "e": round(w["end"] + max(0, a), 3)}
          for sg in r["segments"] for w in sg.get("words", []) if norm(w["word"])]
    # whisper loops on a word it invents (the same word three times): three or more in a row is not speech
    return [w for i, w in enumerate(ws) if not any(len({x["w"] for x in ws[j:j + 3]}) == 1 and len(ws[j:j + 3]) == 3
                                                   for j in range(max(0, i - 2), i + 1))]


# Whisper's own line for a failed transcription (its compression_ratio_threshold): a segment whose text compresses
# 2.4 times or more is text repeating itself. At temperature 0 nothing retries it, and hear() drops a word looped three
# times, so the words left can look clean. Loud mic-handling thumps can come back as a repeated filler and a stray
# sign-off, and would be kept as speech, never listed for an ear. Nothing measured separates such thumps from a voice
# (pitch, low-frequency share and peak all overlap real words), so a looped sound keeps its words and is listed to
# confirm by ear. Listing only: nothing is cut for it.
LOOP_CR = 2.4


def whisper_looped(segments):
    return any(sg.get("compression_ratio", 0) > LOOP_CR for sg in segments)


# A stock phrase whisper invents in quiet, primed by its own prompt ("Uh, let me, let me start again") or its sign-offs.
# Such a phrase is often a faint murmur well under the voice, absent from the span heard whole; a reader would mark it as
# a restart, and the proposal would quote it as the speaker's words. The brief's own test, run by the engine: a stock phrase the whole-span
# hearing doesn't hold nearby is a murmur. It reads "[murmur]" wherever words are quoted, and LEFT IN ignores it.
# Display only: what is cut or kept is unchanged.
STOCK = re.compile(r"\b(let me start (again|over)|thank you|see you)\b", re.I)


def plain(t):
    return " ".join(re.sub(r"[^a-z0-9' ]", " ", t.lower()).split())


def murmurs(phrases, context):
    """{id: [word numbers]}: the words of a stock phrase whisper heard in a sound when the span heard whole (context:
    [[span, t, text]]) doesn't hold that phrase within 30 s before to 5 s after (its segments run up to 30 s, and their
    times are loose). Only the phrase's own words: in a heard "Thank you all for coming." only "Thank you" is marked."""
    out = {}
    for p in phrases:
        words = [w["text"] for w in p["words"]]
        text, at = "", []
        for k, w in enumerate(words):
            at.append(len(text)); text += w + " "
        near = plain(" ".join(t for si, t0, t in context if si == p["span"] and p["s"] - 30 <= t0 <= p["e"] + 5))
        for m in STOCK.finditer(text):
            if plain(m.group(0)) not in near:
                out.setdefault(p["id"], []).extend(k for k in range(len(words)) if m.start() <= at[k] < m.end())
    return out


def context_of(d, M):
    """The span heard whole, [[span, t, text]]: from map.json, or read back from context.txt for an older map that
    doesn't hold it (one "=== story cut ===" line between spans)."""
    if "context" in M:
        return M["context"]
    out, si = [], 0
    if (d / "context.txt").exists():
        for line in (d / "context.txt").read_text().splitlines()[2:]:
            if line.strip() == "=== story cut ===":
                si += 1
            elif re.match(r"\s*-?\d+\.\d+  ", line):
                t0, _, text = line.strip().partition("  ")
                out.append([si, float(t0), text])
    return out


ALIASES = {"gonna": "going", "wanna": "want", "gotta": "got", "kinda": "kind", "sorta": "sort", "lemme": "let",
           "cause": "because", "cuz": "because", "coz": "because", "til": "until", "till": "until", "ok": "okay",
           # whisper spells one "okay" several ways (okie, okey, okeh)
           "okie": "okay", "okey": "okay", "okeh": "okay"}


def same_word(a, b):
    """Near enough to be the same word heard twice: "cause"/"because", "et"/"etc", "gonna"/"going"."""
    a, b = ALIASES.get(a, a), ALIASES.get(b, b)
    if a == b:
        return True
    if min(len(a), len(b)) >= 2 and (a.startswith(b) or b.startswith(a) or (min(len(a), len(b)) >= 3 and (a in b or b in a))):
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.8


def splice_ok(ws, before, after):
    """One of the kept words before the splice is heard, then one of those after it (either list may be empty)."""
    bi = [k for k, w in enumerate(ws) if any(same_word(w, x) for x in before)]
    ai = [k for k, w in enumerate(ws) if any(same_word(w, x) for x in after)]
    if not before or not after:
        return bool(bi or not before) and bool(ai or not after)
    return bool(bi) and any(k > bi[0] for k in ai)


def parse_t(v):
    if v is None or isinstance(v, (int, float)):
        return v
    parts = [float(x) for x in str(v).split(":")]
    return sum(x * 60 ** i for i, x in enumerate(reversed(parts)))


# ---------------------------------------------------------------- 1. map

def voiced_fraction(audio, s, e, line_db):
    """Share of the 40 ms frames above line_db in s..e that have a pitch (70-400 Hz). Whisper hears words in a burst
    of noise (a stock phrase); a voice has a pitch and noise has none."""
    seg, n, loud, voiced = audio[int(s * SR):int(e * SR)], 640, 0, 0
    for i in range(0, max(0, len(seg) - n), 160):
        f = seg[i:i + n].astype(np.float64)
        if 10 * np.log10((f ** 2).mean() + 1e-12) < line_db:
            continue
        loud += 1
        f = f - f.mean()
        ac = np.correlate(f, f, "full")[n - 1:]
        voiced += ac[0] > 0 and (ac[SR // 400:SR // 70] / ac[0]).max() > 0.5
    return voiced / loud if loud else 0.0


def floor_db(audio):
    return float(np.percentile(env10(audio), 10))


def sound_map(audio, line):
    """[(start, end)] of every sound (pauses shorter than PAUSE_MIN stay inside it), from the energy alone."""
    loud = env10(audio) >= line
    out, i, n = [], 0, len(loud)
    while i < n:
        if not loud[i]:
            i += 1; continue
        j = i
        while True:
            while j < n and loud[j]:
                j += 1
            k = j
            while k < n and not loud[k]:
                k += 1
            if k < n and (k - j) < PAUSE_MIN * 100:
                j = k; continue
            break
        out.append((i / 100, j / 100)); i = j
    return out


CONTEXT_HEAD = "The story cut heard whole (no fillers; word times unreliable), as context for read.txt.\n\n"


def context_lines(segs, spans):
    """context.txt's lines for these story spans (indices, in order): one per segment, "=== story cut ===" between spans."""
    out = []
    for k, si in enumerate(spans):
        out += (["=== story cut ==="] if k else []) + [f"{t0:7.2f}  {text}" for sj, t0, text in segs if sj == si]
    return out


def read_head(n, more=()):
    return [f"CLEANUP READ: {n} sounds in the story cut, in order. Each is heard on its own, fillers kept.", *more,
            "Line: id, take seconds, what it says with word numbers for word-level marks (P045.3 = word 3 of P045).",
            "(gap) lines show the quiet between sounds when it is 0.5 s or more. ⚠ = a phrase to look at twice.", ""]


def read_lines(phrases, prev=None, mark_first=False):
    """read.txt's lines for these sounds; `prev`, the sound before them, decides the first gap or story-cut line, and
    mark_first opens with the span's line (a chunk's first sound)."""
    lines = []
    for p in phrases:
        if prev and prev["span"] == p["span"] and p["s"] - prev["e"] >= 0.5:
            lines.append(f"        ({p['s'] - prev['e']:.1f} s)")
        if prev and prev["span"] != p["span"] or mark_first and p is phrases[0]:
            lines.append(f"        === story cut: span {p['span'] + 1} ({p['take']}) ===")
        said = " ".join(f"{w['text']}({k})" for k, w in enumerate(p["words"])) if p["words"] else f"[{p['kind']}: no words, peak {p['peak_db']} dB]"
        flag = ""
        if p.get("murmur"):
            flag += f"   ⚠ murmur: words {','.join(map(str, p['murmur']))} are a stock phrase the span heard whole doesn't hold (not the speaker's words)"
        if p.get("looped"):
            flag += "   ⚠ whisper looped here: maybe a noise, not words"
        flag = flag or ("   ⚠" if p["suspect"] else "")
        lines.append(f"{p['id']}  {p['s']:7.2f}-{p['e']:7.2f}  {said}{flag}")
        prev = p
    return lines


def cmd_map(story_p, src, outdir, cache=True):
    """cache: True keeps every hearing in <outdir>/../.cleanup-cache/ (shared by sibling cleanup folders), a folder or a
    Hearings keeps them there, None hears everything afresh. Returns the Hearings (None with the cache off)."""
    outdir.mkdir(parents=True, exist_ok=True)
    if (outdir / "stumbles.json").exists():
        sys.exit(f"REFUSED: {outdir / 'stumbles.json'} exists: its marks name this map's sounds, and a new map renumbers them. "
                 "Move it aside (or use a new folder) to map again.")
    story = json.loads(Path(story_p).read_text())
    store = cache if isinstance(cache, Hearings) else (Hearings(outdir.parent / CACHE_DIR if cache is True else cache)
                                                        if cache else None)
    phrases, takes, floors, segs = [], {}, {}, []
    for si, sp in enumerate(story):
        take = Path(sp["take"]).expanduser()
        take = take if take.is_absolute() else Path(src).expanduser() / take
        if take not in takes:   # once per take, not once per span: levels, floor, sounds, lookup
            audio = load_audio(take, outdir / f"{take.stem}.16k.f32")
            fl = floor_db(audio)
            takes[take] = audio, env10(audio), fl, sound_map(audio, fl + SOUND_OVER), store.take(audio) if store else None
        audio, env, fl, sounds, heard = takes[take]
        lo = parse_t(sp.get("from")) or 0.0
        hi = parse_t(sp.get("to")) or len(audio) / SR
        isl = [x for x in sounds if x[1] > lo - 0.05 and x[0] < hi + 0.05]
        groups = []
        for s, e in isl:
            if groups and s - groups[-1][1] < PHRASE_GAP:
                groups[-1][1] = e
            else:
                groups.append([s, e])
        for gi, (s, e) in enumerate(groups):
            s, e = max(s, lo - 0.05), min(e, hi + 0.05)
            prev_e = groups[gi - 1][1] if gi else s - 1
            next_s = groups[gi + 1][0] if gi + 1 < len(groups) else e + 1
            pad_l, pad_r = min(0.12, (s - prev_e) / 2), min(0.12, (next_s - e) / 2)
            lp = []
            ws = hear(audio, s - pad_l, e + pad_r, looped=lp, cache=heard) if e - s >= TICK else []
            ws = [w for w in ws if w["e"] > s - pad_l + 0.01 and w["s"] < e + pad_r - 0.01]
            if len(ws) > max(2, 8 * (e - s) + 1):     # more words than the sound can hold: whisper made them up
                ws = []
            if ws and voiced_fraction(audio, s, e, fl + SOUND_OVER) < VOICED_MIN:   # words heard in a sound with no voice
                ws = []
            for w in ws:
                w["s"], w["e"] = max(w["s"], s), min(w["e"], e)
            fr = env[round(s * 100):max(round(e * 100), round(s * 100) + 1)]
            kind = ("speech" if any(w["w"] not in FILLERS for w in ws) else "filler") if ws else \
                   ("tick" if e - s < TICK else "noise" if (fr > fl + NOISE_OVER).sum() >= NOISE_MIN * 100 else "breath")
            phrases.append({"take": take.name, "span": si, "s": round(s, 2), "e": round(e, 2), "kind": kind,
                            "peak_db": round(float(fr.max()) if len(fr) else -99, 1), "words": ws,
                            "suspect": bool(SUSPECT.search(" ".join(w["text"] for w in ws)))})
            if ws and lp and lp[0]:
                phrases[-1]["looped"] = True
        print(f"  {take.name} {lo:.2f}-{hi:.2f}s: {len(groups)} sounds (room {fl:.0f} dB, sound over {fl + SOUND_OVER:.0f} dB)")
        floors[take.name] = round(fl, 1)
        # the whole span heard at once, as context for the reader where a short piece reads oddly
        # condition_on_previous_text off: with it on, a long video's context looped for about 40% of it
        kw = dict(path_or_hf_repo=MODEL, language="en", temperature=0.0, condition_on_previous_text=False)
        seg = audio[int(lo * SR):int(hi * SR)]
        r = heard(lo, hi, seg, kw) if heard else whisper().transcribe(seg, **kw)
        segs += [[si, round(sg["start"] + lo, 2), sg["text"].strip()] for sg in r["segments"]]
    for i, p in enumerate(phrases, 1):
        p["id"] = f"P{i:03d}"
    for pid, ks in murmurs(phrases, segs).items():
        next(p for p in phrases if p["id"] == pid)["murmur"] = ks
    (outdir / "map.json").write_text(json.dumps({"story": story, "src": str(Path(src).expanduser()), "floors": floors, "phrases": phrases,
                                                 "context": segs}, indent=1))
    (outdir / "context.txt").write_text(CONTEXT_HEAD + "\n".join(context_lines(segs, range(len(story)))) + "\n")
    (outdir / "read.txt").write_text("\n".join(read_head(len(phrases)) + read_lines(phrases)) + "\n")
    k = {x: sum(1 for p in phrases if p["kind"] == x) for x in ("speech", "filler", "noise", "breath", "tick")}
    print(f"map -> {outdir / 'map.json'}; read -> {outdir / 'read.txt'}  ({k}, {sum(p['suspect'] for p in phrases)} flagged)")
    print(f"next: read {outdir / 'read.txt'} per {HERE / 'cleanup-brief.md'}, write {outdir / 'stumbles.json'}")
    print(store.line() if store else "cache: off (--no-cache), every sound heard afresh")
    return store


def cmd_chunks(d, minutes):
    """read.txt and context.txt split for reading-pass helpers, chunk N in chunks/read-N.txt with the same stretch of
    the span heard whole in chunks/context-N.txt. Splitting both files by the same line ranges goes wrong: they mark
    story spans differently (read.txt a line per sound and one per span, context.txt a line
    per whisper segment), so two helpers read the wrong context. Here both come from map.json. Chunks don't overlap:
    every sound is in exactly one, so the helpers' stumbles join in chunk order."""
    M = json.loads((d / "map.json").read_text())
    out = d / "chunks"
    if (out / "read-1.txt").exists():
        sys.exit(f"REFUSED: {out / 'read-1.txt'} exists: move the old chunks aside to split again")
    ph, story, segs = M["phrases"], M["story"], context_of(d, M)
    offs, t = {}, 0.0                       # each span's offset in the story cut, for a story clock per sound
    for si, sp in enumerate(story):
        mine = [p for p in ph if p["span"] == si]
        lo, hi = parse_t(sp.get("from")), parse_t(sp.get("to"))
        lo = lo if lo is not None else (mine[0]["s"] if mine else 0.0)
        hi = hi if hi is not None else (mine[-1]["e"] if mine else lo)
        offs[si], t = t - lo, t + max(0.0, hi - lo)
    at = lambda p: offs[p["span"]] + p["s"]
    starts = [0]                            # a chunk opens on the first sound past each mark that opens a span or a gap
    for i in range(1, len(ph)):
        if at(ph[i]) >= len(starts) * minutes * 60 and (ph[i]["span"] != ph[i - 1]["span"] or ph[i]["s"] - ph[i - 1]["e"] >= 0.5):
            starts.append(i)
    parts = [ph[i:j] for i, j in zip(starts, starts[1:] + [len(ph)])]
    out.mkdir(exist_ok=True)
    mm = lambda x: f"{int(x // 60)}:{x % 60:04.1f}"
    for n, part in enumerate(parts, 1):
        spans = sorted({p["span"] for p in part})
        mine = []
        for si in spans:                    # the span's segments that overlap this chunk's stretch of it
            a = min(p["s"] for p in part if p["span"] == si) - 0.5
            b = max(p["e"] for p in part if p["span"] == si) + 0.5
            ss = [x for x in segs if x[0] == si]
            for k, (sj, t0, tx) in enumerate(ss):
                t1 = ss[k + 1][1] if k + 1 < len(ss) else 1e9
                if t0 < b and t1 > a:
                    mine.append([sj, t0, tx])
        head = f"CHUNK {n} of {len(parts)}: {part[0]['id']}-{part[-1]['id']}, story cut {mm(at(part[0]))}-{mm(at(part[-1]) + part[-1]['e'] - part[-1]['s'])}."
        (out / f"read-{n}.txt").write_text("\n".join(read_head(len(part), [head + f" Mark only these ids. The same stretch heard "
                                                                           f"whole is context-{n}.txt."]) + read_lines(part, mark_first=True)) + "\n")
        (out / f"context-{n}.txt").write_text(f"{head} The span heard whole, for read-{n}.txt (times are loose).\n\n"
                                             + "\n".join(context_lines(mine, spans)) + "\n")
        print(f"  chunk {n}: {part[0]['id']}-{part[-1]['id']} ({len(part)} sounds, story spans {', '.join(str(x + 1) for x in spans)})"
              f" -> {out / f'read-{n}.txt'} + context-{n}.txt")
    print(f"next: one helper per chunk (cleanup-brief.md) writes chunks/stumbles-N.json; join them in chunk order into {d / 'stumbles.json'}")


# ---------------------------------------------------------------- 2. propose

def tokens_of(phrases):
    """Every word (and every wordless sound) in order, with the edges of the sound it belongs to."""
    toks = []
    for p in phrases:
        if p["words"]:
            for k, w in enumerate(p["words"]):
                toks.append({"pid": p["id"], "k": k, "take": p["take"], "span": p["span"], "w": w["w"], "text": w["text"],
                             "s": p["s"] if k == 0 else w["s"], "e": p["e"] if k == len(p["words"]) - 1 else w["e"],
                             "kind": "word", "gone": None, "grp": None})
        else:
            toks.append({"pid": p["id"], "k": None, "take": p["take"], "span": p["span"], "w": "", "text": f"[{p['kind']}]",
                         "s": p["s"], "e": p["e"], "kind": p["kind"], "gone": None, "grp": None})
    return toks


def ref_index(toks, ref, last):
    pid, _, k = ref.partition(".")
    hits = [i for i, t in enumerate(toks) if t["pid"] == pid and (not k or t["k"] == int(k))]
    if not hits:
        sys.exit(f"REFUSED: stumbles.json names {ref}, which is not in map.json")
    return hits[-1] if last else hits[0]


LEFT_CUES = [r"\b(start|try) (that|this|it|again|over|back)\b", r"\bthree,? two,? one\b", r"\bresum(e|ing)\b",
             r"\b(cut|trim|scrap|skip) (that|this|all|it|out)\b", r"\brestart in\b"]
LEFT_RUN, LEFT_NEAR = 5, 40   # a run of 5 words said again within 40 words


def left_in(toks, story, trims, cuts):
    """What the reading pass may have missed, read from the words that stay in the built file: a restart or edit cue
    ("okay, try that again, three, two, one") or a run of words said twice close together. A restart the
    reading pass never marks leaves both tries in the master, and checks that look only at the joins can't see it."""
    def stays(t):
        sp = dict(story[t["span"]])
        for tr in trims:
            if tr["span"] == t["span"]:
                sp.update({k: tr[k] for k in ("from", "to") if k in tr})
        lo, hi = parse_t(sp.get("from")), parse_t(sp.get("to"))
        m = (t["s"] + t["e"]) / 2
        return (lo is None or m >= lo) and (hi is None or m <= hi) and \
            not any(c["take"] == t["take"] and c["a"] <= m <= c["b"] for c in cuts)
    ws = [t for t in toks if t["kind"] == "word" and stays(t)]
    out = []
    for si in sorted({t["span"] for t in ws}):
        sw = [t for t in ws if t["span"] == si]
        text, at = "", []
        for t in sw:
            at.append((len(text), t))
            text += re.sub(r"[^\w',]", "", t["w"]) + " "
        def tok_at(i):
            return max((p for p in at if p[0] <= i), key=lambda p: p[0])[1]
        for pat in LEFT_CUES:
            for m in re.finditer(pat, text):
                t = tok_at(m.start())
                k = sw.index(t)
                out.append({"kind": "cue", "at": round(t["s"], 2), "take": t["take"],
                            "text": " ".join(x["text"] for x in sw[max(0, k - 4):k + 8])})
        seen = {}
        for j in range(len(sw) - LEFT_RUN + 1):
            g = tuple(re.sub(r"[^\w']", "", x["w"]) for x in sw[j:j + LEFT_RUN])
            if g in seen and LEFT_RUN <= j - seen[g] <= LEFT_NEAR and not any(
                    o["kind"] == "said twice" and o["take"] == sw[j]["take"] and abs(o["at"] - sw[seen[g]]["s"]) < 15 for o in out):
                out.append({"kind": "said twice", "at": round(sw[seen[g]]["s"], 2), "take": sw[j]["take"],
                            "text": " ".join(x["text"] for x in sw[seen[g]:seen[g] + LEFT_RUN]) + " … again at "
                                    + f"{sw[j]['s']:.2f}s"})
            seen[g] = j
    return sorted(out, key=lambda o: (o["take"], o["at"]))


def leftover(c, L, si, gap, ctx, dead_air):
    """[a KEPT line] when a dead-air cut placed by the sound leaves more than the dead-air line of its gap, else []."""
    if not (c.get("by_sound") and c["breath"] > dead_air):
        return []
    return [{"take": L["take"], "span": si, "at": round(L["e"], 2), "why": f"dead air ({c['breath']:.1f} s of a {gap:.1f} s gap left)",
             "text": "", "ctx": ctx, "reason": "the quiet beside the words isn't settled (a murmur or breath over the room's floor), "
                                               "so the cut placed by the sound stops short of it"}]


def cmd_propose(d, dead_air):
    M = json.loads((d / "map.json").read_text())
    stumbles = json.loads((d / "stumbles.json").read_text()) if (d / "stumbles.json").exists() else None
    if stumbles is None:
        sys.exit(f"REFUSED: no {d / 'stumbles.json'}: do the reading pass first (write [] if the read found nothing)")
    src, story = Path(M["src"]), M["story"]
    toks = tokens_of(M["phrases"])
    mur = {(p["id"], k) for p in M["phrases"] for k in p.get("murmur", [])} | \
          {(pid, k) for pid, ks in murmurs(M["phrases"], context_of(d, M)).items() for k in ks}

    def said(seq):
        """The words of these tokens as the sheet quotes them: a murmur reads [murmur], never as the speaker's words."""
        out = []
        for x in seq:
            m = (x["pid"], x["k"]) in mur
            if x["kind"] == "word" and not (m and out and out[-1] == "[murmur]"):
                out.append("[murmur]" if m else x["text"])
        return " ".join(out)
    # what goes: the reading pass first, then fillers and repeats
    for gi, st in enumerate(stumbles):
        i, j = ref_index(toks, st["from"], False), ref_index(toks, st["to"], True)
        if st.get("keep"):   # words meant twice ("red, red and blue"): no filler or repeat cut takes them
            for t in toks[i:j + 1]:
                t["keep"] = True
            continue
        if st.get("maybe"):
            continue
        for t in toks[i:j + 1]:
            if not t["gone"]:
                t["gone"], t["grp"] = st.get("why", "stumble"), gi
    ws = [t for t in toks if t["kind"] == "word"]
    fl = [i for i, t in enumerate(ws) if t["w"] in FILLERS]
    for i in fl:
        t = ws[i]
        if t["gone"] or t.get("keep"):
            continue
        before = t["s"] - ws[i - 1]["e"] if i > 0 and ws[i - 1]["span"] == t["span"] else 0.0
        after = ws[i + 1]["s"] - t["e"] if i + 1 < len(ws) and ws[i + 1]["span"] == t["span"] else 0.0
        if max(before, after) >= FILLER_PAUSE:
            t["gone"] = "filler"
    words = [t for t in toks if t["kind"] == "word" and not t["gone"]]
    k = 0
    while k < len(words):
        for m in (3, 2, 1):
            a, b = [x["w"] for x in words[k:k + m]], [x["w"] for x in words[k + m:k + 2 * m]]
            same = len({x["span"] for x in words[k:k + 2 * m]}) == 1
            if len(b) == m and a == b and same and not all(x.isdigit() for x in a) and a not in (["that"], ["had"]) \
                    and not any(x.get("keep") for x in words[k:k + 2 * m]):
                for x in words[k:k + m]:
                    x["gone"] = "repeat"
                k += m - 1
                break
        k += 1
    audios = {}

    def audio_of(take):
        if take not in audios:
            audios[take] = load_audio(src / take, d / f"{Path(take).stem}.16k.f32")
        return audios[take]
    cuts, kept, noises, trims = [], [], [], []
    for t in toks:
        if t["kind"] == "noise" and not t["gone"]:
            noises.append({"id": t["pid"], "take": t["take"], "at": t["s"], "dur": round(t["e"] - t["s"], 2)})
    for p in M["phrases"]:      # words whisper only heard by looping: kept as words, and listed to confirm by ear
        if p.get("looped") and any(t["pid"] == p["id"] and not t["gone"] for t in toks):
            noises.append({"id": p["id"], "take": p["take"], "at": p["s"], "dur": round(p["e"] - p["s"], 2),
                           "heard": " ".join(w["text"] for w in p["words"]), "why": "whisper looped: a thump or handling noise, or words"})
    order = {}
    for i, t in enumerate(toks):
        order.setdefault(t["pid"], i)
    noises.sort(key=lambda x: order[x["id"]])     # in story order, as the tokens run
    for si, sp in enumerate(story):
        span = [t for t in toks if t["span"] == si]
        pos = {id(t): i for i, t in enumerate(span)}
        keep = [i for i, t in enumerate(span) if not t["gone"] and t["kind"] in ("word", "noise")]
        if not keep:
            continue
        audio = audio_of(Path(sp["take"]).name)
        fl = M["floors"][Path(sp["take"]).name]

        def side(x, y, left):
            """Where a cut point between x and y (x first) may sit, and whether that is the quiet between two sounds.
            left: x stays and y goes; else x goes and y stays."""
            if x["pid"] != y["pid"]:
                lo_, hi_ = WIDE if y["s"] - x["e"] >= 0.6 else TIGHT
                return ((x["e"] + lo_, min(x["e"] + hi_, y["s"] - 0.02)) if left else
                        (max(y["s"] - hi_, x["e"] + 0.02), y["s"] - lo_)), True
            t = (x["e"] + y["s"]) / 2      # inside one sound: the dip between two words, found by its energy
            return (max(x["s"] + 0.05, t - 0.12), min(y["e"] - 0.05, t + 0.12)), False

        def extra_heard(a, b, qa, qb, run, one_sound):
            """Listening check 1 for a cut a..b with an edge inside a sound: what is heard there that shouldn't go. The
            whole piece is heard (a fragment heard alone is misheard as other words). Inside one sound, every word heard must be one that goes, as always. A piece
            that runs on into the quiet between sounds is judged at its ends, where a misplaced cut would take a kept
            word: the first words heard (an edge inside a sound at the start) or the last (at the end) must be the
            first (last) words that go. Whatever whisper hears in between came from whole sounds the map already heard,
            or from the quiet, which holds no word by the map's measure and which the dead-air cut removes unheard.
            Judging every word would refuse a good mark for a faint murmur in the quiet after it, which
            the dead-air cut then takes out anyway; and whisper's word times can't tell the two apart (a murmur's first
            word can come back timed inside the sound)."""
            words = [t["w"] for t in run if t["kind"] == "word"]
            heard = [w["w"] for w in hear(audio, a, b, CHECK_PROMPT) if w["w"] not in FILLERS]
            if one_sound:
                return [w for w in heard if not any(same_word(w, z) for z in words)]
            words = [w for w in words if w not in FILLERS]
            return ([heard[0]] if heard and not qa and not any(same_word(heard[0], z) for z in words[:3]) else []) + \
                ([heard[-1]] if heard and not qb and not any(same_word(heard[-1], z) for z in words[-3:]) else [])

        def trim_at(x, y, from_side):
            """A story span's edge moved into the dip between two words of one sound (x then y; from_side: y is the
            span's new first word, else x its last), pinned there like a cut, or (None, why)."""
            (w, _) = side(x, y, not from_side)
            t = quietest(audio, *w) if w[1] - w[0] >= 0.06 else None
            if t is None or db(audio, t) > fl + DIP_OVER:
                return None, "no quiet between the words to cut in"
            # listening check 1, as for a cut: everything the span loses, heard whole, ends (starts) on what goes
            gone = span[:pos[id(y)]] if from_side else span[pos[id(x)] + 1:]
            whole = (max(span[0]["s"] - 0.12, (lo_ if lo_ is not None else -1e9) - 0.05), t) if from_side else \
                (t, min(span[-1]["e"] + 0.12, (hi_ if hi_ is not None else 1e9) + 0.05))     # never past the story's edge
            extra = extra_heard(*whole, from_side, not from_side, gone, gone[0]["pid"] == gone[-1]["pid"])
            if extra:
                return None, f"the cut would also take \"{' '.join(extra[:6])}\""
            return round(t, 3), None

        # The span's own edges: a stumble before its first kept sound (or after its last), or a gap over the dead-air
        # line there (without this, a span can open on a tick and 3 s of a murmur under the sound line). A new first
        # (last) word inside a sound, after (before) the stumble in that same sound, is pinned at the dip between them:
        # stitch's lead before a word would carry the stumble's end back in.
        lo_, hi_ = parse_t(sp.get("from")), parse_t(sp.get("to"))
        K0, Kn = span[keep[0]], span[keep[-1]]
        p0 = span[keep[0] - 1] if keep[0] else None
        n0 = span[keep[-1] + 1] if keep[-1] + 1 < len(span) else None
        for edge, gone_, nb, K in (("from", any(t["gone"] for t in span[:keep[0]]), p0, K0),
                                   ("to", any(t["gone"] for t in span[keep[-1] + 1:]), n0, Kn)):
            if nb is not None and nb["pid"] != K["pid"]:
                gap = (K["s"] - nb["e"]) if edge == "from" else (nb["s"] - K["e"])
            elif nb is None and (lo_ if edge == "from" else hi_) is not None:
                gap = (K["s"] - lo_) if edge == "from" else (hi_ - K["e"])
            else:
                gap = 0.0
            if not gone_ and gap < dead_air:
                continue
            where = "start" if edge == "from" else "end"
            tr = {"span": si, edge: K["s"] if edge == "from" else K["e"],
                  "why": f"stumble at the {where} of the span" if gone_ else f"dead air at the {where} of the span ({gap:.1f} s)"}
            if nb is not None and nb["pid"] == K["pid"]:
                t, why_not = trim_at(nb, K, True) if edge == "from" else trim_at(K, nb, False)
                if t is None:
                    run = span[:keep[0]] if edge == "from" else span[keep[-1] + 1:]
                    kept.append({"take": K["take"], "span": si, "at": round(run[0]["s"], 2), "why": tr["why"],
                                 "text": said(run), "ctx": f'"[{said(run)}] {said(span[keep[0]:keep[0] + 4])}..."' if edge == "from"
                                 else f'"...{said(span[max(0, keep[-1] - 3):keep[-1] + 1])} [{said(run)}]"', "reason": why_not})
                    continue
                tr.update({edge: t, "hard_in" if edge == "from" else "hard": True})
            trims.append(tr)

        def words_near(i, step):
            seq = span[i::-1] if step < 0 else span[i:]
            return [x["w"] for x in seq if x["kind"] == "word" and x["w"] not in FILLERS][:2]

        def attempt(L, run, R):
            """A cut taking `run` (empty = dead air only) out between the kept L and R: placed, heard, or (None, why)."""
            (wa, qa), (wb, qb) = side(L, run[0] if run else R, True), side(run[-1] if run else L, R, False)
            a = quietest(audio, *wa) if wa[1] - wa[0] >= 0.06 else None
            b = quietest(audio, *wb) if wb[1] - wb[0] >= 0.06 else None
            if a is None or b is None or b - a < 0.15:
                return None, "no quiet between the words to cut in"
            if db(audio, a) > fl + (SOUND_OVER if qa else DIP_OVER) or db(audio, b) > fl + (SOUND_OVER if qb else DIP_OVER):
                return None, "no quiet between the words to cut in"
            # listening check 1: the piece that goes holds only what should go. Between whole sounds the map already
            # heard every sound in it (and silence makes whisper invent words); a cut inside a sound is heard afresh.
            if not (qa and qb):
                extra = extra_heard(a, b, qa, qb, run, not qa and not qb and L["pid"] == R["pid"])
                if extra:
                    return None, f"the cut would also take \"{' '.join(extra[:6])}\""
            # listening check 2: across the splice, the kept words either side are both heard, in order
            before, after = words_near(pos[id(L)], -1), words_near(pos[id(R)], 1)
            pre, post = audio[int((a - 2.5) * SR):int(a * SR)], audio[int(b * SR):int((b + 2.5) * SR)]
            r = whisper().transcribe(np.concatenate([pre, post]), path_or_hf_repo=MODEL, language="en", word_timestamps=True,
                                     temperature=0.0)
            if not splice_ok([norm(w["word"]) for sg in r["segments"] for w in sg.get("words", [])], before, after):
                unheard = f"across the splice \"{' '.join(before[::-1])}\" / \"{' '.join(after)}\" wasn't heard"
                if run or not (qa and qb):
                    return None, unheard
                a, b = settled(audio, fl, L["e"], R["s"])      # dead air only: decide by the sound
                if a is None:
                    return None, unheard + ", and the gap has no settled quiet at both ends"
                return {"a": a, "b": b, "before": before, "after": after, "L": L, "R": R, "run": run, "by_sound": True,
                        "breath": round((a - L["e"]) + (R["s"] - b), 2)}, None
            return {"a": round(a, 3), "b": round(b, 3), "before": before, "after": after, "L": L, "R": R, "run": run,
                    "breath": round((a - L["e"]) + (R["s"] - b), 2)}, None

        def region(L0, G, R0):
            """Cuts between kept L0 and R0 taking out the gone G: the whole run if it can be placed and heard cleanly,
            else the longest run that can, keeping the rest; gaps left over still lose their dead air. A reading-pass
            mark is one unit, cut whole or kept whole (half an abandoned sentence reads worse than all of it)."""
            U = []
            for t in G:
                if U and t["grp"] is not None and U[-1][-1]["grp"] == t["grp"]:
                    U[-1].append(t)
                else:
                    U.append([t])
            first = None
            for size in range(len(U), -1, -1):
                for i in range(len(U) - size + 1):
                    j = i + size
                    L, R = (L0 if i == 0 else U[i - 1][-1]), (R0 if j == len(U) else U[j][0])
                    run = [t for u in U[i:j] for t in u]
                    if not size and R["s"] - L["e"] < dead_air:
                        continue
                    c, why_not = attempt(L, run, R)
                    first = first or why_not
                    if c:
                        more, lk, rk = [], [t for u in U[:i] for t in u], [t for u in U[j:] for t in u]
                        for seq in ([L0, *lk], [*rk, R0]):
                            for x, y in zip(seq, seq[1:]):
                                if y["s"] - x["e"] >= dead_air:
                                    cc, _ = attempt(x, [], y)
                                    more += [cc] if cc else []
                        return [c, *more], lk + rk, first
            return [], G, first

        for i1, i2 in zip(keep, keep[1:]):
            K1, K2 = span[i1], span[i2]
            G = [t for t in span[i1 + 1:i2] if t["gone"]]
            if not G and K2["s"] - K1["e"] < dead_air:
                continue
            got, left, why_not = region(K1, G, K2)
            for c in got:
                L, R, run = c.pop("L"), c.pop("R"), c.pop("run")
                gap = R["s"] - L["e"]
                why = " + ".join(dict.fromkeys(t["gone"] for t in run)) if run else ""
                if gap >= dead_air:
                    why = (why + " + " if why else "") + f"dead air ({gap:.1f} s)"
                text = said(run)
                li, ri = pos[id(L)], pos[id(R)]
                ctx = f'"...{said(span[max(0, li - 3):li + 1])} [{text or "…"}] {said(span[ri:ri + 4])}..."'
                cuts.append({"take": L["take"], "span": si, "why": why, "text": text, "ctx": ctx,
                             "ids": sorted({t["pid"] for t in run}), "gap": round(gap, 2), **c})
                # A dead-air cut placed by the sound stops where the quiet stops being settled, and what it leaves can
                # still be over the line (a murmur over the room's floor after a word, or the room flickering before
                # the next can keep most of a long gap). Listed, so the pause check and the cut sheet
                # name it as kept on purpose instead of missed.
                kept += leftover(c, L, si, gap, ctx, dead_air)
            if left or not got:
                text = said(left)
                why = " + ".join(dict.fromkeys(t["gone"] for t in left)) if left else f"dead air ({K2['s'] - K1['e']:.1f} s)"
                ctx = f'"...{said(span[max(0, i1 - 3):i1 + 1])} [{text or "…"}] {said(span[i2:i2 + 4])}..."'
                kept.append({"take": K1["take"], "span": si, "at": round((left[0] if left else K1)["s"], 2), "why": why,
                             "text": text, "ctx": ctx, "reason": why_not or "no quiet between the words to cut in"})
    # the edit list: the story spans, split at every cut (tight joins), trims applied
    edl = []
    for si, sp in enumerate(story):
        cur = dict(sp)
        for tr in trims:          # a moved edge is pinned only if the trim pins it (a story pin was for the old edge)
            if tr["span"] == si:
                for k, pin in (("from", "hard_in"), ("to", "hard")):
                    if k in tr:
                        cur[k] = tr[k]
                        cur.pop(pin, None)
                        if tr.get(pin):
                            cur[pin] = True
        end_hard = bool(cur.get("hard"))
        lo, hi = parse_t(cur.get("from")) or -1, parse_t(cur.get("to")) or 1e9
        for c in sorted((c for c in cuts if c["span"] == si and lo < c["a"] and c["b"] < hi), key=lambda c: c["a"]):
            first = dict(cur); first["to"] = c["a"]; first["hard"] = True
            first["note"] = (first.get("note", "") + f" then cut {c['why']}" + (f": {c['text']}" if c["text"] else "")).strip()
            edl.append(first)
            cur = {"take": sp["take"], "from": c["b"], "hard_in": True, "to": cur.get("to")}
            if end_hard:
                cur["hard"] = True
        edl.append(cur)
    (d / "edl.json").write_text(json.dumps(edl, indent=1))
    left = left_in([t for t in toks if (t["pid"], t["k"]) not in mur], story, trims, cuts)
    (d / "report.json").write_text(json.dumps({"cuts": cuts, "kept": kept, "noises": noises, "trims": trims,
                                                "maybe": [s for s in stumbles if s.get("maybe")], "left_in": left}, indent=1))
    lines = [f"PROPOSAL: {len(cuts)} cuts, {sum(c['b'] - c['a'] for c in cuts):.1f} s removed (take times; the sheet after the build gives finished times)", ""]
    lines += [f"  CUT  {c['a']:7.2f}-{c['b']:7.2f}  {c['why']}: {c['ctx']}  (breath left {c['breath']:.2f} s)"
              + ("  [placed by the sound: whisper couldn't hear across the splice]" if c.get("by_sound") else "") for c in cuts]
    if trims:
        lines += ["", "SPAN EDGES MOVED (a stumble at a story span's edge):"] + [f"  span {t['span'] + 1}: {t}" for t in trims]
    if noises:
        lines += ["", "CONFIRM BY EAR (wordless sounds, and words whisper only heard by looping; not cut unless you say so):"] + \
                 [f"  {x['id']} at {x['at']:.2f}s ({x['dur']:.2f} s)" + (f"\n        heard as \"{x['heard']}\", but {x['why']}" if x.get("heard") else "")
                  for x in noises]
    if kept:
        lines += ["", "KEPT (a cut here would clip a word or found no settled quiet):"] + \
                 [f"  {k['at']:7.2f}  {k['why']}: {k['ctx']}  -- {k['reason']}" for k in kept]
    if left:
        lines += ["", "LEFT IN, READ AGAIN (in the words that stay: a restart or edit cue, or a run said twice; mark it, "
                  "or say why it stays):"] + [f"  {x['at']:7.2f}  {x['kind']}: \"{x['text']}\"" for x in left]
    (d / "proposal.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


# ---------------------------------------------------------------- 3. sheet, 4. listen

def joins_of(master):
    return json.loads(Path(master).with_name(Path(master).stem + ".joins.json").read_text())


def cut_at_joins(J, cuts):
    """The cleanup cut made at each join of the built master, or None for a story cut: paired by take time, the cut's
    `a` where the span before the join ends and its `b` where the span after starts, each to within a frame (stitch
    puts both on its frame grid). Pairing by the tight flags instead would read a story join pinned tight on both sides
    as a cleanup cut: every later label would shift by one."""
    tol = 1.0 / J.get("fps", 60) + 0.001
    S = J["spans"]
    return [next((c for c in cuts if c["take"] == s["take"] == n["take"] and abs(c["a"] - (s["take_from"] + s["master_to"] - s["master_from"])) <= tol
                  and abs(c["b"] - n["take_from"]) <= tol), None) for s, n in zip(S, S[1:])]


def clock(t):
    return f"{int(t // 60)}:{t % 60:04.1f}" if t is not None else "(cut out)"


def cmd_sheet(d, master):
    R = json.loads((d / "report.json").read_text())
    edl = json.loads((d / "edl.json").read_text())
    JJ = joins_of(master)
    J, at_join = JJ["spans"], cut_at_joins(JJ, R["cuts"])

    def fin(take, t):   # take time -> finished-file time
        for s in J:
            if s["take"] == take and s["take_from"] <= t <= s["take_from"] + (s["master_to"] - s["master_from"]):
                return s["master_from"] + t - s["take_from"]
        return None
    out = Path(master).with_name(Path(master).stem + " - cut sheet.txt")
    if out.exists():
        sys.exit(f"REFUSED: {out} exists")
    lines = [f"CUT SHEET: {Path(master).name}", "", "Every join in the finished file, and what was removed there:"]
    for k, (s, n) in enumerate(zip(J, J[1:])):
        end = s["take_from"] + s["master_to"] - s["master_from"]
        kind = "tight" if at_join[k] else "story cut"
        note = edl[k].get("note", "") if k < len(edl) else ""
        if kind == "story cut":     # a story span's own note describes that span, so name both sides of the cut
            nxt = edl[k + 1].get("note", "").split(" then cut")[0].strip() if k + 1 < len(edl) else ""
            why = f"before: {note.split(' then cut')[0].strip() or '-'} | after: {nxt or '-'}"
        else:                       # a tight join: only what this cut removed (the span's own note is printed once, above)
            why = "then cut" + note.split("then cut", 1)[1] if "then cut" in note else note
        if s["take"] != n["take"]:
            gap = f"{s['take']} to {n['take']}"
        else:
            gap = f"take {end:.2f}-{n['take_from']:.2f}s removed ({n['take_from'] - end:.2f} s)"
        lines.append(f"  {clock(n['master_from'])}  {kind}: {gap}. {why}")
    if R["noises"]:
        lines += ["", "CONFIRM BY EAR (sounds with no words, and words whisper only heard by looping; kept unless you say cut):"]
        lines += [f"  {x['id']}  {clock(fin(x['take'], x['at']))} (take {x['at']:.2f}s), {x['dur']:.2f} s"
                  + (f"\n        heard as \"{x['heard']}\", but {x['why']}" if x.get("heard") else "") for x in R["noises"]]
    if R.get("maybe"):
        lines += ["", "MAYBE (the reading pass wasn't sure; not cut):"] + [f"  {m['from']}-{m['to']}: {m.get('say', '')} ({m.get('why', '')})" for m in R["maybe"]]
    if R["kept"]:
        lines += ["", "KEPT ON PURPOSE (a cut would clip a word, or found no settled quiet):"]
        lines += [f"  {clock(fin(k['take'], k['at']))}  {k['why']}: {k['ctx']} -- {k['reason']}" for k in R["kept"]]
    out.write_text("\n".join(lines) + "\n")
    print(f"cut sheet -> {out}")


def cmd_listen(d, master):
    """Hear every cleanup join again in the finished master: the last kept word before and the first after, in order."""
    R = json.loads((d / "report.json").read_text())
    JJ = joins_of(master)
    J, at_join = JJ["spans"], cut_at_joins(JJ, R["cuts"])
    audio = load_audio(Path(master), d / f"{Path(master).stem}.16k.f32")
    bad = 0
    for c, n in zip(at_join, J[1:]):
        if not c:
            continue
        t = n["master_from"]
        w = 3.0 if c.get("by_sound") else 2.0      # whisper misses short words in a tight window
        heard = hear(audio, t - w, t + w, None)
        ws = [w["w"] for w in heard]
        ok = splice_ok(ws, c["before"], c["after"])
        bad += not ok
        print(f"  {'PASS' if ok else 'FAIL'}  {clock(t)}  {' '.join(w['text'] for w in heard)}   [{' '.join(c['before'][::-1])} | {' '.join(c['after'])}]")
    missing = [c for c in R["cuts"] if not any(c is x for x in at_join)]
    for c in missing:   # a cut the edit list didn't carry (outside a trimmed span), or a master built from another list
        print(f"  MISSING  take {c['a']:.2f}-{c['b']:.2f}s ({c['why']}): no join in {Path(master).name} at this cut")
    bad += len(missing)
    print(f"{'ALL PASS' if not bad else f'{bad} FAILED'}: every cleanup join heard in {Path(master).name}")
    return 1 if bad else 0


def selftest():
    """A synthetic take from macOS `say`: a sentence, 1.6 s of quiet, "Umm", a sentence, a noise burst alone in a pause,
    a soft sentence (about -42 dB, under the -35 dB line a fixed threshold would use), a last sentence. The engine must
    cut the filler and the dead air, keep the noise and list it, keep every word of the soft sentence, and the built
    file must pass stitch's checks and every join must be heard."""
    import shutil, tempfile, wave
    apply(_settings.DEFAULTS)          # the selftest checks the default lines, whatever the settings file says
    d = Path(tempfile.mkdtemp(prefix="stitch-cleanup-selftest-"))
    R = 48000
    if shutil.which("say") is None:
        sys.exit("the cleanup selftest makes its speech with macOS `say`; it runs on macOS only")
    voice = ["-v", "Samantha"] if "Samantha" in subprocess.run(["say", "-v", "?"], capture_output=True,
                                                               text=True).stdout else []

    def said(text, gain=1.0):
        subprocess.run(["say", *voice, "-o", str(d / "s.aiff"), text], check=True)
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(d / "s.aiff"), "-ar", str(R), "-ac", "1", "-f", "f32le", "-"],
                             capture_output=True, check=True).stdout
        return np.frombuffer(raw, np.float32) * gain
    quiet = lambda t: np.zeros(int(t * R), np.float32)
    soft = said("and then we paint the fence white")
    soft *= 10 ** (-42 / 20) / (np.sqrt((soft[:len(soft) // 160 * 160].reshape(-1, 160) ** 2).mean(axis=1)).max() + 1e-9)
    noise = (np.random.default_rng(1).standard_normal(int(0.3 * R)) * 10 ** (-24 / 20)).astype(np.float32)
    tick = np.full(int(0.01 * R), 10 ** (-20 / 20), np.float32)
    x = np.concatenate([quiet(0.5), tick, quiet(2.0), said("So the bus runs along the main road."), quiet(1.6), said("Umm."), quiet(0.6),
                        said("The coffee is hot and fresh today."), quiet(0.55), noise, quiet(0.55), soft, quiet(0.8),
                        said("That is where you go wrong."), quiet(1.0)])
    with wave.open(str(d / "a.wav"), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(R)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=c=0x808080:s=320x180:r=60:d={len(x) / R:.3f}",
                    "-i", str(d / "a.wav"), "-af", "asetnsamples=n=800",   # one sound packet per frame, as recorders write
                    "-c:v", "prores_ks", "-profile:v", "2", "-pix_fmt", "yuv422p10le", "-vendor", "apl0",
                    "-c:a", "pcm_f32le", "-ar", "48000", "-ac", "2", "-shortest", str(d / "take.mov")], check=True)
    (d / "story.json").write_text(json.dumps([{"take": "take.mov", "from": None, "to": None}]))
    w = d / "clean"
    res = {}
    cmd_map(str(d / "story.json"), str(d), w)
    M = json.loads((w / "map.json").read_text())
    kinds = [p["kind"] for p in M["phrases"]]
    said_all = " ".join(x["w"] for p in M["phrases"] for x in p["words"])
    res["the um is heard as a filler"] = "filler" in kinds
    res["the noise burst is a noise, not a word"] = "noise" in kinds
    res["the soft sentence (-42 dB) is sound, heard in full"] = all(t in said_all for t in ("paint", "fence", "white"))
    (w / "stumbles.json").write_text("[]")
    cmd_propose(w, DEAD_AIR)
    Rp = json.loads((w / "report.json").read_text())
    res["the filler and the dead air around it are cut"] = any("filler" in c["why"] and "dead air" in c["why"] for c in Rp["cuts"])
    res["the noise is listed to confirm, not cut"] = len(Rp["noises"]) == 1 and not any(
        c["a"] < Rp["noises"][0]["at"] < c["b"] for c in Rp["cuts"])
    soft_p = next(p for p in M["phrases"] if "fence" in [x["w"] for x in p["words"]])
    res["no cut touches the soft sentence"] = not any(c["a"] < soft_p["e"] and soft_p["s"] < c["b"] for c in Rp["cuts"])
    first = next(p for p in M["phrases"] if p["words"])
    res["a span opening on a tick and 2 s of quiet starts at its first word"] = any(
        "dead air at the start" in t["why"] and abs(t["from"] - first["s"]) < 0.01 for t in Rp["trims"])
    w3 = d / "clean-3s"
    w3.mkdir()
    for f in ("map.json", "stumbles.json", "take.16k.f32"):
        (w3 / f).write_bytes((w / f).read_bytes())
    cmd_propose(w3, 3.0)
    res["CONTROL: under a 3 s dead-air line the same 2 s opening is left"] = not json.loads((w3 / "report.json").read_text())["trims"]
    out = d / "cleaned.mov"
    r = subprocess.run([sys.executable, str(Path(__file__).with_name("stitch.py")), "--title", "cleaned", "--src", str(d),
                        "--edl", str(w / "edl.json"), "--out", str(out)], capture_output=True, text=True,
                       env=dict(os.environ, STITCH_CONFIG=str(d / "no-settings.json")))
    res["stitch builds it: ALL PASS"] = r.returncode == 0 and "ALL PASS" in r.stdout
    if not res["stitch builds it: ALL PASS"]:
        print(r.stdout[-3000:], r.stderr[-2000:])
    res["every cleanup join is heard in the built file"] = out.exists() and cmd_listen(w, out) == 0
    try:
        cmd_map(str(d / "story.json"), str(d), w); res["CONTROL: re-mapping over a reading pass is REFUSED"] = False
    except SystemExit as e:
        res["CONTROL: re-mapping over a reading pass is REFUSED"] = "REFUSED" in str(e)
    # dead air placed by the sound, on a synthetic room (-70 dB floor): settled quiet is found inside a gap and a
    # breath of it kept beside each sound; a gap held by a murmur 16 dB over the room is never cut by the sound
    rng = np.random.default_rng(2)
    room = lambda t, dbfs=-70: (rng.standard_normal(int(t * SR)) * 10 ** (dbfs / 20)).astype(np.float32)
    g = np.concatenate([room(1.0, -20), room(3.0), room(1.0, -20)])
    sa, sb = settled(g, floor_db(np.concatenate([g, room(20.0)])), 1.0, 4.0)
    res["dead air: a quiet gap is cut by the sound, keeping a breath each side"] = sa is not None and 1.1 <= sa <= 1.3 and 3.7 <= sb <= 3.9
    m = np.concatenate([room(1.0, -20), room(3.0, -54), room(1.0, -20)])
    res["CONTROL: a gap holding a murmur is not cut by the sound"] = settled(m, -70.0, 1.0, 4.0) == (None, None)
    res.update(selftest_edges(d, said))
    res.update(selftest_cache(d))
    bad = [k for k, ok in res.items() if not ok]
    if bad:
        print(f"(kept for a look: {d})")
    else:
        shutil.rmtree(d, ignore_errors=True)
    print("\n== cleanup selftest")
    for k, ok in res.items():
        print(f"   {'PASS' if ok else 'FAIL'}  {k}")
    bad = [k for k, ok in res.items() if not ok]
    print(f"\n{len(res) - len(bad)}/{len(res)} " + ("ALL PASS" if not bad else f"FAILURES: {bad}"))
    return 1 if bad else 0


def selftest_edges(d, said):
    """Edge cases, each with a control that shows the check has teeth."""
    res, R = {}, 48000
    # a mark whose cut runs on through a murmur under the sound line (-58 dB, the line about -52 dB)
    rng = np.random.default_rng(4)
    room = lambda n: (rng.standard_normal(n) * 10 ** (-66 / 20)).astype(np.float32)
    def lvl(x, peak):
        return x * 10 ** (peak / 20) / (np.sqrt((x[:len(x) // 160 * 160].reshape(-1, 160) ** 2).mean(axis=1)).max() + 1e-9)
    a1 = lvl(said("The boats come in to the dock each morning [[slnc 120]] somewhere around the"), -28)
    mm = lvl(said("middle of the week they bring the nets"), -58)
    b1 = lvl(said("Then the crew sells what they caught."), -28)
    x = np.concatenate([np.zeros(int(0.5 * R), np.float32), a1, np.zeros(int(0.5 * R), np.float32), mm,
                        np.zeros(int(0.5 * R), np.float32), b1, np.zeros(int(1.0 * R), np.float32)])
    x = x + room(len(x))
    raw = (np.clip(x, -1, 1) * 32767).astype("<i2").tobytes()
    import wave
    with wave.open(str(d / "m.wav"), "wb") as w_:
        w_.setnchannels(1); w_.setsampwidth(2); w_.setframerate(R); w_.writeframes(raw)
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(d / "m.wav"), "-c:a", "pcm_f32le", str(d / "m.mov")], check=True)
    (d / "m.json").write_text(json.dumps([{"take": "m.mov", "from": None, "to": None}]))
    w = d / "m"
    cmd_map(str(d / "m.json"), str(d), w)
    M = json.loads((w / "map.json").read_text())
    p1 = M["phrases"][0]
    ws = [x["w"] for x in p1["words"]]
    hit = [(p1["id"], k) for k in range(ws.index("morning") + 1, len(ws))] if "morning" in ws and ws[-1] == "the" else []
    if hit:     # "somewhere around the", in the sound that holds "morning" (an abandoned sentence's last words)
        (w / "stumbles.json").write_text(json.dumps([{"from": f"{hit[0][0]}.{hit[0][1]}", "to": f"{hit[-1][0]}.{hit[-1][1]}",
                                                       "why": "abandoned sentence", "say": "somewhere around the"}]))
        keepers = next(p for p in M["phrases"] if "crew" in [x["w"] for x in p["words"]])
        M["phrases"][M["phrases"].index(keepers)]["looped"] = True         # planted: whisper looped here
        (w / "map.json").write_text(json.dumps(M))
        cmd_propose(w, DEAD_AIR)
        Rp = json.loads((w / "report.json").read_text())
        c = next((c for c in Rp["cuts"] if "abandoned sentence" in c["why"]), None)
        res["a mark is cut though a murmur under the sound line follows it"] = c is not None
        heard = [v["w"] for v in hear(load_audio(d / "m.mov", w / "m.16k.f32"), *(((c["a"], c["b"]) if c else
                                      (M["phrases"][0]["s"], keepers["s"]))), CHECK_PROMPT)]
        res["CONTROL: heard whole, that piece holds words beyond the mark (the old check refused it)"] = any(
            not any(same_word(v, z) for z in FILLERS | {"somewhere", "around", "the"}) for v in heard)
        res["a sound whisper only heard by looping is listed to confirm by ear"] = [x["id"] for x in Rp["noises"]] == [keepers["id"]]
    else:
        res[f"the synthetic mark was heard ({hit})"] = False
    # whisper's own failure line
    res["a segment compressing 26x is a loop"] = whisper_looped([{"compression_ratio": 26.2}, {"compression_ratio": 0.6}])
    res["CONTROL: ordinary segments are not"] = not whisper_looped([{"compression_ratio": 0.56}, {"compression_ratio": 1.3}])
    # a stock phrase the span heard whole doesn't hold is a murmur (only its own words)
    ph = [{"id": "P001", "span": 0, "s": 10.0, "e": 11.0, "words": [{"text": t} for t in ("Uh,", "let", "me", "start", "again.")]},
          {"id": "P002", "span": 0, "s": 20.0, "e": 21.0, "words": [{"text": t} for t in ("Thank", "you", "all", "today.")]}]
    res["an unheard 'let me start again' is a murmur, words 1-4"] = murmurs(ph, [[0, 0.0, "the bus runs late"]]) == {"P001": [1, 2, 3, 4], "P002": [0, 1]}
    res["CONTROL: one the span heard whole holds is the speaker's"] = murmurs(ph, [[0, 5.0, "Uh, let me start again. Thank you all today."]]) == {}
    # a dead-air cut placed by the sound that leaves over the line is listed
    L = {"take": "t.mov", "e": 812.40}
    res["2.71 s left of a 3.90 s gap is listed as kept"] = len(leftover({"by_sound": True, "breath": 2.71}, L, 3, 3.90, "", DEAD_AIR)) == 1
    res["CONTROL: a breath of 0.30 s left is not"] = leftover({"by_sound": True, "breath": 0.30}, L, 3, 6.20, "", DEAD_AIR) == []
    # a story join pinned tight on both sides is not a cleanup cut
    J = {"fps": 60, "spans": [{"take": "A", "take_from": 0.0, "master_from": 0.0, "master_to": 2.0, "tight_out": True, "tight_in": False},
                              {"take": "A", "take_from": 5.0, "master_from": 2.0, "master_to": 4.0, "tight_out": True, "tight_in": True},
                              {"take": "A", "take_from": 7.5, "master_from": 4.0, "master_to": 6.0, "tight_out": False, "tight_in": True}]}
    cut = {"take": "A", "a": 7.0, "b": 7.5}
    res["joins pair with cuts by take time (story join, then the cut)"] = cut_at_joins(J, [cut]) == [None, cut]
    by_flags = [c for c, (s_, n_) in zip([cut, None], [(s_, n_) for s_, n_ in zip(J["spans"], J["spans"][1:]) if s_["tight_out"] and n_["tight_in"]])]
    res["CONTROL: pairing by the tight flags gives the cut to the story join"] = by_flags[0] is cut
    # chunks split read.txt and context.txt alike, by span
    w8 = d / "chunks8"
    w8.mkdir()
    ph = [{"id": f"P{i + 1:03d}", "take": "t.mov", "span": 0 if i < 3 else 1, "s": 10.0 + 2 * i if i < 3 else 100.0 + 2 * i,
           "e": 11.0 + 2 * i if i < 3 else 101.0 + 2 * i, "kind": "speech", "peak_db": -30, "suspect": False,
           "words": [{"text": f"w{i}", "w": f"w{i}"}]} for i in range(6)]
    ctx = [[0, 10.0, "first span one"], [0, 13.0, "first span two"], [0, 15.0, "first span three"],
           [1, 105.0, "second span one"], [1, 108.0, "second span two"]]
    (w8 / "map.json").write_text(json.dumps({"story": [{"take": "t.mov", "from": 9.5, "to": 16.0}, {"take": "t.mov", "from": 105.5, "to": 112.0}],
                                             "src": str(d), "floors": {"t.mov": -70.0}, "phrases": ph, "context": ctx}))
    cmd_chunks(w8, 0.1)
    r1, r2_, c1, c2 = ((w8 / "chunks" / f).read_text() for f in ("read-1.txt", "read-2.txt", "context-1.txt", "context-2.txt"))
    ids = [re.findall(r"^(P\d+) ", t, re.M) for t in (r1, r2_)]
    res["chunks: every sound is in exactly one chunk"] = sorted(ids[0] + ids[1]) == [p["id"] for p in ph] and not set(ids[0]) & set(ids[1])
    res["chunks: each chunk's context is its own span's"] = "second span" not in c1 and "first span" in c1 and \
        "second span" in c2 and "first span" not in c2
    k = len(read_head(len(ph))) + len(read_lines(ph[:3]))       # where chunk 2 starts in the whole read.txt
    old_1 = "\n".join((CONTEXT_HEAD + "\n".join(context_lines(ctx, [0, 1]))).splitlines()[:k])
    res["CONTROL: cut at read.txt's line, context.txt hands chunk 1 the second span too"] = "second span" in old_1
    return res


def selftest_cache(d):
    """The hearing cache, on the selftest's take split into two story spans. A warm re-map writes the same files
    as a cold one and as one with the cache off; a changed span is heard again and nothing else, though the takes moved;
    changed sound or a changed prompt is never answered from the cache."""
    import shutil
    res = {}
    M = json.loads((d / "clean" / "map.json").read_text())
    has = lambda w: next((p for p in M["phrases"] if w in [x["w"] for x in p["words"]]), None)
    pw, p3, pn = has("coffee"), has("wrong"), next((p for p in M["phrases"] if p["kind"] == "noise"), None)
    if not (pw and p3 and pn):
        return {"cache: the selftest take's sounds were heard (coffee, the noise, wrong)": False}
    A = [{"take": "take.mov", "from": None, "to": pw["e"]}, {"take": "take.mov", "from": pn["s"], "to": None}]
    B = [A[0], {"take": "take.mov", "from": pn["s"], "to": round((p3["s"] + p3["e"]) / 2, 2)}]   # span 2 ends mid-sentence
    for n, st in (("A", A), ("B", B)):
        (d / f"cache-{n}.json").write_text(json.dumps(st))
    c = d / "cache"
    store, files = c / "store", ("map.json", "context.txt", "read.txt")
    same = lambda x, y: all((c / x / f).read_bytes() == (c / y / f).read_bytes() for f in files)
    mapA = lambda out, cache: cmd_map(str(d / "cache-A.json"), str(d), c / out, cache)
    off = mapA("off", None)
    cold, warm = mapA("cold", Hearings(store)), mapA("warm", Hearings(store))
    hurt_f = sorted(store.rglob("*.json"))[0]          # one hearing cut short, as a run killed mid-write would leave it
    hurt_f.write_bytes(hurt_f.read_bytes()[:hurt_f.stat().st_size // 2])
    hurt = mapA("hurt", Hearings(store))
    tie = _thaw(json.loads(json.dumps(_freeze({"start": np.float64(0.0025)}))))["start"]   # a word time on a tie
    res["cache: a warm re-map is byte-identical to the cold map and to one with the cache off (numbers keep their type; "
        "a damaged hearing is heard again)"] = off is None and same("off", "cold") and same("cold", "warm") and \
        same("cold", "hurt") and cold.hits == 0 and cold.misses > 0 and (warm.hits, warm.misses) == (cold.misses, 0) and \
        (hurt.hits, hurt.misses, hurt.unreadable) == (cold.misses - 1, 1, 1) and \
        type(tie) is np.float64 and round(tie, 3) == round(np.float64(0.0025), 3) != round(0.0025, 3)
    # span 2 now ends mid-sentence, and the takes moved to another folder: only span 2's changed stretches are heard
    (d / "moved").mkdir()
    shutil.copyfile(d / "take.mov", d / "moved" / "take.mov")
    chg = cmd_map(str(d / "cache-B.json"), str(d / "moved"), c / "changed", Hearings(store))
    before = {e[:4] for e in cold.log}                 # (a, b, prompt, word times): every stretch heard before
    missed = [e for e in chg.log if not e[4]]
    res["cache: a changed span re-hears only its own sounds (the takes moved to another folder)"] = \
        all(e[4] == (e[:4] in before) for e in chg.log) and chg.misses == len(missed) >= 2 and \
        all(B[1]["from"] - 0.2 <= e[0] and e[1] <= B[1]["to"] + 0.2 for e in missed) and \
        any(e[4] and e[1] <= pw["e"] + 0.2 for e in chg.log)
    nudged = c / "nudged"
    nudged.mkdir()
    x = np.fromfile(c / "cold" / "take.16k.f32", np.float32)
    x[len(x) // 2] = np.nextafter(x[len(x) // 2], np.float32(np.inf))      # one sample, one step
    x.tofile(nudged / "take.16k.f32")                                     # map reads it as the take's sound
    nud = mapA("nudged", Hearings(store))
    a0, b0 = next(e[:2] for e in cold.log if e[2] == VERBATIM_PROMPT)
    probe, audio = Hearings(store), np.fromfile(c / "cold" / "take.16k.f32", np.float32)
    look = probe.take(audio)
    hear(audio, a0, b0, cache=look)                                       # the same stretch and prompt: from the cache
    hear(audio, a0, b0, "Right, so, well, okay.", cache=look)             # another prompt: heard afresh
    res["CONTROL: changed sound (one sample) or a changed prompt gets no cache hit"] = \
        nud.hits == 0 and nud.misses > 0 and [e[4] for e in probe.log] == [True, False]
    print(f"  cache (hits/misses): cold {cold.hits}/{cold.misses}, warm {warm.hits}/{warm.misses}, damaged "
          f"{hurt.hits}/{hurt.misses} ({hurt.unreadable} unreadable), changed span {chg.hits}/{chg.misses} "
          f"{[(round(e[0], 2), round(e[1], 2)) for e in missed]}, one sample nudged {nud.hits}/{nud.misses}, "
          f"prompt probe {[e[4] for e in probe.log]}")
    return res


def main():
    a = sys.argv[1:]
    if a and a[0] == "selftest":
        sys.exit(selftest())
    if not a:
        sys.exit(__doc__)
    if a[0] == "map":
        if "--cache" in a and "--no-cache" in a:
            sys.exit("map takes --cache <dir> or --no-cache, not both")
        cache = None if "--no-cache" in a else Path(a[a.index("--cache") + 1]).expanduser() if "--cache" in a else True
        return cmd_map(a[1], a[a.index("--src") + 1], Path(a[a.index("--out") + 1]).expanduser(), cache)
    if a[0] == "chunks":
        return cmd_chunks(Path(a[1]).expanduser(), float(a[a.index("--minutes") + 1]) if "--minutes" in a else 8.0)
    if a[0] == "propose":
        return cmd_propose(Path(a[1]).expanduser(), float(a[a.index("--dead-air") + 1]) if "--dead-air" in a else DEAD_AIR)
    if a[0] == "sheet":
        return cmd_sheet(Path(a[1]).expanduser(), Path(a[2]).expanduser())
    if a[0] == "listen":
        return sys.exit(cmd_listen(Path(a[1]).expanduser(), Path(a[2]).expanduser()))
    sys.exit(__doc__)


if __name__ == "__main__":
    main()
