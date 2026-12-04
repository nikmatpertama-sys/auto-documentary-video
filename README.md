# Auto Documentary Video — MM7

Automated vertical documentary generator for Facebook Reels. It researches a
 topic, writes a grounded English documentary script of whatever length the story
 needs, ends it with a spoken follow + comment call to action, fact-checks
 its claims, searches and visually verifies real-world footage, generates a
 voice-over and reference-style subtitles, mixes a royalty-free music bed and
 sound design, renders a 1080x1920 video that ends with the narration, and gates
 the result through a final quality-control report.

Production line:

```
TOPIC -> RESEARCH -> SCRIPT -> FACT-CHECK -> FOOTAGE SEARCH -> VISUAL MATCHING
      -> VOICE-OVER -> EDITING -> AUDIO MIX -> RENDER -> QUALITY CONTROL
```

MM6 details are documented in [`MM6_RELEASE_NOTES.md`](MM6_RELEASE_NOTES.md);
the MM7 production-failure fixes are in
[`MM7_RELEASE_NOTES.md`](MM7_RELEASE_NOTES.md).

## Project skills

The operational knowledge for working on this pipeline — research and
fact-check discipline, footage licensing, editing and QC gates, visual
audit of finished renders, query craft, audio post, colour grading and the
yt-dlp adapter — is planted in [`skills/`](skills/README.md) as a curated
set of instruction documents, one folder per skill. See
[`skills/README.md`](skills/README.md) for the index and the curation
rules.

## MM20 — two-phase pipeline with a human checkpoint

MM20 restructures production around the operator. The monolith flow above
still exists as the legacy `full` mode; the default flow is now two phases
with a human edit in between, driven by the GitHub Actions `mode` input
(`script` / `produce` / `full`).

**Fase A — script (`mm20_script.py`, mode `script`).**
Topic → research → a draft written to the operator's own master prompt
([`SCRIPTWRITER_MASTER_PROMPT.md`](SCRIPTWRITER_MASTER_PROMPT.md)): a
"What if…" hook, at most 250 words including the hook and the exact closing
comment CTA (*"What would you like to discover next? Let us know in the
comments!"*), facts marked in the edit layer (**bold** = common fact,
**bold+underlined** = surprising fact), a MOOD word, per-sentence sources,
and a sentence-by-sentence visual plan. The draft's claims are fact-checked
with the same claim verifier the monolith uses, and the run stops at the
checkpoint: `draft_for_chat.md` (the text the operator edits — their own
jokes, pantun, signature) plus `draft_package.json` and the clean script.

**Fase B — produce (`mm20_produce.py`, mode `produce`).**
The operator commits the approved inputs under `mm20_input/`
(`final_script.txt` required; `draft_package.json`, a voiceover recording
and `chapters.json` optional) and dispatches mode `produce`. Fase B never
rewrites the approved text.

- **Voice-over.** The operator's own recording when supplied — transcribed
  with Groq Whisper purely to align sentence timing; the script text, not
  the transcript, is subtitled. Without a recording, Speechify-first /
  Edge-fallback TTS under the monolith's fail-closed policy.
- **Visual unit = the sentence.** Consecutive sentences that share one
  visual need form a group; footage is searched per group through the
  monolith's discovery, vision-verification and licence gates. Fallback
  ladder per group: exact footage → generic on-topic footage → a real,
  licensed, vision-verified still (Ken Burns) → sharing the neighbour
  group's clip. **Code-generated visuals are banned as filler** — Fase B
  never calls the code-visual fallback and refuses to render one.
- **Hook.** The film opens on its highest-confidence approved clip under
  the opening question (overlay text + VO), not on a text card.
- **Subtitles in the safe zone.** 1–2 lines synced to the VO, positioned
  clear of the bottom 30% of the frame (FB/YT app shell) and the right
  action rail; the geometry is computed in `mm20_produce.py` and enforced
  by QC. Micro-chapter titles from `chapters.json` overlay the footage in
  the same zone; a closing plate lists the research sources. No channel
  watermark, no playlist CTA.
- **Music by MOOD.** A licence-verified track bundled in
  [`assets/music`](assets/music/LICENSES.md) is looped as the bed with the
  usual ducking; SFX (whooshes at cuts, hook impact) come from the
  existing sound-design stage.
- **QC.** All monolith gates stay fail-closed; MM20 adds sentence-level
  gates to `qc_report.json` (`mm20` key): share of sentences on moving
  footage (target ≥ 70%, below → honestly `degraded`), per-sentence
  relevance, subtitle safe-zone, zero code visuals, sources plate present.
  The CTA check validates the operator's exact comment CTA instead of the
  legacy playlist rule (the monolith default is unchanged).

One format contract to know: the render stage keeps the monolith's
70-second minimum film length, so a final script whose voice-over is
shorter stops with a clear error rather than shipping a short film.

## MM11 — the film is edited, not concatenated

A delivered run looked like raw footage with narration on top: one static clip
per scene, hard joins between clips of different aspect ratios, a clip that
restarted from its first frame, and a closing CTA that could be heard twice.
`editor.py` replaces that concatenation with an edit.

- **Shot planning** (`editor.plan_shots`, `edit_plan.json`): a scene is cut into
  1–5 shots of about 2.4 s (`EDIT_SHOT_SECONDS`), each starting at a different
  point of its clip. Consecutive shots alternate shot size (a 6 % punch-in) and
  a camera move — push in, pull out, pan left/right, drift — so the picture is
  never a frozen frame for six seconds. The first shot of the film is always a
  push in, and a reused clip starts on a different frame with a different move.
- **A short clip is slowed, never looped.** When the approved clip is shorter
  than its shot, its playback is ramped down (to 0.35x at most) instead of being
  restarted from its first frame inside the shot.
- **One aspect treatment per film.** Every shot fills 1080x1920: landscape
  footage is covered (subject-biased when a verified crop plan exists), and a
  picture genuinely wider than 9:16 — or a credited still, which the old code
  shadowed from its own render branch — is shown whole on a soft blurred fill of
  itself. No black bars, no 16:9/9:16 mix. The legacy straight-cut renderer
  keeps the dark plate documented in MM10; `CINEMATIC_EDIT=0` selects it.
- **Real cutting grammar.** Shots inside a scene are hard cuts; scene changes
  are a 0.30 s cross-fade (`EDIT_TRANSITION_SECONDS`) whose overlap is added to
  the picture, so scene *k* still starts exactly at its narration time. One
  grade (`eq` + gentle unsharp) is applied to the assembled master so every
  source looks like it belongs to the same film.
