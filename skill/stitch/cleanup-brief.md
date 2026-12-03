# Cleanup reading pass (the `stitch` skill)

You're reading `read.txt`: every sound in the story cut, in order, each heard on its own with fillers kept.
`context.txt` has the same stretch heard whole (cleaner words, unreliable times); check it wherever a short
line reads oddly (a short sound heard alone can come back as the wrong word, or as more words than were said).

**The engine already cuts, by itself:** fillers (um, uh, er, ah, hmm, mm) where a pause of 1.0 s or more sits right
beside them (a quick filler in a flowing sentence stays), a word or up to three words said twice in a row with only
fillers between them ("this, this idea", "a... a"), and every gap over 1.5 s (both lines are settings).
Your job is what only a reader can see.

## Mark, as ranges to cut

1. **Word searches.** The speaker hunting for a word out loud ("hang on, what's it called", "how do I say
   this"), with the false starts and fillers around it. Cut from the last word they keep to the word they find:
   "the trick is *[the, uh... hmm. Hang on, what's it called? The, um.]* the second coat of paint".
2. **Restarts and abandoned sentences.** A flub goes back to the last good sentence: cut the whole abandoned
   attempt, up to the start of the version they finish. "Then we moved *[the boxes, well, we tried to,]* we
   moved the boxes upstairs." A trailing half-sentence never finished ("so that kind of...") goes too.
3. **Stumbles the automatic pass can't see.** A false start of a word or two ("Pa-, painting the trim"), a
   phrase said twice with other words between, a stray interjection that breaks a sentence ("and the
   shelf, *[right, so,]* holds about forty books").
4. **Asides not meant for the viewer:** "hold on, where was I", talking to someone off camera. The story cut
   already took out what the person chose; when in doubt, leave it.

## Never mark

- Anything that changes what the speaker means, or the only place they make a point.
- Repetition used for rhythm or emphasis ("a long road, a long and winding road").
- Their speaking style: "you know" and "right" inside a flowing sentence stay; only a break in the sentence goes.
- A lone filler or a pause (the engine has them), or a wordless sound (the engine lists those to confirm by ear).
- **A stock phrase whisper invents in quiet:** "let me start again", "thank you", "see you", "bye", "okay" alone on
  a short, quiet line (often marked ⚠). Whisper hears these in faint murmurs that were never said. A line marked
  `⚠ murmur: words …` names words the engine found nowhere in the span heard whole (the proposal quotes them as
  `[murmur]`): don't mark them, and never quote them on the cut sheet as something the speaker said.
- **A line marked `⚠ whisper looped here`:** whisper could only hear words there by repeating itself, as it does on a
  mic thump or handling noise (a filler repeated over and over, then a stray sign-off). Don't mark it; the engine
  lists it to confirm by ear.

When unsure, add the range with `"maybe": true`. It goes on the cut sheet for the person to decide and is not cut.

**Read `proposal.txt`'s `LEFT IN, READ AGAIN` list before building.** It reads the words that will stay and lists any
restart or edit cue ("okay, try that again, three, two, one", "scrap that") and any five-word run said twice close
together. A cue there is a mark the reading pass missed, and both tries would stay. Mark it and propose again; a
run meant twice stays, with the reason said.

**Read `proposal.txt` for `repeat` cuts that take words meant twice.** The engine's repeat backstop can't tell a
stammer from a list: "red, red and blue" would lose "red" and change the list. Protect those words with a range marked
`"keep": true` (`{"from": "P017.4", "to": "P017.5", "why": "keep", "keep": true, "say": "red, red"}`), and no filler
or repeat cut takes them.

## Write `stumbles.json`

```json
[
 {"from": "P012", "to": "P014", "why": "word search", "say": "The, uh... hmm. Hang on, what's it called? The, um."},
 {"from": "P027.2", "to": "P027.7", "why": "restart", "say": "the boxes, well, we tried to,"},
 {"from": "P031.4", "to": "P031.4", "why": "stumble", "say": "Pa-", "maybe": true}
]
```

- `from` and `to` are inclusive. A phrase id is the whole phrase; `P027.2` is word 2 of P027.
- Cut whole words. The engine finds the quiet around them and refuses a cut that would clip a word or
  finds no quiet; refused ones show on the cut sheet as KEPT, so mark what should go and let it judge.
- `why`: word search · restart · abandoned sentence · stumble · aside. `say`: the words that go, as heard.
- An empty list `[]` is a valid answer.

A video over about 15 minutes: run `cleanup.py chunks <dir>` (about 8 minutes of story each, split at a gap or a
story span), give helper N `chunks/read-N.txt` with `chunks/context-N.txt` and this brief, and have it write
`chunks/stumbles-N.json`. Never split the two files by hand: they mark story spans differently (read.txt a line per
sound, context.txt a line per whisper segment), so a split by line numbers hands helpers the wrong context. Chunks
don't overlap and phrase ids are the same as in `read.txt`, so `stumbles.json` is the chunks' lists joined in chunk
order. A helper marks only the ids in its own chunk.
