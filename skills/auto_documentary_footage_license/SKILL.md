---
name: auto_documentary_footage_license
description: "Find, verify, reframe and license-check footage for the auto-documentary-video project, and use it for its footage discovery, visual matching or crop stages."
---

# Auto Documentary Footage and Licence

> **Salinan tertanam di repo.** Versi kerja asisten ada di workspace `~/workspace/custom-skills/`; file ini ditanam di repo agar proyek membawa sendiri skill set-nya. Isi dipertahankan dari versi workspace.

## Plan the search

- Build footage queries in short subject-preserving layers with synonym variants, because the source catalogues combine every term in a query.

- Retry a shorter query when the full query returns nothing, and keep the scene subject in every variant.

- Rank a candidate that names the exact subject above one that only names its broad category.

- Prefer native 9:16 footage, then open archives such as Wikimedia Commons, Internet Archive and NASA, and keep Coverr as a native vertical source only.

- Keep Pexels and Pixabay disabled unless the user or the workflow environment explicitly enables them.

## Verify before approval

- Confirm the real file with ffprobe after download, including display rotation, and never trust catalogue dimensions alone.

- Send partly matching candidates to the visual verification model instead of discarding or approving them on metadata alone.

- Respect each vision provider's image limit when batching sampled frames, and merge results back by frame index and timestamp.

- Keep visual relevance, crop failure and asset approval as separate states, so a technical crop failure never erases a visual pass.

- Approve no clip without a visual verdict, and mark a scene unavailable when every route fails so the labelled code visual fallback can cover it.

## Reframe landscape footage carefully

- Admit only high relevance landscape sources within the project's supported aspect and resolution bounds into the crop path.

- Require an AI crop plan with safe margins and the project's minimum confidence before reframing, and reject excessive pan speed or missing boxes.

- Verify the reframed result with fresh frames before selecting it, and stop reframing when crop vision is unavailable.

## Enforce licence and reuse rules

- Check the licence on the original source page before publication, and never accept a search snippet as proof of a reusable licence.

- Reject NonCommercial, NoDerivatives, fair use and unknown licence material for this commercial workflow.

- Record author, licence and source for every approved clip and still in the copyright report and credits.

- Allow a verified clip to cover at most one other scene under the project's reuse limits, prefer unused clips first, and start a reused clip in its back half with a different shot plan.

## Available connectors

- Use `muse.connector_search` to find other connectors and `muse.skill_search` to find related skills.

- If nothing here fits, look on the web for a maintained API or MCP server and set it up with [Custom Connectors and MCPs](/opt/muse/skills/custom-connector-setup/SKILL.md), or build a custom connector.