- **The CTA is spoken once.** `script_cta.dedupe_narration` removes sentences
  that would be recorded twice before the CTA rule runs, and
  `verify_cta_in_voiceover` now fails the run when the script repeats a line,
  when the playlist CTA appears more than once, or when the generated
  voice-over speaks the same sentence twice. This is the audio defect that made
  the closing line sound doubled.

Switches: `CINEMATIC_EDIT` (default `true`; `false` restores the old renderer),
`EDIT_SHOT_SECONDS` (default `2.4`), `EDIT_TRANSITION_SECONDS` (default `0.30`).
`edit_plan.json` records every shot, its source, in-point, speed, camera move,
fill mode and transition for audit and re-render.

**A verifier outage no longer cancels the film.** `MAX_CODE_VISUAL_SHARE` (60 %)
still stops a film that is mostly diagrams when the footage stage *could* judge
candidates, because a documentary without its subject is not a documentary. The
one exception is a documented outage: when `isolate_scene` recorded that every
visual route failed for a scene, no clip was approved *or* rejected on its
merits, so `enforce_code_visual_share` assembles the film anyway and marks it
`degraded` (with the scene list and the reason) in `code_visual_share`, the stage
report and the run log instead of failing at the last gate with nothing
delivered. Real footage is still never approved without an AI verdict.

## MM12 — captions spell the narration, footage never repeats

A delivered film still had two defects: the same footage appeared scene after
scene, and burned-in subtitles read differently from the words being spoken.

- **Captions are the script.** Subtitle text used to be assembled from the TTS
  provider's word marks, and that text is not reliable: it can drop the closing
  punctuation, change casing, or split/merge a word. `caption_words_for_sentence`
  now keeps the narration sentence's own words and uses the marks for timing
  only; when the mark count does not match the sentence, the timing is
  redistributed word by word over the sentence's measured audio length. The
  caption therefore always reads exactly what was said, punctuation included.
- **A verified clip may cover at most one other scene**
  (`MAX_FOOTAGE_REUSE_PER_CLIP`), and only when it is at least
  `MIN_REUSE_CLIP_SECONDS` (5s) long. `footage_reuse_allowed` refuses the same
  clip a second time, and unused clips are preferred, so the related-scene
  fallback can no longer turn one archive clip into half the film.
- **A reused clip starts in its back half.** `plan_shots` gives a scene marked
  `reused_footage_from_scene` shot in-points past the middle of the clip, and its
  in-point de-duplication no longer wraps back to the clip's first frames. Even
  the one permitted repeat is a genuinely different shot.

`qc_report.json` still lists every reused scene under
`no_reused_footage_between_scenes` for audit.

## Plan generation survives a reasoning model

A run aborted in four minutes with "All configured AI providers failed" at plan
generation. The Groq route (`openai/gpt-oss-120b`) is a reasoning model: its
private thinking is billed against the same completion budget as the answer, so
the plan JSON arrived cut off mid-sentence (`finish_reason: "length"`) and every
fallback route was unavailable at that moment.

- **Short thinking, complete answer.** A reasoning model (`gpt-oss`, `deepseek-r`,
  `-thinking`, `qwq`, `nemotron`, …) is asked for `reasoning_effort: "low"`, so
  the 6000-token reply budget is spent on the JSON instead of on the thinking.
- **A cut-off reply is retried once.** When `finish_reason` is `length`, the same
  route is asked again with an explicit "return the complete object, shorter"
  instruction. An answer that was merely bad still fails immediately; only a
  truncated one is retried.
- **One odd sentence no longer rejects the plan.** `assign_scene_sentence_ranges`
  places a scene it cannot match word for word by the sentences that scene
  actually spells out, instead of aborting with "not an exact consecutive
  passage from the script".

## MM7 — production failure fixes

- **Research relevance:** search hits are scored before use. A hit whose *title*
  does not share a topic word is rejected, so "siklus kehidupan semut" no longer
  researches the topic from "Ekosistem" or "Rayap". The topic's own language is
  searched first and its article's Wikipedia language links supply the matching
  English/Indonesian counterpart (`research.json` also records rejected hits).
- **Fact-checking:** claims are identified semantically (a model lists the
  factual statements) with a declarative-sentence fallback. Every claim must
  carry a verdict *and* evidence, and a run with fewer than three checked claims
  fails instead of reporting PASS.
- **Footage discovery:** queries are planned in short, subject-preserving layers
  with synonym variants; every provider retries a shorter query when the full
  one returns nothing (all these APIs AND their terms). Wikimedia Commons uses
  `videoinfo` for real durations and English categories, and candidates whose
  metadata only partly names the subject are sent to the visual model instead of
  being discarded. A new `Web Search` source follows indexed pages to their
  embedded `og:video`/`<video>`/`.mp4` sources, but only when the page states a
  reusable licence.
- **Ranking:** naming the exact subject outranks naming its broad category, so an
  ant colony clip wins over a generic "insect on a leaf" clip.

## MM8 Tahap 1 — production reliability & API resilience

Built from the `logs_124930757418` failure: seven candidates passed visual
verification at 0.95, then the crop planner sent six images to Groq and got HTTP
400 ("maximum of 3 images per request"). That request-shape error disabled the
provider and the run ended in `VisionVerificationError` while OpenRouter and
Cloudflare were out of quota.

- **Crop planning respects each provider's image limit.** The six sampled frames
  are split into batches sized per provider (Groq 3, OpenRouter 4, Gemini 6) and
  merged back using the original frame index, timestamp and normalised box. The
  merged path must pass a continuity check (subject centre jump, box-width jump,
  pan rate); if it does not, one representative frame's position is held instead.
  A request that is known to exceed the model's limit is never sent.
- **Visual relevance and framing are separate states.** `visual_verified`,
  `crop_failed_api`, `crop_invalid`, `reframe_ready`, `asset_approved` and
  `visual_rejected` are recorded per scene (`visual_status`, `crop_status`,
  `asset_status`, `crop_failure`). A technical crop failure no longer erases a
  visual PASS: the verified clip is kept and rendered as the whole frame
  (`WHOLE_FRAME_FIT_ON_CROP_FAILURE=true`). Only the planner's own judgement that
  the content cannot be framed is treated as a visual rejection.
- **Quota router distinguishes failure kinds.** `classify_failure()` separates a
  per-minute rate limit (wait for the advertised reset), a spent daily/period
  quota (park the pool until its reset, or for the run when none is published),
  an invalid credential, an unacceptable payload (never retried), and a provider
  outage. Each pool reports `circuit_status()` (`closed`/`open`/`half_open`) and
  `capacity_report()` without exposing any credential.
