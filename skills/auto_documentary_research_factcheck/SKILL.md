---
name: auto_documentary_research_factcheck
description: "Research a documentary topic, write its script and verify every claim with evidence for the auto-documentary-video project, and use it for its research, script or fact-check stages."
---

# Auto Documentary Research and Fact-Check

> **Salinan tertanam di repo.** Versi kerja asisten ada di workspace `~/workspace/custom-skills/`; file ini ditanam di repo agar proyek membawa sendiri skill set-nya. Isi dipertahankan dari versi workspace.

## Research the topic

- Search in the topic's own language first, then use language links and counterpart articles to reach the matching English or Indonesian sources.

- Score every search hit for topic relevance before using it, and reject a hit whose title shares no topic word with the subject.

- Record evidence, source URLs and licences in `research.json` as the project already does, and keep rejected hits visible for audit.

- Prefer primary and open sources such as Wikipedia, Wikimedia Commons, Internet Archive and NASA for this project, and treat a search snippet as a lead rather than evidence.

## Write the script

- Treat `SCRIPTWRITER_MASTER_PROMPT.md` as the single source of truth for the documentary scriptwriter role, because `main.py` loads it at runtime.

- Let the story decide the scene count within the prompt's range, and never pad scenes to reach a quota.

- Write narration that a voice-over can measure, because the measured voice-over duration is the length rule for the film.

- Keep script language consistent with the project setting, with English as the default and Bahasa Indonesia when `SCRIPT_LANGUAGE=id` is selected.

- End the script with the project's current playlist call to action from `script_cta.py`, and dedupe any sentence that would be spoken twice.

## Fact-check every claim

- Identify factual claims semantically per sentence, and fall back to declarative sentences only when semantic identification is unavailable.

- Require a verdict and evidence for every claim, and treat a run with fewer than three checked claims as a failure rather than a pass.

- Repair a contradicted claim once, then stop the run if the contradiction survives, following the existing fact-check behaviour.

- Grade uncertain claims as uncertain in the report instead of smoothing them into confident narration.

- Check that footage queries in the script stay practical and subject-preserving, so the footage stage can actually find licensed clips for each scene.

## Available connectors

- Use `muse.connector_search` to find other connectors and `muse.skill_search` to find related skills.

- If nothing here fits, look on the web for a maintained API or MCP server and set it up with [Custom Connectors and MCPs](/opt/muse/skills/custom-connector-setup/SKILL.md), or build a custom connector.
