---
name: video_transcript_editing
description: "Edit video transcript-first with an edit decision list and FFmpeg, adapted from browser-use/video-use, and use it when editing existing footage by conversation."
---

# Video Transcript Editing

> **Salinan tertanam di repo.** Versi kerja asisten ada di workspace `~/workspace/custom-skills/`; file ini ditanam di repo agar proyek membawa sendiri skill set-nya. Isi dipertahankan dari versi workspace.

## Adapted source

- Adapt the method from the open source `browser-use/video-use` skill, as instructions only, and do not run its install script or require its transcription API when a local transcriber is available.

## Read the video as text

- Transcribe every source once with word-level verbatim timestamps, cache the transcript per source file, and never re-transcribe an unchanged source.

- Pack the transcripts into a phrase-level reading view, and request visual composites only for ambiguous edit decisions.

- Inventory the sources and propose an editing strategy, then wait for the user's approval before rendering.

## Write the edit as data

- Express the edit as an edit decision list with source, in and out points, overlays and grades, instead of issuing ad hoc render commands.

- Snap every cut edge to a word boundary, and never cut inside a word.

- Extract per segment with lossless stream copy and concatenate, instead of re-encoding the whole film for each overlay pass.

## Apply the hard production rules

- Apply subtitles last in the filter chain, after every overlay.

- Add a short audio fade of about 30 ms at every segment boundary to prevent pops.

- Shift overlays with the correct presentation timestamp offset for their window.

- Compute master subtitle times on the output timeline, accounting for each segment's offset after concatenation.

- Write all session outputs beside the user's footage in an edit folder, never inside the skill's own directory.

## Available connectors

- Use `muse.connector_search` to find other connectors and `muse.skill_search` to find related skills.

- If nothing here fits, look on the web for a maintained API or MCP server and set it up with [Custom Connectors and MCPs](/opt/muse/skills/custom-connector-setup/SKILL.md), or build a custom connector.