- **Provider orchestration is capability based.** `text_generation`,
  `visual_verification` and `crop_planning` are declared per provider
  (`PROVIDER_JOB_CAPABILITIES`); the Cloudflare 11B vision model is a verifier
  only. Each job has its own attempt budget (`RESEARCH_ROUTE_ATTEMPTS`,
  `SCRIPT_GENERATION_ROUTE_ATTEMPTS`, `FACT_CHECKING_ROUTE_ATTEMPTS`,
  `VISION_MAX_ROUTE_ATTEMPTS`, `CROP_MAX_ROUTE_ATTEMPTS`) and
  `visual_readiness_preflight()` runs at production start and again at the
  footage stage. A route that is only cooling down is waited for inside the
  existing failover budget; the stage stops with a resumable status only when no
  route can recover within it, instead of skipping visual verification.

## MM8 Tahap 4 — code visuals, centralized timeline & final QC

A scene that finishes footage discovery without an approved clip is now covered
by a documented, deterministic code-generated visual instead of stopping the run
(or substituting an unrelated clip). Real footage always wins: the planning
layer only runs for scenes with no usable, licensed, visually verified media.

Priority order (`visual_fallback.PRIORITY_TIERS`, also written to
`visual_plan.json`): real footage -> archive/documentation -> data visualisation
-> explainer animation -> clearly labelled reconstruction illustration.

- **Components** (`code_visuals.py`): animated timeline, location map, mechanism
diagram, scientific/biological explainer, statistics chart, before/after
comparison, infographic, conceptual simulation and process/structure diagram.
Each takes a structured spec, visual parameters and a duration, and animates
only content that exists in the narration. Numbers and years are read from the
narration; nothing is invented.
- **Determinism:** every frame is a pure function of the spec, the frame index
and the fixed seed (`DEFAULT_SEED`), so identical input renders identical frames
and a single frame can be rendered on its own. Rendering writes raw RGB frames
into FFmpeg/libx264 at the project's 1080x1920/30 fps, so a code visual is a
normal scene segment in the same edit and mix. Pillow is the only added
dependency (declared in `requirements.txt`).
- **Disclosure:** a generated visual is never presented as archive footage. The
frame carries an on-screen label ("Illustrative visual - not archive footage",
and map/simulation variants), and the scene's `code_visual_documentation`
records type, purpose, data source, rendering parameters, generator module and
component version, timing, and the illustrative/reconstruction flag. Rendering
refuses an undocumented or undisclosed visual.
- **Timeline** (`timeline.py`, `timeline.json`): one record of footage scenes,
code visuals, voice-over sentences, subtitle events, music bed, sound effects,
transitions and scene durations. `retime_scene` moves every later element with
the changed scene so subtitles and voice-over stay in sync; `validate_timeline`
reports gaps, missing sources, out-of-order scenes and duration drift.
- **Final QC** (`qc.py`): samples one frame every 1.5 s
(`QC_SAMPLE_INTERVAL_SECONDS`, 0.5-3.0) plus frames at scene starts/ends, writes
`output/qc_contact_sheet.jpg` and `output/qc_key_frames.jpg`, and adds checks for
black/empty frames, repeated frames, pixel aspect ratio, codec/pixel format,
full-file decode errors, audio track length, unplanned silence, timeline
consistency, render-vs-timeline duration, and code-visual documentation and
disclosure. `qc_report.json` stores the sample review, container details,
decoded errors, silence windows and the timeline verdict.

Switches: `ENABLE_CODE_VISUALS` (default `true`) and
`ALLOW_RECONSTRUCTION_VISUALS` (default `true`; set `false` to forbid the
labelled-reconstruction tier). Scene failures are isolated: when every candidate
for a scene is rejected (licence or visual verification) the scene is marked
`unavailable` and the fallback stage may cover it with a labelled code visual;
with `ENABLE_CODE_VISUALS=false` the original hard failure is restored. A scene
left with no footage and no permitted visual stops the run before rendering
instead of shipping a blank or unrelated cut. See
[`TAHAP4_FINAL_REPORT.md`](TAHAP4_FINAL_REPORT.md) for the audit, test counts
and the failure/recovery simulations.

## MM10 — channel upgrade (narrator, CTA, framing, stills)

- **Narrator by name.** `SPEECHIFY_VOICE_NAME` (default `keenan`) resolves the
  narrator from the live Speechify catalogue and is tried before a pinned
  `SPEECHIFY_VOICE_ID`. When the catalogue cannot be read, the documented id
  spellings (`keenan_32`, `keenan`, `keenan-simba-english`) are tried in order
  and the speech endpoint rotates past a rejected id, so the run never falls
  back to a different narrator silently.
- **Playlist CTA.** The closing spoken line is now a playlist invitation
  ("Check out our playlist The Bigger Picture in 1 Minute ..."), defined in
  `script_cta.py`. A follow/comment request is no longer a valid CTA for the
  scriptwriter, the voice-over check or the final QC.
- **Dark letterbox, never a blur.** A 16:9 clip shown uncropped on the 9:16
  canvas keeps every pixel on a dark plate (`WHOLE_FRAME_BACKGROUND`, default
  `0x0B0B0D`) instead of a blurred copy of itself.
- **Macro-first footage for small subjects.** When the scene is about ants,
  bees, insects or another tiny subject (`SMALL_SUBJECT_PATTERN`), a `macro
  close up` query variant is searched first and macro/close-up candidates are
  ranked ahead of wide shots.
- **Credited reference stills instead of unclear diagrams.** A scene that would
  become a generated infographic first searches Wikimedia Commons and Openverse
  for a commercially reusable picture (`reference_media.py`), verifies it with
  the same vision gate as footage, keeps its author/licence/source, and renders
  it as a slow push-in. Only when no picture passes does the documented code
  visual remain. Licences with NonCommercial, NoDerivatives, fair use or an
  unknown status are rejected.
- **Cinematic finish.** Generated visuals stop above the caption band, captions
  sit at `MarginV=320-330`, and the final cut fades up from black and out at the
  end.
- **Outage handling.** A candidate whose frames the verifier rejected is a
  rejected clip, not a provider outage: remaining scenes keep searching unless
  no visual route is warm and the streak limit is reached.

## MM8 Tahap 5 — verifier outages, real readiness and the visual-mix cap

Run `46260001196` stopped with `Visual verification cannot continue after
automatic provider failover.` Three things produced that outcome, and each is
now handled explicitly.

- **A verdict of confidence 0.00 is a rejection, not an outage.** When a model
  answers `relevant=false` *and* describes what it saw in the frames, the clip is
  rejected and the route stays usable; the run continues with the next candidate.
  Only an empty answer, a refusal/echo of the instructions (six-word shingle
  overlap with the prompt), a timeout or an HTTP failure counts as the route
  being unavailable. Counts are kept per route in `VISION_ZERO_VERDICTS` and
  printed with the footage summary.
