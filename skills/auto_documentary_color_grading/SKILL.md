---
name: auto_documentary_color_grading
description: "Grade and shot-match the auto-documentary-video picture across its mixed licensed sources, and use it when changing the grade filter, the render chain or per-clip colour handling."
---

# Auto Documentary Color Grading

## Match first, stylise second

- The footage pool is mixed by design — Pixabay, Wikimedia Commons, Library
  of Congress, Internet Archive, YouTube CC — so clips arrive with
  different exposure, white balance and saturation. Normalise each clip
  toward a common neutral (exposure and white balance first) before any
  creative grade is applied, or the film reads as pasted-together stock.
- Within one scene, adjacent shots must agree on brightness and colour
  temperature before they agree on style. A visible jump between shots of
  the same scene is a matching failure, not a grade choice.

## The grade can never manufacture black

- MM18's lesson is hard-won: the old `eq` grade pivoted contrast at
  mid-grey and pushed dark-but-visible frames under blackdetect's floor —
  run #169 failed on black stretches the grade itself created. The current
  grade in `editor.py` carries a `lutyuv` shadow floor for exactly this
  reason.
- Never lower the shadow floor, raise contrast, or deepen blacks without
  re-running the black-frame gates. Any grade change is regression-first:
  prove on the darkest scene in the test corpus that graded shadows stay
  above the floor.

## Keep the grade chain in one place

- One grade, applied once, in `editor.py`'s shot filter (with the gentle
  vignette added in MM25). Do not stack extra `eq`/`curves` passes in
  `main.py`, `mm20_produce.py` or per-source adapters — double grading is
  how saturation and crushed shadows sneak back in.
- If a LUT is introduced, load it in that same filter (`lut3d`), ship the
  `.cube` file in the repo with its licence noted, and keep the un-LUTed
  grade as the fallback when the file is missing.

## Verify with instruments and frames

- After any grade change, compare histograms or `signalstats` on matched
  frames before/after, and view the contact sheet from the visual audit:
  skin tones, sky and foliage are the first places a bad grade shows.
- A grade that only looks right on the brightest scene is not done. Check
  the darkest scene and the most saturated scene explicitly.
