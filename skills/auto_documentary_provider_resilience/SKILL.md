---
name: auto_documentary_provider_resilience
description: "Handle provider quota, failover, readiness and resumable runs in the auto-documentary-video project, and use it for quota router, voice-over provider or recovery work."
---

# Auto Documentary Provider Resilience

> **Salinan tertanam di repo.** Versi kerja asisten ada di workspace `~/workspace/custom-skills/`; file ini ditanam di repo agar proyek membawa sendiri skill set-nya. Isi dipertahankan dari versi workspace.

## Route by capability and quota

- Route work through the project's quota router by declared capability, separating text generation, visual verification and crop planning per provider.

- Classify each failure before reacting, separating per-minute rate limits, spent period quota, invalid credentials, unacceptable payloads and provider outages.

- Wait for an advertised reset on a rate limit, park a pool on spent quota, and never retry a payload a provider has rejected as unacceptable.

- Give each job its own attempt budget and report circuit status and capacity without exposing any credential.

## Prove readiness with a real probe

- Run the visual readiness preflight at production start and reuse its measurements at the footage stage.

- Probe each route with a real minimal request instead of treating an existing secret as proof that a route works.

- Block routes whose measured remaining allowance is below the project's minimum quota ratio, and record the blocked reason in the pipeline state.

- Check a configured model slug against the provider's live catalogue at readiness instead of trusting it from memory.

## Handle outages without faking a pass

- Treat a reasoned rejection from a vision model as a rejection that keeps the route usable, and count only empty answers, refusals, timeouts and HTTP failures as route unavailability.

- Isolate a scene whose every verifier failed, mark the outage in its state, and leave it to the labelled fallback instead of approving unverified footage.

- Stop searching after the project's consecutive outage streak limit, and reset the streak after a successful verification.

- Keep failure diagnostics in `failure_report.json` with outage policy, code visual share and zero verdict counts, so a failed run can be reviewed without the Actions log.

## Keep voice-over and runs resumable

- Resolve the Speechify narrator by configured name before a pinned voice id, rotate past a rejected voice id, and never fall back to a different narrator silently.

- Stop on a Speechify failure when it is configured, and use Edge TTS only in the project's documented fallback conditions.

- Record the actual provider, voice, model, language and sentence durations in `voiceover_manifest.json`.

- Resume an interrupted production from the existing checkpoint and manifest state, and verify what already completed before repeating any provider call.

## Available connectors

- Use `muse.connector_search` to find other connectors and `muse.skill_search` to find related skills.

- If nothing here fits, look on the web for a maintained API or MCP server and set it up with [Custom Connectors and MCPs](/opt/muse/skills/custom-connector-setup/SKILL.md), or build a custom connector.
