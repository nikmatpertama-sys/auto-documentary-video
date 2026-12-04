---
name: auto_documentary_run_report
description: "Report a production run of the auto-documentary-video project from its downloaded artifact, and use it after a GitHub Actions run finishes and before you tell the user what caused the result."
---

# Auto Documentary Run Report

> **Salinan tertanam di repo.** Versi kerja asisten ada di workspace `~/workspace/custom-skills/`; file ini ditanam di repo agar proyek membawa sendiri skill set-nya. Isi dipertahankan dari versi workspace.

## Download the artifact before you report

- Download the completed run artifact to a local folder before you write any report about the run.

- Treat the run summary and the log tail as a pointer to where to look and never as proof of a cause.

- Wait for the artifact download to finish and confirm the expected report files are present before you state any scene level result.

## Cross-check every claim in the artifact files

- Read `footage_verification.json` for each scene and compare its verdict and confidence with the QC record for that same scene.

- Read `plan.json` in full for the visual failure reason and never rely on a truncated copy when the reason decides the cause.

- Read `qc_report.json` and `failure_report.json` together so a QC recording error does not become a footage or licence claim.

- Read `pipeline.log` only to locate the stage that stopped and then prove that stage from the matching artifact file.

- Check the rendered video or its contact sheet when a claim is about repetition or a held still and count the real visual changes before you report them.

## Report only what the artifact proves

- State the scene number and the artifact file behind each claim about verification, licence, footage or repetition.

- Say that a cause is unproven when the artifact files disagree or when a file is missing and name the missing file.

- Keep the first report short until the artifact check is complete and send a correction as soon as a later artifact read changes a cause.

- Use English for the voice over and subtitle language in the report when the run used English and keep Indonesian only for the topic wording.

## Available connectors

- [GitHub](/opt/hatch/connectors/github/CONNECTOR.md) for finding the repository and the run that produced the artifact.

- Use `muse.connector_search` to find other connectors and `muse.skill_search` to find related skills.

- If nothing here fits, look on the web for a maintained API or MCP server and set it up with [Custom Connectors and MCPs](/opt/muse/skills/custom-connector-setup/SKILL.md), or build a custom connector.

## Websites

- [auto-documentary-video on GitHub](https://github.com/nikmatpertama-sys/auto-documentary-video) for the repository and its run history. Carry the run number into the browser task and verify the run conclusion and the artifact name there.

## Alternatives for better results

- Save the diagnosis file beside the artifact when a cause is still unproven so the next fix round starts from the same evidence.

- Ask the user only when the artifact leaves a genuine choice open and name the choice and the default you will use.
