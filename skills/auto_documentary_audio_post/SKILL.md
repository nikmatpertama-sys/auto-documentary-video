---
name: auto_documentary_audio_post
description: "Mix and sound-design the auto-documentary-video audio — voice-over, music bed, ducking, SFX and loudness — and use it when changing the mix, the music selection or the render audio chain."
---

# Auto Documentary Audio Post

## Loudness is a delivery spec, not a taste

- Facebook Reels playback normalises to about −14 LUFS integrated. Mix to
  −14 LUFS integrated with true peak at or below −1 dBTP so the platform
  does not turn the video down or let it clip.
- The current master chain in `main.py` normalises with
  `loudnorm=I=-15:TP=-1.5:LRA=9` after the mix. Treat any change to those
  numbers as a spec change: state the target, measure the result with
  `loudnorm` in measurement mode or `ebur128`, and record the measured
  integrated loudness in the run report.

## Voice-over sits on top, always

- The VO is the product. Speechify ("ken", simba voices) generates it in
  Fase B; an operator-supplied recording replaces it and is transcribed for
  timing instead. Either way the mix is built around it.
- Duck the music bed under the VO with the sidechain compressor already in
  `main.py` (threshold 0.032, ratio 8, attack 12 ms, release 320 ms). The
  bed should drop audibly within the first syllable and recover between
  sentences without pumping.
- Keep a low ambience bed under location footage when the source clip has
  usable natural sound; mute production audio from stock clips by default —
  mismatched room tone breaks the narration's spell.

## Music follows the script's mood

- Fase A declares one MOOD per script; `mm20_produce.py` maps it to one of
  the five bundled, licence-verified tracks in `assets/music/`
  (tense, mysterious, chill, classic, wondrous — see its `LICENSES.md`).
- Never add a track without a verified licence entry next to it. Copyrighted
  music is a page-level risk on Facebook, not a style choice.
- Loop or crossfade the bed to the narration length; the video ends with
  the narration, never with a music tail.

## SFX are punctuation, not wallpaper

- A whoosh belongs on a major cut or chapter change, not on every cut —
  the MM17 rule. The hook gets one impact at the first frame; chapter
  overlays may take a soft riser. Everything else stays clean.
- Keep SFX peaks below the VO; an effect the viewer notices as an effect
  is mixed too loud.

## Check the mix before delivery

- Listen for clipping, pumping and bed swells in the gaps (`gap_*.wav`
  spacing in Fase B output) and confirm no segment is silent by accident.
- QC's audio checks passing is necessary, not sufficient: if the measured
  loudness or a ducking failure is visible in the numbers, report it with
  the run, the way the visual audit reports frame defects.
