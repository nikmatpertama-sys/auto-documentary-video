---
name: auto_documentary_pipeline
description: "Work on the user's auto-documentary-video project by its real pipeline stages and invariants, and use it when editing, debugging or extending that repository."
---

# Auto Documentary Pipeline

> **Salinan tertanam di repo.** Versi kerja asisten ada di workspace `~/workspace/custom-skills/`; file ini ditanam di repo agar proyek membawa sendiri skill set-nya. Isi dipertahankan dari versi workspace.

## Know the project before touching it

- Treat the repository `nikmatpertama-sys/auto-documentary-video` as a vertical documentary generator for Facebook Reels at 1080x1920, not as a generic video tool.

- Follow its production line in order: topic, research, script, fact-check, footage search, visual matching, voice-over, editing, audio mix, render, quality control.

- Read `README.md`, `SCRIPTWRITER_MASTER_PROMPT.md` and the newest MM release notes before changing behaviour, because the README records failure fixes that must not regress.

- Map a change to its owning module before editing, such as `research.py` for research, `editor.py` for the edit, `timeline.py` for timing, `render.py` and `main.py` for the pipeline entry, and `qc.py` for the final gate.

- Keep the user's boundary explicit: inspect and report first when they ask for a check, and do not connect, push or modify the GitHub repository without their approval for that exact change.

## Work regression first

- Find the existing `test_mm*` or `test_*` file that covers the stage you will change and read it before writing code.

- Reproduce the reported failure with the smallest local test or synthetic media case before proposing a fix.

- Add or update a regression test for every production failure you fix, following the naming and mocking style already used in the repository.

- Run the focused test file first, then the full unittest discovery suite when the change touches a shared stage such as quota routing, timeline or footage selection.

- Never claim a live provider, footage source or render is verified when the test only used mocked replies or synthetic media.

## Protect the invariants

- Keep the pipeline fail-closed on licence, visual verification and fact-check gates, and never lower a threshold just to make a run pass.

- Keep stages resumable: record state in the existing manifest and checkpoint files instead of inventing a parallel state file.

- Keep secrets out of code, logs, skills and reports, and refer to providers only by their environment variable names.

- Preserve the existing GitHub Actions workflow in `.github/workflows` unless the user explicitly asks for a workflow change.

## Available connectors

- Use `muse.connector_search` to find other connectors and `muse.skill_search` to find related skills.

- If nothing here fits, look on the web for a maintained API or MCP server and set it up with [Custom Connectors and MCPs](/opt/muse/skills/custom-connector-setup/SKILL.md), or build a custom connector.

## Websites

- [auto-documentary-video on GitHub](https://github.com/nikmatpertama-sys/auto-documentary-video.git) for the repository README, root modules and release notes. Read it through `browser.open` for a check, and use `browser.browse` only when the user asks for an action on GitHub.