- **A positive verdict is not discarded for a copied 0.00.** The Cloudflare 11B
  model copies the example number out of its instructions, so the JSON template
  now shows a realistic `0.9` and `relevant=true` with `0.00` is promoted to
  `VISION_MIN_CONFIDENCE`; `relevant=false` with a description is still a
  rejection. Without this, a run whose only live route is Cloudflare rejected
  every clip and stopped on `MAX_CODE_VISUAL_SHARE`.
- **`VISION_OUTAGE_POLICY`** (default `isolate_scene` when `ENABLE_CODE_VISUALS`
  is on, `fail` otherwise). With `isolate_scene`, a scene whose every verifier
  failed is marked `unavailable`, records `visual_verification_outage` and
  `verification_unavailable`, and is left to the documented fallback (Tahap 4
  tiers) instead of ending the run. No clip is ever approved without a verdict:
  the scene either gets a labelled code visual or the run stops before rendering.
  After two consecutive outages the remaining scenes skip the search entirely
  (`VISION_OUTAGE_STREAK_LIMIT`), so a dead stack does not burn the footage
  budget on unanswerable calls; a successful verification resets the streak.
  With `VISION_OUTAGE_POLICY=fail` the old fatal behaviour is restored.
- **`MAX_CODE_VISUAL_SHARE`** (default `0.6`). After the fallback stage,
  `enforce_code_visual_share` counts footage scenes and generated visuals. A film
  whose scenes are more than 60% generated stops the run rather than shipping a
  documentary that is mostly diagrams. Real footage that qualified is never
  replaced to satisfy the ratio; the measured mix is recorded in
  `PIPELINE_STATE["code_visual_share"]` and printed.
- **Real readiness, twice.** `visual_readiness_preflight` no longer treats an
  existing secret as a usable route. At production start (`probe=True`, gated by
  `VISUAL_READINESS_PROBE`, default `true`) it makes one real request per route:
  a one-token Groq completion, an OpenRouter `/api/v1/key` call plus a catalogue
  lookup for the configured model, a `GET /v1beta/models/{model}` for Gemini, and
  `/ai/models/search` for Cloudflare. A dead key, a removed model slug (the old
  `inclusionai/ling-3.2-flash:free` answered 404 for every candidate) or a spent
  allowance is found before research, script and fact-checking spend quota.
  Routes whose measured remaining allowance is below
  `VISUAL_READINESS_MIN_QUOTA_RATIO` (default `0.02`, i.e. 2%) are blocked. The
  footage stage reuses those measurements without probing again, and every
  blocked reason is printed and stored under `PIPELINE_STATE["visual_readiness"]`.
- **Diagnostics.** `failure_report.json` now carries `visual_outage`,
  `visual_outage_policy`, `code_visual_share`, `max_code_visual_share` and
  `visual_zero_verdicts`. The CI job publishes `timeline.json`,
  `visual_plan.json`, `output/qc_contact_sheet.jpg`, `output/qc_key_frames.jpg`
  and `output/scene_manifest.json` alongside the existing reports, so a failed or
  finished run can be reviewed without the Actions log.
- **OpenRouter fallback model** is `google/gemma-4-31b-it:free`; the previous
  `inclusionai/ling-3.2-flash:free` slug has been removed from OpenRouter and
  answered 404. Any configured slug is checked against the live catalogue at
  readiness rather than trusted from memory.

## MM6 — reference-style production stages

- **Language:** English (`SCRIPT_LANGUAGE=en`) is the project default, narrated
  with `en-US-GuyNeural`; `SCRIPT_LANGUAGE=id` switches the script, captions and
  voice to Bahasa Indonesia (`id-ID-ArdiNeural`). Captions, hook and vocabulary
  checks follow the same setting.
- **Research:** `research.py` reads the public Wikipedia API (no key) and stores
  the evidence, URLs and licences in `research.json`.
- **Fact-checking:** claims are identified per sentence (semantically in MM7),
  verified against the research brief, repaired once when needed, and a
  surviving contradiction stops the run (`fact_check.json`).
- **Duration:** the measured voice-over decides the video length. If it is under
  70 seconds the script is deepened or the delivery is slowed naturally and the
  VO regenerated; silence padding is never used.
- **Presentation:** bold centred uppercase subtitles with `MarginV=420` (above
  the Reels UI), an ASS-based opening hook, bundled DejaVu fonts (`fonts/`), a
  locally synthesised music bed ducked under the narration, and procedural
  whoosh/impact sound design. No third-party audio is downloaded.
- **Quality control:** `qc_report.json` verifies resolution, duration, VO
  alignment, audio level/clipping, black gaps, captions, word count, scene count
  and footage reuse after the render.
- **Asset documentation:** `copyright_report.json` records the licence and
  provenance of every clip, the voice provider, the generated audio and the font.

## Master scriptwriter prompt

`SCRIPTWRITER_MASTER_PROMPT.md` remains the single source of truth for the generator's professional documentary scriptwriter role. `main.py` loads it at runtime through `documentary_prompt()`. The prompt enforces factual discipline, a story-driven scene count (4–12 scenes, normally 6–10, never padded to a quota), a narration with no word minimum or maximum (the measured 70-second voice-over is the only length rule), a mandatory closing follow + comment CTA, and practical footage queries. Its claim-by-claim audit is part of the same prompt; it does not create a second independent fact-check API call.

## Footage discovery — MM5 (MM4 source retained)

The active footage search retains the MM4 Coverr integration (when `COVERR_API_KEY` is configured), Internet Archive, Wikimedia Commons, NASA, Web Search (page-embedded reusable video) and Google Search for directly indexed reusable video files. MM7 adds layered query planning, provider-side query relaxation and synonym bridging, because these catalogs AND every term in a query and a natural-language scene description used to return no hits at all. Coverr is queried only for the primary scene query and one targeted retry, using `is_vertical:true`, `is_premium:false`, and `is_ai_generated:false`; catalog aspect ratios other than 9:16 are discarded before download, and `ffprobe` must still confirm the actual downloaded file is native 9:16. Coverr remains a native-vertical source; MM5's landscape reframing applies to other eligible high-relevance candidates only after separate AI crop planning and post-crop visual verification. This uses Coverr's official REST API rather than scraping its website. The open archives are preferred when candidates are similarly relevant; Google Search is a discovery index, not a video host. Ordinary YouTube/social pages are not scraped or downloaded. Google HTML results can be rate-limited or changed, so its candidates are ranked behind comparable archive results.

