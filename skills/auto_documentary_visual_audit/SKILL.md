---
name: auto_documentary_visual_audit
description: "Audit a finished auto-documentary-video render frame by frame against its narration before reporting it, and use it after any Fase B or full production run produces a video."
---

# Auto Documentary Visual Audit

## Never trust QC alone

- Treat `qc.py`'s verdict as a machine gate, never as proof the film looks
  right. A QC "pass" did not stop the MM25 film's colliding chapter titles and
  off-topic panel donors, and run 47317171999 (jamur parasit) passed QC in
  full while 16 of its 20 shots sat on a blurred background. No run is
  reported to the user as good until this audit has seen the frames.

## Extract the audit frames

- Read `timeline.json` (or the edit plan in `output/plan.json`) from the run
  artifact and take three frames per scene — start, middle, end — plus the
  hook frame (first 2 seconds), one frame per chapter-title overlay, and the
  closing sources-plate frame.
- Build a contact sheet from those frames and actually look at it. A claim
  about repetition, a held still or a visual mismatch is only made from
  frames seen, never from the run log or the QC summary.

## Judge every sentence

- Give each narrated sentence one verdict: **relevan** (the sentence's actual
  subject is visible on screen), **parsial** (right topic, wrong subject —
  the habitat instead of the animal, the shop instead of the specimen), or
  **lemah** (generic scenery that could illustrate any topic).
- A verifier confidence of 0.90 is not a relevance verdict: generic pretty
  nature footage passes vision while the sentence's real subject (mycelium
  threads, an infected insect, released spores) is nowhere in the frame.
  Judge what is visible, not what the metadata claims.
- Name the visible subject in the report for every lemah verdict, so the
  failure is checkable.

## Check the known failure shapes

- **Blurred or letterboxed background** around a centred strip of footage
  (the old fit fill). MM30 removed it from `editor.py`; any frame still
  showing it means the run predates the fix or the fix regressed.
- **Text collisions**: chapter titles overlapping subtitles, hook text
  duplicating the first caption, sources plate covering the picture.
- **Held stills**: a reference still held longer than 10 seconds without a
  Ken Burns split (the MM19 long-still rule), or a still whose subject only
  loosely matches its sentence.
- **Clip reuse**: the same clip spanning two scenes, or one clip stretched
  across a whole long sentence group with no range change.
- **Caption craft**: Inter Regular captions in the safe zone, one to two
  lines, readable against the picture; Oswald hook/chapter text not clipped.

## Report the audit

- Report per-sentence verdicts with a count (e.g. 4 relevan, 2 parsial,
  4 lemah) before any overall judgement, and say plainly when the film is
  not clearly better than the previous run.
- Pair every defect with its timestamp so the user can check it in seconds.
- Feed recurring lemah patterns back as fix work: a sentence whose subject
  is routinely unfilmable from licensed stock is a query-craft problem (see
  `auto_documentary_footage_query_craft`), not a render problem.
