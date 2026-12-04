---
name: auto_documentary_edit_caption_qc
description: "Edit, caption, build code visuals and quality-check a film from the auto-documentary-video project, and use it for its editor, timeline, code visuals, render or QC stages."
---

# Auto Documentary Edit, Captions and QC

> **Salinan tertanam di repo.** Versi kerja asisten ada di workspace `~/workspace/custom-skills/`; file ini ditanam di repo agar proyek membawa sendiri skill set-nya. Isi dipertahankan dari versi workspace.

## Edit the film, do not concatenate it

- Plan shots with `editor.plan_shots` so a scene becomes several short shots with different in-points, alternating shot sizes and a camera move such as push in, pull out, pan or drift.

- Slow a short clip down within the project's limit instead of looping it from its first frame.

- Apply one aspect treatment per film at 1080x1920, and keep the documented whole-frame treatment for material that cannot be cropped safely.

- Use hard cuts inside a scene and the project's short cross-fade between scenes, adding the transition overlap so the next scene still starts at its narration time.

- Apply one grade to the assembled master so footage from different sources looks like one film, and record every shot decision in `edit_plan.json`.

## Keep captions and timeline true

- Build caption text from the narration sentence itself and use voice timing marks only for timing, redistributing timing word by word when the mark count differs.

- Keep one timeline record in `timeline.py` for footage, code visuals, voice sentences, subtitle events, music, sound effects, transitions and durations.

- Retime every later element when a scene duration changes, and validate the timeline for gaps, missing sources, out-of-order scenes and duration drift before rendering.

- Apply subtitles last in the render chain, after every overlay, so overlays never hide captions.

## Use code visuals honestly

- Use a code visual only for a scene with no usable licensed and verified footage, following the priority order of real footage, archive material, data visualisation, explainer animation, then labelled reconstruction.

- Animate only content that exists in the narration, and read numbers and years from the narration instead of inventing them.

- Keep rendering deterministic from the spec, frame index and fixed seed, at the project's 1080x1920 and 30 fps settings.

- Label every generated visual on screen as illustrative and record its type, purpose, data source and parameters, and refuse to render an undocumented visual.

- Stop the run when generated visuals would exceed the project's share cap for a documentary, unless a documented provider outage exception applies and the result is marked degraded.

## Judge footage by context, not only by subject (MM32)

- A vision verdict for a Fase B sentence carries two extra structured
  fields beside `relevant`/`confidence`/`visible_subject`:
  `contains_logo_or_dominant_text` (a brand logo, watermark or text
  overlay dominates any sampled frame) and `scene_context` (one of
  `nature`, `food_kitchen`, `studio_product`, `indoor_other`,
  `outdoor`).
- A post-verdict gate rejects a PASS — however high its confidence —
  when a logo or dominant text is present, or when the scene context is
  `food_kitchen` while the spoken sentence is a nature/science sentence
  (a bowl of mushroom soup is not a parasitic fungus invading another
  fungus). A culinary sentence may still pass food footage.
- Candidate sampling always includes one frame from the first second of
  the candidate's range: logos and title cards live at the head of a
  clip, and mid-clip fractions never see them.

## Open on a kinetic hook, never a static text block (MM32)

- The opening question is built phrase by phrase with the same clause
  chunker as the captions. Each phrase is its own Oswald ASS event,
  appearing in sequence (fade plus a small rise) inside sentence 1's own
  voice-over window, timed proportionally to its word count; every
  phrase stays until the window ends and the LAST phrase is gold.
- The old fixed-window static hook block is gone from Fase B. The hook
  footage is still the film's best approved clip (the hook swap).

## Move the camera with a grammar, not one pan (MM32)

- Whole-frame and cover shots draw from one repertoire: `push_in`,
  `pull_out`, `pan_left`, `pan_right`, `drift_up`, `drift_down`,
  `static`. The MM30 single horizontal pan is retired; no graph may
  contain a blurred fill, and the MM18 shadow floor is untouched.
- Assignment is deterministic by shot function: the hook shot pushes
  in; a group's first shot pulls out or drifts; later detail shots
  alternate a small push-in and a static hold. The smart-crop anchor is
  respected by every move.
- Hard plan rule: the same move never appears on two adjacent shots,
  including across group boundaries, and the shot-size ladder keeps
  alternating wide/medium/close inside a group. The plan records the
  move of every shot; QC reports `move_variety` and FAILS a Fase B film
  on any adjacent move repeat.

## Slow motion is an editorial choice (MM32)

- The hook shot and each group's first shot play at 0.9x (`setpts`, the
  source range adjusted so the timeline window is exact). The hook shot
  may go to 0.75x with optical flow (`minterpolate`) — that graph is
  built for that shot only. Every other shot is 1.0x unless the clip
  itself had to be slowed to cover its scene.

## No chapters — fact pops instead (MM32, user order)

- Chapter overlays, auto-derived chapter titles, the chapters.json
  input and the chapter SFX cue are REMOVED from Fase B: nobody ordered
  them. (Shared monolith code that merely reads a `chapters` plan key
  stays inert; a Fase B plan never carries chapters.)
- In their place, FACT POPS: when the narration speaks a numeric fact
  (digits or number words, e.g. "over 260 species", "more than 1,500
  years"), a short display — the number plus at most a three-word
  label, Oswald, the number in gold — pops kinetically at the moment
  the fact is spoken: the number lands first, the label follows. At
  most 3 pops per film, at least one sentence apart, each with a soft
  `fact_hit` SFX cue. Plan and QC report the pops (count + texts).

## Gate the result with QC

- Run the final QC in `qc.py` and read `qc_report.json` before calling a film finished.

- Check sampled frames for black or repeated frames, plus codec, pixel format, full decode errors, audio length, unplanned silence and timeline consistency.

- Review the QC contact sheet and key frames, not only the numeric report.

- Fail the delivery when captions differ from the spoken narration, footage repeats beyond the reuse rule, or the render duration drifts from the timeline.

## Available connectors

- Use `muse.connector_search` to find other connectors and `muse.skill_search` to find related skills.

- If nothing here fits, look on the web for a maintained API or MCP server and set it up with [Custom Connectors and MCPs](/opt/muse/skills/custom-connector-setup/SKILL.md), or build a custom connector.