Coverr is optional: the workflow already maps `COVERR_API_KEY` from GitHub Actions secrets. If the secret is blank or unavailable, Coverr is skipped and all previous sources continue normally. Coverr's current license (updated 2026-11-04) allows commercial use of stock library footage, while the free Demo API tier requires attribution to Coverr and the creator; the retained MM4 integration adds that attribution to `credits.txt`. The API's documented Demo allowance is 50 requests/hour, so the integration caps its own Coverr searches at 18 per run and caches results. It excludes premium/watermarked and AI-generated library clips. See the [Coverr API video filters](https://coverr.co/api/docs/videos), [API rate limits](https://coverr.co/api/docs/start), and [current Coverr license](https://coverr.co/license/).

Pixabay remains **disabled by default** because its catalog was repeatedly too limited or mismatched for this project. It can only be enabled intentionally with `ENABLE_PIXABAY_FALLBACK=true` in the workflow environment, and its API key. MM7.4 enables Pixabay in `render.yml` (its key is configured, and the visual gate still reviews every clip). Text providers are Groq, OpenRouter, Gemini and Cloudflare Workers AI, selected by the quota-aware router.

MM4 adds an API-backed vertical-footage source:
- Uses the existing `COVERR_API_KEY` workflow secret and official Coverr search API, with free/non-premium, authentic (non-AI), vertical filters.
- Requires Coverr's catalog ratio to be 9:16 when present, then keeps the shared FFprobe check as the final truth. The existing mandatory visual verification remains unchanged.
- Limits Coverr to at most two targeted requests per scene and 18 per running job, observes the shared source cooldown/cache system, and writes free-Demo API attribution into `credits.txt`.
- Does not enable Pexels or Pixabay. Coverr candidates still must be native 9:16; MM5's separate landscape crop path does not change Coverr's source filters.


## MM5 — adaptive downloads and AI-verified vertical reframing

MM5 is built directly from MM4, so the Coverr source, its API filters, shared cooldown/cache integration, free-Demo attribution, and existing source priority are all retained.

- **Adaptive download budgets:** ordinary candidates keep the 180 MB limit; candidates scoring at least 0.72 may use up to 650 MB, and candidates scoring at least 0.86 may use up to 900 MB. Known file sizes are checked before transfer where the provider exposes them.
- **Streaming and resume:** footage downloads are streamed in 1 MiB chunks; interrupted transfers make a bounded HTTP Range resume attempt when supported. A 15-minute time budget and 1.5 GB free-disk reserve protect the runner. Servers that do not support Range are safely restarted rather than having duplicate bytes appended.
- **Native portrait remains preferred:** Coverr is still searched with its native vertical/free/non-AI filters and its downloaded files must pass the actual FFprobe check. Any suitable native 9:16 candidate remains preferred over a crop-dependent landscape candidate.
- **Landscape eligibility:** only high-relevance downloaded landscape sources with a display aspect between 1.18 and 2.40 and at least 640 px on the short side may enter the reframing path. Square, non-9:16 portrait, low-resolution and unsupported sources are rejected.
- **AI crop planning:** Gemini, Groq or OpenRouter vision reviews six timestamped frames and returns subject/composition boxes. Every required box must fit within a 9:16 crop with safety margins and confidence of at least 0.55. Excessive pan speed, missing boxes or uncertain composition rejects the candidate. Each provider/model receives at most the number of images it accepts in one request (`GROQ_VISION_MAX_IMAGES`=3, `OPENROUTER_VISION_MAX_IMAGES`=4, `GEMINI_VISION_MAX_IMAGES`=6), so six samples are sent as batches and merged back onto their original frame indices and timestamps before the trajectory is accepted.
- **Dynamic subject tracking:** a smoothed FFmpeg crop follows the AI-provided horizontal tracking path. The path loops safely if a short source clip is repeated to fill a longer scene.
- **Post-crop verification:** three frames from the proposed reframed view are sent through the normal visual verifier. A landscape candidate is selected only if the cropped result remains relevant; otherwise it is rejected and discovery continues.
- **Fail-closed behavior:** if multi-frame crop vision is unavailable, landscape candidates are not reframed. Native 9:16 candidates can still proceed through the regular visual-verification path.
- **Preserved constraints:** Pixabay/Pexels remain disabled, Coverr stays a native-vertical source, scene relevance and license checks remain in force, and no landscape is accepted merely by scaling or padding.

The MM4 workflow template already maps `COVERR_API_KEY`, includes the FFmpeg runtime and runs `python -m unittest discover -v`. The ZIP extractor intentionally preserves the permanent `.github` workflow already installed in the repository; this MM5 upgrade introduces no new secret or required YML change. The combined local suite contains 87 unit/integration tests. Local tests use mocked provider replies and synthetic media; they do not constitute a live Coverr, Gemini, Groq, OpenRouter or archive download test.

MM1 adds four footage-intelligence improvements:
- Intent-aware ranking separates title, tags, descriptive metadata, scene subject, requested action, and camera viewpoint. A title/tag match weighs more than an incidental word buried in a long description.
- Strong off-topic contexts such as military training, urban traffic, industrial scenes, sports, and agriculture are filtered when they are not part of the scene intent.
- Generic forest/tree metadata is never treated as proof of a rainforest match; it may enter the relaxed AI-gated queue only when the request still has enough supporting context, and it cannot satisfy a missing mandatory shot-type anchor by itself.
- If the first candidate batch is exhausted, one bounded second search wave creates up to four subject-preserving queries informed by the visual-review rejection reason and checks at most twelve additional candidates.

With the default `FOOTAGE_VISION_REQUIRED=true`, every selected clip must produce a verified 9:16 result and pass minimum resolution/duration, metadata relevance, and visual-AI checks. Native 9:16 remains the first choice. MM2 fixes one false-negative in discovery: catalog width/height values can describe encoded dimensions without exposing the file's 90-degree display rotation. The search stage uses catalog dimensions only for a low-resolution precheck and a positive portrait-ranking hint; it defers the final aspect-ratio decision until the actual downloaded file is inspected by `ffprobe_video_info()`, which applies display rotation and sample-aspect-ratio metadata. MM5 can additionally consider high-relevance landscape sources only when the downloaded source is within its supported resolution/aspect bounds, an AI crop planner confirms the full scene-critical content fits a moving 9:16 window, and a separate post-crop visual verification passes. Square, 4:5, unsupported landscape, low-resolution, low-confidence, or crop-unsafe sources remain rejected. The pipeline remains fail-closed: it does not lower the visual confidence threshold or silently substitute unrelated footage. Metadata-only selection is possible only when the operator explicitly disables required visual verification; landscape reframing is unavailable in that mode. Wikimedia 429s trigger a persistent timed cooldown instead of short repeat requests; source 5xx/timeouts also cool down temporarily, while downloads use bounded transient retries. License information must be checked against the original source page before publication; Google-indexed license snippets are not a substitute for the source's actual terms.

`footage.py` is retained as a harmless legacy compatibility shim; it no longer contains the old hard-coded Pixabay downloader and is not part of the active `render.py` → `main.py` pipeline.

## Automatic Markdown cleanup — carried forward from 10.21

`main.py` removes generated upgrade notes and validation-report Markdown files from the local project workspace at startup and after success or failure. Version 10.21 adds `persist_generated_markdown.py`, which stages and commits only those matching tracked files that are already gone from the workspace. The supplied `render.yml` calls it after artifact upload even when video generation fails. MM3 also uses that same step to persist the small, non-secret source cooldown state. The archive also carries an optional `.github/workflows/cleanup-generated-markdown.yml` template for users who want cleanup on ordinary pushes; it is not active in a branch unless copied there manually. `README.md`, `SCRIPTWRITER_MASTER_PROMPT.md`, unrelated documentation, and unrelated staged changes are protected.

**Workflow note:** the ZIP-upgrade workflow intentionally preserves the repository's `.github` directory instead of replacing workflows from a project ZIP. On the current `main` branch, the permanent `render.yml` already calls `persist_generated_markdown.py` after artifact upload (with `if: always()`), so generated Markdown deletions are persisted after both successful and failed video runs. The separate cleanup workflow template is optional and only needed for cleanup on ordinary pushes; it is not required for the video-run cleanup path. A local run of `main.py` deletes files from the extracted working directory; it does not rewrite the original ZIP archive or push changes to GitHub by itself.

## GitHub Actions workflow preservation

The archive contains a snapshot of `.github/workflows/render.yml` for reference and local setup. The automated ZIP installer deliberately skips the `.github` directory so it cannot overwrite the repository's permanent workflow. The cleanup template is optional; the active render workflow already persists cleanup after video runs. Keep the repository's existing render workflow unchanged; MM3 uses the already-present always-run persistence step to save the small source cooldown state file.

## Required GitHub Secrets

Add one or more AI provider credentials. The pipeline automatically discovers numbered keys such as `GROQ_API_KEY`, `GROQ_API_KEY_1`, `GROQ_API_KEY_2`; the same convention works for `OPENROUTER_API_KEY` and `GEMINI_API_KEY`.

Cloudflare Workers AI supports paired credentials: `CLOUDFLARE_API_TOKEN` + `CLOUDFLARE_ACCOUNT_ID`, and the additional aliases `CF_API_TK1` + `CF_ID1` (or numbered pairs 2, 3, etc.). It is included as an additional text and visual-verification fallback. `PIXABAY_API_KEY` remains an optional footage-source key. Internet Archive, Wikimedia Commons, and NASA searches do not require API keys.

Speechify is the primary voice-over provider when `SPVO_API` is available. It uses the `simba-3.5` model and automatically searches multiple pages of the available male voice catalog for calm/deep/baritone-style metadata. Set `SPEECHIFY_VOICE_ID` to pin a specific voice. A workspace key can be authorised for speech synthesis while `GET /v1/voices` answers `403 insufficient_scope`; in that case the catalog is skipped (the key is not wrong) and the documented, live-verified shared voice `geffen_32` is used, overridable with `SPEECHIFY_FALLBACK_VOICE_ID`. A voice id rejected by the speech endpoint rotates to the next candidate instead of ending the run. The narration uses a lower pitch and restrained pace, with subtle variation for hooks, questions, and the final line. A Speechify failure stops the run instead of silently substituting another engine; Edge TTS is used only when Speechify is not configured, or when `ALLOW_VOICE_FALLBACK=1` is set for a local test. `output/voiceover_manifest.json` records the provider, voice, model, language and every sentence duration that were actually used.

**Important Cloudflare Vision setup:** the default visual model is `@cf/meta/llama-3.2-11b-vision-instruct`. Cloudflare may require a one-time acceptance of the model's Meta license/AUP. The automation does not accept legal terms on the user's behalf. If Cloudflare rejects the first vision request because that model has not been enabled, accept the required terms in the Cloudflare dashboard or through the provider's official flow, then rerun. Cloudflare text generation can still be used separately if enabled.

**GitHub Actions secret mapping:** repository secrets are not automatically injected into Python. Add these mappings to the existing workflow job's `env:` section (preserve all current entries and do not replace your permanent-apply workflow):

```yaml
CLOUDFLARE_API_TOKEN: ${{ secrets.CLOUDFLARE_API_TOKEN }}
CLOUDFLARE_ACCOUNT_ID: ${{ secrets.CLOUDFLARE_ACCOUNT_ID }}
CF_API_TK1: ${{ secrets.CF_API_TK1 }}
CF_ID1: ${{ secrets.CF_ID1 }}
SPVO_API: ${{ secrets.SPVO_API }}
```

Map any numbered backup keys the same way, for example `GROQ_API_KEY_1: ${{ secrets.GROQ_API_KEY_1 }}`. Do not paste secret values into source files, logs, or workflow text.

## Version 10.15 — quota-aware API routing

The provider selector now ranks eligible routes using the strongest quota signal each provider actually exposes. It does not assume every API key has an independent quota, and it never fabricates a percentage for an API that does not expose remaining usage.

- **OpenRouter:** checks `GET https://openrouter.ai/api/v1/key` for each key's finite spend headroom (`limit_remaining / limit`). It also parses `error.metadata.limit_source` from quota responses and routes each limit to its real scope: `openrouter_key_limit` blocks only that key; free-tier RPM blocks all free-model routes sharing the account for the retry window; free-tier daily exhaustion blocks those free-model routes for the rest of the current workflow run; `upstream_provider_shared_pool` cools only that model route; and account credits/in-flight limits apply to the shared account pool. The free-tier request count itself is not guessed when the API does not expose a live remaining value.
- **Groq:** reads the documented `x-ratelimit-remaining-requests`, `x-ratelimit-limit-requests`, `x-ratelimit-remaining-tokens`, and `x-ratelimit-limit-tokens` response headers. The smaller remaining ratio is used. Since Groq limits are organization-scoped, all keys share one pool by default; use distinct `GROQ_QUOTA_GROUP_1`, `GROQ_QUOTA_GROUP_2`, etc. only when keys are known to belong to different organizations.
- **Gemini:** quotas are project-scoped, not key-scoped. Without a project identifier, configured Gemini keys are treated conservatively as one shared unknown project pool. Optional `GEMINI_PROJECT_ID` or `GEMINI_PROJECT_ID_1`, `GEMINI_PROJECT_ID_2`, etc. can identify distinct projects. Quota depletion and retry hints are learned from 429 responses; AI Studio remains the source for live per-project quota dashboards.
- **Cloudflare Workers AI:** token pairs are grouped by their `CLOUDFLARE_ACCOUNT_ID`/`CF_ID` account ID. Account-scoped rate/credit errors cool down the account pool instead of pointlessly rotating another token for the same account. The public inference response does not provide a generally available live remaining-quota percentage.
- **Speechify:** the documented request-rate and concurrency budgets are account-level, not key-level. A 429 follows `Retry-After` and stops repeated calls through other keys in the same account; HTTP 402 marks the account's balance/plan as unavailable and invokes the full-script Edge TTS fallback. The Speechify Console remains the usage view; no per-key remaining-quota endpoint is assumed.
- **Unknown quota:** when a provider has no preflight quota endpoint or has not yet returned useful headers, it is labelled `UNKNOWN` and scheduled with a neutral score plus least-used/least-recently-used balancing. This is a best-available scheduler, not a claim that unknown quotas have a known percentage.
- **Fallback:** before each new planning or footage-verification request, eligible providers are ranked again. Exhausted, unauthorized, or cooling-down quota pools are skipped. Visual verification remains fail-closed if no verifier can complete a valid check.

The quota router prints provider names, measured percentages where available, and explicit `UNKNOWN` labels only. It never prints API-key values. It is in-memory for each GitHub Actions run; the provider's own quota system remains authoritative between runs. OpenRouter keys are assumed to belong to one account by default. When keys belong to different OpenRouter accounts, set `OPENROUTER_QUOTA_GROUP_1`, `OPENROUTER_QUOTA_GROUP_2`, etc. in the workflow `env:` with a distinct label for each account's key slot. Keys from the same account must use the same group label.

## Output

The pipeline runs RESEARCH → SCRIPTWRITING → FACT-CHECKING → VOICE-OVER (Speechify) → FOOTAGE DISCOVERY → DOWNLOAD → AI VISION → RENDERING → FINAL QC. It produces `documentary.mp4`, `plan.json`, `credits.txt`, `timing.json`, `research.json`, `fact_check.json`, `footage_verification.json`, `copyright_report.json`, `qc_report.json`, voice-over/caption/music files (`output/voiceover_manifest.json`, `output/vision/scene_XX/*.jpg`), and diagnostic files (`failure_report.json`, `stage_report.json`, `output/pipeline.log`).

A local end-to-end check that needs no API key is available with
`python tools/local_e2e.py e2e_run` (real Edge TTS, real render and QC; synthetic
vertical clips instead of stock footage).

## Version 10.10 — source-priority enforcement

- Enforces source-tier selection: Internet Archive → Wikimedia Commons → NASA → Pexels → Pixabay.
- Ranks relevance only within each source, so a high Pexels/Pixabay relevance score cannot outrank an available Internet Archive candidate.
- Gives Internet Archive a larger candidate-check budget than each fallback source.
- Retains the existing visual verification and download-failure fallback behavior.
- Keeps the 10.9 single-role scriptwriter master prompt unchanged and loaded at runtime.
- Does not add a second LLM/API request for fact-checking.
- Omits the outdated bundled `render.yml` so the target repository's updated permanent workflow is preserved.

## Version 10.11 — resilient footage recovery and diagnostics

- Adds dedicated alternative searches for field researchers, scientists, humidity measurements, weather stations, and environmental sensors.
- Applies stronger metadata anchors to prevent off-topic NASA Shuttle footage or generic cloud footage from entering field-research verification.
- Retries Wikimedia Commons HTTP 429 responses politely, uses a timed source cooldown, and avoids caching incomplete multi-source searches.
- Applies a minimum 30-second cooldown to rate-limited visual-verification providers before trying that provider again.
- Creates the failure and stage reports expected by the existing workflow, plus a live `output/pipeline.log` capture.
- Does not add Wikipedia as a footage provider because its videos are already found through Wikimedia Commons.

## Version 10.12 — download throttling and sparse-scene recovery

- Handles Wikimedia Commons media-download HTTP 429 separately from the Commons search API. The first throttled download places Commons into a timed cooldown, so the pipeline skips the remaining Commons URLs and continues to NASA and other lower-priority sources rather than wasting attempts on the same blocked host.
- Shares a polite request interval between Commons API searches and Wikimedia media downloads, honors `Retry-After` where supplied, and removes partial files after failed downloads.
- Triggers targeted fallback searches based on the number of candidates that remain selectable after per-source caps, not the raw metadata count. This closes the gap where dozens of metadata hits could hide a shortlist of only a few usable options.
- Expands NASA, Pexels, and Pixabay candidate caps while preserving strict source-tier priority and the overall 26-candidate limit.
- Adds distinct climate-model/data-visualization alternatives alongside field-research and environmental-instrument shots. Each candidate still must pass metadata filtering and visual verification.
- Requires forest/tree metadata for generic forest queries, reducing unrelated candidates that happen to overlap on one weak term.
- Does not weaken visual verification, disable fail-closed behavior, add Wikipedia as a separate footage source, or alter the master scriptwriter prompt.


## Version 10.13 — portrait integrity, visual relevance, and readable overlays

- Requires downloaded source clips to be genuine portrait 9:16 footage (minimum short side 640 px, with a small aspect-ratio tolerance). The check uses `ffprobe` display dimensions and honors 90-degree rotation metadata; landscape, square, 4:5, and other non-9:16 sources are rejected before visual verification and rendering.
- Prefers native 9:16 renditions when providers expose multiple resolutions, including Pexels, Pixabay, and Internet Archive. MM2 keeps a low-resolution metadata precheck but defers authoritative aspect-ratio validation to the downloaded file's `ffprobe` display dimensions, including 90-degree rotation.
- Removes the fill-and-center-crop rendering path. Approved clips are fit to the 1080×1920 canvas without cropping, and the render stage independently rechecks the source ratio as a second guard.
- Makes scene-primary visual intent mandatory across fallback searches. A broad query such as “tropical forest” can no longer erase the requested aerial canopy, jaguar, raindrop-on-window, or other defining shot. The vision prompt explicitly rejects visually similar but unrelated phenomena such as volcanic ash for a moisture-plume scene.
- Reflows the opening hook over multiple centered lines, calculates a safer font size for longer lines, and no longer cuts the hook at an arbitrary 90-character limit.
- Builds subtitle groups sentence by sentence, restores terminal punctuation where the TTS boundary payload omits it, balances a dangling one-word final caption where practical, and applies one consistent caption style and line-width limit.
- Keeps `SCRIPTWRITER_MASTER_PROMPT.md` unchanged and does not add another fact-check request or new footage provider.
- Validation performed: Python syntax compilation; source-ratio accept/reject checks using synthetic 720×1280, 1280×720, and 1080×1350 samples; primary-query metadata rejection tests; sentence-bounded caption grouping; and a local FFmpeg render of a native 9:16 sample. A complete online production run still requires the configured provider/API credentials and live source availability.


## Version 10.14 — key rotation, Speechify voice-over, and duration rules

- Automatically discovers base and numbered API-key secrets for Groq, OpenRouter, Gemini, and Cloudflare, then rotates to the next configured credential after quota, billing, authentication, or transient provider failures.
- Adds Cloudflare Workers AI as an extra text-generation and visual-verification provider. Visual verification remains fail-closed; the pipeline does not bypass footage review when all providers are exhausted.
- Uses Speechify `simba-3.5` as the primary voice-over provider when `SPVO_API` is configured. The voice selector prefers calm/deep/baritone-style male voice metadata, applies a lower-pitched calm baseline, and varies delivery subtly around hooks, questions, and the ending. Edge TTS remains a complete-script fallback.
- Enforces no narration length at all: there is no minimum and no maximum word count. The only length rule is the measured voice-over — at least 70 seconds of actual Speechify audio — and the script is deepened with sourced detail and re-spoken until it reaches it.
- Requires a closing call to action as the final spoken sentence: the viewer is asked to follow the channel and to comment. It is validated in the script and in the generated audio, so a voice-over without it cannot pass.
- Enforces a minimum final video duration of 70 seconds. If the complete VO timeline is longer than 70 seconds, the video continues to the end of that VO. There is no 90-second maximum; short timelines receive only enough end silence to reach the 70-second minimum.
- Checks final rendered duration and fails if the video ends before the complete VO timeline or falls below the 70-second minimum.


## Version 10.15 — quota-aware API routing

- Adds `quota_router.py` to inspect OpenRouter per-key spend headroom, parse OpenRouter `limit_source` error metadata, parse Groq remaining-request/token headers, and track each provider's true quota scope.
- Re-ranks providers before each planning and visual-verification attempt instead of walking a fixed provider/key list. Known remaining capacity ranks above unknown capacity; unknown routes are balanced by least-used/least-recently-used scheduling without inventing percentages.
- Distinguishes OpenRouter key spending caps, account-level free-model RPM/RPD limits, model-specific upstream shared-pool throttles, and account-level credits/in-flight budgets. It no longer wastes retries on sibling keys when the error says the whole account's free-model budget is exhausted.
- Treats Groq limits as organization-scoped, Gemini limits as project-scoped, Cloudflare Workers AI limits as account-scoped, and Speechify rate/concurrency limits as account-scoped. Same-pool keys are not falsely counted as independent quota pools.
- Supports optional numbered `OPENROUTER_QUOTA_GROUP_n` labels for keys belonging to different OpenRouter accounts; `GEMINI_PROJECT_ID_n` and `GROQ_QUOTA_GROUP_n` remain available for genuinely separate projects/organizations.
- Keeps Speechify as primary VO, with Edge TTS as a full-script fallback when Speechify account-level quota/balance or service availability prevents completion.


## MM1 — smart footage discovery

- Uses metadata title, tags, description, scene intent, and shot-type anchors as separate scoring signals.
- Lets a more relevant candidate outrank source preference; trusted open archives break close-score ties.
- Rejects unrequested military, industrial, agricultural, sports, urban, winter, and other conflicting contexts before download/visual review.
- Keeps ambiguous tree/forest-only candidates in the relaxed queue, where they must pass downloaded-video visual verification.
- Adds one bounded rejection-guided query retry per scene (up to four new search queries and twelve new candidate checks).
- Applies timed source cooldowns after 429, 5xx, and network failures; avoids immediate repeat hits against Wikimedia Commons after HTTP 429.
- Keeps Pixabay/Pexels disabled and preserves strict native 9:16 validation and fail-closed visual verification.

The project ZIP filename is intentionally not used by the GitHub extraction step. The workflow selects the newest ZIP whose contents contain the required project markers, so `mm1.zip`, `mm2.zip`, `mm3.zip`, and later names are supported without changing the extraction script.


## MM2 — display-orientation-aware footage discovery

- Stops discarding search candidates solely because catalog metadata reports landscape-coded width/height; some providers omit 90-degree display-rotation metadata from search results.
- Keeps early minimum-resolution filtering and uses known native-portrait dimensions as a ranking hint within the same relevance band.
- Uses the downloaded file's `ffprobe` display dimensions and sample-aspect-ratio data as the final orientation authority. True landscape, square, 4:5, and other non-native 9:16 footage remains rejected; no crop-based workaround is introduced.
- Keeps title/tag/context ranking, visual verification, rejection-guided retries, and 429/5xx source cooldowns intact.
- CI now runs the complete discovered unittest suite instead of only quota-router tests.
- Replaces the old hard-coded standalone Pixabay demo with an inactive compatibility shim. Pixabay/Pexels remain disabled by default.


## MM3 — persistent source rate-limit protection

- Persists provider cooldowns in `footage_source_state.json` and `.api-cache/footage_source_state.json`. The root state file contains only source names, cooldown timestamps, HTTP status and short reason labels—never API keys, topics, candidate URLs or user data. The existing `persist_generated_markdown.py` always-run workflow step commits this state alongside eligible Markdown deletions, including after a failed render.
- Reads both numeric and HTTP-date `Retry-After` values and retains long provider reset windows (up to a defensive seven-day ceiling). HTTP 429 is not immediately retried; the affected source is skipped until its saved cooldown expires.
- Caches each provider's search results independently. A Wikimedia 429 no longer prevents successful Internet Archive or NASA results from being cached. Successful empty searches are cached too, avoiding repeated no-hit requests. Normal cache TTLs are six hours for Internet Archive and Wikimedia, twelve hours for NASA, and three hours for Google Search.
- Uses a stale per-source result cache for up to seven days when a provider is cooling down or a refresh fails. Stale candidates still pass the same metadata, downloaded-file native 9:16, license and visual-verification checks before selection.
- Adds source-specific request pacing and per-run request ceilings for Internet Archive, Wikimedia Commons, NASA and Google Search. Pacing applies to discovery, metadata/manifest requests and downloads. Request ceilings are safety limits, not goals.
- Caches NASA asset manifests for thirty days and keeps the existing seven-day Internet Archive item-metadata cache.
- Deduplicates candidate URLs across providers before ranking. Source cooldowns reset only after their saved expiry; missing or corrupt cache/state files remain non-fatal.
- Does not add providers, turn on Pixabay/Pexels, weaken footage relevance, lower the visual-confidence threshold, or accept non-native 9:16 footage.

**Workflow note:** no YML replacement is required on the current `main` workflow because its existing final `Persist generated Markdown cleanup to this branch` step already runs with `if: always()` and calls `persist_generated_markdown.py`. MM3 extends that existing helper to commit the small cooldown-state file. Keep the current workflow and upload `mm3.zip` as the project archive.
