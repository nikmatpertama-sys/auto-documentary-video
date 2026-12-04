---
name: auto_documentary_ytdlp_ops
description: "Operate the yt-dlp based YouTube Creative Commons footage adapter in the auto-documentary-video pipeline, and use it when the YouTube source fails, is blocked or needs its search and download behaviour changed."
---

# Auto Documentary yt-dlp Operations

## What the adapter is allowed to do

- `youtube_cc_search` in `main.py` (MM27) searches YouTube through yt-dlp
  with the Creative Commons feature filter (`YOUTUBE_CC_SEARCH_SP`), then
  verifies every candidate's own licence metadata via
  `youtube_cc_license_label` before anything is downloaded. Only a
  verifiably CC-licensed video may enter the footage pool, with title,
  channel and URL recorded for attribution like every other source.
- This is a licence boundary, not a preference: a candidate whose metadata
  does not confirm CC is rejected at discovery and never downloaded,
  whatever its visual quality. No cookies, no logged-in sessions, no
  circumvention — the adapter works unauthenticated or not at all.

## Format selection

- Pick a direct progressive format through `_youtube_direct_format`:
  mp4 between 480p and 1080p. The pipeline needs a few seconds of a clip,
  not an archive copy — prefer the smallest format that survives the 9:16
  smart crop, and let the existing byte-capped streamer enforce the size
  limit.

## Failure handling is cooldown, not combat

- Bot-checks, HTTP 429 and 403 from a datacenter IP are expected weather,
  not bugs. The adapter answers with the shared source governor
  (`_youtube_request_slot`, persistent cooldown in
  `footage_source_state.json`) and reports the source unavailable;
  discovery continues with the other archives. Run 47317171999 showed the
  intended behaviour: YouTube in cooldown, the film still made entirely
  from Wikimedia/Pixabay/LOC/Archive footage.
- Never retry aggressively, rotate identities, or add proxy tricks to beat
  a block. A blocked run costs one source; a ToS fight costs the channel.

## Keep yt-dlp current, carefully

- yt-dlp is pinned as `yt-dlp>=2024.0.0` in `requirements.txt`; YouTube
  changes its extractors often, so a stale yt-dlp fails as "no results",
  not as an error. When the YouTube source goes quiet across several runs,
  bump yt-dlp first and re-run the mocked adapter tests
  (`test_mm27_youtube_cc.py`) before suspecting the search code.
- After any yt-dlp upgrade, re-verify the licence field still arrives in
  the metadata the adapter reads — the whole CC gate depends on that one
  field being present and honest.
