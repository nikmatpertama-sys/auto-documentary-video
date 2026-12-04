---
name: documentary_studio_orchestration
description: "Orchestrate a full documentary from research to YouTube packaging with free-first tools, adapted from ai-documentary-studio and map-documentary-maker, and use it for documentary productions beyond the user's own pipeline."
---

# Documentary Studio Orchestration

> **Salinan tertanam di repo.** Versi kerja asisten ada di workspace `~/workspace/custom-skills/`; file ini ditanam di repo agar proyek membawa sendiri skill set-nya. Isi dipertahankan dari versi workspace.

## Adapted sources

- Adapt the orchestration from `TheMamunZx/ai-documentary-studio` and the free-first workflow from `mrgoraya/map-documentary-maker`, as instructions only, and remember that neither repo supplies models, API credits or rendering tools.

## Run the production in stages

- Move through research, fact-check, script, storyboard, media, voice-over, sound, subtitles, edit, render, quality control, rights tracking and packaging in that order.

- Keep a human approval gate at brief, research, script and preview, and record cost or provider choices before spending on a stage.

- Track every claim to its evidence, and require at least two sources for a load-bearing fact.

- Send the research to a separate fact-check pass that did not write it, and resolve conflicting figures explicitly in the brief.

## Prefer free and local tools first

- Time narration words locally with faster-whisper, and use a free local voice such as Kokoro when the user wants a zero-cost run.

- Source real footage and stills from free-licence archives such as Wikimedia Commons first, and record the licence for every asset.

- Size the script at roughly 150 words per minute of narration, split into short parts for production.

- Animate maps, timelines and diagrams with Python and FFmpeg when a scene needs a visual that no licensed footage covers, and label generated visuals as illustrative.

## Package the result

- Write the title, thumbnail brief, description and sources list as part of the delivery, not as an afterthought.

## Available connectors

- Use `muse.connector_search` to find other connectors and `muse.skill_search` to find related skills.

- If nothing here fits, look on the web for a maintained API or MCP server and set it up with [Custom Connectors and MCPs](/opt/muse/skills/custom-connector-setup/SKILL.md), or build a custom connector.
