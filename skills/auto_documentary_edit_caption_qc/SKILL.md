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

## Gate the result with QC

- Run the final QC in `qc.py` and read `qc_report.json` before calling a film finished.

- Check sampled frames for black or repeated frames, plus codec, pixel format, full decode errors, audio length, unplanned silence and timeline consistency.

- Review the QC contact sheet and key frames, not only the numeric report.

- Fail the delivery when captions differ from the spoken narration, footage repeats beyond the reuse rule, or the render duration drifts from the timeline.

## Available connectors

- Use `muse.connector_search` to find other connectors and `muse.skill_search` to find related skills.

- If nothing here fits, look on the web for a maintained API or MCP server and set it up with [Custom Connectors and MCPs](/opt/muse/skills/custom-connector-setup/SKILL.md), or build a custom connector.
