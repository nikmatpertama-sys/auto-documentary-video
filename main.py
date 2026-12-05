
import io
import os
import re
import math
import json
import time
import asyncio
import hashlib
import base64
import tempfile
import shutil
import subprocess
import textwrap
import sys
import traceback
import html
import threading
from pathlib import Path
from urllib.parse import quote, quote_plus, unquote, urlparse, parse_qs, urljoin
from html.parser import HTMLParser
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests
import edge_tts

import code_visuals
import editor
import reference_media
import footage_discovery
import footage_license
import scene_manifest
import timeline as timeline_module
import visual_fallback
import footage_queries
import qc as qc_module
import reference_style
import research as research_module
import script_cta
from quota_router import (
    FAILURE_CREDENTIAL,
    FAILURE_PAYLOAD,
    FAILURE_PROVIDER,
    FAILURE_QUOTA_EXHAUSTED,
    FAILURE_RATE_LIMIT,
    QuotaAwareRouter,
    classify_failure,
)
from visual_retry import visual_retry_policy, redact_provider_error

# ============================================================
# CONFIG
# ============================================================
OUT = Path("output")
FOOT = OUT / "footage"
CACHE = Path(".api-cache")
QUOTA_ROUTER = QuotaAwareRouter(probe_ttl_seconds=60, timeout=10)

for folder in (OUT, FOOT, CACHE):
    folder.mkdir(parents=True, exist_ok=True)

def _collect_env_values(*base_names):
    """Read one or more numbered API-key secrets without exposing their values."""
    values = []
    seen = set()
    for base in base_names:
        candidates = []
        if os.getenv(base, "").strip():
            candidates.append((0, base))
        pattern = re.compile(r"^" + re.escape(base) + r"(?:_?(\d+))$", re.I)
        numbered = []
        for env_name, env_value in os.environ.items():
            match = pattern.match(env_name)
            if match and str(env_value or "").strip():
                numbered.append((int(match.group(1)), env_name))
        candidates.extend(sorted(numbered, key=lambda item: (item[0], item[1])))
        for _, env_name in candidates:
            value = os.getenv(env_name, "").strip()
            if value and value not in seen:
                seen.add(value)
                values.append(value)
    return values


def _collect_cloudflare_credentials():
    """Pair every configured Cloudflare token with its matching account ID."""
    credentials = []
    seen = set()
    suffixes = [""]
    for number in range(1, 21):
        suffixes.extend((str(number), f"_{number}"))
    pairs = []
    for suffix in suffixes:
        pairs.append((f"CLOUDFLARE_API_TOKEN{suffix}", f"CLOUDFLARE_ACCOUNT_ID{suffix}"))
    # Explicit aliases supplied for this project.
    for number in range(1, 21):
        pairs.append((f"CF_API_TK{number}", f"CF_ID{number}"))
    # Additional common aliases, while retaining explicit user-provided names.
    pairs.extend([
        ("CF_API_TOKEN", "CF_ACCOUNT_ID"),
        ("CLOUDFLARE_TOKEN", "CLOUDFLARE_ACCOUNT_ID"),
    ])
    for token_name, account_name in pairs:
        token = os.getenv(token_name, "").strip()
        account_id = os.getenv(account_name, "").strip()
        if not token or not account_id:
            continue
        fingerprint = hashlib.sha256((token + ":" + account_id).encode()).hexdigest()
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        credentials.append({"token": token, "account_id": account_id, "label": token_name})
    return credentials


def _quota_credential_id(provider, secret):
    """Opaque credential identifier; never logs or persists the secret itself."""
    return f"{str(provider).lower()}::{QuotaAwareRouter.fingerprint(secret)}"


def _quota_scope(provider, api_key=None, account_id=None):
    """Return the real or conservative shared quota pool for a provider."""
    name = str(provider).lower()
    if name == "groq":
        # Groq limits are organization-scoped. Optional numbered group IDs let
        # operators separate keys only when they know the keys belong to distinct orgs.
        key_index = next((i for i, value in enumerate(GROQ_KEYS, 1) if value == api_key), None)
        numbered = os.getenv(f"GROQ_QUOTA_GROUP_{key_index}", "").strip() if key_index else ""
        group = numbered or os.getenv("GROQ_QUOTA_GROUP", "shared-organization").strip()
        return f"Groq::{QuotaAwareRouter.fingerprint(group)}"
    if name == "openrouter":
        # Finite spending caps belong to each OpenRouter key.
        return f"OpenRouterKey::{QuotaAwareRouter.fingerprint(api_key)}"
    if name == "gemini":
        # Gemini quotas are project-scoped, not key-scoped. Numbered project IDs
        # are optional for keys deliberately created in different Google projects.
        key_index = next((i for i, value in enumerate(GEMINI_KEYS, 1) if value == api_key), None)
        numbered = os.getenv(f"GEMINI_PROJECT_ID_{key_index}", "").strip() if key_index else ""
        project = numbered or os.getenv("GEMINI_PROJECT_ID", "").strip() or "unknown-shared-project"
        return f"Gemini::{QuotaAwareRouter.fingerprint(project)}"
    if name == "cloudflare":
        # Workers AI usage/rate limits are tied to the Cloudflare account.
        return f"Cloudflare::{QuotaAwareRouter.fingerprint(account_id or 'unknown-account')}"
    if name == "speechify":
        # Speechify request-rate/concurrency budgets are per account.
        group = os.getenv("SPEECHIFY_QUOTA_GROUP", "shared-account").strip()
        return f"Speechify::{QuotaAwareRouter.fingerprint(group)}"
    return f"{name}::shared"


def _openrouter_account_scope(api_key):
    """Group OpenRouter keys that share one account-level free-model budget."""
    key_index = next((i for i, value in enumerate(OPENROUTER_KEYS, 1) if value == api_key), None)
    numbered = os.getenv(f"OPENROUTER_QUOTA_GROUP_{key_index}", "").strip() if key_index else ""
    group = numbered or os.getenv("OPENROUTER_QUOTA_GROUP", "shared-account").strip()
    return f"OpenRouterAccount::{QuotaAwareRouter.fingerprint(group)}"


def _openrouter_model_scope(model):
    return f"OpenRouterModel::{QuotaAwareRouter.fingerprint(model)}" if model else ""


def _is_openrouter_free_model(model):
    value = str(model or "").strip().lower()
    return value == "openrouter/free" or value.endswith(":free")


def _observe_provider_response(provider, response, api_key=None, account_id=None, model=None):
    scope = _quota_scope(provider, api_key=api_key, account_id=account_id)
    credential_id = _quota_credential_id(provider, api_key or account_id or provider)
    shared_scope = _openrouter_account_scope(api_key) if str(provider).lower() == "openrouter" else None
    model_scope = _openrouter_model_scope(model) if str(provider).lower() == "openrouter" else None
    QUOTA_ROUTER.observe_response(
        provider, scope, response, credential_id,
        shared_scope=shared_scope, model_scope=model_scope,
    )
    return scope, credential_id


def _quota_route(
    provider, name, api_key, callback, account_id=None, route_id=None, model=None, jobs=None
):
    scope = _quota_scope(provider, api_key=api_key, account_id=account_id)
    credential_id = _quota_credential_id(provider, api_key or account_id or name)
    route = {
        "id": route_id or f"{str(provider).lower()}::{QuotaAwareRouter.fingerprint(api_key or account_id or name)}",
        "name": name,
        "provider": provider,
        "scope": scope,
        "credential_id": credential_id,
        "jobs": set(jobs or ()),
        "run": callback,
    }
    # Held in memory only so readiness can make one real check per route. It is
    # never printed, persisted, or copied into a report.
    route["probe_key"] = api_key
    if account_id:
        route["probe_account_id"] = account_id
    if str(provider).lower() == "openrouter":
        route["shared_scope"] = _openrouter_account_scope(api_key)
        route["model"] = str(model or OPENROUTER_MODEL)
        route["model_scope"] = _openrouter_model_scope(route["model"])
        route["uses_free_model"] = _is_openrouter_free_model(route["model"])
    return route


GROQ_KEYS = _collect_env_values("GROQ_API_KEY")
OPENROUTER_KEYS = _collect_env_values("OPENROUTER_API_KEY")
GEMINI_KEYS = _collect_env_values("GEMINI_API_KEY", "GOOGLE_API_KEY")
SPEECHIFY_KEYS = _collect_env_values("SPVO_API", "SPEECHIFY_API_KEY")
CLOUDFLARE_CREDENTIALS = _collect_cloudflare_credentials()

# Backwards-compatible first-key aliases used by older helper code.
GROQ_KEY = GROQ_KEYS[0] if GROQ_KEYS else ""
OPENROUTER_KEY = OPENROUTER_KEYS[0] if OPENROUTER_KEYS else ""
GEMINI_KEY = GEMINI_KEYS[0] if GEMINI_KEYS else ""
PIXABAY_KEY = os.getenv("PIXABAY_API_KEY", "").strip()
COVERR_API_KEY = os.getenv("COVERR_API_KEY", "").strip()
ENABLE_COVERR_SOURCE = bool(COVERR_API_KEY)
TOPIC = os.getenv("INPUT_TOPIC", "").strip()

GROQ_MODEL = os.getenv(
    "GROQ_MODEL", "openai/gpt-oss-120b"
).strip()
OPENROUTER_MODEL = os.getenv(
    "OPENROUTER_MODEL", "openrouter/free"
).strip()
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash").strip()
CLOUDFLARE_CHAT_MODEL = os.getenv(
    "CLOUDFLARE_CHAT_MODEL", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
).strip()
CLOUDFLARE_VISION_MODEL = os.getenv(
    "CLOUDFLARE_VISION_MODEL", "@cf/meta/llama-3.2-11b-vision-instruct"
).strip()
SPEECHIFY_MODEL = os.getenv("SPEECHIFY_MODEL", "simba-3.5").strip() or "simba-3.5"
SPEECHIFY_VOICE_ID = os.getenv("SPEECHIFY_VOICE_ID", "").strip()
# The narrator is chosen by name, not by an opaque id: the channel's voice is
# Speechify's "Keenan". The name is resolved against the live voice catalogue,
# and a few documented id spellings are tried in order (the speech endpoint
# rotates to the next candidate when an id is rejected), so a renamed catalogue
# entry cannot silently swap the narrator back to a different voice.
SPEECHIFY_VOICE_NAME = os.getenv("SPEECHIFY_VOICE_NAME", "keenan").strip()
# A workspace key can be authorised for speech synthesis while GET /v1/voices
# answers 403 insufficient_scope. Speechify documents this shared voice id, and
# it was verified against the live speech endpoint (HTTP 200, wav audio), so it
# is the built-in voice when the catalog cannot be read and no voice is pinned.
SPEECHIFY_DOCUMENTED_VOICE_ID = os.getenv(
    "SPEECHIFY_FALLBACK_VOICE_ID", "geffen_32"
).strip() or "geffen_32"
# Filled at generation time so the manifest records the voice actually used.
SPEECHIFY_VOICE_USED = ""

# MM6: the reference format is an Indonesian vertical documentary. The script
# language also drives the TTS voice, caption casing and vocabulary checks.
LANGUAGE = reference_style.language_profile(os.getenv("SCRIPT_LANGUAGE", ""))
SCRIPT_LANGUAGE = LANGUAGE["code"]
CAPTION_STYLE = reference_style.caption_style(SCRIPT_LANGUAGE)
VOICE = os.getenv("TTS_VOICE", "").strip() or LANGUAGE["edge_voice"]  # Edge TTS
BASE_RATE = os.getenv("TTS_RATE", "-4%").strip()
BASE_PITCH = os.getenv("TTS_PITCH", "-3Hz").strip()
# Set by the duration-recovery loop when the measured VO is shorter than 70s.
VO_RATE_OVERRIDE = None
MIN_VIDEO_DURATION = 70.0
MAX_VIDEO_DURATION = None  # Intentionally unlimited; final duration follows the complete VO.

# MM6 presentation: a locally synthesised royalty-free music bed and subtle
# transition sound design, both generated with FFmpeg (no third-party audio).
# MM31: the bed's default gain rises from -23 dB to -19 dB. At -23 dB under
# sidechain ducking the music was measurably present but not *felt* (the
# user's verdict), which is the failure the audio post skill's platform
# mix guidance exists to prevent; the bed stays ducked under the VO.
MUSIC_BED_ENABLED = os.getenv("MUSIC_BED", "true").strip().lower() not in (
    "0", "false", "no", "off"
)
SFX_ENABLED = os.getenv("SFX_ENABLED", "true").strip().lower() not in (
    "0", "false", "no", "off"
)
try:
    MUSIC_GAIN_DB = float(os.getenv("MUSIC_GAIN_DB", "-19"))
except ValueError:
    MUSIC_GAIN_DB = -19.0
try:
    SFX_GAIN_DB = float(os.getenv("SFX_GAIN_DB", "-17"))
except ValueError:
    SFX_GAIN_DB = -17.0

# MM33 Bagian D: the mix gains are RELATIVE to the measured voice-over
# level, not absolute constants — the music bed lands at 20% of the VO
# level and the accent SFX at 50% below it (the user's numbers). The
# old absolute gains stay only as fallbacks for when a level cannot be
# measured. QC re-measures both ratios on the final mix (qc.py).
MUSIC_VO_RATIO = 0.20
SFX_ACCENT_VO_RATIO = 0.50


def ratio_to_db(ratio):
    """Amplitude ratio -> dB (20% -> -13.98 dB, 50% -> -6.02 dB)."""
    return 20.0 * math.log10(float(ratio))


def measure_audio_level_db(path, peak=False):
    """Mean (or peak) level of an audio file in dBFS, or None."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
             "-vn", "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True, text=True, timeout=180,
        )
    except Exception:
        return None
    text = (result.stderr or "") + (result.stdout or "")
    key = "max_volume" if peak else "mean_volume"
    found = re.search(key + r":\s*(-?inf|-?\d+(?:\.\d+)?) dB", text)
    if not found or "inf" in found.group(1):
        return None
    return float(found.group(1))

W, H, FPS = 1080, 1920, 30
TARGET_SOURCE_ASPECT = 9 / 16
SOURCE_ASPECT_TOLERANCE = 0.003  # Native 9:16 is preferred; verified landscape reframing is allowed.
MIN_CLIP_SHORT_SIDE = 640
MIN_REFRAME_SOURCE_HEIGHT = 640
MAX_REFRAME_SOURCE_ASPECT = 2.40
MIN_REFRAME_SOURCE_ASPECT = 1.18
SMART_CROP_FRAME_COUNT = 6
SMART_CROP_MIN_BOX_CONFIDENCE = 0.55
SMART_CROP_BOX_MARGIN_FRACTION = 0.045
SMART_CROP_MAX_PAN_RATE_PER_SECOND = 0.55

# Vision models accept different numbers of images in one request. Groq rejected
# a six-frame crop request with HTTP 400 ("maximum of 3 images per request"),
# which is a request-shape problem, not a rejection of the footage. A crop plan
# is now requested in batches that each respect the route's own limit, keeping
# the original frame indices, timestamps and normalised boxes for the merge.
VISION_IMAGES_PER_REQUEST = {
    "groq": max(1, int(os.getenv("GROQ_VISION_MAX_IMAGES", "3"))),
    "openrouter": max(1, int(os.getenv("OPENROUTER_VISION_MAX_IMAGES", "4"))),
    "gemini": max(1, int(os.getenv("GEMINI_VISION_MAX_IMAGES", "6"))),
    "cloudflare": max(1, int(os.getenv("CLOUDFLARE_VISION_MAX_IMAGES", "1"))),
}
# Continuity limits used before a multi-request tracking path is accepted.
CROP_TRACK_MAX_CENTER_JUMP = 0.30
CROP_TRACK_MAX_WIDTH_CHANGE = 0.45
# A technical framing failure must not throw away footage that already passed
# visual verification: the whole frame can still be rendered without cutting
# anything. Disable only if a project deliberately prefers another candidate.
WHOLE_FRAME_FIT_ON_CROP_FAILURE = os.getenv(
    "WHOLE_FRAME_FIT_ON_CROP_FAILURE", "true"
).strip().lower() not in ("0", "false", "no", "off")

# Asset status vocabulary. Visual relevance and framing are separate stages, and
# a framing API failure never rewrites a visual verdict.
ASSET_VISUAL_REJECTED = "visual_rejected"
ASSET_VISUAL_VERIFIED = "visual_verified"
ASSET_UNVERIFIED = "unverified"
ASSET_CROP_FAILED_API = "crop_failed_api"
ASSET_CROP_INVALID = "crop_invalid"
ASSET_REFRAME_READY = "reframe_ready"
ASSET_APPROVED = "asset_approved"
CROP_NOT_REQUIRED = "not_required"

# Providers are selected by the kind of work they can actually do.
JOB_TEXT_GENERATION = "text_generation"
JOB_VISUAL_VERIFICATION = "visual_verification"
JOB_CROP_PLANNING = "crop_planning"
PROVIDER_JOB_CAPABILITIES = {
    # Groq and Gemini accept several images and answer JSON reliably.
    "groq": {JOB_TEXT_GENERATION, JOB_VISUAL_VERIFICATION, JOB_CROP_PLANNING},
    "openrouter": {JOB_TEXT_GENERATION, JOB_VISUAL_VERIFICATION, JOB_CROP_PLANNING},
    "gemini": {JOB_TEXT_GENERATION, JOB_VISUAL_VERIFICATION, JOB_CROP_PLANNING},
    # The Cloudflare vision model accepts one image and has been answering every
    # frame with confidence 0.00, so it is a last-resort verifier only. It is not
    # used to plan a crop trajectory.
    "cloudflare": {JOB_VISUAL_VERIFICATION},
    "speechify": set(),
}


def provider_supports_job(provider, job):
    """Return whether a provider can serve this kind of production work."""
    name = str(provider or "").strip().lower()
    return job in PROVIDER_JOB_CAPABILITIES.get(name, set())


# Separate attempt budgets per production job so a late stage (for example crop
# planning) cannot be starved of the retries it needs by an earlier one.
PRODUCTION_JOB_BUDGETS = {
    "research": max(1, min(6, int(os.getenv("RESEARCH_ROUTE_ATTEMPTS", "1")))),
    "script_generation": max(
        1, min(6, int(os.getenv("SCRIPT_GENERATION_ROUTE_ATTEMPTS", "1")))
    ),
    "fact_checking": max(
        1, min(6, int(os.getenv("FACT_CHECKING_ROUTE_ATTEMPTS", "1")))
    ),
    JOB_VISUAL_VERIFICATION: max(
        1, min(6, int(os.getenv("VISION_MAX_ROUTE_ATTEMPTS", "3")))
    ),
    JOB_CROP_PLANNING: max(
        1, min(4, int(os.getenv("CROP_MAX_ROUTE_ATTEMPTS", "2")))
    ),
}


def job_route_budget(job):
    """Attempt budget for one production job; safe default when unknown."""
    return int(PRODUCTION_JOB_BUDGETS.get(str(job), 1))


# A vision model that answers "no evidence" (confidence 0.00) this many times in
# a row is not judging footage, so that route is retired for the run.
VISION_EMPTY_ANSWER_LIMIT = 3
# Counted across the footage stage, so a route that keeps answering "no evidence"
# for candidate after candidate is retired instead of wasting a call on each.
VISION_EMPTY_ANSWERS = {}
# A confidence of 0.00 with a specific, non-echoed reason is a judgement about
# the clip ("the frames show concrete, not the requested shot"), so it rejects
# that candidate instead of counting as a failed route. Counted per route for
# the stage report so an always-rejecting model stays visible.
VISION_ZERO_VERDICTS = {}
# An outage that repeats across consecutive scenes means the verifier stack is
# down, not that the footage is bad; later scenes are isolated without spending
# the whole footage budget on the same failing routes.
VISION_OUTAGE_STATE = {"streak": 0, "scenes": [], "detail": ""}
# Two consecutive scenes whose whole verifier stack failed mean the stack is
# down; later scenes are isolated instead of repeating the same failing calls.
VISION_OUTAGE_STREAK_LIMIT = 2
# Two ways a landscape shot can become 9:16 without losing picture content:
# a tracked crop through the frame, or - when the subject is genuinely wider
# than a 9:16 window - the whole frame over a blurred copy of itself.
DYNAMIC_CROP_MODE = "ai_content_aware_dynamic_crop"
WHOLE_FRAME_FIT_MODE = "whole_frame_fit_9x16"
WHOLE_FRAME_FIT_BLUR_SIGMA = 40
# The bars above and below a 16:9 frame on the 9:16 canvas are a dark plate, not
# a blurred copy of the frame: the blur read as an unclear extra image instead of
# a clean cinematic letterbox.
WHOLE_FRAME_BACKGROUND = os.getenv("WHOLE_FRAME_BACKGROUND", "0x0B0B0D").strip() or "0x0B0B0D"
# Share of a rejected claim's significant words that must appear in a narration
# sentence before that sentence is treated as the one carrying the claim.
UNSUPPORTED_SENTENCE_MATCH_RATIO = 0.6
# Total time one render may spend waiting for vision quota to reset. The per-call
# budget keeps a single verification patient; this keeps the whole footage stage
# bounded, so a stuck provider cannot idle a job until its timeout.
VISION_FAILOVER_TOTAL_WAIT_SECONDS = max(
    0.0, float(os.getenv("VISION_FAILOVER_TOTAL_WAIT_SECONDS", "1800"))
)
VISUAL_FAILOVER_WAIT = {"used": 0.0}
CAPTION_MAX_WORDS = CAPTION_STYLE["max_words"]
CAPTION_MAX_CHARS = CAPTION_STYLE["max_chars"]
X264_PRESET = os.getenv("X264_PRESET", "veryfast").strip() or "veryfast"
X264_CRF = os.getenv("X264_CRF", "19").strip() or "19"

# MM11: the film is edited, not concatenated. Every scene is cut into shots with
# a camera move, landscape footage always fills the 9:16 frame, a short clip is
# slowed down instead of looped, and scene changes cross-fade. CINEMATIC_EDIT=0
# restores the old straight-cut renderer for a direct comparison.
CINEMATIC_EDIT = os.getenv("CINEMATIC_EDIT", "true").strip().lower() not in (
    "0", "false", "no", "off"
)
try:
    EDIT_SHOT_SECONDS = max(0.6, float(os.getenv("EDIT_SHOT_SECONDS", "2.4")))
except ValueError:
    EDIT_SHOT_SECONDS = 2.4
try:
    EDIT_TRANSITION_SECONDS = max(
        0.0, min(1.0, float(os.getenv("EDIT_TRANSITION_SECONDS", "0.30")))
    )
except ValueError:
    EDIT_TRANSITION_SECONDS = 0.30

OPENING_LEAD = 0.75
SENTENCE_GAP = 0.30
HOOK_GAP = 0.70
# Only a tiny tail so the last phoneme is not clipped. The format requires the
# video to end when the narration ends, so there is deliberately no long hold.
ENDING_HOLD = 0.30

MIN_CLIP_WIDTH = 640
# Ordinary candidates keep the original 180 MB budget. Highly relevant footage
# may use a larger bounded allowance when disk space is available.
MAX_CLIP_BYTES = 180 * 1024 * 1024
MAX_ADAPTIVE_CLIP_BYTES = 650 * 1024 * 1024
MAX_EXCEPTIONAL_CLIP_BYTES = 900 * 1024 * 1024
DOWNLOAD_DISK_RESERVE_BYTES = 1536 * 1024 * 1024
DOWNLOAD_MAX_SECONDS = 15 * 60

# Visual verification is deliberately fail-closed by default. Set this to
# false only if you explicitly accept metadata-only footage selection.
VISION_REQUIRED = os.getenv("FOOTAGE_VISION_REQUIRED", "true").strip().lower() not in (
    "0", "false", "no", "off"
)

# Search more of the metadata-ranked pool before declaring a scene impossible.
VISION_CANDIDATE_LIMIT = max(
    1, min(50, int(os.getenv("FOOTAGE_VISION_CANDIDATE_LIMIT", "36")))
)

# MM27: Fase B picks the BEST verified clip per sentence group, not the
# first one that passes — the first-pass rule kept handing groups a
# barely-passing generic clip while a stronger match sat unexamined
# further down the ranked list. Verification stops early only on a
# high-confidence pass; the per-group cap keeps the vision quota sane
# and is recorded on the scene (footage_best_of) for audit.
try:
    MM20_BEST_OF_CANDIDATE_LIMIT = max(
        1, min(12, int(os.getenv("MM20_BEST_OF_CANDIDATE_LIMIT", "4")))
    )
except ValueError:
    MM20_BEST_OF_CANDIDATE_LIMIT = 4
MM20_BEST_OF_EARLY_STOP_CONFIDENCE = 0.90

# Tahap 4: when real footage is unavailable, a documented code-generated visual
# may explain the scene. It never replaces footage that exists, and a labelled
# reconstruction can be refused explicitly.
ENABLE_CODE_VISUALS = os.getenv("ENABLE_CODE_VISUALS", "true").strip().lower() not in (
    "0", "false", "no", "off"
)
ALLOW_RECONSTRUCTION_VISUALS = os.getenv(
    "ALLOW_RECONSTRUCTION_VISUALS", "true"
).strip().lower() not in ("0", "false", "no", "off")
# What a run does when every visual verifier fails at the same time. A provider
# outage says nothing about the candidate clip, so the default isolates the
# scene and leaves it to the documented fallback instead of ending the run.
# Set VISION_OUTAGE_POLICY=fail to keep the strict pre-Tahap-4 behaviour.
VISION_OUTAGE_POLICY = os.getenv("VISION_OUTAGE_POLICY", "").strip().lower()
if VISION_OUTAGE_POLICY not in ("isolate_scene", "fail"):
    VISION_OUTAGE_POLICY = "isolate_scene" if ENABLE_CODE_VISUALS else "fail"
if VISION_OUTAGE_POLICY == "isolate_scene" and not ENABLE_CODE_VISUALS:
    # Nothing could cover an isolated scene, so refusing to continue is the only
    # honest option left.
    VISION_OUTAGE_POLICY = "fail"
# A generated visual is a documented substitute, not a documentary shot. A film
# whose scenes are mostly generated is stopped instead of shipped quietly.
try:
    MAX_CODE_VISUAL_SHARE = float(os.getenv("MAX_CODE_VISUAL_SHARE", "0.6"))
except ValueError:
    MAX_CODE_VISUAL_SHARE = 0.6
MAX_CODE_VISUAL_SHARE = max(0.0, min(1.0, MAX_CODE_VISUAL_SHARE))
# Readiness must rest on a real check, not only on a secret being present.
VISUAL_READINESS_PROBE = os.getenv(
    "VISUAL_READINESS_PROBE", "true"
).strip().lower() not in ("0", "false", "no", "off")
try:
    VISUAL_READINESS_MIN_QUOTA_RATIO = float(
        os.getenv("VISUAL_READINESS_MIN_QUOTA_RATIO", "0.02")
    )
except ValueError:
    VISUAL_READINESS_MIN_QUOTA_RATIO = 0.02
VISUAL_READINESS_MIN_QUOTA_RATIO = max(
    0.0, min(1.0, VISUAL_READINESS_MIN_QUOTA_RATIO)
)
# Final QC samples one frame every 1-2 seconds for the contact-sheet review.
QC_SAMPLE_INTERVAL_SECONDS = max(
    0.5, min(3.0, float(os.getenv("QC_SAMPLE_INTERVAL_SECONDS", "1.5")))
)

# MM4: official Coverr API search for free, authentic native 9:16 vertical stock footage.
# MM5: adaptive large-footage downloads and AI-verified dynamic 9:16 reframing.
# MM3: persistent provider cooldowns, independent source caches, request governor and NASA manifest cache.
# MM2: defer orientation rejection until ffprobe can read display-rotation metadata.
# MM1: intent-aware footage ranking, rejection-guided search retry, and source resilience.
# Base release: project1-10.21.
# Version 10.21: persist generated Markdown cleanup to GitHub branches.
# Version 10.19: tiered metadata discovery, broader candidate pool, balanced stock-source priority, and footage diagnostics.
# Version 10.18: accept common stock-library forest/tree metadata for rainforest close-ups; keep visual verification mandatory.
# Version 10.15: quota-aware provider routing using live quota telemetry and shared account/project scopes.
# Version 10.14: provider key rotation, Cloudflare fallback, Speechify VO, 70s+ duration, 120-200 words.
# Version 10.13: preserve hook/subtitle readability and reject non-native 9:16 footage.
# Version 10.12: recover from Wikimedia download throttling and search sparse tiers better.
# Open archives are preferred only when candidates are similarly relevant;
# a much stronger semantic match can outrank source preference. Stock libraries
# remain opt-in because their catalogs repeatedly produced poor scene matches.
ENABLE_PIXABAY_FALLBACK = os.getenv("ENABLE_PIXABAY_FALLBACK", "false").strip().lower() in ("1", "true", "yes", "on")
# MM8 Stage 2: open-internet discovery. The Library of Congress and Openverse
# adapters use documented, key-free JSON APIs and are on by default because they
# are archives, not stock catalogues. Pixabay stays opt-in.
ENABLE_LOC_SOURCE = os.getenv("ENABLE_LIBRARY_OF_CONGRESS_SOURCE", "true").strip().lower() in ("1", "true", "yes", "on")
ENABLE_OPENVERSE_SOURCE = os.getenv("ENABLE_OPENVERSE_SOURCE", "true").strip().lower() in ("1", "true", "yes", "on")
# MM27: YouTube via yt-dlp, Creative Commons material ONLY (see
# youtube_cc_search). Key-free like the other archives; the licence gate
# is enforced per candidate from yt-dlp metadata, never assumed.
ENABLE_YOUTUBE_CC_SOURCE = os.getenv("ENABLE_YOUTUBE_CC_SOURCE", "true").strip().lower() in ("1", "true", "yes", "on")
# Google's supported search path. No key is invented: without both values the
# pipeline keeps using its other engines and never scrapes Google directly.
GOOGLE_CSE_API_KEY = os.getenv("GOOGLE_CSE_API_KEY", "").strip()
GOOGLE_CSE_ENGINE_ID = (
    os.getenv("GOOGLE_SEARCH_ENGINE_ID", "").strip()
    or os.getenv("GOOGLE_CSE_ID", "").strip()
)
ENABLE_GOOGLE_CSE = bool(GOOGLE_CSE_API_KEY and GOOGLE_CSE_ENGINE_ID)
# One extra request per media URL is a real cost; probe only when enabled.
DISCOVERY_PROBE_MEDIA_DOWNLOAD = os.getenv(
    "DISCOVERY_PROBE_MEDIA_DOWNLOAD", "false"
).strip().lower() in ("1", "true", "yes", "on")
try:
    VISUAL_RESEARCH_QUERY_LIMIT = max(
        0, min(6, int(os.getenv("VISUAL_RESEARCH_QUERY_LIMIT", "3")))
    )
except ValueError:
    VISUAL_RESEARCH_QUERY_LIMIT = 3
try:
    DISCOVERY_MAX_QUERIES_PER_SCENE = max(
        1, min(20, int(os.getenv("DISCOVERY_MAX_QUERIES_PER_SCENE", "8")))
    )
except ValueError:
    DISCOVERY_MAX_QUERIES_PER_SCENE = 8
try:
    DISCOVERY_BALANCE_PER_SOURCE = max(
        1, min(12, int(os.getenv("DISCOVERY_BALANCE_PER_SOURCE", "3")))
    )
except ValueError:
    DISCOVERY_BALANCE_PER_SOURCE = 3
FOOTAGE_SOURCE_PRIORITY = (
    "Coverr",
    "Internet Archive",
    "Library of Congress",
    "Wikimedia Commons",
    "NASA",
    "Openverse",
    "YouTube",
    "Web Search",
    "Google Search",
    "Pixabay",
)
FOOTAGE_SOURCE_CANDIDATE_LIMITS = {
    "Coverr": 12,
    "Internet Archive": 20,
    "Library of Congress": 16,
    "Wikimedia Commons": 16,
    "NASA": 12,
    "Openverse": 16,
    "YouTube": 10,
    "Web Search": 10,
    "Google Search": 12,
    "Pixabay": 4,
}

try:
    VISION_MIN_CONFIDENCE = float(
        os.getenv("FOOTAGE_VISION_MIN_CONFIDENCE", "0.72")
    )
except ValueError:
    VISION_MIN_CONFIDENCE = 0.72

VISION_MIN_CONFIDENCE = max(0.0, min(1.0, VISION_MIN_CONFIDENCE))

VISION_MODEL = (
    os.getenv("GEMINI_VISION_MODEL", MODEL).strip() or MODEL
)

GROQ_VISION_MODEL = (
    os.getenv(
        "GROQ_VISION_MODEL",
        "qwen/qwen3.8-27b"
    ).strip()
    or "qwen/qwen3.8-27b"
)

OPENROUTER_VISION_MODEL = (
    os.getenv(
        "OPENROUTER_VISION_MODEL",
        "nvidia/nemotron-3.5-super-vl:free"
    ).strip()
    or "nvidia/nemotron-3.5-super-vl:free"
)

OPENROUTER_VISION_FALLBACK_MODEL = (
    os.getenv(
        "OPENROUTER_VISION_FALLBACK_MODEL",
        "google/gemma-4-31b-it:free"
    ).strip()
    or "google/gemma-4-31b-it:free"
)

# Avoid silently using the dynamic free router for vision: it may select a
# reasoning model that spends its output budget before returning the verdict.
if OPENROUTER_VISION_MODEL.lower() == "openrouter/free":
    OPENROUTER_VISION_MODEL = "nvidia/nemotron-3.5-super-vl:free"

# Hard model/config errors disable only one route. Quota and transient errors
# use cooldowns, so a provider may recover later during the same workflow run.
VISION_DISABLED_PROVIDERS = set()
VISION_PROVIDER_COOLDOWN_UNTIL = {}
FOOTAGE_SOURCE_DISABLED = set()  # retained for compatibility with cached runs
FOOTAGE_SOURCE_COOLDOWN_UNTIL = {}
# MM3: polite, bounded request pacing for every footage provider. These limits
# are deliberately generous ceilings, not targets; source-specific cache hits
# should make most repeat queries avoid the network entirely.
FOOTAGE_SOURCE_MIN_INTERVAL = {
    "Coverr": 1.5,
    "Internet Archive": 1.0,
    "Library of Congress": 1.5,
    "Wikimedia Commons": 2.0,
    "NASA": 1.0,
    "Openverse": 1.5,
    "YouTube": 2.0,
    "Web Search": 2.5,
    "Google Search": 5.0,
    "Pixabay": 1.0,
}
FOOTAGE_SOURCE_MAX_REQUESTS_PER_RUN = {
    # Coverr Demo keys have a documented 50 requests/hour ceiling. The pipeline
    # makes at most two targeted Coverr searches per scene, capped conservatively.
    "Coverr": 18,
    "Internet Archive": 240,
    "Library of Congress": 120,
    "Openverse": 120,
    # Commons is the workhorse for nature footage and allows paced bulk search.
    # 48 was exhausted before the last scenes of a run, which left them with no
    # discovery at all ("no candidate passed the metadata filter").
    "Wikimedia Commons": 200,
    "NASA": 240,
    "YouTube": 60,
    "Web Search": 80,
    "Google Search": 36,
    # MM19: Pixabay hit the same fate in run #171 — its fixed 48-request
    # ceiling was exhausted before scene 6, so its two most relevant
    # candidates ("eiffel tower sunset", "tour eiffel tourists") were never
    # downloaded. It now scales with the scene count like the others.
    "Pixabay": 48,
}
# MM7: the run budget scales with the script's actual scene count instead of a
# fixed ceiling that ran out before the last scenes of a long video. These are
# still polite ceilings, not targets; cached queries cost nothing.
FOOTAGE_SOURCE_PER_SCENE_BUDGET = {
    "Coverr": 2,
    "Internet Archive": 14,
    "Wikimedia Commons": 16,
    "NASA": 8,
    "YouTube": 6,
    "Web Search": 8,
    "Google Search": 3,
    # MM19: Pixabay was missing here, so configure_footage_budget() never
    # raised its fixed 48-request ceiling and the last scene starved (run
    # #171). 8/scene matches NASA's per-scene share.
    "Pixabay": 8,
}
FOOTAGE_SOURCE_REQUEST_CEILING = {
    "Coverr": 30,
    "Internet Archive": 720,
    "Wikimedia Commons": 900,
    "NASA": 480,
    "YouTube": 240,
    "Web Search": 260,
    "Google Search": 90,
    "Pixabay": 480,
}


def configure_footage_budget(scene_count):
    """Grow each provider's per-run request budget with the real scene count."""
    scene_count = max(1, int(scene_count or 1))
    budgets = {}
    for source, per_scene in FOOTAGE_SOURCE_PER_SCENE_BUDGET.items():
        configured = int(FOOTAGE_SOURCE_MAX_REQUESTS_PER_RUN.get(source, 0) or 0)
        dynamic = 40 + per_scene * scene_count
        ceiling = int(FOOTAGE_SOURCE_REQUEST_CEILING.get(source, dynamic))
        budget = min(ceiling, max(configured, dynamic))
        FOOTAGE_SOURCE_MAX_REQUESTS_PER_RUN[source] = budget
        budgets[source] = budget
    print(
        f"Footage request budget for {scene_count} scene(s): "
        + ", ".join(f"{source}={budget}" for source, budget in budgets.items())
        + ". Cached searches do not consume it."
    )
    return budgets


def footage_source_budget_remaining(source):
    maximum = int(FOOTAGE_SOURCE_MAX_REQUESTS_PER_RUN.get(source, 0) or 0)
    used = int(FOOTAGE_SOURCE_REQUEST_COUNTS.get(source, 0) or 0)
    return max(0, maximum - used)


FOOTAGE_SOURCE_REQUEST_COUNTS = {}
FOOTAGE_SOURCE_LAST_REQUEST_AT = {}
FOOTAGE_SOURCE_REQUEST_LOCK = threading.Lock()
FOOTAGE_SOURCE_CACHE_TTL = {
    "Coverr": 6 * 3600,
    "Internet Archive": 6 * 3600,
    "Library of Congress": 12 * 3600,
    "Wikimedia Commons": 6 * 3600,
    "NASA": 12 * 3600,
    "Openverse": 6 * 3600,
    "YouTube": 6 * 3600,
    "Web Search": 3 * 3600,
    "Google Search": 3 * 3600,
    "Pixabay": 6 * 3600,
}
FOOTAGE_SOURCE_STALE_CACHE_TTL = 7 * 86400
FOOTAGE_SOURCE_CACHE_SCHEMA = 3

# The scene being searched right now. Web-page discovery records its six stages
# here so a thin scene has one explanation, not one per helper function.
ACTIVE_DISCOVERY_ANALYTICS = None


def _active_discovery_analytics():
    return ACTIVE_DISCOVERY_ANALYTICS
FOOTAGE_SOURCE_STATE_SCHEMA = 1
FOOTAGE_SOURCE_STATE_FILE = "footage_source_state.json"
ROOT_FOOTAGE_SOURCE_STATE_FILE = Path(
    os.getenv("FOOTAGE_SOURCE_STATE_FILE", FOOTAGE_SOURCE_STATE_FILE)
)
WIKIMEDIA_CONTACT = os.getenv("FOOTAGE_CONTACT_EMAIL", "").strip()
WIKIMEDIA_USER_AGENT = (
    "AutoDocumentaryVideo/3.0 "
    "(+https://github.com/nikmatpertama-sys/auto-documentary-video"
    + (f"; mailto:{WIKIMEDIA_CONTACT}" if WIKIMEDIA_CONTACT else "")
    + ")"
)
# Do not immediately retry Commons 429s; the caller cools the source and continues elsewhere.
MAX_ADAPTIVE_FOOTAGE_QUERIES = 4
MAX_ADAPTIVE_FOOTAGE_CANDIDATES = 12

PIPELINE_STATE = {
    "status": "not_started",
    "current_stage": "startup",
    "stages": [],
}


class VisionProviderError(RuntimeError):
    def __init__(self, provider, status_code, detail):
        self.provider = provider
        self.status_code = status_code
        super().__init__(
            f"{provider} visual verification HTTP {status_code}: {detail}"
        )


class VisionVerificationError(RuntimeError):
    pass


class VisionResponseError(RuntimeError):
    """A provider answered, but its response could not be used safely."""

    pass


class VisionPayloadError(VisionProviderError):
    """The request body exceeds what the model accepts in one request.

    This is deliberately separate from availability: the provider is healthy,
    so it must not be disabled or cooled down, and the same body is never resent.
    """

    payload_invalid = True


class CropReframeError(RuntimeError):
    """Framing failed; this is never evidence that the footage is irrelevant."""


class CropCompositionRejected(CropReframeError):
    """The planner judged that the required content cannot be framed safely."""


class CropPlanInvalid(CropReframeError):
    """The planner answered, but the trajectory is unusable or unsafe."""


class CropProviderUnavailable(CropReframeError):
    """Every compatible crop provider failed for a technical reason."""


def response_retry_after_seconds(response, default_seconds=120):
    """Read Retry-After seconds or HTTP-date; retain long server reset windows."""
    raw = (getattr(response, "headers", {}) or {}).get("Retry-After", "")
    delay = None
    if raw:
        try:
            delay = float(raw)
        except (TypeError, ValueError):
            try:
                retry_at = parsedate_to_datetime(str(raw))
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                delay = (retry_at - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                delay = None
    if delay is None:
        delay = float(default_seconds)
    # Keep a defensive one-week ceiling for malformed headers while honoring
    # normal provider reset windows, including daily quota resets.
    return max(15.0, min(7 * 86400.0, float(delay)))


def _source_state_payload():
    """Merge the runtime cache and tracked state file without trusting their contents."""
    paths = [CACHE / FOOTAGE_SOURCE_STATE_FILE, ROOT_FOOTAGE_SOURCE_STATE_FILE]
    merged = {"schema_version": FOOTAGE_SOURCE_STATE_SCHEMA, "updated_at": 0.0, "sources": {}}
    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(payload, dict) or payload.get("schema_version") != FOOTAGE_SOURCE_STATE_SCHEMA:
            continue
        sources = payload.get("sources")
        if not isinstance(sources, dict):
            continue
        for source, details in sources.items():
            if source not in FOOTAGE_SOURCE_PRIORITY or not isinstance(details, dict):
                continue
            try:
                until = float(details.get("cooldown_until", 0.0))
                updated = float(details.get("updated_at", 0.0))
            except (TypeError, ValueError):
                continue
            if until <= 0:
                continue
            previous = merged["sources"].get(source, {})
            if updated >= float(previous.get("updated_at", 0.0)):
                merged["sources"][source] = {
                    "cooldown_until": until,
                    "updated_at": updated,
                    "last_status": int(details.get("last_status", 0) or 0),
                    "reason": str(details.get("reason", ""))[:100],
                }
            merged["updated_at"] = max(merged["updated_at"], updated)
    return merged


def _atomic_write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _write_source_state(payload):
    """Persist only public provider cooldown metadata; never keys or user data."""
    safe_sources = {}
    for source, details in (payload.get("sources") or {}).items():
        if source not in FOOTAGE_SOURCE_PRIORITY or not isinstance(details, dict):
            continue
        try:
            until = float(details.get("cooldown_until", 0.0))
            updated = float(details.get("updated_at", time.time()))
            last_status = int(details.get("last_status", 0) or 0)
        except (TypeError, ValueError):
            continue
        if until <= 0:
            continue
        safe_sources[source] = {
            "cooldown_until": until,
            "updated_at": updated,
            "last_status": last_status,
            "reason": str(details.get("reason", ""))[:100],
        }
    safe_payload = {
        "schema_version": FOOTAGE_SOURCE_STATE_SCHEMA,
        "updated_at": time.time(),
        "sources": safe_sources,
    }
    # Cache restore gives fast reuse; the small root file survives failed
    # workflow runs because persist_generated_markdown.py commits it in an
    # always() step. Either copy can be missing without breaking the pipeline.
    for path in (CACHE / FOOTAGE_SOURCE_STATE_FILE, ROOT_FOOTAGE_SOURCE_STATE_FILE):
        try:
            _atomic_write_json(path, safe_payload)
        except OSError as exc:
            print(f"Could not persist footage source state to {path}: {exc}")
    return safe_payload


def _restore_footage_source_cooldowns():
    """Hydrate monotonic in-run timers from epoch timestamps saved by older runs."""
    now_epoch = time.time()
    now_monotonic = time.monotonic()
    state = _source_state_payload()
    active = {}
    for source, details in state.get("sources", {}).items():
        remaining = float(details.get("cooldown_until", 0.0)) - now_epoch
        if remaining > 0:
            active[source] = details
            FOOTAGE_SOURCE_COOLDOWN_UNTIL[source] = max(
                FOOTAGE_SOURCE_COOLDOWN_UNTIL.get(source, 0.0),
                now_monotonic + remaining,
            )
        else:
            FOOTAGE_SOURCE_COOLDOWN_UNTIL.pop(source, None)
    root_state = {}
    try:
        root_payload = json.loads(ROOT_FOOTAGE_SOURCE_STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(root_payload, dict) and root_payload.get("schema_version") == FOOTAGE_SOURCE_STATE_SCHEMA:
            root_state = root_payload.get("sources", {}) if isinstance(root_payload.get("sources"), dict) else {}
    except (OSError, ValueError, TypeError):
        root_state = {}
    if active != state.get("sources", {}) or active != root_state:
        _write_source_state({"sources": active})


def footage_source_cooldown_remaining(source):
    """Return cooldown left, reloading epoch state to survive a new runner process."""
    if not source:
        return 0.0
    now_mono = time.monotonic()
    remaining = max(0.0, FOOTAGE_SOURCE_COOLDOWN_UNTIL.get(source, 0.0) - now_mono)
    state = _source_state_payload()
    details = state.get("sources", {}).get(source)
    if details:
        remaining = max(remaining, float(details.get("cooldown_until", 0.0)) - time.time())
        if remaining > 0:
            FOOTAGE_SOURCE_COOLDOWN_UNTIL[source] = now_mono + remaining
    if remaining <= 0:
        FOOTAGE_SOURCE_COOLDOWN_UNTIL.pop(source, None)
    return max(0.0, remaining)


def _persist_source_cooldown(source, delay, status, reason):
    state = _source_state_payload()
    now = time.time()
    current = state.setdefault("sources", {}).get(source, {})
    until = max(float(current.get("cooldown_until", 0.0)), now + float(delay))
    state["sources"][source] = {
        "cooldown_until": until,
        "updated_at": now,
        "last_status": int(status or 0),
        "reason": str(reason or "")[:100],
    }
    _write_source_state(state)
    return until


def mark_footage_source_rate_limited(source, response=None):
    """Persist a provider's 429 cooldown across jobs and across failed runs."""
    if not source:
        return 0.0
    default = 300.0 if source == "Wikimedia Commons" else 90.0
    delay = response_retry_after_seconds(response, default)
    until_epoch = _persist_source_cooldown(source, delay, 429, "http_429")
    remaining = max(0.0, until_epoch - time.time())
    FOOTAGE_SOURCE_COOLDOWN_UNTIL[source] = time.monotonic() + remaining
    print(
        f"{source} rate-limited; persisted cooldown for "
        f"{remaining:.0f}s (Retry-After respected when supplied)."
    )
    return remaining


def mark_footage_source_temporarily_unavailable(source, seconds=45.0):
    """Persist a short backoff after network failure or provider 5xx."""
    if not source:
        return 0.0
    delay = max(30.0, min(900.0, float(seconds)))
    until_epoch = _persist_source_cooldown(source, delay, 0, "temporary_unavailable")
    remaining = max(0.0, until_epoch - time.time())
    FOOTAGE_SOURCE_COOLDOWN_UNTIL[source] = time.monotonic() + remaining
    print(
        f"{source} temporarily unavailable; persisted cooldown for "
        f"{remaining:.0f}s."
    )
    return remaining


class FootageSourceBudgetExceeded(RuntimeError):
    """Local per-provider request ceiling reached; no remote request was made."""


class FootageSourceCooldownActive(RuntimeError):
    """A persisted source cooldown prevented a request before it reached the network."""


def _footage_source_get(source, url, **kwargs):
    """Rate-governed GET for footage discovery, manifests, metadata and downloads."""
    remaining = footage_source_cooldown_remaining(source)
    if remaining > 0:
        raise FootageSourceCooldownActive(
            f"{source} is in cooldown for about {remaining:.0f}s; request skipped."
        )
    minimum_interval = float(FOOTAGE_SOURCE_MIN_INTERVAL.get(source, 1.0))
    maximum_requests = int(FOOTAGE_SOURCE_MAX_REQUESTS_PER_RUN.get(source, 120))
    with FOOTAGE_SOURCE_REQUEST_LOCK:
        count = int(FOOTAGE_SOURCE_REQUEST_COUNTS.get(source, 0))
        if count >= maximum_requests:
            raise FootageSourceBudgetExceeded(
                f"{source} reached its local request ceiling ({maximum_requests}) for this run."
            )
        elapsed = time.monotonic() - FOOTAGE_SOURCE_LAST_REQUEST_AT.get(source, 0.0)
        wait = minimum_interval - elapsed
        if wait > 0:
            time.sleep(wait)
        FOOTAGE_SOURCE_REQUEST_COUNTS[source] = count + 1
        FOOTAGE_SOURCE_LAST_REQUEST_AT[source] = time.monotonic()

    try:
        response = requests.get(url, **kwargs)
    except requests.RequestException:
        mark_footage_source_temporarily_unavailable(source, 60.0)
        raise
    status = int(getattr(response, "status_code", 0) or 0)
    if status == 429:
        mark_footage_source_rate_limited(source, response)
    elif status in (408, 425):
        mark_footage_source_temporarily_unavailable(source, 45.0)
    elif 500 <= status <= 599:
        mark_footage_source_temporarily_unavailable(source, 90.0)
    return response


def _footage_source_cache_path(source, query):
    normalized_query = clean_query(query).lower()
    key = hashlib.sha256(
        (f"mm3-source-cache-v{FOOTAGE_SOURCE_CACHE_SCHEMA}|{source}|{normalized_query}").encode("utf-8")
    ).hexdigest()
    return CACHE / f"source-{key}.json"


def _read_footage_source_cache(source, query, allow_stale=False):
    path = _footage_source_cache_path(source, query)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(payload, dict)
            or payload.get("schema_version") != FOOTAGE_SOURCE_CACHE_SCHEMA
            or payload.get("source") != source
            or payload.get("query") != clean_query(query).lower()
            or not isinstance(payload.get("results"), list)
        ):
            return None
        age = max(0.0, time.time() - float(payload.get("cached_at", 0.0)))
    except (OSError, ValueError, TypeError):
        return None
    ttl = int(FOOTAGE_SOURCE_CACHE_TTL.get(source, 21600))
    if age <= ttl:
        return {"results": payload["results"], "age": age, "stale": False}
    if allow_stale and age <= FOOTAGE_SOURCE_STALE_CACHE_TTL:
        return {"results": payload["results"], "age": age, "stale": True}
    return None


def _write_footage_source_cache(source, query, results):
    payload = {
        "schema_version": FOOTAGE_SOURCE_CACHE_SCHEMA,
        "source": source,
        "query": clean_query(query).lower(),
        "cached_at": time.time(),
        "results": results if isinstance(results, list) else [],
    }
    try:
        _atomic_write_json(_footage_source_cache_path(source, query), payload)
        return True
    except OSError as exc:
        print(f"Could not write {source} search cache: {exc}")
        return False


def _nasa_manifest_cache_path(nasa_id):
    digest = hashlib.sha256(str(nasa_id).encode("utf-8")).hexdigest()
    return CACHE / f"nasa-manifest-{digest}.json"


def _get_nasa_asset_manifest(nasa_id):
    """Reuse NASA asset manifests; only valid responses are cached for 30 days."""
    cache_path = _nasa_manifest_cache_path(nasa_id)
    if cache_path.exists() and time.time() - cache_path.stat().st_mtime < 30 * 86400:
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, list):
                return cached
        except (OSError, ValueError):
            pass
    response = _footage_source_get(
        "NASA",
        f"https://images-api.nasa.gov/asset/{quote(str(nasa_id), safe='')}",
        timeout=35,
        headers={"User-Agent": "AutoDocumentaryVideo/3.0 (+https://github.com/nikmatpertama-sys/auto-documentary-video)"},
    )
    response.raise_for_status()
    assets = response.json().get("collection", {}).get("items", [])
    if not isinstance(assets, list):
        assets = []
    try:
        _atomic_write_json(cache_path, assets)
    except OSError:
        pass
    return assets


# Load saved source cooldowns immediately on process startup. Missing/corrupt
# files are expected (for example after a GitHub cache eviction) and harmless.
_restore_footage_source_cooldowns()

def is_wikimedia_url(url):
    """Recognize both Commons API and upload.wikimedia.org media URLs."""
    host = (urlparse(str(url or "")).hostname or "").lower()
    return host == "wikimedia.org" or host.endswith(".wikimedia.org")


def run(cmd):
    """Run a command and surface stderr so failures are diagnosable in Actions."""
    result = subprocess.run(
        [str(x) for x in cmd],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    if result.returncode != 0:
        details = (
            result.stderr
            or result.stdout
            or "No diagnostic output."
        ).strip()

        raise RuntimeError(
            f"Command failed with exit code {result.returncode}: "
            f"{details[-5000:]}"
        )

    if result.stdout:
        print(result.stdout, end="")


def ffprobe_duration(path):
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(path)
        ],
        capture_output=True,
        text=True,
        check=True
    )

    return max(0.0, float(result.stdout.strip()))



def ffprobe_video_info(path):
    """Return displayed source dimensions, honoring 90-degree rotation metadata."""
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries",
            "stream=width,height,sample_aspect_ratio:stream_tags=rotate:stream_side_data=rotation",
            "-of", "json", str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    try:
        stream = (json.loads(result.stdout or "{}").get("streams") or [])[0]
        width = int(stream.get("width") or 0)
        height = int(stream.get("height") or 0)
    except (ValueError, TypeError, IndexError, KeyError) as exc:
        raise RuntimeError("Source video has no readable video dimensions.") from exc

    rotation = 0.0
    has_side_data_rotation = False
    for side_data in stream.get("side_data_list") or []:
        try:
            if "rotation" in side_data:
                rotation = float(side_data["rotation"])
                has_side_data_rotation = True
                break
        except (TypeError, ValueError):
            pass
    if not has_side_data_rotation:
        try:
            rotation = float((stream.get("tags") or {}).get("rotate", 0.0))
        except (TypeError, ValueError):
            rotation = 0.0

    # A landscape-coded file with a 90-degree display rotation is portrait
    # when played. FFmpeg's normal autorotation is retained during rendering.
    rotated_90 = int(round(abs(rotation))) % 180 == 90
    if rotated_90:
        width, height = height, width

    sar = str(stream.get("sample_aspect_ratio") or "1:1")
    try:
        sar_num, sar_den = (int(value) for value in sar.split(":", 1))
        if sar_num <= 0 or sar_den <= 0:
            raise ValueError("invalid sample aspect ratio")
        # Pixel aspect is inverted when the image is rotated by 90 degrees.
        pixel_aspect = sar_den / sar_num if rotated_90 else sar_num / sar_den
        display_aspect = (width / max(1, height)) * pixel_aspect
    except (ValueError, ZeroDivisionError):
        display_aspect = width / max(1, height)

    return {
        "width": width,
        "height": height,
        "sample_aspect_ratio": sar,
        "aspect_ratio": round(display_aspect, 6),
        "rotation_degrees": rotation,
    }


def is_native_portrait_916(
    width, height, tolerance=SOURCE_ASPECT_TOLERANCE, aspect_ratio=None
):
    """True only for genuine portrait source dimensions close to 9:16."""
    try:
        width, height = int(width), int(height)
        ratio = float(aspect_ratio) if aspect_ratio is not None else width / height
    except (TypeError, ValueError, ZeroDivisionError):
        return False
    if min(width, height) < MIN_CLIP_SHORT_SIDE or height <= width:
        return False
    return abs(ratio - TARGET_SOURCE_ASPECT) <= tolerance


def candidate_metadata_precheck(hit):
    """Reject only clearly under-sized source metadata before downloading.

    Catalog APIs often report encoded width/height without rotation metadata.
    A portrait phone clip can therefore look landscape-coded in search results.
    Aspect ratio is authoritative only after download, when ffprobe_video_info()
    can apply display rotation and sample-aspect-ratio metadata.
    """
    try:
        width = int(float(hit.get("width") or 0))
        height = int(float(hit.get("height") or 0))
    except (TypeError, ValueError):
        return None

    if width > 0 and height > 0:
        if min(width, height) < MIN_CLIP_SHORT_SIDE:
            return "resolution"
    elif max(width, height) > 0 and max(width, height) < MIN_CLIP_SHORT_SIDE:
        return "resolution"
    return None


def has_native_portrait_metadata_hint(hit):
    """Use catalog dimensions as a ranking hint, never as a final orientation verdict."""
    try:
        width = int(float(hit.get("width") or 0))
        height = int(float(hit.get("height") or 0))
    except (TypeError, ValueError):
        return False
    return bool(width and height and is_native_portrait_916(width, height))


def is_smart_reframe_eligible(width, height, aspect_ratio=None):
    """Allow sufficiently large landscape sources for verified 9:16 reframing only."""
    try:
        width = int(width)
        height = int(height)
        aspect = float(aspect_ratio) if aspect_ratio is not None else width / max(1, height)
    except (TypeError, ValueError, ZeroDivisionError):
        return False
    return bool(
        width > height
        and height >= MIN_REFRAME_SOURCE_HEIGHT
        and MIN_REFRAME_SOURCE_ASPECT <= aspect <= MAX_REFRAME_SOURCE_ASPECT
    )


def candidate_download_limit(score, hit=None):
    """Return a bounded byte budget based on relevance and known file size."""
    try:
        relevance = float(score)
    except (TypeError, ValueError):
        relevance = 0.0
    limit = MAX_CLIP_BYTES
    if relevance >= 0.86:
        limit = MAX_EXCEPTIONAL_CLIP_BYTES
    elif relevance >= 0.72:
        limit = MAX_ADAPTIVE_CLIP_BYTES

    hit = hit if isinstance(hit, dict) else {}
    known_size = 0
    for field in ("file_size", "filesize", "size_bytes", "size"):
        try:
            known_size = int(float(hit.get(field) or 0))
        except (TypeError, ValueError):
            continue
        if known_size > 0:
            break
    if known_size > limit:
        raise RuntimeError(
            f"Candidate file is {known_size / 1024 / 1024:.1f} MB, above its "
            f"relevance-based {limit / 1024 / 1024:.0f} MB download budget."
        )
    return limit


def split_sentences(text):
    return [
        x.strip()
        for x in re.findall(
            r"[^.!?]+[.!?]+|[^.!?]+$",
            text
        )
        if x.strip()
    ]


def normalize_words(text):
    return re.findall(
        r"[a-z0-9']+",
        str(text).lower()
    )


def candidate_search_text(hit):
    """All searchable text a provider supplied for one candidate.

    Catalogs disagree about which field holds the useful words: Commons keeps
    the description and categories in extmetadata, Internet Archive in
    ``subject``, a web result in its page title, and every one of them ships a
    filename that often names the subject (``Ant_trail_on_concrete.webm``).
    Normalising them here means relevance decisions behave the same across
    providers and incomplete metadata is not mistaken for irrelevance.
    """
    url_path = ""
    try:
        url_path = unquote(urlparse(str(hit.get("url") or "")).path).replace("_", " ")
    except Exception:
        url_path = ""
    return " ".join([
        str(hit.get("title") or ""),
        str(hit.get("tags") or ""),
        str(hit.get("metadata") or ""),
        str(hit.get("page_url") or ""),
        url_path,
    ])


def candidate_partial_subject_match(hit, query):
    """True when metadata names the scene's subject, even if details are missing.

    Such a candidate is not accepted; it merely earns an AI visual review, which
    is the only authority on whether the footage really matches the scene.
    """
    text_tokens = set(normalize_words(candidate_search_text(hit)))
    if not text_tokens:
        return False
    _, groups = query_concepts(str(query or ""))
    subject_names = {
        "rainforest", "forest", "canopy", "aerial", "river", "waterfall",
        "wildlife", "insect", "orchid", "jaguar", "bird", "rain", "ocean",
        "desert", "forest_floor", "mountain", "research_activity",
        "field_instrument",
    }
    subject_aliases = []
    for name, aliases in groups.items():
        if name in subject_names:
            subject_aliases.append(aliases)
    canonical = footage_queries.canonical_subject(
        footage_queries.content_terms(str(query or ""))
    )
    if canonical:
        subject_aliases.append(footage_queries.SYNONYM_GROUPS.get(canonical, set()))
    return any(text_tokens & set(aliases) for aliases in subject_aliases)


# ============================================================
# AI DOCUMENTARY PLANNER
# ============================================================

def documentary_prompt(topic, research_brief=None):
    """Load the scriptwriter master prompt and bind topic, language, research."""
    prompt_path = Path(__file__).with_name("SCRIPTWRITER_MASTER_PROMPT.md")

    if not prompt_path.is_file():
        raise RuntimeError(
            "SCRIPTWRITER_MASTER_PROMPT.md is missing. "
            "Restore the prompt file from the project package before running."
        )

    prompt = prompt_path.read_text(encoding="utf-8").strip()

    if "[[TOPIC]]" not in prompt:
        raise RuntimeError(
            "SCRIPTWRITER_MASTER_PROMPT.md must contain the [[TOPIC]] placeholder."
        )

    brief = str(research_brief or "").strip()
    if not brief:
        brief = (
            "(No external source material was supplied for this run. Keep the "
            "narration to widely established, uncontroversial knowledge and avoid "
            "specific statistics, dates and quotations.)"
        )

    brief = (
        brief
        + "\n\nEVIDENCE RULES: every factual sentence must be supported by the "
        "material above. Do not state a percentage, a share, a date, a number or "
        "a superlative (largest, most, only) unless it appears in the material. "
        "A claim outside the material is treated as unverified and the script is "
        "rejected, so describe mechanisms instead of inventing figures."
    )

    replacements = {
        "[[TOPIC]]": str(topic or "").strip(),
        "[[LANGUAGE]]": LANGUAGE["name"],
        "[[LANGUAGE_NATIVE]]": LANGUAGE["native_name"],
        "[[RESEARCH_BRIEF]]": brief,
    }
    for token, value in replacements.items():
        prompt = prompt.replace(token, value)
    return prompt


def extract_json_object(raw_text):
    """Extract the first complete JSON object, including fenced responses."""
    if isinstance(raw_text, dict):
        return raw_text

    raw = str(raw_text or "").strip()

    raw = re.sub(
        r"^```(?:json)?\s*",
        "",
        raw,
        flags=re.IGNORECASE
    )

    raw = re.sub(r"\s*```$", "", raw)

    start = -1
    depth = 0
    in_string = False
    escaped = False

    for index, char in enumerate(raw):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue

        if char == '"':
            in_string = True

        elif char == "{":
            if depth == 0:
                start = index
            depth += 1

        elif char == "}":
            if depth > 0:
                depth -= 1

                if depth == 0 and start >= 0:
                    return json.loads(
                        raw[start:index + 1]
                    )

    raise ValueError(
        "Provider response did not contain a complete JSON object."
    )


def post_with_transient_retry(url, retries=1, **kwargs):
    """Retry temporary network/server failures; never retry HTTP 429."""
    last_error = None
    retries = max(0, int(retries))

    for attempt in range(retries + 1):
        try:
            response = requests.post(url, **kwargs)

            if response.status_code == 429:
                return response

            if response.status_code in (408, 500, 502, 503, 504):
                last_error = RuntimeError(
                    f"Temporary HTTP {response.status_code}: "
                    f"{response.text[:500]}"
                )

                if attempt < retries:
                    print(
                        "Temporary AI service issue; retrying once in 5s..."
                    )
                    time.sleep(5)
                    continue

            return response

        except (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
        ) as exc:
            last_error = exc

            if attempt < retries:
                print(
                    "AI connection issue; retrying once in 5s..."
                )
                time.sleep(5)
                continue

    if last_error:
        raise last_error

    raise RuntimeError(
        "AI request failed without a response."
    )


TEXT_ROUTE_MAX_WAIT_SECONDS = 300.0


def _route_wait_seconds(route):
    """Seconds until this route's cooldown clears, or None when it is not waiting."""
    now = time.monotonic()
    waits = []
    for scope in (route.get("scope"), route.get("shared_scope"), route.get("model_scope")):
        if not scope:
            continue
        pool = QUOTA_ROUTER.pools.get(str(scope)) or {}
        until = float(pool.get("cooldown_until", 0.0) or 0.0)
        if until > now:
            waits.append(until - now)
    return max(waits) if waits else None


def _soonest_text_route(routes, limit=TEXT_ROUTE_MAX_WAIT_SECONDS):
    """The route that comes back soonest within the wait budget, with its wait."""
    candidates = []
    for route in routes:
        wait = _route_wait_seconds(route)
        if wait is not None and 0 < wait <= limit:
            candidates.append((wait, route))
    if not candidates:
        return None, None
    return min(candidates, key=lambda item: item[0])


def transient_retry_after(exc):
    """Seconds until a provider's own short rate-limit window clears, else None.

    A per-minute token limit answers "Please try again in 23.1s", which is a
    short pause rather than a dead provider: one real run aborted because the
    only remaining routes were inside that window. A daily quota ("retry in
    22h37m", "requests per day") is not worth waiting for.
    """
    text = str(exc or "")
    lowered = text.lower()
    if any(marker in lowered for marker in (
        "per day", "free_tier", "resource_exhausted", "daily quota",
    )):
        return None
    if re.search(r"[0-9]+\s*h\s*[0-9]+\s*m", lowered):
        return None
    if "429" not in text and "rate limit" not in lowered and "rate_limit" not in lowered:
        return None
    match = re.search(r"(try again|retry) in ([0-9]+(?:\.[0-9]+)?)\s*s", text, re.I)
    if not match:
        return None
    wait = float(match.group(2))
    if wait <= 0 or wait > 60:
        return None
    return wait


def is_reasoning_model(model):
    """Whether a model spends part of the completion budget on private thinking.

    That budget is shared with the answer, so a long JSON plan asked of such a
    model arrives truncated unless the thinking is kept short.
    """
    name = str(model or "").lower()
    return any(
        marker in name
        for marker in (
            "gpt-oss", "reasoning", "deepseek-r", "qwq", "-thinking",
            "/o1", "/o3", "/o4", "magistral", "nemotron",
        )
    )


JSON_SYSTEM_PROMPT = (
    "You are an expert documentary writer and visual producer. "
    "Follow the requested schema exactly. "
    "Return only one valid JSON object, with no markdown."
)

TEXT_SYSTEM_PROMPT = (
    "You are an expert documentary writer and visual producer. "
    "Follow the user's instructions exactly. "
    "Return only the document requested, with no preamble, "
    "commentary, or markdown code fences."
)


def call_openai_compatible(provider, api_key, model, prompt, raw_text=False):
    if provider == "Groq":
        url = (
            "https://api.groq.com/openai/v1/chat/completions"
        )

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

    else:
        url = (
            "https://openrouter.ai/api/v1/chat/completions"
        )

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": os.getenv(
                "OPENROUTER_SITE_URL",
                "https://github.com/"
            ),
            "X-Title": "Auto Documentary Video",
        }

    def build_payload(user_prompt):
        payload = {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": TEXT_SYSTEM_PROMPT if raw_text else JSON_SYSTEM_PROMPT,
                },
                {
                    "role": "user",
                    "content": user_prompt
                },
            ],
            "temperature": 0.35,
        }

        if provider == "Groq":
            payload["max_completion_tokens"] = 6000
            if is_reasoning_model(model):
                # A reasoning model spends this same completion budget on its
                # private thinking. A long plan then arrives cut off in the
                # middle of a JSON string (finish_reason "length"), which is how
                # one run lost its script on every provider in a row.
                payload["reasoning_effort"] = "low"
        else:
            payload["max_tokens"] = 6000
            if is_reasoning_model(model):
                payload["reasoning_effort"] = "low"
        return payload

    user_prompt = prompt

    for attempt in (1, 2):
        response = post_with_transient_retry(
            url,
            headers=headers,
            json=build_payload(user_prompt),
            timeout=(20, 180),
        )
        _observe_provider_response(provider, response, api_key=api_key, model=model)

        if response.status_code >= 400:
            detail = response.text[:700].replace("\n", " ")

            raise RuntimeError(
                f"{provider} HTTP {response.status_code}: {detail}"
            )

        data = response.json()
        if provider == "OpenRouter":
            QUOTA_ROUTER.invalidate_probe(_quota_credential_id(provider, api_key))

        choice = (data.get("choices") or [{}])[0] or {}
        finish_reason = str(choice.get("finish_reason") or "")
        content = (choice.get("message") or {}).get("content")
        if raw_text and finish_reason != "length":
            return str(content or "")
        try:
            if raw_text:
                # Only reachable when the reply was cut off (finish "length"):
                # fall into the same one-more-ask recovery as a truncated JSON.
                raise ValueError("the reply was cut off by the output limit")
            return extract_json_object(content)
        except Exception as exc:
            if finish_reason == "length" and attempt == 1:
                # The reply was cut off by the output limit, not answered badly.
                # One more request with an explicit size instruction recovers the
                # route instead of losing the whole script.
                print(
                    f"{provider}: the reply hit the output limit and was cut off; "
                    "asking again for one complete, shorter object."
                )
                user_prompt = (
                    prompt
                    + "\n\nIMPORTANT: your previous reply was cut off by the "
                    "output token limit and was unusable. Return the complete "
                    + ("document" if raw_text else "JSON object")
                    + " this time and keep every narration sentence short."
                )
                continue
            raise RuntimeError(
                f"{provider} returned an unreadable response: {exc}; "
                f"finish_reason={finish_reason!r}; body={str(data)[:700]}"
            ) from exc

    raise RuntimeError(f"{provider} returned no usable response.")


def call_gemini(api_key, model, prompt, raw_text=False):
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent"
    )

    generation_config = {"temperature": 0.55}
    if not raw_text:
        # JSON mode pins the response MIME type; text mode must not, or the
        # model answers a sectioned-document prompt with a JSON object.
        generation_config["responseMimeType"] = "application/json"

    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt}
                ]
            }
        ],
        "generationConfig": generation_config,
    }

    response = post_with_transient_retry(
        url,
        params={"key": api_key},
        json=payload,
        timeout=(20, 180),
    )
    _observe_provider_response("Gemini", response, api_key=api_key)

    if response.status_code >= 400:
        detail = response.text[:700].replace("\n", " ")

        raise RuntimeError(
            f"Gemini HTTP {response.status_code}: {detail}"
        )

    data = response.json()

    try:
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        return str(text or "") if raw_text else extract_json_object(text)

    except Exception as exc:
        raise RuntimeError(
            f"Gemini returned an unreadable response: {exc}; "
            f"body={str(data)[:700]}"
        ) from exc


def call_cloudflare_chat(api_token, account_id, model, prompt, raw_text=False):
    """Use Cloudflare Workers AI's OpenAI-compatible chat endpoint."""
    url = (
        "https://api.cloudflare.com/client/v4/accounts/"
        f"{account_id}/ai/v1/chat/completions"
    )
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": TEXT_SYSTEM_PROMPT if raw_text else (
                    "You are an expert documentary writer and visual producer. "
                    "Follow the requested schema exactly. Return only one valid JSON object."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.35,
        "max_tokens": 6000,
    }
    response = post_with_transient_retry(
        url,
        retries=1,
        headers=headers,
        json=payload,
        timeout=(20, 180),
    )
    _observe_provider_response("Cloudflare", response, account_id=account_id)
    if response.status_code >= 400:
        raise RuntimeError(
            f"Cloudflare AI HTTP {response.status_code}: "
            f"{response.text[:700].replace(chr(10), ' ')}"
        )
    try:
        data = response.json()
        content = data["choices"][0]["message"]["content"]
        return str(content or "") if raw_text else extract_json_object(content)
    except Exception as exc:
        raise RuntimeError(
            f"Cloudflare AI returned an unreadable response: {exc}; "
            f"body={response.text[:700]}"
        ) from exc


def call_json_with_providers(prompt, label="auxiliary request"):
    """Ask any available free provider for one JSON object.

    Used by the fact-check and script-repair stages. Routes are rebuilt each call
    so quota-aware ranking and key rotation still apply.
    """
    return _call_with_providers(prompt, label, raw_text=False)


def call_text_with_providers(prompt, label="text request", prefer=()):
    """Ask any available free provider for one plain-text document.

    Same quota-aware routes as the JSON helper, but every provider is called
    in text mode: no JSON-forcing system prompt and no JSON response MIME
    type, and the model's raw reply is returned unparsed. Used by stages
    whose contract is a formatted document rather than a JSON object
    (the MM20 Fase A master prompt).

    ``prefer`` names provider families in quality order for this call (the
    Fase A draft passes its writing routes first); see
    :func:`_call_with_providers`.
    """
    return _call_with_providers(prompt, label, raw_text=True, prefer=prefer)


def _call_with_providers(prompt, label, raw_text=False, prefer=()):
    routes = []
    for key_index, api_key in enumerate(GROQ_KEYS, 1):
        routes.append(_quota_route(
            "Groq", f"Groq key {key_index}", api_key,
            lambda api_key=api_key: call_openai_compatible(
                "Groq", api_key, GROQ_MODEL, prompt, raw_text=raw_text
            ),
        ))
    for key_index, api_key in enumerate(OPENROUTER_KEYS, 1):
        routes.append(_quota_route(
            "OpenRouter", f"OpenRouter key {key_index}", api_key,
            lambda api_key=api_key: call_openai_compatible(
                "OpenRouter", api_key, OPENROUTER_MODEL, prompt, raw_text=raw_text
            ),
            model=OPENROUTER_MODEL,
        ))
    for key_index, api_key in enumerate(GEMINI_KEYS, 1):
        routes.append(_quota_route(
            "Gemini", f"Gemini key {key_index}", api_key,
            lambda api_key=api_key: call_gemini(api_key, MODEL, prompt, raw_text=raw_text),
            route_id=f"Gemini::{QuotaAwareRouter.fingerprint(api_key)}",
        ))
    for key_index, credentials in enumerate(CLOUDFLARE_CREDENTIALS, 1):
        routes.append(_quota_route(
            "Cloudflare", f"Cloudflare AI key pair {key_index}", credentials["token"],
            lambda credentials=credentials: call_cloudflare_chat(
                credentials["token"], credentials["account_id"], CLOUDFLARE_CHAT_MODEL,
                prompt, raw_text=raw_text
            ),
            account_id=credentials["account_id"],
        ))

    if not routes:
        raise RuntimeError(
            f"No AI provider is configured for the {label}."
        )

    errors = []
    pending = list(routes)
    retryable = []
    retry_wait = None
    waited_for_cooldown = False
    while pending:
        # MM28: a caller may name provider families in quality order
        # (``prefer``). The quota router still ranks, but only inside the
        # best remaining tier; when that tier is entirely in cooldown the
        # call falls back to the remaining routes instead of starving —
        # preference orders the routes, it never excludes them.
        pool = pending
        for family in prefer or ():
            tier = [
                route for route in pending
                if str(route.get("provider") or "") == family
            ]
            if tier:
                pool = tier
                break
        ranked = QUOTA_ROUTER.rank_routes(pool)
        if not ranked and pool is not pending:
            ranked = QUOTA_ROUTER.rank_routes(pending)
        if not ranked:
            if not waited_for_cooldown:
                # Every route is inside a cooldown the router itself set (a Groq
                # per-minute window, for example). A run that stops here does so
                # with no failed request at all, so wait for the soonest reset.
                wait, route = _soonest_text_route(pending)
                if route is not None:
                    print(
                        f"{label}: every provider route is cooling down; waiting "
                        f"{wait:.0f}s for {route['name']}."
                    )
                    time.sleep(wait + 1)
                    waited_for_cooldown = True
                    continue
            break
        route = ranked[0]
        pending.remove(route)
        QUOTA_ROUTER.mark_selected(route)
        try:
            return route["run"](), route["name"]
        except Exception as exc:
            errors.append(f"{route['name']}: {exc}")
            print(f"{label}: {errors[-1]}")
            wait = transient_retry_after(exc)
            if wait:
                retryable.append(route)
                retry_wait = wait if retry_wait is None else min(retry_wait, wait)
    # Every route is inside a short rate-limit window: wait it out once instead
    # of ending the stage with a provider outage the pause would have cleared.
    if retryable and retry_wait:
        print(
            f"{label}: providers are rate limited for {retry_wait:.0f}s; "
            "waiting before one more attempt."
        )
        time.sleep(retry_wait + 1)
        for route in retryable:
            QUOTA_ROUTER.mark_selected(route)
            try:
                return route["run"](), route["name"]
            except Exception as exc:
                errors.append(f"{route['name']} (after waiting): {exc}")
                print(f"{label}: {errors[-1]}")
    if not errors:
        errors = [
            "{}: unavailable ({})".format(
                route["name"],
                (QUOTA_ROUTER.pools.get(str(route.get("scope"))) or {}).get(
                    "quota_detail"
                ) or "cooling down beyond the wait budget",
            )
            for route in routes
        ]
    raise RuntimeError(
        f"All configured AI providers failed during the {label}:\n- " + "\n- ".join(errors)
    )


def gemini_plan(topic, research_brief=None):
    """Generate the documentary plan through live quota-aware provider ranking."""
    prompt = documentary_prompt(topic, research_brief=research_brief)
    routes = []

    for key_index, api_key in enumerate(GROQ_KEYS, 1):
        routes.append(_quota_route(
            "Groq", f"Groq key {key_index}", api_key,
            lambda api_key=api_key: call_openai_compatible("Groq", api_key, GROQ_MODEL, prompt),
        ))

    for key_index, api_key in enumerate(OPENROUTER_KEYS, 1):
        routes.append(_quota_route(
            "OpenRouter", f"OpenRouter key {key_index}", api_key,
            lambda api_key=api_key: call_openai_compatible("OpenRouter", api_key, OPENROUTER_MODEL, prompt),
            model=OPENROUTER_MODEL,
        ))

    for key_index, api_key in enumerate(GEMINI_KEYS, 1):
        routes.append(_quota_route(
            "Gemini", f"Gemini key {key_index}", api_key,
            lambda api_key=api_key: call_gemini(api_key, MODEL, prompt),
            route_id=f"Gemini::{QuotaAwareRouter.fingerprint(api_key)}",
        ))


    for key_index, credentials in enumerate(CLOUDFLARE_CREDENTIALS, 1):
        routes.append(_quota_route(
            "Cloudflare", f"Cloudflare AI key pair {key_index}", credentials["token"],
            lambda credentials=credentials: call_cloudflare_chat(
                credentials["token"], credentials["account_id"], CLOUDFLARE_CHAT_MODEL, prompt
            ),
            account_id=credentials["account_id"],
        ))

    if not routes:
        raise RuntimeError(
            "No AI provider API key found. Configure at least one Groq, "
            "OpenRouter, Gemini, or Cloudflare AI token/account pair."
        )

    errors = []
    plan = None
    pending = list(routes)

    while pending:
        ranked = QUOTA_ROUTER.rank_routes(pending)
        if not ranked:
            break
        route = ranked[0]
        pending.remove(route)
        QUOTA_ROUTER.mark_selected(route)
        provider_name = route["name"]
        print(f"Quota-aware selection: {provider_name} (best currently known capacity).")

        try:
            candidate = validate_plan_candidate(route["run"]())
            plan = candidate
            print(f"Documentary plan generated successfully by {provider_name}.")
            print(
                "Narration length is decided by the measured voice-over, not by a "
                "word count; the script is measured and extended after speech."
            )
            break
        except Exception as exc:
            errors.append(f"{provider_name}: {exc}")
            print(errors[-1])
            if pending:
                print("Rechecking provider availability and ranking the remaining routes...")

    if plan is None:
        if not errors:
            errors.append("All routes are exhausted, cooling down, or unauthorized.")
        raise RuntimeError("All configured AI providers failed:\n- " + "\n- ".join(errors))

    Path("plan.json").write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Script ready: {len(plan['script'].split())} words, {len(plan['scenes'])} scenes.")
    return plan


def validate_plan_candidate(candidate):
    """Validate a generated/repaired/expanded plan and map its sentences.

    Shared by the initial plan, the fact-check repair pass and the duration
    recovery pass. Narration length is deliberately not checked here: the only
    length rule is the measured voice-over in the orchestrator, so a short or a
    long script is equally acceptable as long as the story is complete. What
    every plan must carry is the closing follow + comment CTA.
    """
    if not isinstance(candidate, dict):
        raise RuntimeError("Plan response is not a JSON object.")
    candidate["scenes"] = candidate.get("scenes", [])
    # MM7: the scene count follows the story. Four to twelve scenes are accepted;
    # no scene may be added just to satisfy a number.
    if (
        not isinstance(candidate["scenes"], list)
        or not MIN_PLAN_SCENES <= len(candidate["scenes"]) <= MAX_PLAN_SCENES
    ):
        raise RuntimeError(
            "AI returned an unusable plan. Expected "
            f"{MIN_PLAN_SCENES}-{MAX_PLAN_SCENES} scenes that follow the story, got "
            f"{len(candidate['scenes']) if isinstance(candidate['scenes'], list) else 'no list'}."
        )

    scene_narrations = []
    for scene_index, scene in enumerate(candidate["scenes"], 1):
        if not isinstance(scene, dict):
            raise RuntimeError(f"Scene {scene_index} is not a JSON object.")
        narration = re.sub(r"\s+", " ", str(scene.get("narration", ""))).strip()
        if not narration:
            raise RuntimeError(f"Scene {scene_index} has empty narration.")
        # The script is the scenes joined with a single space, and the
        # scene-to-sentence map then has to find each scene as whole sentences.
        # A scene narration the writer left without a closing mark would merge
        # with the next scene and the map would reject the plan.
        if not re.search(r"[.!?][\"'\u2019\u201d\)\]]*$", narration):
            narration = narration + "."
        scene["narration"] = narration
        scene_narrations.append(narration)

    candidate["script"] = " ".join(scene_narrations).strip()
    # The language is judged on the writer's narration only: the CTA is ours and
    # always written in the requested language, so it must not skew the check.
    if not reference_style.narration_language_matches(candidate["script"], SCRIPT_LANGUAGE):
        raise RuntimeError(
            f"Narration is not written in {LANGUAGE['name']}. "
            "The provider ignored the requested narration language."
        )
    # MM7.5: the CTA is the last spoken sentence of the narration, not metadata.
    narrations, cta_info = script_cta.enforce_cta(
        scene_narrations,
        SCRIPT_LANGUAGE,
        topic=candidate.get("title") or candidate.get("topic"),
        seed=candidate.get("hook"),
    )
    for scene, narration in zip(candidate["scenes"], narrations):
        scene["narration"] = narration
    candidate["script"] = " ".join(narrations).strip()
    candidate["cta"] = cta_info
    if cta_info["source"] == "appended":
        print(f"Closing CTA added to the final scene: {cta_info['text']}")

    hook = str(candidate.get("hook") or "").strip()
    if not hook:
        hook = split_sentences(candidate["script"])[0] if candidate["script"] else ""
        candidate["hook"] = hook
    hook_words = str(hook).split()
    if len(hook_words) > 12:
        # Keep the strongest opening clause but never invent a new sentence.
        candidate["hook"] = " ".join(hook_words[:12]).rstrip(",;:-") + "..."

    candidate["scenes"][0]["visual_type"] = "footage"
    # An AI-written visual research block is used only after validation; a
    # malformed block is dropped and rebuilt deterministically at search time.
    for scene in candidate["scenes"]:
        block = scene.get("visual_research")
        if not block:
            continue
        normalized = footage_queries.normalize_visual_research(block)
        if normalized:
            scene["visual_research"] = normalized
        else:
            scene.pop("visual_research", None)
    assign_scene_sentence_ranges(candidate)
    return candidate


def _research_sources(research_data):
    return [
        {"title": article.get("title"), "url": article.get("url")}
        for article in (research_data or {}).get("articles") or []
    ]


def _verify_claims(script, claims, research_data, label="fact check"):
    sources = _research_sources(research_data)
    prompt = research_module.fact_check_prompt(
        script, claims, research_data.get("brief", ""), sources=sources
    )
    payload, provider = call_json_with_providers(prompt, label)
    result = research_module.summarise_verification(payload, claims, sources=sources)
    result["provider"] = provider
    result["research_articles"] = sources
    return result


# Scene counts are derived from the story, never padded to a quota.
MIN_PLAN_SCENES = 4
MAX_PLAN_SCENES = 12
# There is no minimum or maximum narration length. Word counts are never a
# quality signal and never reject a script: the only length rule is the measured
# voice-over, which the orchestrator grows to MIN_VIDEO_DURATION by extending the
# script with sourced detail and speaking it again.

# A fact-check that checked nothing is a failure, not a pass.
MIN_FACT_CHECK_CLAIMS = 3
# A legitimately atmospheric script can have no factual claim at all, but that
# is a different outcome from the extractor failing to read the narration.
NO_CLAIMS_COVERAGE = 0.8


# A claim the extractor writes down so differently that almost none of its
# significant words appear in any narration sentence is not a claim of this
# script; verifying it would block a run over text that is never spoken.
CLAIM_PRESENCE_RATIO = 0.6


def _normalise_for_match(text):
    return re.sub(r"[^a-z0-9 ]+", " ", str(text or "").lower()).strip()


def _drop_claims_absent_from_script(claims, script):
    """Keep only claims the narration actually says.

    The semantic extractor is told to copy sentences verbatim, but it can still
    return a sentence the script does not contain. Such a claim can never be
    pruned from the narration either, so before an earlier fix one hallucinated
    claim aborted the whole run.
    """
    script_norm = _normalise_for_match(script)
    sentence_words = [
        {word for word in _normalise_for_match(sentence).split() if len(word) > 3}
        for sentence in split_sentences(script)
    ]
    kept = []
    absent = []
    for claim in claims:
        claim_norm = _normalise_for_match(claim)
        if not claim_norm:
            continue
        if claim_norm in script_norm:
            kept.append(claim)
            continue
        words = {word for word in claim_norm.split() if len(word) > 3}
        known = bool(words) and any(
            len(words & sentence) / float(len(words)) >= CLAIM_PRESENCE_RATIO
            for sentence in sentence_words
        )
        (kept if known else absent).append(claim)
    if absent:
        print(
            "Claim extraction returned "
            f"{len(absent)} claim(s) that the narration does not contain; they "
            "are not verified and cannot block the run: "
            + " | ".join(str(item)[:120] for item in absent[:3])
        )
    return kept


def _is_playlist_closer(sentence):
    """True for the closing playlist invitation, which asserts nothing.

    The spoken CTA names our own playlist (*The Bigger Picture in 1 Minute*).
    No research source can support that name, so verifying it as a factual claim
    turned a correct narration into a failed run. It is an invitation, not a
    statement about the world, so it is classified as non-factual.
    """
    text = str(sentence or "")
    return bool(script_cta.is_cta_sentence(text) or script_cta.PLAYLIST_PATTERN.search(text))


def _split_playlist_closers(claims, non_factual):
    """Move playlist/CTA sentences out of the factual claims."""
    kept = []
    moved = []
    for claim in claims:
        (moved if _is_playlist_closer(claim) else kept).append(claim)
    seen = {str(item).lower() for item in non_factual}
    for item in moved:
        if str(item).lower() not in seen:
            non_factual.append(item)
            seen.add(str(item).lower())
    return kept, non_factual


def analyse_script_claims(script):
    """Classify every narration sentence as a factual claim or non-factual.

    The semantic extractor is asked to account for the whole script. Sentences it
    leaves out are recorded as skipped and then re-read by the sentence-level
    analyser, so a claim can never disappear from verification silently. The
    heuristic path is only used when no provider is reachable.
    """
    script = str(script or "").strip()
    analysis = {
        "claims": [],
        "non_factual": [],
        "source": "none",
        "provider": None,
        "coverage": research_module.claim_coverage(script, [], []),
        "skipped_sentences": [],
        "error": None,
    }
    if not script:
        return analysis

    try:
        payload, provider = call_json_with_providers(
            research_module.claims_prompt(script), "claim extraction"
        )
        semantic = research_module.parse_claim_analysis(payload)
        if semantic["claims"] or semantic["non_factual"]:
            analysis.update(
                claims=semantic["claims"],
                non_factual=semantic["non_factual"],
                source=f"semantic:{provider}",
                provider=provider,
            )
            analysis["coverage"] = research_module.claim_coverage(
                script, analysis["claims"], analysis["non_factual"]
            )
            uncovered = list(analysis["coverage"].get("uncovered_sentences") or [])
            if uncovered:
                # Sentences the extractor skipped are still part of the script.
                # Re-read them individually instead of letting them vanish.
                extra = research_module.extract_claims(" ".join(uncovered))
                known = {claim.lower() for claim in analysis["claims"]}
                # Every non-question statement in the uncovered set is treated as
                # a claim: verifying too much is safe, dropping a claim is not.
                extra.extend(
                    sentence for sentence in uncovered
                    if len(sentence.split()) >= 4
                    and not sentence.rstrip().endswith("?")
                )
                added = []
                for claim in extra:
                    if claim.lower() in known:
                        continue
                    known.add(claim.lower())
                    added.append(claim)
                if added:
                    analysis["claims"].extend(added)
                    print(
                        f"Claim extraction skipped {len(uncovered)} sentence(s); "
                        f"{len(added)} were recovered as claims for verification."
                    )
                analysis["skipped_sentences"] = [
                    sentence for sentence in uncovered
                    if sentence.lower() not in {claim.lower() for claim in analysis["claims"]}
                ]
            analysis["claims"] = _drop_claims_absent_from_script(
                analysis["claims"], script
            )
            # A CTA sentence is often the one the extractor leaves uncovered and
            # the recovery step re-reads as a claim; the closing invitation must
            # never be verified against the research.
            analysis["claims"], analysis["non_factual"] = _split_playlist_closers(
                analysis["claims"], analysis["non_factual"]
            )
            analysis["coverage"] = research_module.claim_coverage(
                script, analysis["claims"], analysis["non_factual"]
            )
            return analysis
        analysis["error"] = "The semantic extractor returned no sentence classification."
        print("Claim extraction returned no usable classification; falling back to sentence-level analysis.")
    except Exception as exc:
        analysis["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        print(
            "Semantic claim extraction unavailable "
            f"({str(exc)[:200]}); using sentence-level analysis."
        )

    heuristic = research_module.extract_claims(script)
    claims, non_factual = _split_playlist_closers(heuristic, [])
    analysis.update(claims=claims, non_factual=non_factual, source="heuristic")
    analysis["coverage"] = research_module.claim_coverage(script, claims, non_factual)
    analysis["skipped_sentences"] = list(
        analysis["coverage"].get("uncovered_sentences") or []
    )
    return analysis


def extract_script_claims(script):
    """Backwards-compatible wrapper: semantic claims plus their provenance."""
    analysis = analyse_script_claims(script)
    return analysis["claims"], analysis["source"]


def _fail_fact_check(research_data, status, message, analysis=None, verification=None):
    """Record the failed fact-check state in fact_check.json before aborting.

    The claims and their verdicts are kept. An earlier version wrote an empty
    claim list here, so the only place that said *which* claim was unsupported
    was a log line nobody without account access could read.
    """
    analysis = analysis or {}
    verification = verification or {}
    payload = {
        "status": status,
        "overall": "fail",
        "claims": list(verification.get("claims") or []),
        "checked": int(verification.get("checked") or 0),
        "supported": int(verification.get("supported") or 0),
        "unsupported": int(verification.get("unsupported") or 0),
        "contradicted": int(verification.get("contradicted") or 0),
        "rejected_claims": [
            {
                "claim": item.get("claim"),
                "verdict": item.get("verdict"),
                "evidence": item.get("evidence"),
            }
            for item in (verification.get("claims") or [])
            if item.get("verdict") != "supported"
        ],
        "claim_source": analysis.get("source"),
        "coverage": analysis.get("coverage"),
        "skipped_sentences": analysis.get("skipped_sentences") or [],
        "error": analysis.get("error"),
        "research_articles": _research_sources(research_data),
    }
    try:
        research_module.write_research_files(research_data, payload)
    except Exception as exc:
        print(f"Could not persist the failed fact-check report: {exc}")
    raise RuntimeError(message)


def _retrieve_evidence_for_rejected_claims(plan, verification, research_data, claims):
    """Look up the passages the rejected claims need, then re-verify.

    Rewriting a script is not research. When a claim is unsupported, the honest
    next step is to find the passage that actually discusses it and re-run the
    same evidence-bound verifier against that enriched material. If nothing new
    is found, the original verdicts stand and the repair path continues.
    """
    rejected = [
        item.get("claim") for item in (verification.get("claims") or [])
        if item.get("verdict") in ("unsupported", "contradicted") and item.get("claim")
    ]
    if not rejected:
        return verification

    languages = []
    topic_language = str(research_data.get("topic_language") or "").strip()
    for language in (topic_language, SCRIPT_LANGUAGE, "en"):
        if language and language not in languages:
            languages.append(language)

    try:
        retrieval = research_module.gather_claim_evidence(
            rejected,
            languages=languages,
            topic_terms=research_data.get("topic_terms") or [],
        )
    except Exception as exc:
        print(f"Claim evidence retrieval failed: {str(exc)[:300]}")
        return verification

    if not retrieval.get("brief"):
        # MM14: Wikipedia is one source family. When it has no passage for a
        # rejected claim, look for the same claim on the open web before
        # giving up on it, so the re-verification judges the claim against a
        # genuinely different source instead of the same encyclopaedia.
        try:
            web_retrieval = research_module.gather_web_claim_evidence(
                rejected,
                topic_terms=research_data.get("topic_terms") or [],
            )
        except Exception as exc:
            print(f"Web claim evidence retrieval failed: {str(exc)[:300]}")
            web_retrieval = None
        if web_retrieval and web_retrieval.get("brief"):
            print(
                "Wikipedia had no passage for "
                f"{len(rejected)} rejected claim(s); using "
                f"{len(web_retrieval.get('articles') or [])} non-Wikipedia "
                "web source(s) as the evidence instead."
            )
            retrieval = web_retrieval
            research_data["claim_evidence_from_web"] = True

    if not retrieval.get("brief"):
        print(
            "Claim evidence retrieval found no new passage for "
            f"{len(rejected)} rejected claim(s); keeping the original verdicts."
        )
        return verification

    existing = str(research_data.get("brief") or "")
    research_data["brief"] = (existing + "\n\n" + retrieval["brief"]).strip()
    research_data.setdefault("articles", []).extend(retrieval.get("articles") or [])
    research_data["claim_evidence"] = {
        "from_web": bool(research_data.get("claim_evidence_from_web")),
        "queries": retrieval.get("queries") or [],
        "characters": retrieval.get("characters") or 0,
        "sources": [
            {"title": article.get("title"), "url": article.get("url")}
            for article in retrieval.get("articles") or []
        ],
    }
    print(
        "Retrieved "
        f"{len(retrieval.get('articles') or [])} additional source(s) for "
        f"{len(rejected)} rejected claim(s); re-verifying against the enriched brief."
    )
    try:
        rechecked = _verify_claims(
            plan["script"], claims, research_data,
            label="fact check with retrieved evidence",
        )
    except Exception as exc:
        # Re-checking against the extra passages only ever makes a verdict more
        # generous. If no provider can be reached right now, the verdicts we
        # already have still stand and the repair path continues instead of the
        # whole run aborting on an optional step.
        print(
            "Re-verification against the retrieved evidence could not run "
            f"({str(exc)[:300]}); keeping the original verdicts."
        )
        return verification
    rechecked["evidence_retrieval"] = research_data["claim_evidence"]
    return rechecked


def _rebuild_script_from_scenes(plan):
    """Re-derive the script text, the closing CTA and the scene sentence map.

    Called after narration sentences are pruned, so the voice-over, subtitles
    and scene timing all follow the text that is actually spoken.
    """
    narrations, cta_info = script_cta.enforce_cta(
        [scene.get("narration", "") for scene in plan.get("scenes") or []],
        SCRIPT_LANGUAGE,
        topic=plan.get("title") or plan.get("topic"),
        seed=plan.get("hook"),
    )
    for scene, narration in zip(plan.get("scenes") or [], narrations):
        scene["narration"] = narration
    plan["script"] = " ".join(narrations).strip()
    plan["cta"] = cta_info
    assign_scene_sentence_ranges(plan)


def prune_unsupported_sentences(plan, unsupported, reason="unsupported"):
    """Delete narration sentences whose claims the research could not support.

    A repair model can hand back the very same unsupported sentence twice. The
    rule this pipeline enforces is that only verified claims are spoken, so the
    sentence is removed instead of the run being allowed to narrate it. Returns
    the removed sentences so the report can name exactly what was dropped.
    """
    def normalise(text):
        return re.sub(r"[^a-z0-9 ]+", " ", str(text or "").lower()).strip()

    def significant(text):
        return {word for word in normalise(text).split() if len(word) > 3}

    targets = [
        item.get("claim") for item in unsupported if isinstance(item, dict)
    ]
    # A claim often comes back as a condensed version of the sentence it was read
    # from, so an exact substring test misses it and the sentence stays in the
    # script. Compare significant words instead.
    targets = [
        (normalise(claim), significant(claim)) for claim in targets
        if len(significant(claim)) >= 3
    ]
    if not targets:
        return []

    removed = []
    emptied = []
    for scene in plan.get("scenes") or []:
        sentences = split_sentences(scene.get("narration", ""))
        if not sentences:
            continue
        kept = []
        dropped = []
        for sentence in sentences:
            candidate = normalise(sentence)
            sentence_words = significant(sentence)
            matches = False
            for target_text, target_words in targets:
                if not candidate or not target_words:
                    continue
                if target_text in candidate or candidate in target_text:
                    matches = True
                    break
                overlap = len(target_words & sentence_words) / len(target_words)
                if overlap >= UNSUPPORTED_SENTENCE_MATCH_RATIO:
                    matches = True
                    break
            if matches:
                dropped.append(sentence)
            else:
                kept.append(sentence)
        if not dropped:
            continue
        if kept:
            scene["narration"] = " ".join(kept).strip()
            removed.extend(dropped)
        else:
            # The scene existed only to speak the unsupported sentence. Blanking
            # it is not allowed and keeping it would narrate an unverified
            # claim, so the scene is remembered here and dropped below when the
            # plan still keeps enough scenes.
            emptied.append((scene, scene.get("narration", ""), dropped))

    if emptied:
        scenes = list(plan.get("scenes") or [])
        emptied_ids = {id(scene) for scene, _, _ in emptied}
        remaining = [scene for scene in scenes if id(scene) not in emptied_ids]
        if len(remaining) >= MIN_PLAN_SCENES:
            for scene, narration, dropped in emptied:
                print(
                    "Fact check: dropped a scene whose only narration was an "
                    f"{reason} claim instead of speaking it: "
                    + str(narration)[:160]
                )
                removed.extend(dropped)
                scene["narration"] = ""
            plan["scenes"] = remaining
        else:
            # Dropping the scene would leave the plan below the minimum scene
            # count, so the claim stays supported by nothing and the caller
            # still fails the fact check honestly.
            print(
                "Fact check: a scene's only narration is an "
                f"{reason} claim, but removing the scene would leave fewer than "
                f"{MIN_PLAN_SCENES} scenes; the claim cannot be pruned."
            )
    return removed


def fact_check_plan(plan, research_data, max_repairs=2):
    """Verify every factual claim and repair contradicted/unsupported wording.

    Requirements enforced here:
    * each claimant gets a verdict, evidence and (when available) the cited
      source title/URL stored in fact_check.json;
    * a script with no factual claim is reported separately from an extraction
      failure, and neither can be turned into a PASS;
    * sentences skipped by the extractor are recorded, never dropped;
    * unsupported or contradicted wording is repaired and re-verified, and the
      run aborts rather than shipping unverified factual claims.
    """
    analysis = analyse_script_claims(plan.get("script", ""))
    claims = list(analysis["claims"])
    claim_source = analysis["source"]
    coverage = analysis.get("coverage") or {}

    if not claims:
        script_sentences = int(coverage.get("script_sentences") or 0)
        non_factual = analysis.get("non_factual") or []
        looks_classified = (
            bool(non_factual)
            and float(coverage.get("coverage") or 0.0) >= NO_CLAIMS_COVERAGE
            and script_sentences > 0
        )
        if looks_classified:
            _fail_fact_check(
                research_data,
                "no_factual_claims",
                "Fact check: the script contains no verifiable factual claim "
                f"({len(non_factual)} sentence(s) classified as non-factual via "
                f"{claim_source}). This is a legitimate no-claim narration, so the "
                "run stops instead of issuing a PASS with nothing checked.",
                analysis,
            )
        _fail_fact_check(
            research_data,
            "extraction_failed",
            "Fact check failed to extract claims from the script "
            f"(source={claim_source}, error={analysis.get('error')}). No claim was "
            "verified, so no PASS is possible.",
            analysis,
        )

    if len(claims) < MIN_FACT_CHECK_CLAIMS:
        _fail_fact_check(
            research_data,
            "insufficient_claims",
            "Fact check could not identify at least "
            f"{MIN_FACT_CHECK_CLAIMS} verifiable claims in the script "
            f"(found {len(claims)} via {claim_source}). A PASS without checked "
            "claims is not allowed; the script must be regenerated with concrete, "
            "verifiable statements.",
            analysis,
        )

    verification = _verify_claims(plan["script"], claims, research_data)
    verification = _retrieve_evidence_for_rejected_claims(plan, verification, research_data, claims)
    verification["claim_source"] = claim_source
    verification["coverage"] = coverage
    verification["skipped_sentences"] = analysis.get("skipped_sentences") or []
    verification["status"] = "checked"
    print(
        f"Fact check: {verification['supported']} supported "
        f"({verification.get('sourced_supports', 0)} with a cited source), "
        f"{verification['unsupported']} unsupported, "
        f"{verification['contradicted']} contradicted "
        f"(overall {verification['overall']}); sentence coverage "
        f"{float(coverage.get('coverage') or 0.0):.0%}."
    )

    repairs = 0
    while verification["overall"] != "pass" and repairs < max_repairs:
        repairs += 1
        problems = "\n".join(
            f"- {item['claim']} ({item['verdict']}): {item['evidence']}"
            for item in verification["claims"]
            if item["verdict"] != "supported"
        )
        scene_count = len(plan.get("scenes") or [])
        prompt = (
            "You are correcting a documentary script so that every factual claim "
            "is supported. Rewrite only what is necessary; keep the same story "
            "and the same visual queries. Remove, correct or soften each "
            "problem claim. Do not add new numbers, dates or quotations that the "
            "source material does not contain.\n\n"
            "RULES FOR THE REWRITE:\n"
            "- A contradicted claim is wrong. Never restate it in any form, and do "
            "not replace it with a similar statistic.\n"
            "- Do not introduce any new number, share, percentage, date or "
            "superlative (largest, biggest, most, only) unless those exact words "
            "appear in the source material. Describe the mechanism instead.\n"
            "- Deleting a sentence is allowed. Replacing a removed claim with "
            "another unverifiable dramatic line is not: correctness comes first "
            "and length is never a reason to keep a claim.\n"
            "- Keep at least three separate sentences that make a checkable "
            "statement the source material supports.\n\n"
            f"SOURCE MATERIAL:\n{research_data.get('brief') or '(none supplied)'}\n\n"
            f"CURRENT PLAN JSON:\n{json.dumps(plan, ensure_ascii=False)[:9000]}\n\n"
            f"PROBLEMS:\n{problems}\n\n"
            "Return ONLY the same JSON object schema: title, hook, script, and "
            f"exactly {scene_count} scenes each with narration, visual_query, "
            "visual_queries, source_label, source_url. Write the narration in "
            f"{LANGUAGE['name']} and keep the final sentence as a call to action "
            "that asks the viewer to follow and to comment. There is no word "
            "limit: keep exactly the sentences the corrected story needs."
        )
        repaired = None
        provider = None
        repair_prompt = prompt
        for attempt in range(1, 3):
            try:
                payload, provider = call_json_with_providers(repair_prompt, "fact-check repair")
                # A corrected script is allowed to be shorter than a fresh one:
                # removing an unsupported claim must not be rejected by the
                # length gate that the later duration expansion restores. That
                # rejection used to abort the repair and fail the whole run.
                repaired = validate_plan_candidate(payload)
                break
            except Exception as exc:
                print(f"Fact-check repair attempt {attempt} failed: {str(exc)[:300]}")
                repair_prompt = (
                    prompt
                    + "\n\nYour previous answer was rejected by the plan validator: "
                    + str(exc)[:300]
                    + "\nReturn a corrected JSON object that fixes exactly that problem. "
                    "Every sentence must stay supported by the source material; do not "
                    "invent numbers, dates or superlatives to reach a length."
                )
        if repaired is None:
            break
        plan.clear()
        plan.update(repaired)
        repaired_analysis = analyse_script_claims(plan["script"])
        repaired_claims = repaired_analysis["claims"]
        if len(repaired_claims) < MIN_FACT_CHECK_CLAIMS:
            _fail_fact_check(
                research_data,
                "insufficient_claims_after_repair",
                "The repaired script no longer contains enough verifiable claims "
                f"({len(repaired_claims)} via {repaired_analysis['source']}); "
                "refusing to report a fact-check pass.",
                repaired_analysis,
            )
        verification = _verify_claims(
            plan["script"],
            repaired_claims,
            research_data,
            label="fact-check re-verification",
        )
        verification["claim_source"] = repaired_analysis["source"]
        verification["coverage"] = repaired_analysis.get("coverage")
        verification["skipped_sentences"] = repaired_analysis.get("skipped_sentences") or []
        verification["repair_provider"] = provider
        verification["repair_attempt"] = repairs
        verification["status"] = "checked"
        print(
            f"Fact check after repair {repairs}: {verification['supported']} supported, "
            f"{verification['unsupported']} unsupported, "
            f"{verification['contradicted']} contradicted."
        )

    contradicted = [
        item for item in verification["claims"]
        if item["verdict"] == "contradicted"
    ]
    if contradicted:
        # A contradicted claim is wrong, not merely unsupported, so it must never
        # be spoken. Delete the sentence carrying it and verify the shortened
        # script instead of aborting the whole video over one sentence.
        removed = prune_unsupported_sentences(plan, contradicted, reason="contradicted")
        if removed:
            print(
                "Fact check: dropped "
                f"{len(removed)} contradicted sentence(s) from the narration "
                "instead of speaking a claim the source contradicts: "
                + " | ".join(sentence[:160] for sentence in removed[:3])
            )
            _rebuild_script_from_scenes(plan)
            pruned_analysis = analyse_script_claims(plan["script"])
            if len(pruned_analysis["claims"]) < MIN_FACT_CHECK_CLAIMS:
                _fail_fact_check(
                    research_data,
                    "insufficient_claims_after_pruning",
                    "Removing the contradicted sentence left fewer than "
                    f"{MIN_FACT_CHECK_CLAIMS} verifiable claims, so the "
                    "narration cannot be verified.",
                    pruned_analysis,
                )
            verification = _verify_claims(
                plan["script"],
                pruned_analysis["claims"],
                research_data,
                label="fact-check after removing contradicted sentences",
            )
            verification["claim_source"] = pruned_analysis["source"]
            verification["coverage"] = pruned_analysis.get("coverage")
            verification["skipped_sentences"] = pruned_analysis.get("skipped_sentences") or []
            verification["pruned_sentences"] = (removed + (verification.get("pruned_sentences") or []))
            verification["status"] = "checked"
            contradicted = [
                item for item in verification["claims"]
                if item["verdict"] == "contradicted"
            ]
            print(
                f"Fact check after removing {len(removed)} contradicted sentence(s): "
                f"{verification['supported']} supported, "
                f"{verification['unsupported']} unsupported, "
                f"{verification['contradicted']} contradicted."
            )
    if contradicted:
        _fail_fact_check(
            research_data,
            "contradicted",
            "Fact check found claims contradicted by the source material after "
            "repair: " + " | ".join(
                f"{item['claim']} ({item['evidence']})" for item in contradicted
            ),
            analysis,
            verification,
        )

    unsupported = [
        item for item in verification["claims"]
        if item["verdict"] == "unsupported"
    ]
    if unsupported:
        allow = os.getenv("ALLOW_UNSUPPORTED_CLAIMS", "").strip().lower() in (
            "1", "true", "yes", "on"
        )
        if not allow:
            # A repair pass can keep an unsupported sentence alive. Delete it and
            # verify the shortened script, so the narration never speaks a claim
            # the research could not support.
            for prune_round in range(1, 3):
                removed = prune_unsupported_sentences(plan, unsupported)
                if not removed:
                    break
                print(
                    "Fact check: removed "
                    f"{len(removed)} unsupported sentence(s) from the narration "
                    "instead of speaking an unverified claim: "
                    + " | ".join(sentence[:160] for sentence in removed[:3])
                )
                # The scene-to-sentence map has to follow the shortened script,
                # otherwise subtitles and voice-over timing would use stale text.
                _rebuild_script_from_scenes(plan)

                pruned_analysis = analyse_script_claims(plan["script"])
                if len(pruned_analysis["claims"]) < MIN_FACT_CHECK_CLAIMS:
                    _fail_fact_check(
                        research_data,
                        "insufficient_claims_after_pruning",
                        "Removing the unsupported sentence left fewer than "
                        f"{MIN_FACT_CHECK_CLAIMS} verifiable claims, so the "
                        "narration cannot be verified.",
                        pruned_analysis,
                    )
                verification = _verify_claims(
                    plan["script"],
                    pruned_analysis["claims"],
                    research_data,
                    label="fact-check after removing unsupported sentences",
                )
                verification["claim_source"] = pruned_analysis["source"]
                verification["coverage"] = pruned_analysis.get("coverage")
                verification["skipped_sentences"] = pruned_analysis.get("skipped_sentences") or []
                verification["pruned_sentences"] = removed
                verification["prune_round"] = prune_round
                verification["status"] = "checked"

                pruned_contradicted = [
                    item for item in verification["claims"]
                    if item["verdict"] == "contradicted"
                ]
                if pruned_contradicted:
                    _fail_fact_check(
                        research_data,
                        "contradicted",
                        "Fact check found claims contradicted by the source material "
                        "after removing the unsupported sentences: "
                        + " | ".join(
                            f"{item['claim']} ({item['evidence']})"
                            for item in pruned_contradicted
                        ),
                        analysis,
                        verification,
                    )
                unsupported = [
                    item for item in verification["claims"]
                    if item["verdict"] == "unsupported"
                ]
                print(
                    f"Fact check after removing {len(removed)} sentence(s): "
                    f"{verification['supported']} supported, "
                    f"{verification['unsupported']} unsupported, "
                    f"{verification['contradicted']} contradicted."
                )
            if unsupported:
                _fail_fact_check(
                    research_data,
                    "unsupported",
                    "Fact check could not support "
                    f"{len(unsupported)} claim(s) after {max_repairs} repair "
                    "attempt(s) and could not remove them from the narration, "
                    "so the script is not safe to narrate: "
                    + " | ".join(item["claim"] for item in unsupported[:6])
                    + ". Set ALLOW_UNSUPPORTED_CLAIMS=1 only to keep such wording "
                    "with an explicit flag in fact_check.json.",
                    analysis,
                    verification,
                )
        flagged = [
            {"claim": item["claim"], "evidence": item["evidence"]}
            for item in unsupported
        ]
        verification["flagged_claims"] = flagged
        if allow and unsupported:
            print(
                "Fact-check warning: ALLOW_UNSUPPORTED_CLAIMS is set; "
                f"{len(unsupported)} unsupported claim(s) stay in the script and are "
                "flagged in fact_check.json."
            )

    return verification


def extend_plan_for_duration(plan, research_brief, target_words=None):
    """Ask the writer to deepen the script until the spoken VO reaches 70s.

    There is no word minimum and no word maximum. ``target_words`` is only an
    estimate of how much script the measured speaking rate needs for
    ``MIN_VIDEO_DURATION`` seconds; the orchestrator speaks the result and
    measures the real audio, so the estimate never becomes a hard limit and a
    draft of any length is accepted here.
    """
    estimate_note = (
        f"The measured speaking rate suggests about {int(target_words)} words for "
        f"{MIN_VIDEO_DURATION:.0f} seconds, but that is an estimate, not a limit: "
        "write as much as the story honestly needs. "
        if target_words else ""
    )
    prompt = (
        "A documentary voice-over measured shorter than the required "
        f"{MIN_VIDEO_DURATION:.0f} seconds. Deepen the narration so the spoken "
        f"voice-over reaches at least {MIN_VIDEO_DURATION:.0f} seconds. "
        + estimate_note
        + "Add concrete, source-supported detail, a clearer mechanism, or a "
        "stronger transition; never add filler, repetition, or unsupported "
        "numbers. Keep the current number of scenes (never add a scene just to "
        "lengthen the video), keep every visual query usable, keep the hook at 12 "
        "words or fewer, and end the narration with a call to action that asks the "
        "viewer to follow and to comment.\n\n"
        f"SOURCE MATERIAL:\n{research_brief or '(none supplied)'}\n\n"
        f"CURRENT PLAN JSON:\n{json.dumps(plan, ensure_ascii=False)[:9000]}\n\n"
        "Return ONLY the same JSON object schema: title, hook, script, and the "
        f"same {len(plan.get('scenes') or [])} scenes each with narration, "
        "visual_query, visual_queries, source_label, source_url. Narration "
        f"language: {LANGUAGE['name']}."
    )
    # A provider can under-deliver, and one ignored answer used to end the run at
    # a 40-second voice-over. Ask again when the estimate was missed, but keep the
    # longest answer: no draft is rejected for its length.
    attempts = 0
    current_prompt = prompt
    extended = None
    provider = None
    words = 0
    while attempts < 3:
        attempts += 1
        payload, provider = call_json_with_providers(current_prompt, "duration extension")
        candidate = validate_plan_candidate(payload)
        words = len(candidate["script"].split())
        if extended is None or words > len(extended["script"].split()):
            extended = candidate
        if not target_words or words >= int(target_words):
            break
        print(
            f"Duration recovery: the provider returned {words} words "
            f"(attempt {attempts}/3, about {int(target_words)} estimated); asking for "
            "more sourced detail."
        )
        current_prompt = (
            prompt
            + f"\n\nYour previous answer was shorter than the measured rate needs "
            f"(about {int(target_words)} words for {MIN_VIDEO_DURATION:.0f}s). Deepen "
            "each scene with source-supported detail. Do not repeat sentences, do "
            "not pad, and do not invent numbers, dates or superlatives."
        )

    # The footage for each scene was already downloaded and visually verified
    # against the original narration, so keep both the approved media and its
    # visual intent when the wording is deepened.
    carry_over = (
        "media_file", "visual_type", "selected_footage_source",
        "selected_footage_tags", "selected_footage_url", "source", "creator",
        "page_url", "license", "coverr_attribution", "source_video_dimensions",
        "smart_vertical_reframe", "reused_footage_from_scene",
        "footage_search_retry_count", "footage_search_retry_queries",
    )
    for old_scene, new_scene in zip(plan.get("scenes", []), extended["scenes"]):
        for key in carry_over:
            if key in old_scene:
                new_scene[key] = old_scene[key]
        if old_scene.get("visual_query"):
            new_scene["visual_query"] = old_scene["visual_query"]
        if old_scene.get("visual_queries"):
            new_scene["visual_queries"] = old_scene["visual_queries"]
    print(
        f"Duration recovery: script expanded to "
        f"{len(extended['script'].split())} words by {provider} "
        "(length is not judged by a word rule; the next voice-over is measured)."
    )
    return extended


def assign_scene_sentence_ranges(plan):
    """Map each scene to exact script sentences.

    The script is these scene narrations joined with a space, so the map is
    derivable from the narrations themselves. A scene the splitter cannot match
    word for word (an odd mark, a repair reply that re-punctuated a sentence) is
    placed by the sentences it actually spells out instead of rejecting a plan
    that is otherwise ready: one stray character used to end a whole run with
    "not an exact consecutive passage from the script".
    """
    sentences = split_sentences(plan["script"])

    normalized = [
        " ".join(normalize_words(s))
        for s in sentences
    ]

    total = len(sentences)
    cursor = 0

    for index, scene in enumerate(plan["scenes"]):
        narration = str(
            scene.get("narration", "")
        ).strip()

        target = " ".join(
            normalize_words(narration)
        )

        if not target:
            raise RuntimeError(
                f"Scene {index + 1} has no narration."
            )

        target_words = target.split()
        found = None

        for start in range(cursor, total):
            joined = []

            for end in range(
                start,
                min(total, start + 5)
            ):
                joined.extend(
                    normalized[end].split()
                )

                if joined == target_words:
                    found = (start, end)
                    break

                if len(joined) >= len(target_words):
                    break

            if found:
                break

        if not found:
            count = max(1, len(split_sentences(narration)))
            start = min(cursor, max(0, total - 1))
            end = min(total - 1, start + count - 1)
            found = (start, max(start, end))
            print(
                f"Scene {index + 1} narration could not be matched word for word "
                "in the script; it is mapped by its own sentence count instead of "
                "rejecting the plan."
            )

        scene["sentence_start"] = found[0]
        scene["sentence_end"] = found[1]

        cursor = found[1] + 1

    if cursor != len(sentences):
        raise RuntimeError(
            "Some script sentences are not assigned to a scene."
        )


# ============================================================
# FOOTAGE SEARCH AND RELEVANCE
# ============================================================

def download_stream(url, dest, source=None, max_bytes=None):
    """Stream a candidate to disk with adaptive byte limits and HTTP Range resume."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    byte_limit = int(max_bytes or MAX_CLIP_BYTES)
    if byte_limit <= 0 or byte_limit > MAX_EXCEPTIONAL_CLIP_BYTES:
        raise ValueError("Download byte limit is outside the configured safety range.")

    is_commons = is_wikimedia_url(url)
    source = "Wikimedia Commons" if is_commons else (source or "Internet Archive")
    max_attempts = 3
    started_at = time.monotonic()
    dest.unlink(missing_ok=True)

    for attempt in range(1, max_attempts + 1):
        offset = part.stat().st_size if part.is_file() else 0
        headers = {
            "User-Agent": WIKIMEDIA_USER_AGENT if is_commons else (
                "AutoDocumentaryVideo/5.0 (+https://github.com/nikmatpertama-sys/auto-documentary-video)"
            )
        }
        if offset > 0:
            headers["Range"] = f"bytes={offset}-"

        try:
            with _footage_source_get(
                source,
                url,
                stream=True,
                timeout=(25, 180),
                headers=headers,
            ) as response:
                status = int(getattr(response, "status_code", 0) or 0)
                if status == 429:
                    response.raise_for_status()

                if status == 416 and offset > 0:
                    part.unlink(missing_ok=True)
                    if attempt < max_attempts:
                        continue
                    raise RuntimeError("Server rejected the resume range; restart budget exhausted.")

                if status in (408, 425) or 500 <= status <= 599:
                    if attempt < max_attempts:
                        delay = response_retry_after_seconds(response, default_seconds=5 * attempt)
                        delay = min(30.0, max(3.0, delay))
                        print(
                            f"{source} returned HTTP {status}; retrying download in "
                            f"{delay:.0f}s ({attempt}/{max_attempts - 1})."
                        )
                        time.sleep(delay)
                        continue

                response.raise_for_status()
                if status == 206 and offset > 0:
                    content_range = str(response.headers.get("Content-Range") or "")
                    match = re.match(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", content_range, re.I)
                    if not match or int(match.group(1)) != offset:
                        part.unlink(missing_ok=True)
                        raise RuntimeError("Server returned an invalid Content-Range for resume.")
                    mode = "ab"
                    declared = int(match.group(3)) if match.group(3).isdigit() else 0
                else:
                    # A server that ignores Range returns 200; safely restart the partial file.
                    mode = "wb"
                    offset = 0
                    declared_length = int(response.headers.get("Content-Length") or 0)
                    declared = declared_length

                if declared and declared > byte_limit:
                    part.unlink(missing_ok=True)
                    raise RuntimeError(
                        f"Clip is {declared / 1024 / 1024:.1f} MB, above the "
                        f"{byte_limit / 1024 / 1024:.0f} MB relevance-based limit."
                    )

                disk_free = shutil.disk_usage(dest.parent).free
                if disk_free < DOWNLOAD_DISK_RESERVE_BYTES + min(byte_limit, declared or byte_limit):
                    raise RuntimeError(
                        "Insufficient safe disk headroom for this footage download; "
                        "the generator is preserving space for models, audio and rendering."
                    )

                total = offset
                with open(part, mode) as handle:
                    for chunk in response.iter_content(1024 * 1024):
                        if not chunk:
                            continue
                        if time.monotonic() - started_at > DOWNLOAD_MAX_SECONDS:
                            raise RuntimeError(
                                f"Footage download exceeded the {DOWNLOAD_MAX_SECONDS // 60}-minute time budget."
                            )
                        total += len(chunk)
                        if total > byte_limit:
                            part.unlink(missing_ok=True)
                            raise RuntimeError(
                                f"Clip exceeded its {byte_limit / 1024 / 1024:.0f} MB download budget."
                            )
                        if shutil.disk_usage(dest.parent).free < DOWNLOAD_DISK_RESERVE_BYTES:
                            raise RuntimeError(
                                "Download stopped to preserve the configured free-disk reserve."
                            )
                        handle.write(chunk)
                    handle.flush()
                    os.fsync(handle.fileno())

            if not part.is_file() or part.stat().st_size < 50000:
                raise RuntimeError("Downloaded clip is unexpectedly small.")
            part.replace(dest)
            return

        except requests.RequestException as exc:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
            if status == 429:
                # Keep a valid partial file for a later Range resume after cooldown.
                raise
            transient = status in (None, 408, 425) or (
                isinstance(status, int) and 500 <= status <= 599
            )
            if transient and attempt < max_attempts:
                delay = min(20.0, 3.0 * (2 ** (attempt - 1)))
                print(
                    f"Temporary download error from {source}: {exc}; "
                    f"retrying/resuming in {delay:.0f}s ({attempt}/{max_attempts - 1})."
                )
                time.sleep(delay)
                continue
            if transient:
                mark_footage_source_temporarily_unavailable(source, 45.0)
            raise
        except Exception:
            # A connection interruption retains .part for the bounded retry; policy
            # and validation errors remove it so partial content cannot be mistaken for media.
            if isinstance(__import__("sys").exc_info()[1], (RuntimeError, ValueError)):
                message = str(__import__("sys").exc_info()[1]).lower()
                if any(token in message for token in ("above", "exceeded", "insufficient", "invalid content-range", "unexpectedly small")):
                    part.unlink(missing_ok=True)
            raise

    raise RuntimeError("Footage download exhausted its retry budget.")


def clean_query(query):
    return re.sub(
        r"[^a-zA-Z0-9 ]",
        " ",
        str(query)
    ).strip()[:95]


class _GoogleResultParser(HTMLParser):
    """Extract ordinary result links and their visible title text from Google HTML."""
    def __init__(self):
        super().__init__()
        self.results = []
        self._href = None
        self._text = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href:
            self.results.append((self._href, " ".join(self._text).strip()))
            self._href = None
            self._text = []


def _google_direct_file_search(query):
    """Discover directly indexed reusable MP4 files through Google Search.

    Google is a discovery index, not a video host. Only direct video-file URLs
    carrying an explicit public-domain/CC reuse signal in the indexed result
    are admitted; ordinary YouTube/social pages are not scraped or downloaded.
    """
    query = clean_query(query)
    if not query:
        return []

    search_text = (
        f'{query} filetype:mp4 ("public domain" OR "Creative Commons" OR CC0 OR "CC BY")'
    )
    response = _footage_source_get(
        "Google Search",
        "https://www.google.com/search",
        params={"q": search_text, "num": 30, "filter": "0"},
        headers={
            "User-Agent": "AutoDocumentaryVideo/3.0 (+https://github.com/nikmatpertama-sys/auto-documentary-video)",
            "Accept-Language": "en-US,en;q=0.9",
        },
        timeout=30,
    )
    response.raise_for_status()
    parser = _GoogleResultParser()
    parser.feed(response.text)

    results = []
    seen = set()
    reuse_terms = re.compile(r"public\s*domain|creative\s*commons|\bcc0\b|\bcc\s*by\b", re.I)
    for raw_url, title in parser.results:
        if raw_url.startswith("/url?"):
            raw_url = parse_qs(urlparse(raw_url).query).get("q", [""])[0]
        if not raw_url.startswith(("http://", "https://")):
            continue
        parsed = urlparse(raw_url)
        if parsed.scheme != "https" or not parsed.path.lower().endswith((".mp4", ".m4v", ".mov", ".webm")):
            continue
        if raw_url in seen:
            continue
        # Google places useful license/context text near the result anchor,
        # often outside the anchor title itself. Inspect a bounded local slice.
        position = response.text.find(raw_url)
        nearby_html = response.text[max(0, position - 1200):position + 1800] if position >= 0 else title
        nearby_text = html.unescape(re.sub(r"<[^>]+>", " ", nearby_html))
        result_context = " ".join((title, nearby_text))
        if not reuse_terms.search(result_context):
            continue
        seen.add(raw_url)
        results.append({
            "source": "Google Search",
            "id": hashlib.sha256(raw_url.encode()).hexdigest()[:20],
            "url": raw_url,
            "width": 0,
            "height": 0,
            "duration": 0,
            "title": title,
            "metadata": result_context[:1200],
            "tags": title,
            "creator": "See source page",
            "page_url": raw_url,
            "license": "Google indexed result indicates public-domain/Creative Commons; verify source terms",
        })
        if len(results) >= 12:
            break
    if results:
        print(f"  Google Search: {len(results)} direct reusable-video file candidate(s)")
    return results


# Hosts whose media is published for reuse by the site owner or by statute.
_PUBLIC_MEDIA_HOSTS = (
    "nasa.gov", "noaa.gov", "usgs.gov", "nps.gov", "loc.gov", "si.edu",
    "commons.wikimedia.org", "archive.org", "esa.int", "esa.int",
    "pixabay.com", "coverr.co", "videvo.net", "mixkit.co",
)
_REUSE_SIGNAL = re.compile(
    r"public\s*domain|creative\s*commons|\bcc0\b|\bcc[\s-]?by\b|free\s+to\s+use|"
    r"royalty[\s-]free|no\s+attribution\s+required",
    re.IGNORECASE,
)
_VIDEO_FILE_PATTERN = re.compile(
    r"https?://[^\s\"'<>]+?\.(?:mp4|m4v|mov|webm)(?:\?[^\s\"'<>]*)?", re.IGNORECASE
)
_VIDEO_PAGE_PATTERN = re.compile(
    r"<(?:video|source)[^>]+src=[\"']([^\"']+)[\"']|"
    r"<meta[^>]+(?:property|name)=[\"'](?:og:video(?::secure_url|:url)?|"
    r"twitter:player:stream)[\"'][^>]+content=[\"']([^\"']+)[\"']",
    re.IGNORECASE,
)


def _decode_search_result_href(href):
    """Resolve Google redirect links and DuckDuckGo ``uddg`` wrappers."""
    href = str(href or "").strip()
    if href.startswith("/url?"):
        return parse_qs(urlparse(href).query).get("q", [""])[0]
    parsed = urlparse(href)
    if "duckduckgo.com" in (parsed.hostname or "") and parsed.path.startswith("/l/"):
        return parse_qs(parsed.query).get("uddg", [""])[0]
    if href.startswith("//"):
        return "https:" + href
    return href


def _web_result_pages(search_text, source="Web Search", limit=40):
    """Ordinary web result pages from Google, falling back to DuckDuckGo HTML.

    Google increasingly answers scripted requests with a consent/JavaScript page
    that contains no result links; DuckDuckGo's HTML endpoint is a free,
    no-key fallback that still exposes indexed pages. Only result *pages* are
    returned here; media URLs are resolved and licence-checked separately.
    """
    # The supported Google path first: its JSON API, never scraped HTML. It is
    # only attempted when the operator configured both a key and an engine id.
    if ENABLE_GOOGLE_CSE:
        try:
            cse_pages = footage_discovery.google_cse_pages(
                search_text,
                _footage_source_get,
                GOOGLE_CSE_API_KEY,
                GOOGLE_CSE_ENGINE_ID,
                limit=min(10, limit),
            )
            if cse_pages:
                active = _active_discovery_analytics()
                if active is not None:
                    active.record_query("Google Search", search_text, status="ok", results=len(cse_pages))
                print(f"  Google CSE web discovery: {len(cse_pages)} result page(s).")
                return cse_pages
            print("  Google CSE returned no result pages.")
        except (FootageSourceBudgetExceeded, FootageSourceCooldownActive) as exc:
            print(f"  Google CSE skipped: {str(exc)[:160]}")
        except Exception as exc:
            failure = footage_discovery.classify_exception(exc)
            active = _active_discovery_analytics()
            if active is not None:
                active.record_query("Google Search", search_text, status="failed", failure=failure)
            print(f"  Google CSE unavailable ({failure}): {str(exc)[:160]}")

    engines = (
        ("DuckDuckGo", "https://html.duckduckgo.com/html/", {"q": search_text}),
        ("Google", "https://www.google.com/search", {"q": search_text, "num": 30, "filter": "0"}),
    )
    for engine, endpoint, params in engines:
        try:
            response = _footage_source_get(
                source,
                endpoint,
                params=params,
                headers={
                    "User-Agent": "AutoDocumentaryVideo/7.0 (+https://github.com/nikmatpertama-sys/auto-documentary-video)",
                    "Accept-Language": "en-US,en;q=0.9",
                },
                timeout=30,
            )
            response.raise_for_status()
        except (FootageSourceBudgetExceeded, FootageSourceCooldownActive):
            raise
        except Exception as exc:
            # Name the real cause (rate limit, consent page, empty result) instead
            # of printing one generic "unavailable" line for all of them.
            failure = footage_discovery.classify_exception(exc)
            active = _active_discovery_analytics()
            if active is not None:
                active.record_query("Web Search", search_text, status="failed", failure=failure, detail=engine)
            print(f"  {engine} web discovery unavailable ({failure}): {str(exc)[:180]}")
            continue

        parser = _GoogleResultParser()
        parser.feed(response.text)
        pages = []
        seen = set()
        for href, title in parser.results:
            resolved = _decode_search_result_href(href)
            if not resolved.startswith("https://"):
                continue
            host = (urlparse(resolved).hostname or "").lower()
            if not host or any(
                blocked in host
                for blocked in ("google.", "gstatic.", "duckduckgo.", "youtube.", "youtu.be")
            ):
                continue
            if resolved in seen:
                continue
            seen.add(resolved)
            pages.append((engine, resolved, title))
            if len(pages) >= limit:
                break
        if not pages:
            reason = footage_discovery.classify_search_response(
                getattr(response, "status_code", 200), getattr(response, "text", "")
            )
            active = _active_discovery_analytics()
            if active is not None:
                active.record_query("Web Search", search_text, status="empty", failure=reason, detail=engine)
            print(f"  {engine} web discovery returned no usable result page ({reason}).")
            continue
        print(f"  {engine} web discovery: {len(pages)} result page(s).")
        return pages
    return []


def _page_video_urls(page_url, page_html):
    urls = []
    for match in _VIDEO_PAGE_PATTERN.finditer(page_html):
        candidate = match.group(1) or match.group(2)
        if candidate:
            urls.append(candidate)
    urls.extend(_VIDEO_FILE_PATTERN.findall(page_html[:400000]))

    resolved = []
    seen = set()
    for raw in urls:
        absolute = urljoin(page_url, html.unescape(str(raw or "").strip()))
        if not absolute.startswith("https://"):
            continue
        if not re.search(r"\.(?:mp4|m4v|mov|webm)(?:\?|$)", absolute, re.IGNORECASE):
            continue
        if absolute in seen:
            continue
        seen.add(absolute)
        resolved.append(absolute)
        if len(resolved) >= 4:
            break
    return resolved


def _page_license_note(page_url, page_text):
    """Return a licence statement only when the page actually grants reuse."""
    host = (urlparse(page_url).hostname or "").lower()
    if any(host == allowed or host.endswith("." + allowed) for allowed in _PUBLIC_MEDIA_HOSTS):
        return f"Published by {host} for reuse; verify page terms ({page_url})"
    match = _REUSE_SIGNAL.search(page_text)
    if match:
        return f"Page states reusable licence ('{match.group(0)}'); verify page terms ({page_url})"
    return ""


def google_open_web_video_search(query):
    """Discover directly indexed reusable MP4 files through Google Search.

    When the precise direct-file path finds little, page-embedded video sources
    are added by ``web_page_video_search`` through the separate web-page source.
    """
    query = clean_query(query)
    if not query:
        return []

    try:
        results = _google_direct_file_search(query)
    except (FootageSourceBudgetExceeded, FootageSourceCooldownActive) as exc:
        print(f"  Google Search skipped: {str(exc)[:160]}")
        return []

    if len(results) >= 8:
        return results[:12]
    return _web_page_video_candidates(query, results)


def web_page_video_search(query):
    """Discover reusable video files embedded in ordinary web pages.

    Search engines index *pages* that host footage (stock libraries, agency
    media galleries, university and museum sites), not only bare .mp4 files.
    Those pages are fetched and their embedded video sources (``<video>``,
    ``og:video`` and .mp4 links) are extracted. A page is only used when it
    carries an explicit reuse licence or belongs to a public-media host, so web
    discovery never turns into "download whatever a search result shows".
    """
    return _web_page_video_candidates(clean_query(query), [])


def _web_page_video_candidates(query, results, analytics=None):
    """Append page-embedded video candidates discovered through web search.

    The six discovery stages (search -> page -> metadata -> media URL ->
    download eligibility -> licence) live in ``footage_discovery``; this wrapper
    binds them to the project's rate-governed fetch and licence detection so the
    legacy call sites keep working.
    """
    if not query:
        return results
    seen_urls = {item["url"] for item in results}
    search_text = (
        f'{query} video ("creative commons" OR "public domain" OR CC0 OR "CC BY" '
        'OR "free stock footage")'
    )
    active_analytics = analytics or _active_discovery_analytics()
    try:
        page_candidates = footage_discovery.web_page_video_candidates(
            search_text,
            lambda value: _web_result_pages(value, source="Web Search", limit=30),
            _footage_source_get,
            _page_license_note,
            analytics=active_analytics,
            limit=max(0, 12 - len(results)),
            probe_media=DISCOVERY_PROBE_MEDIA_DOWNLOAD,
        )
    except (FootageSourceBudgetExceeded, FootageSourceCooldownActive) as exc:
        print(f"  Web page discovery stopped: {str(exc)[:160]}")
        return results

    for candidate in page_candidates:
        video_url = candidate.get("url")
        if not video_url or video_url in seen_urls:
            continue
        seen_urls.add(video_url)
        results.append(candidate)
        print(f"  Web page video source accepted: {candidate.get('page_url', '')[:100]}")
    return results[:12]


def pixabay_search(query):
    if not PIXABAY_KEY:
        return []

    query = clean_query(query)

    cache_file = CACHE / (
        hashlib.sha256(
            query.lower().encode()
        ).hexdigest() + ".json"
    )

    if (
        cache_file.exists()
        and time.time() - cache_file.stat().st_mtime < 86400
    ):
        try:
            return json.loads(
                cache_file.read_text(encoding="utf-8")
            ).get("hits", [])
        except Exception:
            pass

    response = _footage_source_get(
        "Pixabay",
        "https://pixabay.com/api/videos/",
        params={
            "key": PIXABAY_KEY,
            "q": query,
            "per_page": 25,
            "safesearch": "true",
            "video_type": "film",
            "order": "popular"
        },
        timeout=35
    )

    if response.status_code == 429:
        raise RuntimeError(
            "Pixabay rate limit reached."
        )

    response.raise_for_status()

    data = response.json()

    cache_file.write_text(
        json.dumps(data),
        encoding="utf-8"
    )

    results = []

    for hit in data.get("hits", []):
        renditions = hit.get("videos", {})

        available_renditions = [
            rendition for rendition in renditions.values()
            if isinstance(rendition, dict) and rendition.get("url")
        ]
        available_renditions.sort(
            key=lambda item: (
                0 if is_native_portrait_916(
                    item.get("width") or 0, item.get("height") or 0
                ) else 1,
                0 if min(
                    int(item.get("width") or 0),
                    int(item.get("height") or 0),
                ) >= MIN_CLIP_SHORT_SIDE else 1,
                -int(item.get("height") or 0),
            )
        )
        rendition = available_renditions[0] if available_renditions else {}

        if not rendition.get("url"):
            continue

        results.append({
            "source": "Pixabay",
            "id": str(hit.get("id")),
            "url": rendition.get("url"),
            "width": int(rendition.get("width") or 0),
            "height": int(rendition.get("height") or 0),
            "duration": float(hit.get("duration") or 0),
            "metadata": " ".join([
                str(hit.get("tags", "")),
                str(hit.get("pageURL", ""))
            ]),
            "tags": str(hit.get("tags", "")),
            "creator": hit.get("user", "Unknown"),
            "page_url": hit.get("pageURL", ""),
            "license": "Pixabay Content License",
        })

    return results


def nasa_search(query):
    """NASA public media API; video assets only."""
    response = _footage_source_get(
        "NASA",
        "https://images-api.nasa.gov/search",
        params={
            "q": query,
            "media_type": "video",
            "page_size": 16
        },
        timeout=35
    )

    response.raise_for_status()

    results = []

    for item in response.json().get(
        "collection", {}
    ).get("items", [])[:6]:

        data = (item.get("data") or [{}])[0]
        nasa_id = data.get("nasa_id")

        if not nasa_id:
            continue

        metadata = " ".join([
            str(data.get("title", "")),
            str(data.get("description", "")),
            " ".join(data.get("keywords") or [])
        ])

        try:
            assets = _get_nasa_asset_manifest(nasa_id)
        except (FootageSourceCooldownActive, FootageSourceBudgetExceeded) as exc:
            exc.partial_results = list(results)
            raise
        except Exception as exc:
            if (
                getattr(getattr(exc, "response", None), "status_code", None) == 429
                or footage_source_cooldown_remaining("NASA") > 0
            ):
                try:
                    exc.partial_results = list(results)
                except Exception:
                    pass
                raise
            print(f"NASA asset lookup skipped ({nasa_id}): {exc}")
            continue

        urls = [
            str(x.get("href", ""))
            for x in assets
            if str(x.get("href", "")).split(
                "?", 1
            )[0].lower().endswith(
                (".mp4", ".mov", ".m4v")
            )
        ]

        if not urls:
            continue

        urls.sort(
            key=lambda u: (
                0 if re.search(
                    r"(medium|small|low)",
                    u,
                    re.I
                ) else 1,
                len(u)
            )
        )

        results.append({
            "source": "NASA",
            "id": str(nasa_id),
            "title": str(data.get("title", "")),
            "url": urls[0],
            # NASA search does not consistently expose video dimensions;
            # the downloaded asset is checked with ffprobe before vision/API use.
            "width": 0,
            "height": 0,
            "duration": 0,
            "metadata": metadata,
            "tags": metadata,
            "creator": data.get("center", "NASA"),
            "page_url": item.get(
                "href",
                f"https://images.nasa.gov/details/{nasa_id}"
            ),
            "license": (
                "NASA media usage guidelines; "
                "verify third-party credits where noted"
            ),
        })

    return results


def library_of_congress_search(query):
    """Library of Congress video search through its documented JSON API."""
    found = footage_discovery.loc_search(query, _footage_source_get)
    if found:
        print(f"  Library of Congress: {len(found)} video candidate(s).")
    return found


def openverse_search(query):
    """Openverse openly licensed video search (commercial + modification only)."""
    found = footage_discovery.openverse_search(query, _footage_source_get)
    if found:
        print(f"  Openverse: {len(found)} openly licensed video candidate(s).")
    return found


# ---------------------------------------------------------------------------
# MM27: YouTube via yt-dlp — Creative Commons material ONLY.
#
# Most of YouTube is NOT reusable, so this source carries two licence
# gates and no shortcuts (per the footage-licence skill):
#   1. the search itself carries YouTube's Creative Commons feature
#      filter, and
#   2. every candidate's licence is verified from its own yt-dlp
#      metadata before it becomes a candidate — a video whose metadata
#      does not name a Creative Commons licence is rejected at
#      discovery and is never downloaded.
# Survivors flow through the same metadata anchors, licence resolution
# (footage_license.resolve_license confirms the CC BY label and builds
# the credit record with title/channel/page URL), vision verification
# and QC as every other source. Any YouTube failure (bot-check, 429,
# 403, missing yt-dlp) degrades to "source unavailable": the cooldown is
# persisted and discovery continues with the other sources.
# ---------------------------------------------------------------------------
YOUTUBE_CC_SEARCH_RESULTS = 8
YOUTUBE_CC_METADATA_LIMIT = 6
# The sp token the YouTube results page itself uses for its
# "Creative Commons" feature filter.
YOUTUBE_CC_SEARCH_SP = "EgIwAQ%253D%253D"
_YOUTUBE_CC_REJECT_MARKERS = (
    "noncommercial", "non-commercial", "no derivatives",
    "cc by-nc", "cc by-nd", "by-nc", "by-nd",
)


def _yt_dlp_extract(url, options):
    """One yt-dlp extraction (lazy import; tests patch this wrapper)."""
    try:
        import yt_dlp
    except ImportError as exc:
        raise RuntimeError(
            "yt-dlp is not installed; the YouTube source is unavailable."
        ) from exc
    with yt_dlp.YoutubeDL(options) as ydl:
        return ydl.extract_info(url, download=False)


def _youtube_request_slot():
    """Rate-governed slot for one yt-dlp call (mirrors _footage_source_get)."""
    source = "YouTube"
    remaining = footage_source_cooldown_remaining(source)
    if remaining > 0:
        raise FootageSourceCooldownActive(
            f"{source} is in cooldown for about {remaining:.0f}s; "
            "request skipped."
        )
    minimum_interval = float(FOOTAGE_SOURCE_MIN_INTERVAL.get(source, 2.0))
    maximum_requests = int(FOOTAGE_SOURCE_MAX_REQUESTS_PER_RUN.get(source, 60))
    with FOOTAGE_SOURCE_REQUEST_LOCK:
        count = int(FOOTAGE_SOURCE_REQUEST_COUNTS.get(source, 0) or 0)
        if count >= maximum_requests:
            raise FootageSourceBudgetExceeded(
                f"{source} reached its local request ceiling "
                f"({maximum_requests}) for this run."
            )
        elapsed = time.monotonic() - FOOTAGE_SOURCE_LAST_REQUEST_AT.get(source, 0.0)
        wait = minimum_interval - elapsed
        if wait > 0:
            time.sleep(wait)
        FOOTAGE_SOURCE_REQUEST_COUNTS[source] = count + 1
        FOOTAGE_SOURCE_LAST_REQUEST_AT[source] = time.monotonic()


def youtube_cc_license_label(info):
    """CC BY label when yt-dlp metadata verifies a CC licence, else None.

    YouTube offers uploaders exactly one Creative Commons licence
    (CC BY), surfaced by yt-dlp in the ``license`` field ("Creative
    Commons Attribution license (reuse allowed)"). Anything else — the
    standard YouTube licence, a missing field, or an NC/ND marker — is
    not reusable here. The returned label is worded so
    footage_license.resolve_license confirms it as Creative Commons
    Attribution and requires attribution.
    """
    raw = re.sub(r"\s+", " ", str((info or {}).get("license") or "")).strip()
    if not raw:
        return None
    lowered = raw.lower()
    if "creative commons" not in lowered:
        return None
    if any(marker in lowered for marker in _YOUTUBE_CC_REJECT_MARKERS):
        return None
    return (
        "Creative Commons Attribution (CC BY 3.0); "
        f"yt-dlp licence metadata: {raw}"
    )


def _youtube_direct_format(info):
    """Pick a bounded, directly downloadable format from yt-dlp metadata.

    The pipeline downloads through its existing byte-capped streamer and
    trims with its existing edit path, so the candidate needs a direct
    media URL: prefer mp4 at documentary-friendly heights (480-1080).
    """
    info = info if isinstance(info, dict) else {}
    formats = [
        item for item in (info.get("formats") or [])
        if isinstance(item, dict) and item.get("url")
        and str(item.get("vcodec") or "none") != "none"
    ]
    if not formats:
        if info.get("url"):
            return {
                "url": info["url"],
                "width": int(info.get("width") or 0),
                "height": int(info.get("height") or 0),
            }
        return None

    def rank(fmt):
        height = int(fmt.get("height") or 0)
        return (
            0 if str(fmt.get("ext") or "") == "mp4" else 1,
            0 if 480 <= height <= 1080 else 1,
            abs(height - 720),
        )

    best = min(formats, key=rank)
    return {
        "url": best["url"],
        "width": int(best.get("width") or 0),
        "height": int(best.get("height") or 0),
    }


def youtube_cc_search(query):
    """YouTube search restricted to Creative Commons videos (yt-dlp)."""
    results = []
    try:
        _youtube_request_slot()
        search_url = (
            "https://www.youtube.com/results?search_query="
            + quote_plus(str(query or ""))
            + "&sp=" + YOUTUBE_CC_SEARCH_SP
        )
        listing = _yt_dlp_extract(search_url, {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "playlistend": YOUTUBE_CC_SEARCH_RESULTS,
            "skip_download": True,
        }) or {}
        entries = [
            entry for entry in (listing.get("entries") or [])
            if isinstance(entry, dict) and entry.get("id")
        ]
        for entry in entries[:YOUTUBE_CC_METADATA_LIMIT]:
            video_id = str(entry.get("id") or "").strip()
            if not video_id:
                continue
            _youtube_request_slot()
            info = _yt_dlp_extract(
                f"https://www.youtube.com/watch?v={video_id}",
                {"quiet": True, "no_warnings": True, "skip_download": True},
            ) or {}
            label = youtube_cc_license_label(info)
            if label is None:
                # Not verifiably Creative Commons: rejected at
                # discovery, never downloaded.
                continue
            chosen = _youtube_direct_format(info)
            if not chosen:
                continue
            title = str(
                info.get("title") or entry.get("title") or video_id
            ).strip()
            channel = str(
                info.get("uploader") or info.get("channel")
                or "YouTube creator"
            ).strip()
            description = re.sub(
                r"\s+", " ", str(info.get("description") or "")
            ).strip()
            tags = " ".join(
                str(tag) for tag in (info.get("tags") or []) if tag
            )
            try:
                duration = float(info.get("duration") or 0)
            except (TypeError, ValueError):
                duration = 0.0
            results.append({
                "source": "YouTube",
                "id": video_id,
                "title": title,
                "url": chosen["url"],
                "width": chosen["width"],
                "height": chosen["height"],
                "duration": duration,
                "metadata": " ".join(
                    part for part in (title, description[:400], tags) if part
                ),
                "tags": tags or title,
                "creator": channel,
                "creator_url": str(
                    info.get("uploader_url") or info.get("channel_url") or ""
                ),
                "page_url": str(
                    info.get("webpage_url")
                    or f"https://www.youtube.com/watch?v={video_id}"
                ),
                "license": label,
                "youtube_license_raw": str(info.get("license") or ""),
            })
    except (FootageSourceBudgetExceeded, FootageSourceCooldownActive) as exc:
        exc.partial_results = list(results)
        raise
    except Exception as exc:
        # Graceful degradation: a blocked or broken YouTube never fails
        # discovery — the source cools down and the others carry on.
        mark_footage_source_temporarily_unavailable("YouTube", 180.0)
        print(f"  YouTube CC search unavailable for '{query}': {exc}")
    if results:
        print(f"  YouTube: {len(results)} CC-verified candidate(s).")
    return results


def commons_search(query):
    """Search Commons with subject-preserving query relaxation.

    Commons search ANDs every term, so a natural-language scene description such
    as "ant colony underground tunnels macro" matches no file at all. The full
    query is tried first, then progressively shorter variants that still name the
    scene subject. Relaxed discovery is only discovery: every candidate is still
    filtered by the metadata anchors and reviewed by the visual model.
    """
    variants = footage_queries.provider_query_variants(query, 3) or [clean_query(query)]
    first_error = None
    for index, variant in enumerate(variants):
        try:
            results = _commons_search_once(variant)
        except (FootageSourceBudgetExceeded, FootageSourceCooldownActive):
            raise
        except Exception as exc:
            # A provider hiccup on a relaxed variant must not hide results the
            # strict query could still deliver.
            if first_error is None:
                first_error = exc
            print(f"  Wikimedia Commons: query {variant!r} failed: {str(exc)[:200]}")
            continue
        if results:
            if index:
                print(
                    f"  Wikimedia Commons: relaxed query {variant!r} produced "
                    f"{len(results)} candidate(s)."
                )
            return results
    if first_error is not None and len(variants) == 1:
        raise first_error
    return []


def _commons_search_once(query):
    """Make one paced Commons search; the caller cools the source after HTTP 429."""
    global WIKIMEDIA_LAST_REQUEST_AT

    params = {
        "action": "query",
        "format": "json",
        "generator": "search",
        "gsrsearch": f"filetype:video {clean_query(query)}",
        "gsrnamespace": 6,
        "gsrlimit": 20,
        # videoinfo carries the play length, and categories are the English
        # subject labels many non-English uploads rely on.
        "prop": "videoinfo|categories",
        "viprop": "url|size|mime|extmetadata|metadata",
        "clshow": "!hidden",
        "cllimit": 20,
    }
    headers = {
        "User-Agent": WIKIMEDIA_USER_AGENT
    }

    response = _footage_source_get(
        "Wikimedia Commons",
        "https://commons.wikimedia.org/w/api.php",
        params=params,
        headers=headers,
        timeout=35,
    )
    response.raise_for_status()

    pages = response.json().get("query", {}).get("pages", {})
    results = []

    for page in pages.values():
        info = (page.get("videoinfo") or page.get("imageinfo") or [{}])[0]
        mime = str(info.get("mime", ""))
        if not mime.startswith("video/"):
            continue

        ext = info.get("extmetadata") or {}
        license_name = re.sub(
            r"<[^>]+>", "",
            str((ext.get("LicenseShortName") or {}).get("value", "")),
        )
        license_normalized = (
            license_name.lower().replace(" ", "").replace("_", "-")
        )
        restricted = any(
            term in license_normalized
            for term in (
                "noncommercial", "non-commercial", "cc-by-nc", "ccby-nc",
                "noderivatives", "no-derivatives", "cc-by-nd", "ccby-nd",
            )
        )
        reusable = (
            "cc0" in license_normalized
            or "publicdomain" in license_normalized
            or "public-domain" in license_normalized
            or "ccby" in license_normalized
            or "creativecommonsattribution" in license_normalized
        )
        if restricted or not reusable:
            continue

        url = info.get("url", "")
        if not url:
            continue

        artist = re.sub(
            r"<[^>]+>", "",
            str((ext.get("Artist") or {}).get("value", "Unknown")),
        )
        description = re.sub(
            r"<[^>]+>", " ",
            str((ext.get("ImageDescription") or {}).get("value", "")),
        )
        categories = " ".join(
            re.sub(r"^Category:", "", str(category.get("title") or ""))
            for category in (page.get("categories") or [])
            if isinstance(category, dict)
        )
        duration = 0.0
        for entry in info.get("metadata") or []:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("name") or "").lower() not in (
                "length", "playtime_seconds", "duration"
            ):
                continue
            raw_length = str(entry.get("value") or "").strip()
            try:
                duration = float(raw_length)
            except (TypeError, ValueError):
                try:
                    parts = [float(part) for part in raw_length.split(":")]
                    duration = 0.0
                    for part in parts:
                        duration = duration * 60 + part
                except (TypeError, ValueError):
                    duration = 0.0
            break

        metadata = f"{page.get('title', '')} {description} {categories}"
        results.append({
            "source": "Wikimedia Commons",
            "id": str(page.get("pageid")),
            "title": str(page.get("title", "")),
            "url": url,
            "width": int(info.get("width") or 0),
            "height": int(info.get("height") or 0),
            "duration": duration,
            "metadata": metadata,
            "tags": f"{page.get('title', '')} {categories}",
            "creator": artist,
            "page_url": (
                page.get("canonicalurl")
                or "https://commons.wikimedia.org/wiki/"
                + str(page.get("title", "")).replace(" ", "_")
            ),
            "license": license_name or "See file page",
        })

    return results


def internet_archive_search(query):
    """Search Internet Archive with subject-preserving query relaxation.

    Its advanced search treats an over-specific query as a set of required
    terms; the strict query runs first and shorter variants are only tried when
    it finds nothing. Licences are still checked per item below.
    """
    variants = footage_queries.provider_query_variants(query, 3) or [clean_query(query)]
    for index, variant in enumerate(variants):
        results = _internet_archive_search_once(variant)
        if results:
            if index:
                print(
                    f"  Internet Archive: relaxed query {variant!r} produced "
                    f"{len(results)} candidate(s)."
                )
            return results
    return []


def _internet_archive_search_once(query):
    """Search Internet Archive for video files with an explicit reusable license."""
    query = clean_query(query)
    terms = [term for term in query.lower().split() if len(term) > 2]
    if not terms:
        return []

    # Query title, description and subject separately so a single rare phrase
    # is not required to match the item's full metadata.
    clauses = []
    for term in terms[:7]:
        safe_term = re.sub(r"[^a-z0-9]", "", term)
        if not safe_term:
            continue
        clauses.extend([
            f'title:"{safe_term}"',
            f'description:"{safe_term}"',
            f'subject:"{safe_term}"',
        ])

    if not clauses:
        return []

    search_query = "mediatype:movies AND (" + " OR ".join(clauses) + ")"

    try:
        response = _footage_source_get(
            "Internet Archive",
            "https://archive.org/advancedsearch.php",
            params=[
                ("q", search_query),
                ("fl[]", "identifier"),
                ("fl[]", "title"),
                ("fl[]", "description"),
                ("fl[]", "creator"),
                ("fl[]", "subject"),
                ("fl[]", "licenseurl"),
                ("fl[]", "rights"),
                ("fl[]", "source_pixel_width"),
                ("fl[]", "runtime"),
                ("rows", "30"),
                ("page", "1"),
                ("output", "json"),
            ],
            headers={
                "User-Agent": "AutoDocumentaryVideo/3.0 (footage research)"
            },
            timeout=40,
        )
        response.raise_for_status()
        documents = response.json().get("response", {}).get("docs", [])
        if not documents:
            print(f"  Internet Archive: no item matched {query!r}.")
    except requests.RequestException as exc:
        if (
            getattr(getattr(exc, "response", None), "status_code", None) == 429
            or footage_source_cooldown_remaining("Internet Archive") > 0
        ):
            raise
        print(f"  Internet Archive search failed: {exc}")
        return []
    except (ValueError, KeyError) as exc:
        print(f"  Internet Archive search returned invalid data: {exc}")
        return []

    def classify_license(values):
        raw = " ".join(str(value or "") for value in values).lower()
        compact = re.sub(r"[\s_-]+", "", raw)

        restricted = any(term in compact for term in (
            "bync", "noncommercial", "bynd", "noderivatives",
            "bysa", "sharealike"
        ))
        if restricted:
            return None

        if (
            "creativecommons.org/publicdomain/zero" in raw
            or re.search(r"\bcc0\b", raw)
        ):
            return "CC0"

        if (
            "creativecommons.org/licenses/by/" in raw
            or re.search(r"\bcc[- ]by(?:\s|$)", raw)
        ):
            return "CC BY"

        if (
            "creativecommons.org/publicdomain/mark/" in raw
            or re.search(r"\bpublic domain\b", raw)
        ):
            return "Public Domain"

        return None

    def parse_runtime(value):
        if value in (None, ""):
            return 0.0
        try:
            return float(value)
        except (TypeError, ValueError):
            parts = str(value).strip().split(":")
            try:
                seconds = 0.0
                for part in parts:
                    seconds = seconds * 60 + float(part)
                return seconds
            except (TypeError, ValueError):
                return 0.0

    results = []
    metadata_checks = 0
    rejected_license = 0
    for item in documents[:16]:
        if len(results) >= 8 or metadata_checks >= 12:
            break

        identifier = str(item.get("identifier") or "").strip()
        if not identifier:
            continue

        # Search results expose licenseurl. Reject unknown or restrictive
        # declarations before making the per-item metadata request.
        license_name = classify_license([
            item.get("licenseurl"),
            item.get("rights"),
        ])
        if not license_name:
            rejected_license += 1
            continue

        metadata_cache = CACHE / (
            "internet-archive-"
            + hashlib.sha256(identifier.encode()).hexdigest()
            + ".json"
        )
        archive_item = None

        if (
            metadata_cache.exists()
            and time.time() - metadata_cache.stat().st_mtime < 7 * 86400
        ):
            try:
                archive_item = json.loads(
                    metadata_cache.read_text(encoding="utf-8")
                )
            except Exception:
                archive_item = None

        if archive_item is None:
            metadata_checks += 1
            try:
                metadata_response = _footage_source_get(
                    "Internet Archive",
                    f"https://archive.org/metadata/{identifier}",
                    headers={
                        "User-Agent": "AutoDocumentaryVideo/3.0 (footage research)"
                    },
                    timeout=35,
                )
                metadata_response.raise_for_status()
                archive_item = metadata_response.json()
                try:
                    metadata_cache.write_text(
                        json.dumps(archive_item),
                        encoding="utf-8"
                    )
                except Exception:
                    pass
            except (FootageSourceCooldownActive, FootageSourceBudgetExceeded) as exc:
                exc.partial_results = list(results)
                raise
            except requests.RequestException as exc:
                if (
                    getattr(getattr(exc, "response", None), "status_code", None) == 429
                    or footage_source_cooldown_remaining("Internet Archive") > 0
                ):
                    exc.partial_results = list(results)
                    raise
                print(f"  Internet Archive metadata skipped ({identifier}): {exc}")
                continue
            except ValueError as exc:
                print(f"  Internet Archive metadata skipped ({identifier}): {exc}")
                continue

        metadata = archive_item.get("metadata") or {}
        license_name = classify_license([
            item.get("licenseurl"),
            item.get("rights"),
            metadata.get("licenseurl"),
            metadata.get("rights"),
        ])
        if not license_name:
            continue

        video_files = []
        for archive_file in archive_item.get("files", []):
            filename = str(archive_file.get("name") or "")
            if not filename.lower().endswith((".mp4", ".m4v", ".mov")):
                continue
            if archive_file.get("private") in ("true", True, 1):
                continue
            try:
                file_size = int(archive_file.get("size") or 0)
            except (TypeError, ValueError):
                continue
            if file_size <= 50000 or file_size > MAX_EXCEPTIONAL_CLIP_BYTES:
                continue
            video_files.append((archive_file, file_size))

        if not video_files:
            continue

        def file_preference(entry):
            archive_file, file_size = entry
            filename = str(archive_file.get("name") or "").lower()
            width_value = archive_file.get("width") or item.get("source_pixel_width") or 0
            try:
                width = int(float(width_value))
            except (TypeError, ValueError):
                width = 0
            try:
                height = int(float(archive_file.get("height") or 0))
            except (TypeError, ValueError):
                height = 0
            return (
                0 if is_native_portrait_916(width, height) else 1,
                0 if filename.endswith(".mp4") else 1,
                0 if width >= MIN_CLIP_WIDTH else 1,
                abs(width - 1080) if width else 99999,
                file_size,
            )

        video_files.sort(key=file_preference)
        selected_file = video_files[0][0]
        filename = str(selected_file.get("name") or "")
        if not filename:
            continue

        title = str(metadata.get("title") or item.get("title") or identifier)
        description = metadata.get("description") or item.get("description") or ""
        if isinstance(description, list):
            description = " ".join(str(value) for value in description)

        creator = metadata.get("creator") or item.get("creator") or "Unknown"
        if isinstance(creator, list):
            creator = ", ".join(str(value) for value in creator)

        subjects = metadata.get("subject") or item.get("subject") or []
        if isinstance(subjects, str):
            subjects = [subjects]
        subject_text = " ".join(str(value) for value in subjects)
        combined_metadata = " ".join((title, str(description), subject_text, str(creator)))

        width_value = (
            selected_file.get("width")
            or item.get("source_pixel_width")
            or 0
        )
        try:
            width = int(float(width_value))
        except (TypeError, ValueError):
            width = 0

        file_url = (
            "https://archive.org/download/"
            + quote(identifier, safe="")
            + "/"
            + quote(filename, safe="")
        )
        page_url = "https://archive.org/details/" + quote(identifier, safe="")

        results.append({
            "source": "Internet Archive",
            "id": identifier,
            "title": title,
            "url": file_url,
            "width": width,
            "height": int(selected_file.get("height") or 0),
            "file_size": file_size,
            "duration": parse_runtime(item.get("runtime") or metadata.get("runtime")),
            "metadata": combined_metadata,
            "tags": subject_text or combined_metadata,
            "creator": str(creator),
            "page_url": page_url,
            "license": license_name,
        })

    if not results:
        print(
            f"  Internet Archive: {len(documents)} item(s) matched {query!r} but "
            f"none had a reusable licence and a usable video file "
            f"({rejected_license} rejected for licence)."
        )
    return results

def _deduplicate_footage_results(items):
    deduplicated = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        identity = str(item.get("url") or "").strip().lower()
        if not identity:
            identity = f"{item.get('source', '')}:{item.get('id', '')}".lower()
        if not identity or identity in seen:
            continue
        seen.add(identity)
        deduplicated.append(item)
    return deduplicated



def coverr_search(query):
    """Search Coverr for free, authentic native-vertical stock clips.

    Coverr's API supports is_vertical, is_premium, and is_ai_generated filters.
    We request only non-premium, non-AI vertical results, then require the exact
    9:16 ratio from catalog metadata when available and always verify the file
    itself with ffprobe after download.
    """
    if not COVERR_API_KEY:
        return []

    query = clean_query(query)
    if not query:
        return []

    response = _footage_source_get(
        "Coverr",
        "https://api.coverr.co/videos",
        params={
            "query": query,
            "page": 0,
            "page_size": 20,
            "sort": "popular",
            "filter": "is_vertical:true,is_premium:false,is_ai_generated:false",
            "urls": "true",
        },
        headers={
            "x-api-key": COVERR_API_KEY,
            "Accept": "application/json",
            "User-Agent": "AutoDocumentaryVideo/4.0 (+https://github.com/nikmatpertama-sys/auto-documentary-video)",
        },
        timeout=30,
    )

    try:
        response.raise_for_status()
        payload = response.json()
    except requests.HTTPError as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (401, 403):
            print(
                "  Coverr API authentication/permission failed "
                f"(HTTP {status}); check the COVERR_API_KEY secret and API access."
            )
            return []
        raise
    except (ValueError, TypeError) as exc:
        print(f"  Coverr API returned invalid JSON: {exc}")
        return []

    if isinstance(payload, dict):
        hits = payload.get("hits", payload.get("videos", []))
        if isinstance(hits, dict):
            hits = hits.get("hits", [])
    else:
        hits = []

    if not isinstance(hits, list):
        return []

    def parse_ratio(value):
        text_value = str(value or "").strip().lower()
        if not text_value:
            return None
        if ":" in text_value:
            left, right = text_value.split(":", 1)
            try:
                return float(left) / float(right)
            except (TypeError, ValueError, ZeroDivisionError):
                return None
        try:
            return float(text_value)
        except (TypeError, ValueError):
            return None

    def safe_coverr_media_url(value):
        value = str(value or "").strip()
        if not value:
            return ""
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not (
            host == "coverr.co" or host.endswith(".coverr.co")
        ):
            return ""
        return value

    results = []
    for video in hits[:20]:
        if not isinstance(video, dict):
            continue
        if video.get("is_vertical") is not True:
            continue
        if video.get("is_premium") is True:
            continue
        if video.get("is_ai_generated") is True:
            continue

        ratio = parse_ratio(video.get("aspect_ratio"))
        if ratio is not None and abs(ratio - TARGET_SOURCE_ASPECT) > SOURCE_ASPECT_TOLERANCE:
            # is_vertical also includes ratios such as 4:5 and 2:3. The generator
            # requires real 9:16 and must not silently crop a different format.
            continue

        urls = video.get("urls") or {}
        if not isinstance(urls, dict):
            urls = {}
        media_url = safe_coverr_media_url(
            urls.get("mp4_download") or urls.get("mp4")
        )
        if not media_url:
            continue

        video_id = str(video.get("id") or video.get("slug") or "").strip()
        if not video_id:
            continue

        title = str(video.get("title") or video.get("name") or video_id).strip()
        description = str(video.get("description") or "").strip()
        raw_tags = video.get("tags") or []
        if isinstance(raw_tags, str):
            tags = raw_tags
        elif isinstance(raw_tags, list):
            tags = " ".join(
                str(tag.get("name") or tag.get("title") or "")
                if isinstance(tag, dict) else str(tag)
                for tag in raw_tags
            )
        else:
            tags = ""

        creator_value = video.get("creator") or video.get("author") or {}
        if isinstance(creator_value, dict):
            creator = str(
                creator_value.get("name")
                or creator_value.get("display_name")
                or creator_value.get("username")
                or "Coverr creator"
            )
            creator_url = str(
                creator_value.get("profile_url")
                or creator_value.get("url")
                or ""
            )
        else:
            creator = str(creator_value or "Coverr creator")
            creator_url = str(video.get("creator_url") or "")

        page_url = str(video.get("page_url") or video.get("url") or "").strip()
        if not page_url.startswith("https://coverr.co/"):
            page_url = "https://coverr.co/videos/" + quote(
                str(video.get("slug") or video_id), safe=""
            )

        def positive_dimension(*values):
            for value in values:
                try:
                    parsed = int(float(value or 0))
                except (TypeError, ValueError):
                    continue
                if parsed > 0:
                    return parsed
            return 0

        width = positive_dimension(video.get("width"), video.get("max_width"))
        height = positive_dimension(video.get("height"), video.get("max_height"))

        try:
            duration = float(video.get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0.0

        metadata = " ".join(
            part for part in (
                title,
                description,
                tags,
                "native vertical portrait stock video",
                str(video.get("scene") or ""),
            ) if part
        )

        results.append({
            "source": "Coverr",
            "id": video_id,
            "title": title,
            "url": media_url,
            "width": width,
            "height": height,
            "duration": duration,
            "metadata": metadata,
            "tags": tags or metadata,
            "creator": creator,
            "creator_url": creator_url,
            "page_url": page_url,
            "license": (
                "Coverr stock library; commercial use permitted under Coverr License "
                "(updated 2026-11-04); free Demo API attribution required"
            ),
            "is_vertical": True,
            "is_ai_generated": False,
            "aspect_ratio": video.get("aspect_ratio") or "9:16",
        })

    return results


def search_all_footage_sources(query, include_coverr=False, analytics=None):
    analytics = analytics or _active_discovery_analytics()
    """Search sources independently so one 429 cannot discard successful providers.

    Open archives are queried before stock catalogues, and every failure is
    classified for the discovery report instead of being flattened into one
    "search failed" line. A provider that fails never stops the others.
    """
    searches = [
        ("Internet Archive", internet_archive_search),
        ("Wikimedia Commons", commons_search),
        ("NASA", nasa_search),
    ]
    if ENABLE_LOC_SOURCE:
        searches.append(("Library of Congress", library_of_congress_search))
    if ENABLE_OPENVERSE_SOURCE:
        searches.append(("Openverse", openverse_search))
    if ENABLE_YOUTUBE_CC_SOURCE:
        searches.append(("YouTube", youtube_cc_search))
    searches.extend([
        ("Web Search", web_page_video_search),
        ("Google Search", google_open_web_video_search),
    ])
    # Coverr is queried only for the primary scene query and one targeted retry.
    # Its Demo API has a finite request/hour allowance; this avoids spending
    # requests on every synonym generated by the general search expansion.
    if include_coverr and ENABLE_COVERR_SOURCE:
        searches.insert(0, ("Coverr", coverr_search))
    if ENABLE_PIXABAY_FALLBACK and PIXABAY_KEY:
        searches.append(("Pixabay", pixabay_search))

    combined = []
    for source, search_fn in searches:
        cached = _read_footage_source_cache(source, query, allow_stale=False)
        if cached is not None:
            print(
                f"  {source}: {len(cached['results'])} cached candidate(s) "
                f"(independent source cache, age {cached['age'] / 60:.0f}m)."
            )
            combined.extend(cached["results"])
            if analytics is not None:
                analytics.record_query(source, query, status="ok", results=len(cached["results"]), detail="cache")
            continue

        stale_cache = _read_footage_source_cache(source, query, allow_stale=True)
        cooldown = footage_source_cooldown_remaining(source)
        if cooldown > 0:
            if stale_cache is not None:
                print(
                    f"  {source}: serving {len(stale_cache['results'])} stale cached candidate(s) "
                    f"while source cools down ({cooldown:.0f}s remaining)."
                )
                combined.extend(stale_cache["results"])
            else:
                print(
                    f"  {source}: skipped during persisted cooldown "
                    f"({cooldown:.0f}s remaining); no stale cache available."
                )
            if analytics is not None:
                analytics.record_query(
                    source, query, status="failed", failure="unavailable",
                    detail=f"cooldown {cooldown:.0f}s",
                )
            continue

        FOOTAGE_SOURCE_DISABLED.discard(source)
        try:
            found = search_fn(query)
            if not isinstance(found, list):
                found = []
            combined.extend(found)
            if analytics is not None:
                analytics.record_query(source, query, status="ok", results=len(found))
            if footage_source_cooldown_remaining(source) > 0:
                # A nested metadata/manifest request failed. Keep the partial
                # candidates for this run, but never cache them as a complete search.
                print(f"  {source}: source entered cooldown mid-search; partial results were not cached.")
                if stale_cache is not None:
                    combined.extend(stale_cache["results"])
            else:
                # Cache successful empty results too: repeated no-hit queries should
                # not hammer the same catalog for the full TTL.
                _write_footage_source_cache(source, query, found)
                print(f"  {source}: {len(found)} candidate(s); source result cached.")
        except (FootageSourceBudgetExceeded, FootageSourceCooldownActive) as exc:
            partial = getattr(exc, "partial_results", [])
            if isinstance(partial, list):
                combined.extend(partial)
            if stale_cache is not None:
                print(
                    f"  {source}: using stale cache after source governor skip "
                    f"({len(stale_cache['results'])} candidate(s))."
                )
                combined.extend(stale_cache["results"])
            else:
                print(f"  {source}: {exc}")
            if analytics is not None:
                analytics.record_query(
                    source, query, status="failed", failure="unavailable",
                    detail=str(exc)[:160],
                )
        except Exception as exc:
            partial = getattr(exc, "partial_results", [])
            if isinstance(partial, list):
                combined.extend(partial)
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
            if status_code == 429:
                # The request wrapper normally persists this before the error
                # reaches here; repeat safely for custom provider call paths.
                mark_footage_source_rate_limited(source, response)
            elif status_code in (408, 425):
                mark_footage_source_temporarily_unavailable(source, 45.0)
            elif status_code is not None and 500 <= int(status_code) <= 599:
                mark_footage_source_temporarily_unavailable(source, 90.0)
            elif isinstance(exc, requests.RequestException):
                mark_footage_source_temporarily_unavailable(source, 60.0)
            print(f"  {source} search unavailable for '{query}': {exc}")
            if analytics is not None:
                analytics.record_query(
                    source, query, status="failed",
                    failure=footage_discovery.classify_exception(exc),
                    detail=str(exc)[:160],
                )
            if stale_cache is not None:
                print(
                    f"  {source}: using stale cache after failed refresh "
                    f"({len(stale_cache['results'])} candidate(s))."
                )
                combined.extend(stale_cache["results"])

    # URL first, then provider identifier, then title/page hash: the same clip
    # listed by two catalogues (or twice by one) is downloaded once.
    deduplicated = footage_discovery.deduplicate_candidates(combined, analytics=analytics)
    if len(deduplicated) != len(combined):
        print(f"  Source deduplication: {len(combined) - len(deduplicated)} duplicate candidate(s) removed.")
    return deduplicated


STOP_WORDS = {
    "the", "and", "for", "with", "from", "into", "that", "this", "over", "of",
    "under", "through", "about", "near", "video",
    "cinematic", "footage", "close", "up", "wide", "angle",
    "slow", "motion", "beautiful", "nature", "scene", "view", "real",
    "world", "camera", "showing", "moving", "during", "while", "where",
    "what", "when", "which", "their", "there", "they", "these", "those",
    "onto", "its", "are", "was", "were", "been", "being", "has",
    "have", "had", "will", "would", "could", "should", "can", "may",
    "one", "two", "first", "second", "then", "than", "also", "more",
    "most", "very", "some", "many", "such", "like", "make", "made",
    "high", "low", "level", "shot", "shots", "footage", "clip"
}

# Synonym groups bridge the gap between a scene's precise wording and the
# shorter tags commonly supplied by stock-footage libraries.
CONCEPT_GROUPS = {
    "rainforest": {
        "amazon", "rainforest", "jungle",
        "tropical", "tropics", "equatorial"
    },
    "canopy": {
        "canopy", "treetop", "treetops",
        "tree", "trees", "foliage", "crown",
        "leaf", "leaves"
    },
    "sunrise": {
        "sunrise", "dawn", "daybreak", "morning",
        "sunlight", "sun", "golden"
    },
    "forest": {
        "forest", "woodland", "woods", "timberland", "trees"
    },
    "aerial": {
        "aerial", "drone", "overhead",
        "topdown", "birdseye", "helicopter", "fromabove"
    },
    "river": {
        "river", "rivers", "waterway", "tributary", "stream"
    },
    "waterfall": {
        "waterfall", "falls", "cascade", "cascades"
    },
    "wildlife": {
        "wildlife", "animal", "animals", "fauna"
    },
    "insect": {
        "insect", "insects", "bug", "bugs", "ant", "ants",
        "beetle", "beetles", "butterfly", "butterflies",
        "mosquito", "mosquitoes", "dragonfly", "dragonflies"
    },
    "orchid": {
        "orchid", "orchids", "orchidaceae"
    },
    "jaguar": {
        "jaguar", "jaguars"
    },
    "rain": {
        "rain", "rainstorm", "rainstorms", "rainfall",
        "raining", "downpour", "monsoon", "raindrop", "raindrops"
    },
    "forest_floor": {
        "floor", "undergrowth", "understory",
        "understorey", "leaflitter", "groundcover"
    },
    "bird": {
        "bird", "birds", "avian", "parrot",
        "parrots", "macaw", "macaws"
    },
    "mountain": {
        "mountain", "mountains", "mountainous",
        "peak", "peaks", "alpine"
    },
    "ocean": {
        "ocean", "sea", "marine", "underwater"
    },
    "desert": {
        "desert", "arid", "dunes", "sand"
    },
    # 10.11: distinguish field research and measuring equipment from generic
    # NASA/space-program metadata that can coincidentally mention a crew/team.
    "research_activity": {
        "researcher", "researchers", "scientist", "scientists",
        "research", "researching", "fieldwork", "field", "fieldstudy",
        "investigator", "technician", "biologist", "ecologist",
        "team", "crew", "expedition", "sampling", "sample",
    },
    "field_instrument": {
        "sensor", "sensors", "humidity", "humidimeter", "hygrometer",
        "thermometer", "barometer", "anemometer", "weather", "station",
        "weatherstation", "meteorological", "temperature", "measurement",
        "measuring", "instrument", "instruments", "equipment", "datalogger",
        "monitoring", "monitor", "logger",
    },
}


CONTEXT_CONFLICTS = {
    "snow_winter": {
        "snow", "snowy", "winter", "ice",
        "icy", "frost", "frozen"
    },
    "autumn": {
        "autumn", "fall", "falling", "maple", "orangeleaves"
    },
    "underwater": {
        "underwater", "submarine", "coral",
        "reef", "fish", "fishes"
    },
    "urban": {
        "urban", "city", "cities", "street",
        "building", "buildings", "traffic"
    },
    "desert": {
        "desert", "dunes", "arid", "sandstorm"
    },
    "spaceflight": {
        "shuttle", "spacecraft", "astronaut", "astronauts", "rocket",
        "launchpad", "liftoff", "orbiter", "kennedy", "columbiaaccident",
    },
    "military": {
        "military", "soldier", "soldiers", "army", "troop", "troops",
        "combat", "battle", "warfare", "tactical", "weapon", "weapons",
        "rifle", "firearm", "bootcamp", "drill", "barracks",
    },
    "industrial": {
        "industrial", "industry", "factory", "factories", "refinery",
        "manufacturing", "warehouse", "workshop", "assemblyline",
    },
    "agriculture": {
        "agriculture", "agricultural", "farmland", "farm", "farms",
        "farmer", "farmers", "tractor", "crop", "crops", "livestock",
        "pasture", "plantation",
    },
    "sports": {
        "sport", "sports", "athlete", "athletes", "stadium", "match",
        "soccer", "football", "basketball", "tennis", "racing", "racecar",
    },
    "volcanic_ash": {
        "volcanic", "volcano", "volcanoes", "eruption", "eruptions",
        "ash", "sulfur", "sulphur", "sulfurdioxide",
    },
}


def query_concepts(text):
    tokens = set(
        normalize_words(text)
    ) - STOP_WORDS

    concepts = {}

    for name, aliases in CONCEPT_GROUPS.items():
        if tokens & aliases:
            concepts[name] = aliases

    covered = (
        set().union(*concepts.values())
        if concepts
        else set()
    )

    for token in tokens - covered:
        if len(token) > 2:
            concepts[f"term:{token}"] = {token}

    return tokens, concepts


def expand_visual_queries(raw_queries, narration=""):
    """Build deduplicated, scene-aware footage searches without repeating words."""
    expanded = []
    seen = set()

    replacements = (
        (r"\bAmazon\b", "tropical rainforest"),
        (r"\bcanopy\b", "treetops"),
        (r"\bsunrise\b", "dawn"),
        (r"\baerial view\b", "drone view"),
    )

    mood_words = {
        "sunrise", "sunset", "dawn", "dusk",
        "morning", "evening", "golden",
        "cinematic", "slow", "motion"
    }

    def add_query(value):
        cleaned = clean_query(value)
        if not cleaned:
            return

        # De-duplicate tokens such as the previous "amazon canopy canopy" query.
        deduplicated = []
        token_seen = set()
        for token in normalize_words(cleaned):
            if token not in token_seen:
                token_seen.add(token)
                deduplicated.append(token)

        normalized = " ".join(deduplicated).strip()
        key = normalized.lower()
        if normalized and key not in seen:
            expanded.append(normalized)
            seen.add(key)

    # Every footage API ANDs the terms of a query, so a long natural-language
    # scene description frequently returns zero hits. Short subject-preserving
    # layers go first because they are the queries that actually reach footage;
    # each one still names the scene subject and is filtered as strictly below.
    for raw in raw_queries:
        for layer in footage_queries.layered_queries(raw, narration, limit=4):
            add_query(layer)

    for raw in raw_queries:
        base = clean_query(raw)
        if not base:
            continue

        add_query(base)

        variant = base
        for pattern, replacement in replacements:
            variant = re.sub(
                pattern,
                replacement,
                variant,
                flags=re.IGNORECASE
            )
        add_query(variant)

        core_words = [
            token
            for token in normalize_words(base)
            if token not in STOP_WORDS and token not in mood_words
        ]
        add_query(" ".join(core_words))

    joined = " ".join(expanded).lower()
    context_text = (joined + " " + str(narration or "")).lower()
    context_tokens = set(normalize_words(context_text))

    if "amazon" in joined and ("canopy" in joined or "treetop" in joined):
        for query in (
            "Amazon rainforest aerial canopy",
            "Amazon rainforest drone canopy",
            "Brazil Amazon rainforest aerial treetops",
            "tropical rainforest canopy drone view",
            "Amazon jungle overhead forest canopy",
        ):
            add_query(query)

    has_research_context = bool(context_tokens & {
        "researcher", "researchers", "scientist", "scientists", "research",
        "fieldwork", "field", "study", "studying", "measurement", "measuring",
    })
    has_forest_context = bool(context_tokens & {
        "forest", "forests", "rainforest", "amazon", "jungle", "woodland",
    })
    has_climate_model_context = (
        "climate" in context_tokens
        and bool(context_tokens & {
            "model", "models", "modeling", "modelling", "simulation",
            "computer", "computers", "projection", "projections", "data",
        })
    )

    # Make the most useful fieldwork/data alternatives part of the first search
    # wave. Relying only on the later sparse-pool fallback missed scenes whose
    # raw metadata count was high but whose candidates were semantically weak.
    if has_research_context and has_forest_context:
        for query in (
            "field researcher measuring humidity in tropical forest",
            "forest weather station environmental sensors",
        ):
            add_query(query)

    if has_climate_model_context:
        for query in (
            "climate model simulation visualization earth atmosphere",
            "NASA atmospheric climate model data visualization",
            "scientist analyzing climate model data computer screen",
        ):
            add_query(query)

    # Bound the API cost per scene. Six variants per scene stay inside the
    # per-run request budgets of every provider, including Commons.
    return expanded[:6]


def scene_subject_phrase(query, max_words=2):
    """The scene's subject words, without shot and style descriptors."""
    phrases = footage_queries.subject_phrases(str(query or "")) or []
    if phrases:
        return phrases[0]
    words = [
        word for word in dict.fromkeys(normalize_words(clean_query(str(query or ""))))
        if word not in footage_queries.SHOT_WORDS and len(word) > 2
    ]
    return " ".join(words[:max_words])


def fallback_visual_queries(raw_queries, narration=""):
    """Broaden sparse searches with independent, subject-preserving variants.

    Version 10.13 adds safe hook layout, sentence-bounded captions, strict visual anchors,
    and native 9:16 source validation. Version 10.12 expands sparse-tier search and
    climate-model shot recovery.
    Version 10.11 added documentary fieldwork: people, research activity, and
    environmental instruments. The variants deliberately separate wide
    shots of researchers from close-ups of sensors so a scene can be covered
    by a truthful, visually verified relevant shot without demanding every
    object appear in the same frame.
    """
    primary = next(
        (str(value).strip() for value in raw_queries if str(value).strip()),
        "",
    )
    if not primary:
        return []

    context_text = " ".join(
        [str(value or "") for value in raw_queries]
        + [str(narration or "")]
    ).lower()
    context_tokens = set(normalize_words(context_text))
    _, groups = query_concepts(context_text)
    names = set(groups)
    subject_phrase = scene_subject_phrase(primary)
    candidates = []

    research_terms = {
        "researcher", "researchers", "scientist", "scientists", "fieldwork",
        "research", "researching", "investigator", "technician", "team",
        "measuring", "measurement", "monitoring", "sample", "sampling",
        "humidity", "sensor", "sensors", "weather", "meteorological",
        "station", "temperature", "climate",
    }
    has_research_context = bool(context_tokens & research_terms)
    has_forest_context = bool(context_tokens & {
        "forest", "rainforest", "amazon", "tropical", "jungle", "woodland"
    })
    has_weather_context = bool(context_tokens & {
        "humidity", "sensor", "sensors", "weather", "meteorological",
        "station", "temperature", "climate", "measurement", "measuring",
    })
    has_climate_model_context = (
        "climate" in context_tokens
        and bool(context_tokens & {
            "model", "models", "modeling", "modelling", "simulation",
            "computer", "computers", "projection", "projections", "data",
        })
    )

    if has_research_context:
        if has_forest_context:
            candidates.extend([
                "scientist conducting field research in tropical rainforest",
                "field researcher measuring humidity in tropical forest",
                "environmental scientist recording forest data",
                "research team conducting rainforest fieldwork",
                "forest weather station sensors and monitoring equipment",
                "climate monitoring instruments in tropical forest",
            ])
        else:
            candidates.extend([
                "scientist conducting outdoor field research",
                "field researcher recording environmental measurements",
                "research team monitoring scientific instruments outdoors",
                "weather station sensors and monitoring equipment",
                "temperature humidity data logger field equipment",
                "meteorological instruments at research station",
            ])

    if has_climate_model_context:
        # A scientific model can be represented truthfully by its data output;
        # the clip need not show a researcher physically operating a computer.
        # These are separate shot options and still pass the same visual check.
        candidates.extend([
            "climate model simulation visualization of earth atmosphere",
            "NASA atmospheric climate model data visualization",
            "scientist analyzing climate model data on computer screen",
            "global temperature climate projection data visualization",
        ])

    if has_weather_context:
        candidates.extend([
            "weather station instruments and sensors outdoors",
            "meteorological station temperature humidity sensors",
            "handheld digital humidity meter field measurement",
        ])

    if "rainforest" in names and "canopy" in names:
        candidates.extend([
            "tropical rainforest canopy aerial",
            "rainforest treetops drone",
            "jungle canopy overhead",
            "tropical forest canopy aerial",
            "jungle treetops aerial",
            "Amazon basin forest canopy",
        ])
    elif "rainforest" in names and "river" in names:
        candidates.extend([
            "tropical rainforest river aerial",
            "jungle river winding",
            "river through tropical forest",
            "Amazon river forest aerial",
        ])
    elif "rainforest" in names:
        candidates.extend([
            "tropical rainforest aerial",
            "jungle forest wildlife",
            "tropical forest trees",
            "rainforest landscape aerial",
        ])
    elif "canopy" in names:
        candidates.extend([
            "forest canopy aerial",
            "tree canopy drone",
            "forest treetops aerial",
        ])
    elif "waterfall" in names:
        candidates.extend([
            "waterfall flowing water",
            "forest waterfall aerial",
            "waterfall nature landscape",
        ])
    elif "river" in names:
        candidates.extend([
            "river flowing aerial",
            "river winding through forest",
            "river landscape drone",
        ])
    elif "insect" in names:
        # The concept group says "insect"; only the scene query knows which one.
        # Dropping that word produced a moth/beetle/grasshopper pool that the
        # visual gate then rejected, so the subject is kept and only the shot
        # wording is broadened.
        candidates.extend([
            f"{subject_phrase} macro nature",
            f"{subject_phrase} on leaf closeup",
            f"{subject_phrase} crawling plant",
        ])
    elif "orchid" in names:
        candidates.extend([
            "orchid flower closeup",
            "orchid tropical plant",
            "orchid growing tree",
        ])
    elif "jaguar" in names:
        candidates.extend([
            "jaguar walking forest",
            "jaguar wildlife habitat",
            "jaguar resting jungle",
        ])
    elif "bird" in names:
        candidates.extend([
            "tropical bird perched tree",
            "bird flying forest",
            "parrot wildlife closeup",
        ])

    unique = []
    seen = set()
    for item in candidates:
        cleaned = clean_query(item)
        key = " ".join(dict.fromkeys(normalize_words(cleaned))).lower()
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(cleaned)

    # Bound the additional API work per difficult scene; every alternative
    # remains independently metadata-filtered and visually verified.
    return unique[:12]


def unrequested_context_conflicts(hit, query, narration=""):
    """Return strong off-topic contexts found in metadata but absent from scene intent."""
    metadata = candidate_search_text(hit)
    metadata_tokens = set(normalize_words(metadata))
    intent_tokens = set(normalize_words(f"{query or ''} {narration or ''}"))
    return tuple(
        name for name, conflict_terms in CONTEXT_CONFLICTS.items()
        if metadata_tokens & conflict_terms and not intent_tokens & conflict_terms
    )


def relevance_score(hit, query, narration):
    """Score explicit title/tags strongly and treat long descriptions as supporting evidence."""
    title_tokens = set(normalize_words(hit.get("title", "")))
    tag_tokens = set(normalize_words(hit.get("tags", "")))
    # Providers expose different fields; treat every descriptive field plus the
    # filename as supporting evidence so missing metadata is not read as off-topic.
    filename_tokens = set(normalize_words(
        unquote(urlparse(str(hit.get("url") or "")).path).replace("_", " ")
    ))
    description_tokens = set(normalize_words(hit.get("metadata", ""))) | filename_tokens
    page_tokens = set(normalize_words(hit.get("page_url", "")))
    primary_metadata_tokens = title_tokens | tag_tokens
    supporting_metadata_tokens = description_tokens | page_tokens
    metadata_tokens = primary_metadata_tokens | supporting_metadata_tokens

    query_tokens, query_groups = query_concepts(query)
    _narration_tokens, narration_groups = query_concepts(narration)

    if not metadata_tokens or not query_tokens:
        return 0.0, 0, max(1, len(query_groups))

    # Core subject and shot-type concepts outweigh mood or generic wording.
    weights = {
        "rainforest": 3.0, "jaguar": 3.2, "insect": 3.0, "orchid": 3.0,
        "wildlife": 2.8, "bird": 2.6, "canopy": 2.7, "aerial": 2.7,
        "river": 2.6, "waterfall": 2.6, "forest_floor": 2.4,
        "ocean": 2.5, "desert": 2.5, "mountain": 2.3,
        "research_activity": 2.4, "field_instrument": 2.4,
    }
    total_weight = sum(
        weights.get(name, 1.0 if name.startswith("term:") else 1.25)
        for name in query_groups
    ) or 1.0

    def group_coverage(tokens):
        covered = sum(
            weights.get(name, 1.0 if name.startswith("term:") else 1.25)
            for name, aliases in query_groups.items()
            if tokens & aliases
        )
        return covered / total_weight

    title_group_coverage = group_coverage(title_tokens)
    tag_group_coverage = group_coverage(tag_tokens)
    supporting_group_coverage = group_coverage(supporting_metadata_tokens)

    # Normalize over fields that actually exist. If a source provides only a
    # long description, it remains discoverable but receives a conservative cap.
    group_parts = []
    if title_tokens:
        group_parts.append((0.42, title_group_coverage))
    if tag_tokens:
        group_parts.append((0.38, tag_group_coverage))
    if supporting_metadata_tokens:
        group_parts.append((0.20, supporting_group_coverage))
    if group_parts:
        part_weight = sum(weight for weight, _coverage in group_parts)
        weighted_group_coverage = sum(
            weight * coverage for weight, coverage in group_parts
        ) / max(0.01, part_weight)
    else:
        weighted_group_coverage = 0.0
    if not primary_metadata_tokens:
        weighted_group_coverage *= 0.45

    direct_coverage = (
        len(query_tokens & primary_metadata_tokens) / max(1, len(query_tokens))
        if primary_metadata_tokens else 0.0
    )
    title_coverage = len(query_tokens & title_tokens) / max(1, len(query_tokens))
    tag_coverage = len(query_tokens & tag_tokens) / max(1, len(query_tokens))
    description_coverage = len(
        query_tokens & supporting_metadata_tokens
    ) / max(1, len(query_tokens))

    narration_matches = sum(
        1 for aliases in narration_groups.values() if metadata_tokens & aliases
    )
    narration_coverage = narration_matches / max(1, min(6, len(narration_groups)))

    camera_aliases = CONCEPT_GROUPS.get("aerial", set())
    camera_requested = bool(query_tokens & camera_aliases)
    camera_match = bool(metadata_tokens & camera_aliases)
    camera_bonus = 0.08 if camera_requested and camera_match else 0.0
    camera_penalty = 0.10 if camera_requested and not camera_match else 0.0

    # Naming the exact subject beats naming its broad category: an ant clip must
    # outrank a generic "insect on a leaf" clip for an ant scene.
    specificity = 0.0
    canonical = footage_queries.canonical_subject(
        footage_queries.content_terms(str(query or ""))
    )
    required = footage_queries.specific_terms(canonical)
    if required:
        # Naming the subject itself is stronger evidence than naming its broad
        # category ("insect", "animal"). The broad-only clip is down-ranked, not
        # discarded: the visual model remains the deciding gate.
        specificity = 0.12 if (metadata_tokens & required) else -0.15

    conflicts = unrequested_context_conflicts(hit, query, narration)
    conflict_penalty = 0.0
    for conflict in conflicts:
        conflict_penalty += 0.32 if conflict in {"military", "sports"} else 0.24

    score = (
        0.42 * weighted_group_coverage
        + 0.16 * direct_coverage
        + 0.14 * title_coverage
        + 0.12 * tag_coverage
        + 0.06 * description_coverage
        + 0.10 * narration_coverage
        + camera_bonus
        + specificity
        - camera_penalty
        - min(0.72, conflict_penalty)
    )

    # The matched count still uses combined metadata for relaxed discovery;
    # admission is never acceptance and still requires the configured visual gate.
    matched_groups = sum(
        1 for aliases in query_groups.values() if metadata_tokens & aliases
    )
    return max(0.0, min(1.0, score)), matched_groups, max(1, len(query_groups))


def required_visual_anchors(query):
    """Extract anchors from the actual search query, not always the primary query."""
    _, groups = query_concepts(str(query or ""))
    return groups


def candidate_matches_visual_anchors(hit, query, primary_query=None):
    """Require metadata to preserve the candidate shot and the scene's core intent.

    Search alternatives may broaden wording, but they must not erase the
    primary requested subject/shot. This prevents a generic "tropical forest"
    fallback from substituting a bird nest for a rainforest canopy aerial.
    """
    anchors = required_visual_anchors(query)
    if not anchors:
        return False

    tokens = set(normalize_words(candidate_search_text(hit)))

    strict_aliases = {
        # Generic forest/tree wording is not enough to claim a rainforest match.
        # Such candidates can still enter the relaxed queue for visual-AI review.
        "rainforest": {
            "amazon", "rainforest", "jungle", "tropical", "tropics", "equatorial",
        },
        "forest": {"forest", "forests", "woodland", "woods", "timberland", "tree", "trees", "rainforest", "jungle"},
        "canopy": {"canopy", "canopies", "treetop", "treetops", "foliage", "crown", "leaf", "leaves", "tree", "trees"},
        "aerial": {"aerial", "drone", "overhead", "topdown", "birdseye", "helicopter", "fromabove"},
        "insect": {"insect", "insects", "bug", "bugs", "ant", "ants", "beetle", "beetles", "butterfly", "butterflies", "mosquito", "mosquitoes", "dragonfly", "dragonflies"},
        "orchid": {"orchid", "orchids", "orchidaceae"},
        "jaguar": {"jaguar", "jaguars"},
        "forest_floor": {"floor", "undergrowth", "understory", "understorey", "leaflitter", "groundcover", "underbrush"},
        "rain": {"rain", "rainstorm", "rainstorms", "rainfall", "raining", "downpour", "monsoon", "raindrop", "raindrops"},
        "river": {"river", "rivers", "waterway", "tributary", "stream"},
        "waterfall": {"waterfall", "falls", "cascade", "cascades"},
        "wildlife": {"wildlife", "animal", "animals", "fauna"},
        "bird": {"bird", "birds", "avian", "parrot", "parrots", "macaw", "macaws"},
        "research_activity": {"researcher", "researchers", "scientist", "scientists", "research", "researching", "fieldwork", "field", "fieldstudy", "investigator", "technician", "biologist", "ecologist", "team", "crew", "expedition", "sampling", "sample"},
        "field_instrument": {"sensor", "sensors", "humidity", "humidimeter", "hygrometer", "thermometer", "barometer", "anemometer", "station", "weatherstation", "meteorological", "temperature", "measurement", "measuring", "instrument", "instruments", "equipment", "datalogger", "logger"},
    }

    def anchor_matches(name, aliases):
        if name.startswith("term:"):
            return name.split(":", 1)[1] in tokens
        return bool(tokens & strict_aliases.get(name, aliases))

    matched = {name for name, aliases in anchors.items() if anchor_matches(name, aliases)}
    subject_groups = {
        "forest", "canopy", "river", "waterfall", "wildlife", "insect",
        "orchid", "jaguar", "bird", "mountain", "ocean", "desert", "forest_floor",
    }
    requested_subjects = subject_groups.intersection(anchors.keys())
    requested_specific = {"insect", "orchid", "jaguar", "bird", "wildlife"}.intersection(anchors.keys())

    if requested_specific and not requested_specific.issubset(matched):
        return False
    for mandatory_anchor in ("research_activity", "field_instrument"):
        if mandatory_anchor in anchors and mandatory_anchor not in matched:
            return False

    # Only the subject the query actually leads with is mandatory. A word that
    # merely appears later in the sentence ("ants carrying leaves" -> "leaves"
    # belongs to the canopy group) describes the shot, not its required subject;
    # demanding every such group would reject correct footage such as a clip of
    # ants carrying seeds. Relevance scoring and the visual model still judge
    # those secondary words.
    head_terms = set(footage_queries.content_terms(str(query or ""))[:2])
    head_groups = {
        name for name, aliases in anchors.items() if head_terms & set(aliases)
    }
    mandatory_subjects = requested_subjects & head_groups
    if mandatory_subjects:
        if not mandatory_subjects.issubset(matched):
            return False
    elif requested_subjects and not (requested_subjects & matched):
        return False

    if "rainforest" in anchors and "rainforest" not in matched:
        return False
    if "aerial" in anchors and "aerial" not in matched:
        return False

    # A broad synonym group is not evidence of a specific subject: "insect on a
    # leaf" is not an ant colony, and "animal" is not a jaguar. When the query
    # names a specific subject, the metadata must name that subject (or a real
    # synonym for it) to qualify strictly. Otherwise it waits for visual review
    # in the partial-metadata queue instead of being accepted.
    canonical = footage_queries.canonical_subject(
        footage_queries.content_terms(str(query or ""))
    )
    required = footage_queries.specific_terms(canonical)
    if required and not (tokens & required):
        return False

    # Preserve core anchors from the original scene query even when the
    # current search is a broad fallback variant. Mood words like sunrise
    # are intentionally excluded.
    if primary_query:
        primary = required_visual_anchors(primary_query)
        primary_core = {
            "rainforest", "forest", "canopy", "aerial", "river", "waterfall",
            "wildlife", "insect", "orchid", "jaguar", "bird", "rain", "ocean",
            "desert", "forest_floor", "mountain",
        }
        # Same rule as above: only the subject the scene query leads with is
        # mandatory. A later word ("...carrying leaves") qualifies the shot and
        # must not veto footage whose subject is correct.
        primary_head = set(footage_queries.content_terms(str(primary_query))[:2])
        for name, aliases in primary.items():
            if name not in primary_core:
                continue
            if not (primary_head & set(aliases)):
                continue
            if not anchor_matches(name, aliases):
                return False

        primary_tokens = set(normalize_words(primary_query))
        exact_intents = {
            "satellite": {"satellite", "satellites", "spaceborne", "remote", "sensing"},
            "cloud": {"cloud", "clouds", "cloudbank", "cloudscape"},
            "plume": {"plume", "plumes", "moisture", "vapor", "vapour"},
            "window": {"window", "windows", "glass", "pane", "panes"},
        }
        for source_term, aliases in exact_intents.items():
            if source_term in primary_tokens and not (tokens & aliases):
                return False

        # "Clear-cut" is a defining ecological condition, not a generic forest shot.
        if "clear" in primary_tokens and "cut" in primary_tokens:
            clearcut_terms = {
                "clearcut", "deforestation", "deforested", "logging", "logged",
                "clearing", "cleared", "clearance", "treecutting", "landclearing",
                "forestloss", "burned", "burnt", "slashburn",
            }
            if not (tokens & clearcut_terms):
                return False

    return bool(matched) or bool(primary_query and required_visual_anchors(primary_query))


def candidate_matches_relaxed_metadata(hit, query, narration="", min_score=0.08):
    """Admit plausible metadata matches to the visual-AI queue.

    This is deliberately not an acceptance decision: every candidate admitted
    only by this relaxed path must still pass downloaded-video visual review.
    """
    score, matched, _total = relevance_score(hit, query, narration)
    return matched >= 1 and score >= float(min_score)


def tag_similarity(tags_a, tags_b):
    a = set(
        normalize_words(tags_a)
    )
    b = set(
        normalize_words(tags_b)
    )

    if not a or not b:
        return 0.0

    return len(a & b) / max(
        1,
        len(a | b)
    )


def _extract_single_frame(video_path, timestamp, frame_path):
    """Write one JPEG frame, tolerating sources whose first seek fails.

    Some archive uploads decode badly on an input-side seek or carry a pixel
    format the MJPEG encoder rejects ("parameters such as bit_rate, rate, width
    or height"). Falling back to an output-side seek with an explicit even-sized
    yuvj420p conversion keeps those clips reviewable instead of losing an
    otherwise valid candidate.
    """
    attempts = (
        [
            "-ss", f"{timestamp:.3f}", "-i", str(video_path),
            "-frames:v", "1", "-vf", "scale=768:-2", "-q:v", "5", str(frame_path),
        ],
        [
            "-i", str(video_path), "-ss", f"{timestamp:.3f}",
            "-frames:v", "1",
            "-vf", "scale=768:-2:flags=lanczos,format=yuvj420p",
            "-pix_fmt", "yuvj420p", "-q:v", "5", str(frame_path),
        ],
        [
            "-i", str(video_path), "-frames:v", "1",
            "-vf", "scale=768:-2:flags=lanczos,format=yuvj420p",
            "-pix_fmt", "yuvj420p", "-q:v", "5", str(frame_path),
        ],
    )
    result = None
    for args in attempts:
        result = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if result.returncode == 0 and frame_path.exists():
            return result
    return result


def _vision_sample_timestamps(duration, frame_count=3):
    """Sample timestamps for visual verification of one candidate.

    MM32: the first sample always lands inside the candidate's first
    second. Logos, watermarks and title cards live at the head of a
    clip, and the old fraction ladder (15% of a 60s clip = 9s in) never
    saw them — the MM31 Fase B film shipped a company logo and an
    incubator product shot for the mycelium sentence because every
    sampled frame came from after the logo card had left the screen.
    """
    duration = float(duration)
    if frame_count <= 3:
        fractions = (
            0.20,
            0.50,
            0.80
        )[:max(2, min(3, frame_count))]
    else:
        # MM17: five samples, so a dark stretch in the middle of a long clip
        # (run #168: a near-black frame at 80% that the verifier excused)
        # is much harder to miss between two bright ones.
        fractions = (
            0.15,
            0.35,
            0.50,
            0.65,
            0.85
        )[:max(2, min(5, frame_count))]

    timestamps = []

    for fraction in fractions:
        timestamp = min(
            max(0.1, duration * fraction),
            max(0.1, duration - 0.1)
        )

        if (
            not timestamps
            or abs(timestamp - timestamps[-1]) >= 0.05
        ):
            timestamps.append(timestamp)

    if timestamps and timestamps[0] > 1.0:
        # Keep the sample count: the earliest fraction is replaced by a
        # first-second frame, the rest of the ladder is unchanged.
        timestamps[0] = min(0.5, max(0.1, duration - 0.1))
    return timestamps


def extract_vision_frames(video_path, frame_count=3, save_dir=None):
    """Extract evenly spaced, low-resolution frames for visual inspection.

    When ``save_dir`` is given the exact frames shown to the vision provider are
    kept on disk as audit evidence for the accepted clip.
    """
    duration = ffprobe_duration(video_path)

    if duration <= 0:
        raise RuntimeError(
            "Downloaded candidate has no readable video duration."
        )

    timestamps = _vision_sample_timestamps(duration, frame_count)

    frame_paths = []

    with tempfile.TemporaryDirectory(
        prefix="footage_vision_"
    ) as temp_dir:

        temp_path = Path(temp_dir)

        for index, timestamp in enumerate(timestamps, 1):
            frame_path = temp_path / f"frame_{index:02d}.jpg"

            result = _extract_single_frame(video_path, timestamp, frame_path)

            if (
                result.returncode != 0
                or not frame_path.exists()
            ):
                detail = (
                    result.stderr
                    or "FFmpeg did not create a frame."
                ).strip()

                raise RuntimeError(
                    f"Could not extract visual-check frame: "
                    f"{detail[-700:]}"
                )

            frame_paths.append(
                frame_path.read_bytes()
            )

            if save_dir is not None:
                keep_dir = Path(save_dir)
                keep_dir.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(
                    frame_path,
                    keep_dir / f"frame_{index:02d}_{timestamp:.2f}s.jpg",
                )

    if len(frame_paths) < 2:
        raise RuntimeError(
            "Not enough readable frames for visual verification."
        )

    return frame_paths


# Words that describe the camera instead of what is in the frame. A query that
# demands one of them is met by almost no archive clip, and the reframing stage
# decides the final framing, so they are removed before searching and judging.
CAMERA_DIRECTIVE_PATTERN = re.compile(
    r"\b(aerial(?: view| shot)?|drone(?: shot| footage| view)?|overhead(?: view| shot)?|"
    r"top[- ]down(?: view)?|bird[- ]?s?[- ]?eye(?: view)?|from above|satellite view|"
    r"cinematic|4k|uhd|slow[- ]motion|time[- ]?lapse|hyperlapse)\b",
    re.IGNORECASE,
)


# Very small subjects are unrecognisable at phone size unless the clip itself is
# a macro shot: a colony of ants filmed from three metres away reads as dirt.
SMALL_SUBJECT_PATTERN = re.compile(
    r"\b(ants?|bees?|wasps?|hornets?|insects?|beetles?|bugs?|flies|fly|"
    r"mosquito(?:es)?|butterfl(?:y|ies)|moths?|spiders?|mites?|ticks?|termites?|"
    r"grasshoppers?|crickets?|dragonfl(?:y|ies)|ladybugs?|aphids?|plankton|krill|"
    r"parasites?|larva(?:e)?|caterpillars?|pupae?|nematodes?|worms?|"
    r"semut|lebah|tawon|serangga|kumbang|nyamuk|kupu-kupu|laba-laba|belalang|"
    r"ulat|larva|kutu|cacing)\b",
    re.IGNORECASE,
)

MACRO_METADATA_PATTERN = re.compile(
    r"\b(macro|close[- ]?up|extreme close|microscop\w*|magnif\w*|"
    r"detail shot|super macro|zoom(?:ed)? in)\b",
    re.IGNORECASE,
)


def wants_macro_footage(*texts):
    """True when the scene is about a subject too small to read at phone size."""
    return any(SMALL_SUBJECT_PATTERN.search(str(text or "")) for text in texts)


def candidate_is_macro(hit):
    """True when the catalog metadata advertises a close/macro shot."""
    descriptor = " ".join(
        str((hit or {}).get(key) or "")
        for key in ("title", "tags", "metadata", "description")
    )
    return bool(MACRO_METADATA_PATTERN.search(descriptor))


def strip_camera_directives(text):
    """Drop shot-type words while keeping the visible subject intact."""
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if not cleaned:
        return ""
    stripped = CAMERA_DIRECTIVE_PATTERN.sub(" ", cleaned)
    stripped = re.sub(r"\s+", " ", stripped).strip(" ,-|;")
    # Removing "drone shot" leaves a dangling preposition ("of a rainforest
    # canopy"); drop the connectors so the search keeps a usable phrase.
    while True:
        trimmed = re.sub(
            r"^(?:of|the|a|an|in|on|with|from|at)\s+", "", stripped, flags=re.IGNORECASE
        )
        if trimmed == stripped:
            break
        stripped = trimmed.strip(" ,-|;")
    # A query that was nothing but a camera instruction would lose its subject,
    # so the original wording is kept instead of returning an empty search.
    if len(stripped.split()) < 2:
        return cleaned
    return stripped


def _parse_visual_json(provider, raw_text):
    """Parse one strict JSON object from a vision provider."""
    try:
        verdict = extract_json_object(raw_text)
    except Exception as exc:
        preview = re.sub(r"\s+", " ", str(raw_text or "")).strip()[:350]
        raise VisionResponseError(
            f"{provider} did not return valid JSON: {exc}; response preview={preview!r}"
        ) from exc
    if not isinstance(verdict, dict):
        raise VisionResponseError(f"{provider} returned JSON, but it was not an object.")
    return verdict


def _parse_visual_verdict(provider, raw_text):
    """Parse and validate a strict visual-verification JSON response."""
    verdict = _parse_visual_json(provider, raw_text)
    relevant_value = verdict.get("relevant")

    if not isinstance(relevant_value, bool):
        raise VisionResponseError(
            f"{provider} JSON is missing a boolean 'relevant' field."
        )

    confidence_value = verdict.get("confidence")

    if isinstance(confidence_value, bool):
        raise VisionResponseError(
            f"{provider} returned a boolean instead of numeric confidence."
        )

    try:
        confidence = float(confidence_value)

    except (TypeError, ValueError) as exc:
        raise VisionResponseError(
            f"{provider} JSON is missing numeric 'confidence'."
        ) from exc

    if not 0.0 <= confidence <= 1.0:
        raise VisionResponseError(
            f"{provider} confidence must be between 0 and 1."
        )

    reason = re.sub(
        r"\s+",
        " ",
        str(
            verdict.get(
                "reason",
                "No visual evidence supplied."
            )
        )
    ).strip()

    return relevant_value, confidence, reason, _visual_context_from_verdict(verdict)


# MM32: the context vocabulary a Fase B verdict classifies its frames
# into. Anything outside the set is treated as "not reported" — a small
# model inventing a sixth label must not crash the gate or fake a pass.
SCENE_CONTEXTS = ("nature", "food_kitchen", "studio_product", "indoor_other", "outdoor")


def _visual_context_from_verdict(verdict):
    """MM32 context fields from a parsed verdict dict.

    Returns {} when the provider reported neither field (older prompts,
    the Cloudflare short prompt): absence is not evidence either way and
    the context gate stays inert for such verdicts.
    """
    if not isinstance(verdict, dict):
        return {}
    context = {}
    logo = verdict.get("contains_logo_or_dominant_text")
    if isinstance(logo, bool):
        context["contains_logo_or_dominant_text"] = logo
    scene_context = str(verdict.get("scene_context") or "").strip().lower()
    if scene_context in SCENE_CONTEXTS:
        context["scene_context"] = scene_context
    return context


def vision_image_limit(provider):
    """Maximum images one request may attach for this provider/model."""
    return VISION_IMAGES_PER_REQUEST.get(str(provider or "").strip().lower(), 3)


def _enforce_vision_image_limit(provider, frames):
    """Refuse to send a request the model is documented to reject."""
    limit = vision_image_limit(provider)
    if len(frames) > limit:
        raise VisionPayloadError(
            provider,
            400,
            f"request contains {len(frames)} images but this provider accepts at "
            f"most {limit} per request",
        )


# Word count used to notice a verifier that answers with the instruction text
# instead of describing the frames it was given.
VISION_PROMPT_SHINGLE_WORDS = 6


def _visual_answer_shingles(text, size=VISION_PROMPT_SHINGLE_WORDS):
    """Word shingles, so an echoed instruction can be recognised."""
    words = re.findall(r"[a-z0-9]+", str(text or "").lower())
    if len(words) < size:
        return set()
    return {tuple(words[index:index + size]) for index in range(len(words) - size + 1)}


def is_substantive_visual_verdict(reason, prompt):
    """True when a confidence-0.00 answer is a judgement about this clip.

    A verifier that never looked at the frames still answers 0.00, but it answers
    with an empty string or by repeating the instruction. A verifier that did
    look at the clip names what it saw and why that misses the requested shot.
    Only the second kind is evidence that this candidate is wrong; the first is
    a provider outage and must not reject footage.
    """
    cleaned = re.sub(r"\s+", " ", str(reason or "")).strip()
    # Three words is enough for a real judgement: the smallest useful answer is
    # short and specific ("no winged alates visible"), and treating it as an
    # empty answer retired the only live verifier and cost a whole run.
    if len(cleaned.split()) < 3:
        return False
    instruction_text = re.sub(r"\s+", " ", str(prompt or "")).lower()
    answer = _visual_answer_shingles(cleaned)
    instruction = _visual_answer_shingles(prompt)
    if answer and instruction:
        echoed = len(answer & instruction) / len(answer)
        if echoed >= 0.6:
            return False
    elif cleaned.lower().strip(" .") in instruction_text:
        # Too short for a six-word shingle; a verbatim quote still shows up.
        return False
    return True


def positive_confidence_without_a_number(relevant, confidence, reason, prompt):
    """Confidence for a positive verdict that printed 0.00 by accident.

    Small vision models sometimes copy the example number from their
    instructions while still naming the requested subject. A ``relevant=true``
    answer with a substantive description is a positive judgement, so it is
    accepted at the minimum bar instead of being discarded as "no evidence".
    """
    if relevant and float(confidence or 0.0) <= 0.0 and is_substantive_visual_verdict(
        reason, prompt
    ):
        return VISION_MIN_CONFIDENCE
    return confidence


def cloudflare_verification_prompt(subject):
    """Short binary question for the 11B Cloudflare vision model.

    The example number matters: the model copies it verbatim, so the example
    must show a realistic clear-match value instead of 0.0.
    """
    subject = re.sub(r"\s+", " ", str(subject or "")).strip() or "the requested subject"
    return (
        "You are checking one stock-video candidate for a documentary.\n"
        f"QUESTION: do these frames show {subject}?\n"
        "Judge the visible subject and action only; the camera framing does not "
        "matter. Reject animations, games, CGI, text, interfaces and unrelated "
        "subjects.\n"
        "Answer with one JSON object only. Pick the confidence yourself: about "
        "0.9 when the subject is clearly visible, 0.0 when it is absent. Do not "
        "copy the example number.\n"
        '{"relevant": true, "confidence": 0.9, "reason": "what you actually see"}'
    )


def _verify_with_gemini(frames, prompt, api_key=None, return_json=False):
    effective_frames = list(frames) if return_json else list(frames[:2])
    _enforce_vision_image_limit("Gemini", effective_frames)
    parts = [{"text": prompt}]

    for frame in effective_frames:
        parts.append({
            "inline_data": {
                "mime_type": "image/jpeg",
                "data": base64.b64encode(frame).decode("ascii"),
            }
        })

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{VISION_MODEL}:generateContent"
    )

    payload = {
        "contents": [
            {"parts": parts}
        ],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.1,
            "maxOutputTokens": 1200 if return_json else 512,
        },
    }

    effective_key = api_key or GEMINI_KEY
    response = post_with_transient_retry(
        url,
        retries=1,
        params={"key": effective_key},
        json=payload,
        timeout=(15, 55),
    )
    _observe_provider_response("Gemini", response, api_key=effective_key)

    if response.status_code >= 400:
        detail = response.text[:700].replace("\n", " ")

        raise VisionProviderError(
            "Gemini",
            response.status_code,
            detail
        )

    try:
        data = response.json()

        raw_text = "\n".join(
            part.get("text", "")
            for part in data["candidates"][0]["content"]["parts"]
            if part.get("text")
        )

    except Exception as exc:
        raise VisionResponseError(
            f"Gemini visual verification returned an unreadable payload: "
            f"{exc}; body={response.text[:500]}"
        ) from exc

    return (
        _parse_visual_json("Gemini", raw_text)
        if return_json else _parse_visual_verdict("Gemini", raw_text)
    )


def _verify_with_cloudflare_vision(credentials, frames, prompt):
    """Verify a representative frame with Cloudflare Llama 3.2 Vision."""
    if not frames:
        raise VisionResponseError("Cloudflare Vision received no image frames.")
    frame = frames[len(frames) // 2]
    encoded = base64.b64encode(frame).decode("ascii")
    url = (
        "https://api.cloudflare.com/client/v4/accounts/"
        f"{credentials['account_id']}/ai/run/{CLOUDFLARE_VISION_MODEL}"
    )
    payload = {
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a strict documentary footage reviewer. "
                    "Return exactly one JSON object with relevant, confidence, and reason."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        "image": f"data:image/jpeg;base64,{encoded}",
        "max_tokens": 512,
        "temperature": 0.1,
    }
    response = post_with_transient_retry(
        url,
        retries=1,
        headers={
            "Authorization": f"Bearer {credentials['token']}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=(20, 75),
    )
    _observe_provider_response("Cloudflare", response, account_id=credentials["account_id"])
    if response.status_code >= 400:
        raise VisionProviderError(
            "Cloudflare Vision",
            response.status_code,
            response.text[:700].replace("\n", " "),
        )
    try:
        data = response.json()
        result = data.get("result", data)
        if isinstance(result, str):
            raw_text = result
        elif isinstance(result, dict):
            raw_text = (
                result.get("response")
                or result.get("output")
                or result.get("text")
                or ""
            )
        else:
            raw_text = ""
        if not raw_text:
            raise ValueError("Cloudflare Vision response did not contain result.response.")
    except Exception as exc:
        raise VisionResponseError(
            f"Cloudflare Vision returned an unreadable payload: {exc}; "
            f"body={response.text[:500]}"
        ) from exc
    return _parse_visual_verdict("Cloudflare Vision", raw_text)


def _verify_with_openai_compatible_vision(
    provider,
    api_key,
    model,
    frames,
    prompt,
    return_json=False,
):
    _enforce_vision_image_limit(provider, frames)
    if provider == "Groq":
        url = (
            "https://api.groq.com/openai/v1/chat/completions"
        )

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

    else:
        url = (
            "https://openrouter.ai/api/v1/chat/completions"
        )

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": os.getenv(
                "OPENROUTER_SITE_URL",
                "https://github.com/"
            ),
            "X-Title": "Auto Documentary Video",
        }

    content = [
        {
            "type": "text",
            "text": prompt
        }
    ]

    for frame in frames:
        encoded = base64.b64encode(
            frame
        ).decode("ascii")

        content.append({
            "type": "image_url",
            "image_url": {
                "url": f"data:image/jpeg;base64,{encoded}"
            },
        })

    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a strict documentary footage reviewer. "
                    "Return exactly one JSON object with relevant, confidence, "
                    "and reason. Do not add markdown or commentary."
                ),
            },
            {
                "role": "user",
                "content": content
            },
        ],
        "temperature": 0.1,
        "response_format": {
            "type": "json_object"
        },
    }

    if provider == "Groq":
        # Groq's free tier caps output at 1000 tokens per minute; asking for 1200
        # for a crop plan was rejected outright (HTTP 429, "Requested 1200") and
        # cost a framing attempt. A crop plan needs a few hundred tokens.
        payload["max_completion_tokens"] = 640 if return_json else 384

    else:
        payload["max_tokens"] = 1400 if return_json else 768
        payload["reasoning"] = {
            "enabled": False
        }

    response = post_with_transient_retry(
        url,
        retries=0,
        headers=headers,
        json=payload,
        timeout=(15, 65),
    )
    _observe_provider_response(provider, response, api_key=api_key, model=model)

    if response.status_code >= 400:
        detail = response.text[:700].replace("\n", " ")

        raise VisionProviderError(
            provider,
            response.status_code,
            detail
        )

    try:
        data = response.json()

        message = data["choices"][0]["message"]
        message_content = message.get("content")

        if isinstance(message_content, list):
            text_parts = []

            for item in message_content:
                if isinstance(item, str):
                    text_parts.append(item)

                elif (
                    isinstance(item, dict)
                    and item.get("text")
                ):
                    text_parts.append(
                        str(item["text"])
                    )

            raw_text = "\n".join(
                text_parts
            ).strip()

        else:
            raw_text = str(
                message_content or ""
            ).strip()

        if not raw_text:
            choice = data.get("choices", [{}])[0]
            usage = data.get("usage", {})

            raise ValueError(
                "Empty response content "
                f"(model={data.get('model', model)!r}, "
                f"finish_reason={choice.get('finish_reason')!r}, "
                f"completion_tokens={usage.get('completion_tokens')!r})."
            )

    except Exception as exc:
        raise VisionResponseError(
            f"{provider} visual verification returned an unreadable response: "
            f"{exc}; body={response.text[:500]}"
        ) from exc

    return (
        _parse_visual_json(provider, raw_text)
        if return_json else _parse_visual_verdict(provider, raw_text)
    )


def _provider_retry_delay(error_text, default_seconds=60):
    """Read retry timing from common rate-limit error messages."""
    text = str(error_text or "")

    patterns = (
        r"try again in\s*([0-9]+(?:\.[0-9]+)?)\s*s",
        r"retry[- ]after[\s:=]+([0-9]+(?:\.[0-9]+)?)",
    )

    for pattern in patterns:
        match = re.search(
            pattern,
            text,
            flags=re.IGNORECASE
        )

        if match:
            try:
                return max(
                    5,
                    min(180, float(match.group(1)))
                )
            except ValueError:
                pass

    return float(default_seconds)


def _provider_cooldown_remaining(provider_id):
    return max(
        0.0,
        VISION_PROVIDER_COOLDOWN_UNTIL.get(
            provider_id,
            0.0
        ) - time.monotonic(),
    )



def extract_crop_analysis_frames(video_path, frame_count=SMART_CROP_FRAME_COUNT):
    """Extract timestamped frames for AI subject-box tracking."""
    duration = ffprobe_duration(video_path)
    if duration < 1.0:
        raise RuntimeError("Landscape candidate is too short for safe subject tracking.")
    count = max(4, min(8, int(frame_count)))
    fractions = [0.10 + (0.80 * index / (count - 1)) for index in range(count)]
    frames = []
    for fraction in fractions:
        timestamp = min(max(0.05, duration * fraction), max(0.05, duration - 0.05))
        frame_path = None
        with tempfile.TemporaryDirectory(prefix="smart_crop_frame_") as temp_dir:
            frame_path = Path(temp_dir) / "frame.jpg"
            result = subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{timestamp:.3f}", "-i", str(video_path),
                    "-frames:v", "1", "-vf", "scale=768:-2:flags=lanczos",
                    "-q:v", "4", str(frame_path),
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            if result.returncode != 0 or not frame_path.is_file():
                raise RuntimeError(
                    "Could not extract smart-crop analysis frame: "
                    + (result.stderr or "FFmpeg produced no frame.")[-500:]
                )
            frames.append({"t": round(timestamp, 4), "image": frame_path.read_bytes()})
    if len(frames) < 4:
        raise RuntimeError("Not enough frames were available for dynamic subject tracking.")
    return frames


def _crop_vision_prompt(scene, query, metadata, frame_times, source_info):
    times = ", ".join(f"{value:.3f}" for value in frame_times)
    return f"""You are a precise video reframing analyst. The attached images are chronological frames from one landscape video.

DOCUMENTARY SCENE PRIMARY VISUAL: {scene.get('visual_query') or query}
SEARCH VARIANT: {query}
NARRATION CONTEXT: {scene.get('narration', '')}
SOURCE METADATA: {str(metadata or 'Not supplied')[:900]}
SOURCE DISPLAY DIMENSIONS: {source_info.get('width')}x{source_info.get('height')} (aspect {source_info.get('aspect_ratio')})
TARGET FRAME: portrait 9:16, using a horizontal window that spans the full source height.
FRAME TIMESTAMPS IN ATTACHMENT ORDER (seconds): [{times}]

TASK:
1. Identify the main visual subject AND all scene-critical elements needed to preserve the requested meaning. For a group, include the whole group; for a broad aerial canopy or landscape, include the area that makes the shot type recognizable.
2. For every attached frame, return one normalized bounding box [x1,y1,x2,y2] from 0 to 1 around that entire required visual content in the ORIGINAL frame. Coordinates are normalized to the full image: origin top-left. Do not return a box for a tiny arbitrary detail while ignoring other required scene elements.
3. Classify the shot in subject_kind. Use "discrete" when the scene is built around one object or group that must stay whole in frame (an animal, a person, a vehicle, a single nest, a machine). Use "extended" when the frame is itself the subject and no single element must stay whole at one instant: landscape, aerial or canopy views, horizons, weather, textures, migration lines, trails, crowds, fire fronts.
   - discrete: a single 9:16 window at each time must contain the whole bounding box plus safe margin. If the subject is too wide, clipped by the edge, not visible, or cannot stay in one vertical window, set composition_fits=false.
   - extended: the vertical window may traverse the scene with a smooth horizontal pan, because the narration describes the whole expanse. Set composition_fits=false only when the content cannot be traversed smoothly within the pan-speed limit, or extends beyond the source edge.
4. Track the same subject/composition across time. Bounding boxes must follow movement frame by frame, not stay fixed at image center.
5. Be conservative. If you cannot identify the requested content reliably, set subject_visible=false or composition_fits=false. Never invent off-frame positions.

Return ONLY JSON with exactly this structure:
{{"subject":"short subject description","subject_kind":"discrete","subject_visible":true,"composition_fits":true,"reason":"brief reason","frames":[{{"bbox":[0.20,0.10,0.42,0.80],"confidence":0.90}}]}}

The frames array MUST contain exactly {len(frame_times)} boxes, in the same order as the attached images. Every bbox coordinate must be numeric from 0 to 1 and satisfy x1<x2 and y1<y2. Confidence must be 0 to 1. Do not include markdown."""


def whole_frame_fit_plan(source_info, subject, reason):
    """Describe a 9:16 composition that keeps every pixel of a landscape frame.

    Used when the scene-critical subject is wider than the vertical window: the
    whole frame is scaled to the portrait width and centred on a blurred copy of
    itself. It is not a loosened quality gate - the footage still has to pass the
    identification check for the scene and the post-framing vision review - it is
    the framing that stops a wide subject from being cut off.
    """
    width = int(source_info.get("width") or 0)
    height = int(source_info.get("height") or 0)
    return {
        "mode": WHOLE_FRAME_FIT_MODE,
        "target_aspect": "9:16",
        "subject_kind": "whole_frame",
        "source_width": width,
        "source_height": height,
        "source_aspect_ratio": round(width / max(1, height), 6),
        "subject": re.sub(r"\s+", " ", str(subject or "scene subject")).strip()[:120],
        "reason": re.sub(r"\s+", " ", str(reason or "")).strip()[:300],
        "layout": (
            "The complete source frame is shown: scaled to the 1080px portrait "
            "width and centred over a blurred copy of itself. No content is cropped "
            "away, so no scene-critical subject is cut off."
        ),
        "points": [],
    }


def validate_smart_crop_plan(payload, source_info, frame_times):
    """Validate AI boxes and derive a smooth, safe 9:16 tracking path."""
    if not isinstance(payload, dict):
        raise CropPlanInvalid("Crop planner returned a non-object response.")
    if payload.get("subject_visible") is not True or payload.get("composition_fits") is not True:
        # This is the planner's own visual judgement: the requested content is
        # not visible, or cannot be framed. It is not a technical failure.
        raise CropCompositionRejected(
            "Required scene content cannot be kept inside one vertical crop: "
            + str(payload.get("reason", "AI crop-fit check rejected the composition"))[:240]
        )
    raw_frames = payload.get("frames")
    if not isinstance(raw_frames, list) or len(raw_frames) != len(frame_times):
        raise CropPlanInvalid(
            "Crop planner did not return one bounding box for every sampled frame."
        )
    subject_kind = str(payload.get("subject_kind") or "").strip().lower()
    if subject_kind not in ("discrete", "extended"):
        subject_kind = ""

    width = int(source_info.get("width") or 0)
    height = int(source_info.get("height") or 0)
    aspect = float(source_info.get("aspect_ratio") or (width / max(1, height)))
    if not is_smart_reframe_eligible(width, height, aspect):
        raise CropPlanInvalid(
            "Downloaded source is outside the supported landscape reframing dimensions."
        )

    crop_fraction = TARGET_SOURCE_ASPECT / aspect
    if crop_fraction <= 0 or crop_fraction >= 1:
        raise CropPlanInvalid("Invalid 9:16 crop window for this source aspect ratio.")
    margin = crop_fraction * SMART_CROP_BOX_MARGIN_FRACTION
    extended_frames_used = 0
    points = []
    desired_starts = []
    feasible_ranges = []

    for index, (frame, timestamp) in enumerate(zip(raw_frames, frame_times)):
        if not isinstance(frame, dict):
            raise CropPlanInvalid(f"Crop planner frame {index + 1} is malformed.")
        bbox = frame.get("bbox")
        if not isinstance(bbox, list) or len(bbox) != 4:
            raise CropPlanInvalid(f"Crop planner frame {index + 1} has no four-value bbox.")
        try:
            x1, y1, x2, y2 = [float(value) for value in bbox]
            confidence = float(frame.get("confidence", 0.0))
        except (TypeError, ValueError):
            raise CropPlanInvalid(
                f"Crop planner frame {index + 1} contains non-numeric coordinates."
            )
        if not (0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1):
            raise CropPlanInvalid(
                f"Crop planner frame {index + 1} has out-of-range bounding coordinates."
            )
        if not SMART_CROP_MIN_BOX_CONFIDENCE <= confidence <= 1:
            raise CropPlanInvalid(
                f"Crop planner frame {index + 1} confidence is too low ({confidence:.2f})."
            )
        box_width = x2 - x1
        box_height = y2 - y1
        # An extended scene (aerial canopy, horizon, trail, crowd) cannot fit a
        # single vertical window at one instant, and does not have to: the shot
        # is the expanse, and the crop pans across it while the narration runs.
        # A discrete subject must still stay whole, which is what keeps the
        # fail-closed rule against cutting off scene-critical content.
        frame_kind = subject_kind
        if not frame_kind:
            # Without an explicit classification, only a box that covers almost
            # the whole frame (an aerial, horizon or texture shot) counts as an
            # extended scene. Anything smaller keeps the strict rule, so a wide
            # subject group is never panned away from.
            frame_kind = (
                "extended"
                if box_width > crop_fraction and box_width >= 0.85 and box_height >= 0.70
                else "discrete"
            )
        extended_frame = frame_kind == "extended"
        if not extended_frame and box_width + 2 * margin > crop_fraction:
            # The subject is wider than the vertical window. Cutting it is not an
            # option, so the shot keeps the whole frame: full width scaled to the
            # portrait width, centred on a blurred copy of the same frame. Nothing
            # is cropped away, and the post-framing vision check still has to pass.
            return whole_frame_fit_plan(
                source_info,
                payload.get("subject"),
                f"Sample {index + 1}: the subject spans {box_width:.0%} of the frame "
                f"width, wider than the {crop_fraction:.0%} a 9:16 crop keeps, so the "
                "whole frame is shown instead of cutting the subject.",
            )

        if extended_frame:
            # The window must stay inside the extended content and is free to
            # traverse it, so the feasible interval is the traversable span.
            low = max(0.0, min(1.0 - crop_fraction, x1))
            high = min(1.0 - crop_fraction, x2 - crop_fraction)
            if low > high:
                raise CropPlanInvalid(
                    f"Required visual content touches an unsafe edge at sample {index + 1}."
                )
            extended_frames_used += 1
        else:
            # Feasible crop-left interval that keeps the full bbox plus safety margin.
            low = max(0.0, x2 + margin - crop_fraction)
            high = min(1.0 - crop_fraction, x1 - margin)
            if low > high:
                return whole_frame_fit_plan(
                    source_info,
                    payload.get("subject"),
                    f"Sample {index + 1}: the subject cannot stay inside one 9:16 "
                    "window without touching an unsafe edge, so the whole frame is "
                    "shown instead of cutting it.",
                )
        center = (x1 + x2) / 2.0
        preferred = center - crop_fraction / 2.0
        preferred = max(low, min(high, preferred))
        desired_starts.append(preferred)
        feasible_ranges.append((low, high))
        points.append({
            "t": float(timestamp),
            "bbox": [round(x1, 5), round(y1, 5), round(x2, 5), round(y2, 5)],
            "confidence": round(confidence, 4),
        })

    # A short moving average smooths jitter; each result is clamped back into
    # the frame-specific interval that guarantees full subject containment.
    smoothed = []
    for index, value in enumerate(desired_starts):
        neighborhood = desired_starts[max(0, index - 1):min(len(desired_starts), index + 2)]
        average = sum(neighborhood) / len(neighborhood)
        low, high = feasible_ranges[index]
        smoothed.append(max(low, min(high, average)))

    for index, value in enumerate(smoothed):
        points[index]["x"] = round(value, 6)
        if index:
            dt = max(0.001, points[index]["t"] - points[index - 1]["t"])
            pan_rate = abs(value - smoothed[index - 1]) / dt
            if pan_rate > SMART_CROP_MAX_PAN_RATE_PER_SECOND:
                raise CropPlanInvalid(
                    "The required subject moves too abruptly for a safe, smooth vertical crop."
                )

    return {
        "mode": DYNAMIC_CROP_MODE,
        "target_aspect": "9:16",
        "subject_kind": "extended" if extended_frames_used else "discrete",
        "extended_scene_frames": extended_frames_used,
        "source_width": width,
        "source_height": height,
        "source_aspect_ratio": round(aspect, 6),
        "crop_width_fraction": round(crop_fraction, 6),
        "subject": re.sub(r"\s+", " ", str(payload.get("subject", "scene subject"))).strip()[:120],
        "reason": re.sub(r"\s+", " ", str(payload.get("reason", ""))).strip()[:300],
        "points": points,
    }


def crop_x_at_time(crop_plan, timestamp):
    points = crop_plan.get("points") if isinstance(crop_plan, dict) else None
    if not isinstance(points, list) or len(points) < 2:
        raise RuntimeError("Smart crop plan has insufficient tracking points.")
    t = float(timestamp)
    if t <= float(points[0]["t"]):
        return float(points[0]["x"])
    if t >= float(points[-1]["t"]):
        return float(points[-1]["x"])
    for left, right in zip(points, points[1:]):
        t0, t1 = float(left["t"]), float(right["t"])
        if t0 <= t <= t1:
            ratio = (t - t0) / max(0.001, t1 - t0)
            return float(left["x"]) + (float(right["x"]) - float(left["x"])) * ratio
    return float(points[-1]["x"])


def smart_crop_geometry(source_info, crop_plan):
    """Return even crop dimensions and a safe FFmpeg x expression."""
    width = int(source_info.get("width") or 0)
    height = int(source_info.get("height") or 0)
    if width <= height or height < MIN_REFRAME_SOURCE_HEIGHT:
        raise RuntimeError("Smart crop requires a supported landscape source.")
    if int(crop_plan.get("source_width") or 0) != width or int(crop_plan.get("source_height") or 0) != height:
        raise RuntimeError("Smart crop plan dimensions do not match the downloaded source.")
    crop_width = int(round((height * TARGET_SOURCE_ASPECT) / 2.0)) * 2
    crop_height = height - (height % 2)
    if crop_width < 2 or crop_width > width:
        raise RuntimeError("Smart crop geometry is invalid for the downloaded source.")
    if not isinstance(crop_plan.get("points"), list) or len(crop_plan["points"]) < 2:
        raise RuntimeError("Smart crop plan is missing tracking points.")

    xs = [max(0.0, min(1.0 - crop_width / width, float(p["x"]))) * width for p in crop_plan["points"]]
    times = [float(p["t"]) for p in crop_plan["points"]]
    source_duration = float(crop_plan.get("source_duration") or 0.0)
    time_expr = f"mod(t,{source_duration:.4f})" if source_duration > 0 else "t"
    expression = f"{xs[-1]:.3f}"
    for index in range(len(xs) - 2, -1, -1):
        dt = max(0.001, times[index + 1] - times[index])
        interpolation = (
            f"{xs[index]:.3f}+({xs[index + 1]:.3f}-{xs[index]:.3f})"
            f"*({time_expr}-{times[index]:.4f})/{dt:.4f}"
        )
        expression = f"if(lt({time_expr},{times[index + 1]:.4f}),{interpolation},{expression})"
    expression = f"if(lt({time_expr},{times[0]:.4f}),{xs[0]:.3f},{expression})"
    return crop_width, crop_height, expression


def smart_crop_filter(source_info, crop_plan, output_width=768):
    crop_width, crop_height, x_expression = smart_crop_geometry(source_info, crop_plan)
    return (
        f"crop={crop_width}:{crop_height}:x='{x_expression}':y=0:exact=1,"
        f"scale={output_width}:-2:flags=lanczos,setsar=1"
    )


def extract_smart_crop_verification_frames(video_path, source_info, crop_plan):
    """Extract three frames through the proposed framing for post-crop AI review."""
    duration = ffprobe_duration(video_path)
    fractions = (0.20, 0.50, 0.80)
    whole_frame = (
        isinstance(crop_plan, dict) and crop_plan.get("mode") == WHOLE_FRAME_FIT_MODE
    )
    if whole_frame:
        # The whole frame is what the viewer sees, so the review frames are the
        # untouched source frames; nothing is cropped out of them.
        crop_width, crop_height = 0, 0
    else:
        crop_width, crop_height, _expression = smart_crop_geometry(source_info, crop_plan)
    frames = []
    for fraction in fractions:
        timestamp = min(max(0.1, duration * fraction), max(0.1, duration - 0.1))
        if whole_frame:
            crop_filter = "scale=768:-2:flags=lanczos,setsar=1"
        else:
            x_fraction = crop_x_at_time(crop_plan, timestamp)
            x_pixels = int(round(x_fraction * int(source_info["width"])))
            x_pixels = max(0, min(int(source_info["width"]) - crop_width, x_pixels))
            crop_filter = (
                f"crop={crop_width}:{crop_height}:{x_pixels}:0:exact=1,"
                "scale=768:-2:flags=lanczos,setsar=1"
            )
        with tempfile.TemporaryDirectory(prefix="smart_crop_verify_") as temp_dir:
            frame_path = Path(temp_dir) / "crop.jpg"
            result = subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{timestamp:.3f}", "-i", str(video_path),
                    "-frames:v", "1", "-vf", crop_filter,
                    "-q:v", "4", str(frame_path),
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            if result.returncode != 0 or not frame_path.is_file():
                raise RuntimeError(
                    "Could not extract post-crop verification frame: "
                    + (result.stderr or "FFmpeg produced no frame.")[-500:]
                )
            frames.append(frame_path.read_bytes())
    return frames


def crop_frame_batches(frame_count, limit):
    """Group original frame indices into requests a model will accept."""
    limit = max(1, int(limit))
    frame_count = max(0, int(frame_count))
    return [
        list(range(start, min(frame_count, start + limit)))
        for start in range(0, frame_count, limit)
    ]


def _crop_batch_payload(
    run, scene, query, candidate_metadata, source_info, frame_times, frames, indices
):
    """Ask for boxes for one batch, keeping each frame's original timestamp."""
    batch_times = [float(frame_times[index]) for index in indices]
    prompt = _crop_vision_prompt(
        scene, query, candidate_metadata, batch_times, source_info
    )
    payload = run([frames[index] for index in indices], prompt)
    if not isinstance(payload, dict):
        raise VisionResponseError("Crop planner returned a non-object response.")
    return payload


def merge_crop_batch_results(batch_results, frame_times):
    """Rebuild one payload in original frame order from per-batch answers."""
    merged_frames = [None] * len(frame_times)
    subject = ""
    subject_kind = ""
    reasons = []
    for indices, payload in batch_results:
        raw_frames = payload.get("frames")
        if not isinstance(raw_frames, list) or len(raw_frames) != len(indices):
            raise VisionResponseError(
                "Crop planner batch did not return one bounding box per sampled frame."
            )
        subject = subject or str(payload.get("subject") or "")
        if not subject_kind:
            subject_kind = str(payload.get("subject_kind") or "").strip().lower()
        if payload.get("reason"):
            reasons.append(str(payload.get("reason")))
        for position, index in enumerate(indices):
            merged_frames[index] = raw_frames[position]
    missing = [index for index, frame in enumerate(merged_frames) if frame is None]
    if missing:
        raise VisionResponseError(
            f"Crop planner left frame(s) {missing} without a bounding box."
        )
    return {
        "subject": subject or "scene subject",
        "subject_kind": subject_kind,
        "subject_visible": True,
        "composition_fits": True,
        "reason": " | ".join(reasons)[:600],
        "frames": merged_frames,
    }


def merged_crop_tracking_consistent(frames, frame_times):
    """Check a merged path for object jumps and box-size jumps."""
    previous = None
    for index, frame in enumerate(frames):
        if not isinstance(frame, dict):
            return False, f"frame {index + 1} is malformed"
        bbox = frame.get("bbox")
        if not isinstance(bbox, list) or len(bbox) != 4:
            return False, f"frame {index + 1} has no four-value bbox"
        try:
            x1, _y1, x2, _y2 = [float(value) for value in bbox]
        except (TypeError, ValueError):
            return False, f"frame {index + 1} has non-numeric coordinates"
        center = (x1 + x2) / 2.0
        width = x2 - x1
        if previous is not None:
            if abs(center - previous["center"]) > CROP_TRACK_MAX_CENTER_JUMP:
                return False, (
                    "subject centre jumped "
                    f"{abs(center - previous['center']):.2f} of the frame width between "
                    f"samples {index} and {index + 1}"
                )
            if abs(width - previous["width"]) > CROP_TRACK_MAX_WIDTH_CHANGE:
                return False, (
                    "subject width changed "
                    f"{abs(width - previous['width']):.2f} of the frame between "
                    f"samples {index} and {index + 1}"
                )
        previous = {"center": center, "width": width}
    return True, ""


def representative_crop_payload(batch_results, frame_times):
    """Hold one confident frame's position when a merged track is inconsistent."""
    best = None
    for _indices, payload in batch_results:
        raw_frames = payload.get("frames") or []
        for frame in raw_frames:
            if not isinstance(frame, dict) or not isinstance(frame.get("bbox"), list):
                continue
            try:
                confidence = float(frame.get("confidence") or 0.0)
            except (TypeError, ValueError):
                continue
            if best is None or confidence > best["confidence"]:
                best = {
                    "confidence": confidence,
                    "bbox": list(frame["bbox"]),
                    "subject": payload.get("subject"),
                    "subject_kind": str(payload.get("subject_kind") or "").strip().lower(),
                    "reason": payload.get("reason"),
                }
    if best is None or len(frame_times) < 2:
        return None
    repeated = [
        {"bbox": list(best["bbox"]), "confidence": best["confidence"]}
        for _ in range(2)
    ]
    return {
        "subject": best["subject"] or "scene subject",
        "subject_kind": best["subject_kind"],
        "subject_visible": True,
        "composition_fits": True,
        "reason": (
            "Representative-frame tracking: the merged multi-request path was "
            "inconsistent, so the most confident verified frame position is held "
            "for the shot. " + str(best["reason"] or "")
        )[:600],
        "frames": repeated,
        "_frame_times": [float(frame_times[0]), float(frame_times[-1])],
    }


def analyze_smart_crop(video_path, scene, query, candidate_metadata, source_info):
    """Ask quota-aware vision models for boxes within their image limits."""
    sampled = extract_crop_analysis_frames(video_path)
    frame_times = [item["t"] for item in sampled]
    frames = [item["image"] for item in sampled]
    routes = []

    if GROQ_KEYS and provider_supports_job("Groq", JOB_CROP_PLANNING):
        for key_index, api_key in enumerate(GROQ_KEYS, 1):
            key_hash = hashlib.sha256(api_key.encode()).hexdigest()[:10]
            routes.append(_quota_route(
                "Groq", f"Groq crop tracker key {key_index} ({GROQ_VISION_MODEL})", api_key,
                lambda batch_frames, batch_prompt, api_key=api_key: _verify_with_openai_compatible_vision(
                    "Groq", api_key, GROQ_VISION_MODEL, batch_frames, batch_prompt,
                    return_json=True
                ),
                route_id=f"GroqCrop::{key_hash}",
                jobs={JOB_CROP_PLANNING},
            ))

    if OPENROUTER_KEYS and provider_supports_job("OpenRouter", JOB_CROP_PLANNING):
        models = []
        for model_name in (OPENROUTER_VISION_MODEL, OPENROUTER_VISION_FALLBACK_MODEL):
            if model_name and model_name not in models:
                models.append(model_name)
        for key_index, api_key in enumerate(OPENROUTER_KEYS, 1):
            key_hash = hashlib.sha256(api_key.encode()).hexdigest()[:10]
            for model_name in models:
                routes.append(_quota_route(
                    "OpenRouter", f"OpenRouter crop tracker key {key_index} ({model_name})", api_key,
                    lambda batch_frames, batch_prompt, api_key=api_key, model_name=model_name: _verify_with_openai_compatible_vision(
                        "OpenRouter", api_key, model_name, batch_frames, batch_prompt,
                        return_json=True
                    ),
                    route_id=f"OpenRouterCrop::{key_hash}::{model_name}",
                    model=model_name,
                    jobs={JOB_CROP_PLANNING},
                ))

    if provider_supports_job("Gemini", JOB_CROP_PLANNING):
        for key_index, api_key in enumerate(GEMINI_KEYS, 1):
            key_hash = hashlib.sha256(api_key.encode()).hexdigest()[:10]
            routes.append(_quota_route(
                "Gemini", f"Gemini crop tracker key {key_index} ({VISION_MODEL})", api_key,
                lambda batch_frames, batch_prompt, api_key=api_key: _verify_with_gemini(
                    batch_frames, batch_prompt, api_key=api_key, return_json=True
                ),
                route_id=f"GeminiCrop::{key_hash}",
                jobs={JOB_CROP_PLANNING},
            ))

    if not routes:
        raise CropProviderUnavailable(
            "No vision provider that can plan a crop is available for safe "
            "landscape reframing."
        )

    errors = []
    pending = list(routes)
    max_route_attempts = job_route_budget(JOB_CROP_PLANNING)
    route_attempts = {}
    while pending:
        for stale_route in list(pending):
            if route_attempts.get(stale_route["id"], 0) >= max_route_attempts:
                pending.remove(stale_route)
        ranked = QUOTA_ROUTER.rank_routes(pending)
        if not ranked:
            break
        route = ranked[0]
        pending.remove(route)
        route_attempts[route["id"]] = route_attempts.get(route["id"], 0) + 1
        QUOTA_ROUTER.mark_selected(route)
        provider_key = str(route.get("provider") or "").strip().lower()
        limit = vision_image_limit(provider_key)
        batches = crop_frame_batches(len(frames), limit)
        print(
            f"Crop planner: {route['name']} receives {len(frames)} sampled frame(s) in "
            f"{len(batches)} request(s) of at most {limit} image(s)."
        )
        try:
            results = []
            for indices in batches:
                payload = _crop_batch_payload(
                    route["run"], scene, query, candidate_metadata,
                    source_info, frame_times, frames, indices,
                )
                if (
                    payload.get("subject_visible") is not True
                    or payload.get("composition_fits") is not True
                ):
                    raise CropCompositionRejected(
                        "Required scene content cannot be kept inside one vertical "
                        "crop: " + str(
                            payload.get("reason", "AI crop-fit check rejected the composition")
                        )[:240]
                    )
                results.append((indices, payload))

            merged = merge_crop_batch_results(results, frame_times)
            selection = "batched_multi_request"
            plan_times = frame_times
            consistent, inconsistency = merged_crop_tracking_consistent(
                merged["frames"], frame_times
            )
            if not consistent:
                selection = "representative_frame"
                print(
                    f"Crop planner: merged tracking from {route['name']} was "
                    f"inconsistent ({inconsistency}); using a representative frame."
                )
                representative = representative_crop_payload(results, frame_times)
                if representative is None:
                    raise CropPlanInvalid(
                        "Crop planner returned no usable representative frame."
                    )
                merged = representative
                plan_times = representative["_frame_times"]
            try:
                plan = validate_smart_crop_plan(merged, source_info, plan_times)
            except CropPlanInvalid as exc:
                if not WHOLE_FRAME_FIT_ON_CROP_FAILURE:
                    raise
                print(
                    f"Crop planner: {route['name']} trajectory is unusable "
                    f"({str(exc)[:180]}); showing the whole frame instead."
                )
                plan = whole_frame_fit_plan(
                    source_info,
                    merged.get("subject"),
                    "The planned crop trajectory was unusable "
                    f"({str(exc)[:160]}), so the complete frame is shown instead.",
                )
                plan["framing_fallback_from"] = ASSET_CROP_INVALID
            plan["source_duration"] = round(ffprobe_duration(video_path), 4)
            plan["vision_provider"] = route["name"]
            plan["frame_selection"] = selection
            plan["frame_batching"] = {
                "sampled_frames": len(frames),
                "requests": len(batches),
                "images_per_request_limit": limit,
            }
            if plan["mode"] == WHOLE_FRAME_FIT_MODE:
                print(
                    f"Vertical framing: {route['name']} kept the whole frame for "
                    f"{plan['subject']!r}; a 9:16 crop would have cut the subject "
                    f"({plan['reason']})."
                )
            else:
                print(
                    f"Smart crop planner: {route['name']} tracked {len(plan['points'])} "
                    f"frame(s) for {plan['subject']!r} via {selection}; all boxes fit "
                    "inside 9:16."
                )
            return plan
        except CropCompositionRejected:
            # A visual judgement from the planner: never bypass it with another
            # model, and never relabel it as a provider outage.
            raise
        except VisionPayloadError as exc:
            detail = redact_provider_error(
                str(exc), GROQ_KEYS + OPENROUTER_KEYS + GEMINI_KEYS, max_chars=400
            )
            errors.append(detail)
            print(
                f"Crop planner {route['name']} rejected the request shape; the "
                f"provider stays available. Detail: {detail[:400]}"
            )
        except VisionProviderError as exc:
            detail = redact_provider_error(
                str(exc), GROQ_KEYS + OPENROUTER_KEYS + GEMINI_KEYS, max_chars=500
            )
            errors.append(detail)
            outcome = classify_failure(
                str(route.get("provider") or ""), exc.status_code, str(exc)
            )
            if outcome["category"] in (FAILURE_QUOTA_EXHAUSTED, FAILURE_CREDENTIAL):
                VISION_DISABLED_PROVIDERS.add(route["id"])
            elif outcome["category"] in (FAILURE_RATE_LIMIT, FAILURE_PROVIDER):
                VISION_PROVIDER_COOLDOWN_UNTIL[route["id"]] = (
                    time.monotonic() + _provider_retry_delay(detail)
                )
            print(
                f"Crop planner {route['name']} failed ({outcome['category']}): "
                f"{detail[:400]}"
            )
        except VisionResponseError as exc:
            errors.append(str(exc)[:350])
            print(f"Crop planner {route['name']} returned unusable output: {str(exc)[:350]}")
        except Exception as exc:
            errors.append(str(exc)[:350])
            print(f"Crop planner {route['name']} failed: {str(exc)[:350]}")

    raise CropProviderUnavailable(
        "No vision provider produced a safe dynamic crop plan. "
        + " | ".join(errors[:3])
    )

# MM17: a sampled frame darker than this is not a moody shot, it is a black
# stretch of the clip. The vision prompt used to excuse such a frame as part
# of an "interior sequence" (run #168, scene 5 passed at 0.88 with a sample
# frame at mean Y 9), so the gate is numeric and runs before any provider.
#
# MM18: run #169 showed the flat rule also rejected clips that are simply
# dark all over (every sample at mean Y ~16 - a night interior, not a black
# stretch). The local gate now rejects only true black frames (mean Y below
# VISION_BLACK_LUMA) and the black-stretch pattern - a near-black frame
# alongside a clearly bright one. A uniformly dark clip keeps its samples
# between the two thresholds with no bright contrast and is left for the
# vision providers to judge on relevance.
VISION_NEAR_BLACK_LUMA = 20.0
VISION_BLACK_LUMA = 8.0
VISION_BRIGHT_FRAME_LUMA = 60.0


def frame_mean_luma(frame_bytes):
    """Mean luma (0-255) of one encoded frame, or None when undecodable."""
    try:
        from PIL import Image, ImageStat

        with Image.open(io.BytesIO(frame_bytes)) as image:
            return float(ImageStat.Stat(image.convert("L")).mean[0])
    except Exception:
        return None


# MM26: phrases in a verifier's own reason that describe a frame
# dominated by a human face or a posed portrait. A nature/history scene
# whose query never asks for a person must not pass on such a frame —
# in the MM25 jellyfish run a portrait of a bearded man was approved at
# 0.90 for a jellyfish sentence because the stage-direction intent
# mentioned a human silhouette "for scale".
_PORTRAIT_DOMINANCE_RE = re.compile(
    r"human portrait dominant|portrait of (a|the|an)\b|headshot|"
    r"face (fills|dominates|dominating)|dominated by (a |the |an )?"
    r"(human )?face|close[- ]up of (a |the |an )?(bearded )?"
    r"(man|woman|person|face)\b|bearded man|posed portrait|"
    r"studio portrait|man'?s face|woman'?s face",
    re.IGNORECASE,
)
_HUMAN_QUERY_RE = re.compile(
    r"\b(person|people|man|woman|men|women|human|portrait|face|"
    r"scientist|researcher|worker|farmer|artist|speaker|presenter)\b",
    re.IGNORECASE,
)


def portrait_dominance_rejection(scene, query, reason):
    """Explain why a passing verdict must be rejected as a portrait, or
    return None when the verdict stands.

    Pure: driven only by the verifier's own reason text and the scene's
    concrete search query. A portrait is a legitimate match only when
    the query itself asks for a person.
    """
    if not _PORTRAIT_DOMINANCE_RE.search(str(reason or "")):
        return None
    asked = " ".join([
        str((scene or {}).get("visual_query") or ""),
        str(query or ""),
    ])
    if _HUMAN_QUERY_RE.search(asked):
        return None
    return (
        "human_portrait_dominant: the verifier's own reason describes a "
        "human portrait/face, which this scene's visual query does not "
        "ask for."
    )


# MM27: the marker a Fase B verifier uses when a clip matches only the
# video's broad topic instead of the spoken sentence's specific subject.
_TOPIC_LEVEL_ONLY_RE = re.compile(r"topic[- ]level only", re.IGNORECASE)


def sentence_level_prompt_block(scene):
    """Extra judging instructions for Fase B (MM20) scenes, or "".

    MM26 evidence: the monolith verifier judged candidates against the
    visual query, so generic topic footage passed for specific
    sentences (a distant jellyfish for a sentence about neurotoxin in
    stinging tentacles). Fase B scenes carry the exact sentence(s) being
    spoken, so the verifier must name the visible subject and judge it
    against that sentence; a topic-level-only match is a rejection.
    """
    scene = scene if isinstance(scene, dict) else {}
    if not scene.get("mm20_sentence_numbers"):
        return ""
    narration = re.sub(
        r"\s+", " ", str(scene.get("narration") or "")
    ).strip()
    search_visual = re.sub(
        r"\s+", " ", str(scene.get("visual_query") or "")
    ).strip()
    return (
        "\n\nSENTENCE-LEVEL JUDGING (Fase B: this clip will play under "
        "one specific spoken sentence of the finished film):\n"
        f"- THE SENTENCE BEING SPOKEN: {narration}\n"
        f"- THE FILMABLE VISUAL FOR IT: {search_visual}\n"
        "- First name the subject that is ACTUALLY visible in the "
        "frames: put it in the \"visible_subject\" JSON field and begin "
        "the reason with \"Visible subject: ...\".\n"
        "- PASS only when that visible subject illustrates THIS "
        "sentence's specific subject. Matching the video's broad topic "
        "is not enough: for example, a sentence about a neurotoxin in "
        "stinging tentacles needs visible tentacles/stinging detail, "
        "not a distant generic jellyfish.\n"
        "- When the frames match only the broad topic and not the "
        "sentence's specific subject, set relevant=false and begin the "
        "reason with \"topic-level only:\".\n"
        "- Also judge the frames' CONTEXT, not only their subject: set "
        "\"contains_logo_or_dominant_text\" to true when any frame is "
        "dominated by a brand logo, watermark, title card or text "
        "overlay (logos usually sit in the first second of a clip), "
        "otherwise false; and set \"scene_context\" to one of "
        "\"nature\", \"food_kitchen\" (food, cooking or a kitchen), "
        "\"studio_product\" (a product or appliance presented "
        "indoors), \"indoor_other\" or \"outdoor\".\n"
        "- A clip dominated by a logo or text overlay, or a "
        "food/kitchen scene under a nature or science sentence, is NOT "
        "a match even when its subject is literally right: set "
        "relevant=false for those as well.\n"
        "- Return JSON in this shape: {\"relevant\": true, "
        "\"confidence\": 0.92, \"visible_subject\": \"the subject you "
        "actually see\", \"contains_logo_or_dominant_text\": false, "
        "\"scene_context\": \"nature\", \"reason\": \"Visible subject: "
        "...\"}"
    )


def topic_level_only_rejection(scene, reason):
    """Explain why a passing Fase B verdict must be rejected as
    topic-level only, or return None when the verdict stands.

    Pure: driven by the verifier's own reason text. Scoped to MM20
    scenes, whose verdicts are instructed to carry the marker; the
    monolith's scenes are judged by the general rules alone.
    """
    if not (scene or {}).get("mm20_sentence_numbers"):
        return None
    if not _TOPIC_LEVEL_ONLY_RE.search(str(reason or "")):
        return None
    return (
        "topic_level_only: the verifier's own verdict marks this clip "
        "as matching only the broad topic, not the specific subject of "
        "the sentence being spoken."
    )


# MM32: words that make a sentence culinary. A food/kitchen clip may
# illustrate THESE sentences; under any other sentence it is the wrong
# context even when the visible subject (a mushroom) is literally right.
_CULINARY_SENTENCE_RE = re.compile(
    r"\b(soup|stew|recipe|recipes|cooking|cooked|cook|dish|dishes|meal|"
    r"meals|cuisine|restaurant|kitchen|eating|edible|taste|tastes|"
    r"flavour|flavor|ingredient|ingredients|chef|fried|baked|grilled|"
    r"boiled|seasoned|delicacy|broth|noodles?)\b",
    re.IGNORECASE,
)


def sentence_is_culinary(scene):
    """True when the scene's spoken sentence is itself about food.

    The domain heuristic reads the narration first (what the viewer
    hears decides the domain), falling back to the visual query. The
    parasitic-fungi script is nature/science throughout — none of its
    sentences is culinary — while a sentence about cooking mushrooms
    in a soup plainly is.
    """
    scene = scene if isinstance(scene, dict) else {}
    text = str(scene.get("narration") or scene.get("visual_query") or "")
    return bool(_CULINARY_SENTENCE_RE.search(text))


def context_rejection(scene, context):
    """Explain why a passing verdict must be rejected on CONTEXT
    grounds, or return None when the verdict stands (MM32).

    Pure: driven only by the verdict's own structured context fields.
    A dominant logo/text overlay rejects outright — a logo card is not
    documentary footage of anything. A ``food_kitchen`` scene context
    rejects when the spoken sentence is not itself culinary: right
    subject, wrong context (the MM31 film's mushroom soup).
    """
    if not isinstance(context, dict) or not context:
        return None
    if context.get("contains_logo_or_dominant_text"):
        return (
            "logo_or_dominant_text: the verifier's own verdict reports "
            "a logo, watermark or text overlay dominating the frames; "
            "branding is not footage of the sentence's subject."
        )
    if context.get("scene_context") == "food_kitchen" and not sentence_is_culinary(scene):
        return (
            "context_mismatch: the verifier's own verdict places the "
            "clip in a food/kitchen context, but the sentence being "
            "spoken is not culinary — right subject, wrong context."
        )
    return None


# --------------------------------------------------------------------------
# MM33: the DEDICATED context checker (spec Bagian A).
#
# MM32 folded the context fields into the main relevance verdict and
# the production providers simply never returned them — the gate sat
# inert while a logo card and a soup bowl shipped at 0.90 confidence.
# The fix the user locked in grill: a SEPARATE vision call whose whole
# prompt is the context questions, fired per checked candidate, with a
# full veto behind it. The required context is derived from the
# SENTENCE itself by the user's connector rule: a culinary connector
# word (sup, kaldu, soup, broth, ...) means the sentence NEEDS a food
# context; without one it needs the subject in its natural setting.
# --------------------------------------------------------------------------

CONTEXT_CHECK_CANDIDATE_CAP = 3

_CULINARY_CONNECTOR_RE = re.compile(
    r"\b(soup|soups|broth|stew|stews|recipe|recipes|cooking|cooked|cook|"
    r"dish|dishes|meal|meals|cuisine|restaurant|kitchen|eating|edible|"
    r"taste|tastes|flavour|flavor|ingredient|ingredients|chef|fried|"
    r"baked|grilled|boiled|seasoned|delicacy|noodles?|"
    r"sup|kaldu|masakan|dimasak|resep|kuah|hidangan|makanan|dapur|"
    r"bumbu|tumis|rebus|goreng|panggang|dimakan|disantap)\b",
    re.IGNORECASE,
)


def required_context_for_text(text):
    """The context a sentence NEEDS, by the user's connector rule.

    "food" when the sentence itself carries a culinary connector word;
    "natural" otherwise (the subject in its own habitat). The checker
    only judges the CLIP's context; the match is computed against this.
    """
    return "food" if _CULINARY_CONNECTOR_RE.search(str(text or "")) else "natural"


def context_check_prompt():
    """The dedicated checker's whole prompt: three questions, one JSON."""
    return (
        "You are a strict CONTEXT checker for documentary footage. "
        "You are NOT judging whether the subject matches a sentence; "
        "another reviewer does that. Answer ONLY these questions about "
        "the frames, in exactly one JSON object:\n"
        "1. \"contains_logo_or_dominant_text\": true when any frame is "
        "dominated by a brand logo, watermark, channel bug, title card "
        "or large text overlay (logos usually sit in the first second "
        "of a clip), otherwise false.\n"
        "2. \"scene_context\": the setting the frames actually show — "
        "one of \"nature\" (the subject in a natural habitat), "
        "\"food_kitchen\" (food, cooking or a kitchen), "
        "\"studio_product\" (a product or appliance presented "
        "indoors), \"indoor_other\", or \"outdoor\".\n"
        "3. \"confidence\": how sure you are, from 0 to 1.\n"
        "Return JSON in this shape: {\"contains_logo_or_dominant_text\": "
        "false, \"scene_context\": \"nature\", \"confidence\": 0.9}"
    )


def parse_context_check_reply(data):
    """Validate one checker reply; None when it is empty or malformed.

    An empty/malformed reply is NOT a clean verdict: the caller treats
    None as "the checker could not answer", which is exactly the
    failure mode that must stay visible (spec Bagian A.6).
    """
    if not isinstance(data, dict):
        return None
    logo = data.get("contains_logo_or_dominant_text")
    scene_context = str(data.get("scene_context") or "").strip().lower()
    if not isinstance(logo, bool) or scene_context not in SCENE_CONTEXTS:
        return None
    try:
        confidence = float(data.get("confidence"))
    except (TypeError, ValueError):
        return None
    if not 0.0 <= confidence <= 1.0:
        return None
    return {
        "contains_logo_or_dominant_text": logo,
        "scene_context": scene_context,
        "confidence": confidence,
    }


def check_clip_context(frames):
    """One dedicated context check over ``frames`` (JPEG byte strings).

    Tries the vision providers in the pipeline's usual preference
    order, each with the dedicated prompt and a JSON reply. Returns the
    parsed context dict (with a "provider" key), or None when every
    provider fails or answers empty — the caller must treat None as an
    UNCHECKED candidate, never as a clean one.
    """
    frames = [frame for frame in (frames or []) if frame]
    if not frames:
        return None
    prompt = context_check_prompt()
    attempts = []
    if GROQ_KEYS and provider_supports_job("Groq", JOB_VISUAL_VERIFICATION):
        for key in GROQ_KEYS:
            attempts.append((
                "Groq",
                lambda key=key: _verify_with_openai_compatible_vision(
                    "Groq", key, GROQ_VISION_MODEL,
                    frames[:vision_image_limit("Groq")], prompt,
                    return_json=True,
                ),
            ))
    if OPENROUTER_KEYS and provider_supports_job(
        "OpenRouter", JOB_VISUAL_VERIFICATION
    ):
        for key in OPENROUTER_KEYS:
            for model in (OPENROUTER_VISION_MODEL,
                          OPENROUTER_VISION_FALLBACK_MODEL):
                attempts.append((
                    "OpenRouter",
                    lambda key=key, model=model:
                        _verify_with_openai_compatible_vision(
                            "OpenRouter", key, model,
                            frames[:vision_image_limit("OpenRouter")],
                            prompt, return_json=True,
                        ),
                ))
    if GEMINI_KEYS and provider_supports_job("Gemini", JOB_VISUAL_VERIFICATION):
        for key in GEMINI_KEYS:
            attempts.append((
                "Gemini",
                lambda key=key: _verify_with_gemini(
                    frames, prompt, api_key=key, return_json=True
                ),
            ))
    for provider_name, attempt in attempts:
        try:
            parsed = parse_context_check_reply(attempt())
        except Exception as exc:
            print(
                f"Context checker: {provider_name} failed "
                f"({str(exc)[:160]}); trying the next provider."
            )
            continue
        if parsed is not None:
            parsed["provider"] = provider_name
            return parsed
        print(
            f"Context checker: {provider_name} answered without usable "
            "context fields; trying the next provider."
        )
    return None


def context_veto_reason(required, context):
    """Why a checked candidate is DIRTY under ``required``, or None.

    A logo/watermark/dominant-text flag is always dirty. A food/kitchen
    clip is dirty when the sentence needs the subject's natural
    context; any non-food clip is dirty when the sentence's own
    connector words demand a food context.
    """
    if not isinstance(context, dict):
        return None
    if context.get("contains_logo_or_dominant_text"):
        return (
            "logo_or_dominant_text: the dedicated context checker "
            "reports a logo, watermark or dominant text overlay in the "
            "frames; branding is not footage of the sentence's subject."
        )
    clip_context = context.get("scene_context")
    if required == "food" and clip_context != "food_kitchen":
        return (
            "context_mismatch: the sentence's own words demand a food "
            f"context, but the checker places the clip in "
            f"'{clip_context}'."
        )
    if required != "food" and clip_context == "food_kitchen":
        return (
            "context_mismatch: the checker places the clip in a "
            "food/kitchen context, but the sentence carries no culinary "
            "connector — it needs the subject in its natural context."
        )
    return None


def verify_footage_visually(
    video_path,
    scene,
    query,
    candidate_metadata="",
    frames_override=None,
):
    """Verify visible shot content, using catalog metadata for provenance."""
    frames = (
        list(frames_override)
        if frames_override is not None
        else extract_vision_frames(video_path, frame_count=5)
    )
    if len(frames) < 2:
        raise VisionResponseError("Visual verification needs at least two usable frames.")

    measured_lumas = [
        (index + 1, round(value, 1))
        for index, value in enumerate(
            frame_mean_luma(frame) for frame in frames
        )
        if value is not None
    ]
    black_frames = [
        (index, value) for index, value in measured_lumas
        if value < VISION_BLACK_LUMA
    ]
    if black_frames:
        detail = ", ".join(
            f"frame {index} mean Y {value}" for index, value in black_frames
        )
        return (
            False,
            0.0,
            "near_black_frame: sampled frame(s) are effectively black "
            f"({detail}); a clip containing true black frames cannot "
            "illustrate the narration.",
            "Local luma gate",
        )
    near_black_frames = [
        (index, value) for index, value in measured_lumas
        if value < VISION_NEAR_BLACK_LUMA
    ]
    brightest = max((value for _index, value in measured_lumas), default=0.0)
    if near_black_frames and brightest > VISION_BRIGHT_FRAME_LUMA:
        detail = ", ".join(
            f"frame {index} mean Y {value}" for index, value in near_black_frames
        )
        return (
            False,
            0.0,
            "black_stretch: sampled frame(s) are near-black "
            f"({detail}) while another frame is bright (mean Y "
            f"{brightest}); a black stretch inside an otherwise lit clip "
            "cannot illustrate the narration.",
            "Local luma gate",
        )

    metadata_context = re.sub(
        r"\s+",
        " ",
        str(candidate_metadata or "")
    ).strip()[:1200]

    prompt = f"""You are a strict documentary footage verifier.
Inspect the attached frames sampled from one candidate video clip.

SCENE PRIMARY VISUAL QUERY: {scene.get('visual_query') or query}
CANDIDATE SEARCH VARIANT: {query}
SCENE NARRATION: {scene.get('narration', '')}
SOURCE CATALOG METADATA: {metadata_context or 'Not supplied'}

IMPORTANT DISTINCTION:
- Judge the visible subject, the action and the environment from the images. The camera framing is chosen later by the reframing stage and is never the reason to reject.
- Use explicit source catalog metadata as supporting provenance for geographic identity.
- Do NOT demand that an image visually proves an exact country, river basin, or rainforest name. A genuine Amazon rainforest clip cannot always be distinguished geographically from another tropical rainforest by pixels alone.
- However, metadata alone cannot turn an unrelated image into a match. The visible footage must still show the requested type of scene.

VISUAL MATCH RULES:
- The SCENE PRIMARY VISUAL QUERY sets the required main subject and the defining visual condition. A fallback search phrase may change wording, but it may not replace the main subject or the subject the narration is about.
- The main concrete subject named in the primary query must be visible. For example, a jaguar primary query must show a jaguar, an ant query must show ants, and a raindrop-on-window primary query must show rain/water drops on glass.
- A generic forest, green foliage, wildlife, or atmospheric shot is NOT a match for a more specific primary query.
- Alternative shot details may support the narration, but they cannot be used to bypass the primary visual intent.
- Weather and mood words such as rain, mist, wet, or sunrise are supporting context. Do not reject a clearly matching subject only because a brief weather condition is not obvious in the sampled frames.
- Camera framing and shot scale (aerial, drone, overhead, wide, close-up, macro) are preferences, not requirements: the reframing stage chooses the final crop. Never reject a clip only because the shot angle or shot scale differs from what the query asked for.
- A requested action or behaviour is a bonus, not a gate. Footage of the same subject doing a related, non-contradictory behaviour qualifies when the exact behaviour is not visible; reject only when what the frames show contradicts the narration.
- Reject cartoons, animations, CGI, video-game footage, illustrations, slideshows, maps, screenshots, on-screen text or interface overlays: those are not real footage of the subject.
- If the primary query asks for a specific phenomenon (for example deforestation, rainfall, or a moisture plume), unrelated phenomena with similar shapes (such as volcanic ash clouds) must be rejected.
- Judge the visible subject first, and only then any region or species. Do not label a canopy as temperate/European merely because the exact location is not visually identifiable.
- Use source catalog metadata for geographic provenance. If metadata supports a tropical/rainforest setting and the frames show compatible dense green forest canopy, accept the visual match without demanding that the exact country be visible.
- If the catalog explicitly identifies a conflicting setting (for example, a manicured park or temperate autumn woodland), reject it. Never describe a generic canopy clip as confirmed Amazon footage unless the source metadata supports that claim.
- The narration provides context, but do not require every fact in the narration to appear in one clip.
- Do not infer the main subject if it is not visible. If the frames contradict the requested shot, reject.
- If the frames are dominated by a human face or a posed portrait, say so in the reason with the words "human portrait dominant"; a portrait counts as a match only when the primary visual query asks for a person.

Return ONLY JSON (the number below is an example of a clear match, not a fixed value):
{{"relevant": true, "confidence": 0.92, "reason": "brief visible evidence and metadata basis"}}

Set relevant=true only when the frames clearly show the named main subject and the clip does not contradict the scene narration; source metadata must support any specific geographic or species claim. If the main subject is absent, if only a broad setting matches, or if the shot is animated or generated, set false. Confidence must be a number from 0 to 1: use 0.90-1.00 when the subject and the requested action are both clearly visible, 0.75-0.89 when the subject is clear and the action is approximate, and below 0.60 when unsure."""

    # MM27: Fase B verdicts are judged against the spoken sentence,
    # not just the visual query (see sentence_level_prompt_block).
    sentence_block = sentence_level_prompt_block(scene)
    if sentence_block:
        prompt = prompt + sentence_block

    providers = []

    if GROQ_KEYS and provider_supports_job("Groq", JOB_VISUAL_VERIFICATION):
        groq_frames = [frames[len(frames) // 2]]
        for key_index, api_key in enumerate(GROQ_KEYS, 1):
            key_hash = hashlib.sha256(api_key.encode()).hexdigest()[:10]
            providers.append(_quota_route(
                "Groq", f"Groq key {key_index} ({GROQ_VISION_MODEL})", api_key,
                lambda api_key=api_key: _verify_with_openai_compatible_vision(
                    "Groq", api_key, GROQ_VISION_MODEL, groq_frames, prompt
                ),
                route_id=f"Groq::{key_hash}",
                jobs={JOB_VISUAL_VERIFICATION},
            ))

    if OPENROUTER_KEYS and provider_supports_job("OpenRouter", JOB_VISUAL_VERIFICATION):
        models = []
        for model_name in (OPENROUTER_VISION_MODEL, OPENROUTER_VISION_FALLBACK_MODEL):
            if model_name and model_name not in models:
                models.append(model_name)
        openrouter_frames = [frames[0], frames[-1]] if len(frames) > 1 else frames
        for key_index, api_key in enumerate(OPENROUTER_KEYS, 1):
            key_hash = hashlib.sha256(api_key.encode()).hexdigest()[:10]
            for model_name in models:
                providers.append(_quota_route(
                    "OpenRouter", f"OpenRouter key {key_index} ({model_name})", api_key,
                    lambda api_key=api_key, model_name=model_name: _verify_with_openai_compatible_vision(
                        "OpenRouter", api_key, model_name, openrouter_frames, prompt
                    ),
                    route_id=f"OpenRouter::{key_hash}::{model_name}",
                    model=model_name,
                    jobs={JOB_VISUAL_VERIFICATION},
                ))

    gemini_frames = [frames[0], frames[-1]] if len(frames) > 1 else frames
    if provider_supports_job("Gemini", JOB_VISUAL_VERIFICATION):
        for key_index, api_key in enumerate(GEMINI_KEYS, 1):
            key_hash = hashlib.sha256(api_key.encode()).hexdigest()[:10]
            providers.append(_quota_route(
                "Gemini", f"Gemini key {key_index} ({VISION_MODEL})", api_key,
                lambda api_key=api_key: _verify_with_gemini(gemini_frames, prompt, api_key=api_key),
                route_id=f"Gemini::{key_hash}",
                jobs={JOB_VISUAL_VERIFICATION},
            ))

    # Cloudflare's 11B vision model ignores a long rule list and answers
    # "no evidence", which used to retire the only route left after the daily
    # free allowances were gone. A short binary question gets a real verdict.
    compact_prompt = cloudflare_verification_prompt(
        str(scene.get("visual_query") or query or "")
    )

    for key_index, credentials in enumerate(CLOUDFLARE_CREDENTIALS, 1):
        if not provider_supports_job("Cloudflare", JOB_VISUAL_VERIFICATION):
            break
        pair_hash = hashlib.sha256(
            (credentials["token"] + ":" + credentials["account_id"]).encode()
        ).hexdigest()[:10]
        providers.append(_quota_route(
            "Cloudflare", f"Cloudflare Vision key pair {key_index} ({CLOUDFLARE_VISION_MODEL})",
            credentials["token"],
            lambda credentials=credentials: _verify_with_cloudflare_vision(
                credentials, frames, compact_prompt
            ),
            account_id=credentials["account_id"],
            route_id=f"Cloudflare::{pair_hash}",
            jobs={JOB_VISUAL_VERIFICATION},
        ))

    errors = []
    attempted = 0
    pending = list(providers)
    route_attempts = {}
    max_route_attempts = job_route_budget(JOB_VISUAL_VERIFICATION)
    recovery_wait_budget = max(
        0.0,
        min(600.0, float(os.getenv("VISION_FAILOVER_WAIT_BUDGET_SECONDS", "180"))),
    )
    recovery_wait_used = 0.0
    # A vision route that hit its per-minute token limit advertises a reset a few
    # minutes away. Failing the scene instead of waiting for it threw away an
    # otherwise finished volcano run (the reset was 259s away, the budget 180s).
    # The wait is bounded twice: per call, and across the whole footage stage, so
    # a long render cannot idle forever.
    global_wait_left = max(
        0.0,
        VISION_FAILOVER_TOTAL_WAIT_SECONDS - VISUAL_FAILOVER_WAIT["used"],
    )

    def route_cooldown_remaining(candidate_route):
        """Include both local verifier and quota-router cooldown clocks."""
        candidate_id = candidate_route["id"]
        now = time.monotonic()
        remaining = _provider_cooldown_remaining(candidate_id)
        for scope_name in (
            candidate_route.get("scope"),
            candidate_route.get("shared_scope"),
            candidate_route.get("model_scope"),
        ):
            if not scope_name:
                continue
            pool_state = QUOTA_ROUTER.pools.get(str(scope_name), {})
            remaining = max(
                remaining,
                float(pool_state.get("cooldown_until", 0.0)) - now,
            )
        return max(0.0, remaining)

    def safe_error(exc):
        known_secrets = list(GROQ_KEYS) + list(OPENROUTER_KEYS) + list(GEMINI_KEYS)
        for item in CLOUDFLARE_CREDENTIALS:
            known_secrets.extend((item.get("token", ""), item.get("account_id", "")))
        known_secrets.extend(SPEECHIFY_KEYS)
        return redact_provider_error(str(exc), known_secrets, max_chars=700)

    while pending:
        eligible = []
        for candidate_route in list(pending):
            candidate_id = candidate_route["id"]
            if candidate_id in VISION_DISABLED_PROVIDERS:
                pending.remove(candidate_route)
                continue
            if route_attempts.get(candidate_id, 0) >= max_route_attempts:
                pending.remove(candidate_route)
                continue
            if route_cooldown_remaining(candidate_route) > 0:
                continue
            eligible.append(candidate_route)

        ranked = QUOTA_ROUTER.rank_routes(eligible)
        if not ranked:
            # Temporary 429/5xx routes are re-queued. Wait for the earliest
            # advertised/reset cooldown instead of aborting immediately.
            waiting_routes = [
                candidate_route
                for candidate_route in pending
                if candidate_route["id"] not in VISION_DISABLED_PROVIDERS
                and route_attempts.get(candidate_route["id"], 0) < max_route_attempts
                and route_cooldown_remaining(candidate_route) > 0
            ]
            if waiting_routes:
                wait_seconds = min(route_cooldown_remaining(item) for item in waiting_routes)
                budget_left = min(
                    recovery_wait_budget - recovery_wait_used,
                    global_wait_left,
                )
                if wait_seconds <= budget_left:
                    actual_wait = wait_seconds + 0.25
                    print(
                        "All remaining visual routes are temporarily cooling down; "
                        f"waiting {actual_wait:.1f}s for quota/service recovery "
                        f"(budget remaining {budget_left:.1f}s)."
                    )
                    time.sleep(actual_wait)
                    recovery_wait_used += actual_wait
                    global_wait_left -= actual_wait
                    VISUAL_FAILOVER_WAIT["used"] += actual_wait
                    continue
                errors.append(
                    f"Visual failover recovery wait budget exhausted; "
                    f"next provider reset is in {wait_seconds:.1f}s."
                )
            break

        route = ranked[0]
        pending.remove(route)
        provider_id = route["id"]
        provider_name = route["name"]
        verify = route["run"]
        route_attempts[provider_id] = route_attempts.get(provider_id, 0) + 1
        attempt_number = route_attempts[provider_id]
        QUOTA_ROUTER.mark_selected(route)
        attempted += 1
        print(
            f"Visual verifier: quota-aware selection -> {provider_name} "
            f"(attempt {attempt_number}/{max_route_attempts})..."
        )

        try:
            verdict_result = verify()
            relevant, confidence, reason = verdict_result[:3]
            # MM32: providers that answer the extended prompt return a
            # fourth element, the structured context fields; mocked or
            # older routes return the classic triple and the context
            # gate simply stays inert for them.
            verdict_context = (
                verdict_result[3]
                if len(verdict_result) > 3
                and isinstance(verdict_result[3], dict)
                else {}
            )

            promoted = positive_confidence_without_a_number(
                relevant, confidence, reason, prompt
            )
            if promoted != confidence:
                print(
                    f"Visual verifier: {provider_name} answered relevant=true "
                    f"with confidence 0.00; treating it as "
                    f"{float(promoted):.2f}."
                )
                confidence = promoted

            if confidence <= 0.0 and is_substantive_visual_verdict(
                reason, prompt
            ):
                # The model inspected the frames and described what it saw. That
                # is a rejection of this candidate, not an outage of the route,
                # so the candidate is dropped and the next one is tried. Counting
                # it as a route failure used to abort a whole run on one bad clip.
                VISION_ZERO_VERDICTS[provider_id] = (
                    VISION_ZERO_VERDICTS.get(provider_id, 0) + 1
                )
                print(
                    f"Visual verifier: {provider_name} rejected this candidate "
                    f"(confidence 0.00): {str(reason)[:200]}"
                )
                return (
                    False,
                    confidence,
                    reason,
                    provider_name
                )

            if confidence <= 0.0:
                # Confidence 0.00 is not a mild rejection: it means the model
                # found no evidence at all. Cloudflare's 11B vision model answers
                # every frame that way (28 candidates in one scene, the prompt
                # echoed back as the reason). Such an answer is asked again of the
                # next verifier instead of discarding the clip, and a route is
                # only retired after repeated empty answers, so one confused
                # answer cannot remove the only working verifier.
                empty_answers = VISION_EMPTY_ANSWERS.get(provider_id, 0) + 1
                VISION_EMPTY_ANSWERS[provider_id] = empty_answers
                errors.append(
                    f"{provider_name}: returned confidence 0.00, no evidence "
                    f"({reason[:120]})"
                )
                if empty_answers >= VISION_EMPTY_ANSWER_LIMIT:
                    VISION_DISABLED_PROVIDERS.add(provider_id)
                    print(
                        f"Visual verifier {provider_name} gave no evidence for "
                        f"{empty_answers} candidate(s); retiring this route."
                    )
                else:
                    print(
                        f"Visual verifier {provider_name} reported no evidence "
                        f"(confidence 0.00, {empty_answers}/"
                        f"{VISION_EMPTY_ANSWER_LIMIT}); asking the next verifier."
                    )
                continue

            accepted = (
                relevant
                and confidence >= VISION_MIN_CONFIDENCE
            )
            if accepted:
                # MM26: a PASS whose own reason describes a frame
                # dominated by a human face/portrait is not a match for
                # a scene that never asked for a person — the MM25
                # jellyfish run approved a bearded man's portrait as
                # "human scale" for a Nomura's jellyfish sentence.
                portrait_note = portrait_dominance_rejection(
                    scene, query, reason
                )
                if portrait_note:
                    accepted = False
                    reason = f"{reason} | {portrait_note}"
                # MM27: a Fase B PASS whose own verdict admits the clip
                # matches only the broad topic is rejected the same
                # way — the sentence being spoken decides, not the topic.
                if accepted:
                    topic_note = topic_level_only_rejection(scene, reason)
                    if topic_note:
                        accepted = False
                        reason = f"{reason} | {topic_note}"
                # MM32: a PASS whose own structured verdict reports a
                # dominant logo/text overlay, or a food/kitchen scene
                # under a non-culinary sentence, is rejected however
                # high the confidence — the MM31 film shipped a logo
                # card and a bowl of mushroom soup at 0.90 because the
                # verifier judged the subject and never the context.
                if accepted:
                    context_note = context_rejection(scene, verdict_context)
                    if context_note:
                        accepted = False
                        reason = f"{reason} | {context_note}"

            print(
                f"Visual verifier: {provider_name} returned "
                f"{'PASS' if accepted else 'REJECT'} "
                f"({confidence:.2f})."
            )

            return (
                accepted,
                confidence,
                reason,
                provider_name
            )

        except VisionProviderError as exc:
            detail = safe_error(exc)
            errors.append(detail)
            should_retry, delay, retry_reason = visual_retry_policy(
                provider_name,
                exc.status_code,
                detail,
                attempt_number=attempt_number,
                max_attempts=max_route_attempts,
            )

            if should_retry:
                now = time.monotonic()
                VISION_PROVIDER_COOLDOWN_UNTIL[provider_id] = now + delay
                # Cool down model siblings for the same OpenRouter key so an
                # exhausted model route does not cause pointless sibling calls.
                route_parts = provider_id.split("::")
                if provider_name.startswith("OpenRouter") and len(route_parts) >= 2:
                    route_group = "::".join(route_parts[:2])
                    for sibling_route in providers:
                        sibling_id = sibling_route["id"]
                        if sibling_id.startswith(route_group + "::"):
                            VISION_PROVIDER_COOLDOWN_UNTIL[sibling_id] = now + delay
                pending.append(route)
                print(
                    f"Visual verifier {provider_name} returned HTTP {exc.status_code}; "
                    f"{retry_reason}. It will be reconsidered after {delay:.0f}s. "
                    f"Detail: {detail[:500]}"
                )
            else:
                outcome = classify_failure(provider_name, exc.status_code, detail)
                if outcome["category"] == FAILURE_PAYLOAD:
                    # The request body was unacceptable (for example too many
                    # images). The provider is healthy: keep it for a corrected
                    # request instead of retiring the only working verifier.
                    print(
                        f"Visual verifier {provider_name} rejected the request shape "
                        f"(HTTP {exc.status_code}); the provider stays available and "
                        f"the identical request is not resent. Detail: {detail[:500]}"
                    )
                elif outcome["category"] == FAILURE_QUOTA_EXHAUSTED:
                    VISION_DISABLED_PROVIDERS.add(provider_id)
                    print(
                        f"Visual verifier {provider_name} has no quota left "
                        f"({outcome['reason']}); parking this route. Detail: {detail[:500]}"
                    )
                elif exc.status_code in (401, 402, 403, 404, 413, 415, 422):
                    VISION_DISABLED_PROVIDERS.add(provider_id)
                    print(
                        f"Visual verifier {provider_name} has a non-retryable "
                        f"configuration/auth error (HTTP {exc.status_code}); "
                        f"disabling this route. Detail: {detail[:650]}"
                    )
                else:
                    print(
                        f"Visual verifier {provider_name} will not be retried "
                        f"(HTTP {exc.status_code}; {retry_reason}). "
                        f"Detail: {detail[:500]}"
                    )

        except VisionResponseError as exc:
            detail = safe_error(exc)
            errors.append(detail)
            VISION_DISABLED_PROVIDERS.add(provider_id)
            print(
                f"Visual verifier {provider_name} returned unusable output; "
                f"disabling this route. Detail: {detail[:500]}"
            )

        except requests.exceptions.Timeout as exc:
            detail = safe_error(exc)
            errors.append(f"{provider_name}: timeout: {detail}")
            should_retry, delay, retry_reason = visual_retry_policy(
                provider_name,
                408,
                detail,
                attempt_number=attempt_number,
                max_attempts=max_route_attempts,
            )
            if should_retry:
                VISION_PROVIDER_COOLDOWN_UNTIL[provider_id] = time.monotonic() + delay
                pending.append(route)
            print(
                f"Visual verifier {provider_name} timed out; "
                f"{retry_reason}; wait {delay:.0f}s before retry."
                if should_retry else
                f"Visual verifier {provider_name} timed out and exhausted its retry budget."
            )

        except Exception as exc:
            detail = safe_error(exc)
            errors.append(f"{provider_name}: {detail}")
            should_retry, delay, retry_reason = visual_retry_policy(
                provider_name,
                503,
                detail,
                attempt_number=attempt_number,
                max_attempts=max_route_attempts,
            )
            if should_retry:
                VISION_PROVIDER_COOLDOWN_UNTIL[provider_id] = time.monotonic() + delay
                pending.append(route)
            print(
                f"Visual verifier {provider_name} failed; "
                f"{retry_reason}. Detail: {detail[:500]}"
            )

    if not providers:
        detail = (
            "No visual AI credentials are configured."
        )

    elif attempted == 0:
        detail = (
            "All visual AI routes are disabled or cooling down."
        )

    elif not errors:
        detail = (
            "No provider produced a usable visual-verification response."
        )

    else:
        detail = " | ".join(errors)

    raise VisionVerificationError(
        "All visual verification routes failed for this candidate. "
        + detail
    )


    return combined


def rank_footage_candidates_by_source(candidates, prefer_macro=False):
    """Rank primarily by visual-intent relevance; trust tier breaks near-ties only."""
    candidates_by_source = {}
    for candidate_item in candidates:
        candidate_source = str(candidate_item[1].get("source") or "").strip()
        candidates_by_source.setdefault(candidate_source, []).append(candidate_item)

    source_order = {name: index for index, name in enumerate(FOOTAGE_SOURCE_PRIORITY)}
    capped = []
    for candidate_source, source_candidates in candidates_by_source.items():
        source_candidates.sort(key=lambda item: float(item[0]), reverse=True)
        source_limit = FOOTAGE_SOURCE_CANDIDATE_LIMITS.get(candidate_source, 4)
        capped.extend(source_candidates[:source_limit])

    # A 0.08 score band lets a more relevant clip beat source preference, while
    # keeping the more reliable open archives ahead when candidates are close.
    def sort_key(item):
        score = max(0.0, float(item[0]))
        hit = item[1]
        source = str(hit.get("source") or "").strip()
        trust_rank = source_order.get(source, len(source_order) + 1)
        # Within the same relevance band, try known native-portrait media first.
        # Other candidates remain eligible because catalog dimensions may omit
        # display rotation; their actual ratio is checked after download.
        portrait_hint = int(has_native_portrait_metadata_hint(hit))
        # For a small subject the macro hint is worth more than a portrait
        # source: a close-up landscape clip still reads better than a wide shot.
        macro_hint = int(bool(prefer_macro) and candidate_is_macro(hit))
        return (int(score / 0.08), macro_hint, portrait_hint, -trust_rank, score)

    return sorted(capped, key=sort_key, reverse=True)


def write_discovery_report(reports):
    """Write the per-scene discovery diagnostics and their aggregate.

    The report answers the questions a thin footage run raises: what was asked,
    which providers answered or failed and how, how many candidates were unique,
    where they were filtered out, and whether the search was too narrow.
    """
    scene_payloads = [
        report.to_dict() for report in reports if hasattr(report, "to_dict")
    ]
    license_totals = {"checked": 0, "confirmed": 0, "unknown": 0, "restricted": 0}
    visual_totals = {"checked": 0, "approved": 0, "rejected": 0}
    download_totals = {"attempted": 0, "succeeded": 0}
    providers = {}
    flags = set()
    for report in reports:
        if not hasattr(report, "to_dict"):
            continue
        for key in license_totals:
            license_totals[key] += int(report.license.get(key, 0) or 0)
        for key in visual_totals:
            visual_totals[key] += int(report.visual.get(key, 0) or 0)
        for key in download_totals:
            download_totals[key] += int(report.downloads.get(key, 0) or 0)
        for name, entry in report.providers.items():
            aggregate = providers.setdefault(
                name, {"queries": 0, "results": 0, "failures": 0}
            )
            for key in aggregate:
                aggregate[key] += int(entry.get(key, 0) or 0)
        flags.update(report.diagnose().get("flags") or [])

    overall = {
        "raw_candidates": sum(int(report.candidates_raw) for report in reports if hasattr(report, "candidates_raw")),
        "unique_candidates": sum(int(report.candidates_unique) for report in reports if hasattr(report, "candidates_unique")),
        "downloads": download_totals,
        "license": license_totals,
        "visual": visual_totals,
        "providers": providers,
        "flags": sorted(flags),
        "enabled_sources": list(FOOTAGE_SOURCE_PRIORITY),
        "google_cse_configured": ENABLE_GOOGLE_CSE,
        "library_of_congress_enabled": ENABLE_LOC_SOURCE,
        "openverse_enabled": ENABLE_OPENVERSE_SOURCE,
    }
    payload = {
        "schema": "mm8-footage-discovery",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stages": list(footage_discovery.DISCOVERY_STAGES),
        "overall": overall,
        "scenes": scene_payloads,
    }
    Path("footage_discovery.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return payload


def balance_ranked_footage(ranked, per_source=None, limit=None):
    """Round-robin the ranked pool across providers, preserving score order.

    A catalogue that returns forty near-identical clips must not fill the whole
    download queue: each provider contributes at most ``per_source`` candidates
    before another source's best candidate is tried.
    """
    per_source = max(1, int(per_source or DISCOVERY_BALANCE_PER_SOURCE))
    buckets = {}
    order = []
    for item in ranked:
        try:
            source = str(item[1].get("source") or "").strip() or "Unknown"
        except (IndexError, TypeError, AttributeError):
            continue
        if source not in buckets:
            buckets[source] = []
            order.append(source)
        buckets[source].append(item)
    target = max(1, int(limit or len(ranked)))
    balanced = []
    index = 0
    while len(balanced) < target:
        added = False
        for source in order:
            bucket = buckets[source]
            if index < per_source and index < len(bucket):
                balanced.append(bucket[index])
                added = True
                if len(balanced) >= target:
                    break
        if not added:
            break
        index += 1
    return balanced


def visual_rejection_context_groups(feedback, query, narration=""):
    """Identify metadata contexts the visual verifier rejected for this scene."""
    feedback_text = " ".join(
        str(item.get("reason", "") if isinstance(item, dict) else item)
        for item in (feedback or [])
    )
    feedback_tokens = set(normalize_words(feedback_text))
    requested_tokens = set(normalize_words(f"{query or ''} {narration or ''}"))
    return {
        name for name, terms in CONTEXT_CONFLICTS.items()
        if feedback_tokens & terms and not requested_tokens & terms
    }


def adaptive_visual_retry_queries(scene, rejection_feedback=None):
    """Create a small, subject-preserving second-wave search from failed scene intent."""
    primary = clean_query(scene.get("visual_query", ""))
    narration = str(scene.get("narration", "") or "")
    combined = f"{primary} {narration}"
    tokens = set(normalize_words(combined))
    _, groups = query_concepts(primary)
    group_names = set(groups)
    feedback_text = " ".join(
        str(item.get("reason", "") if isinstance(item, dict) else item)
        for item in (rejection_feedback or [])
    ).lower()
    feedback_tokens = set(normalize_words(feedback_text))

    queries = []
    seen = set()

    def add(value):
        cleaned = clean_query(value)
        normalized_tokens = list(dict.fromkeys(normalize_words(cleaned)))
        normalized = " ".join(normalized_tokens)
        key = normalized.lower()
        if normalized and key not in seen and key != " ".join(normalize_words(primary)).lower():
            seen.add(key)
            queries.append(normalized)

    wants_aerial = "aerial" in group_names or bool(tokens & CONCEPT_GROUPS.get("aerial", set()))
    wants_rainforest = "rainforest" in group_names
    wants_canopy = "canopy" in group_names

    if wants_rainforest and wants_canopy and wants_aerial:
        add("Amazon tropical rainforest continuous canopy drone aerial overhead perspective wide")
        add("Brazil rainforest treetops high altitude drone panorama natural forest canopy")
    elif wants_rainforest and wants_canopy:
        add("Amazon tropical rainforest treetop foliage canopy detailed close view")
        add("dense tropical jungle canopy leaves treetops natural habitat")
    elif wants_aerial and "river" in group_names:
        add("river winding through tropical forest drone aerial overhead")
        add("natural river course landscape overhead perspective aerial footage")
    elif wants_aerial and "forest" in group_names:
        add("remote natural forest canopy drone overhead wide aerial landscape")
        add("continuous woodland treetops overhead perspective aerial documentary")
    elif "jaguar" in group_names:
        add("wild jaguar moving in natural rainforest habitat camera trap")
        add("jaguar wildlife in dense tropical forest natural environment")
    elif "insect" in group_names:
        # Keep the scene's own subject in every fallback. "insect" alone matches
        # beetles, bees and crickets as readily as the ant the narration is about.
        add(f"{scene_subject_phrase(primary)} macro closeup on natural leaf detailed footage")
        add(f"wild {scene_subject_phrase(primary)} crawling on plant macro documentary video")
    elif "orchid" in group_names:
        add("wild tropical orchid flowering naturally on tree closeup")
        add("orchid epiphyte growing on rainforest tree macro footage")
    elif group_names & {"research_activity", "field_instrument"} or tokens & {
        "research", "researcher", "scientist", "measuring", "measurement", "sensor", "humidity"
    }:
        add("field scientist collecting environmental data in natural forest research station")
        add("researcher measuring humidity with portable sensor in tropical forest")
        add("outdoor weather station instruments environmental monitoring closeup")
    elif wants_aerial:
        add(f"{primary} drone aerial overhead perspective wide documentary footage")
        add(f"{primary} high altitude aerial camera wide landscape")
    else:
        add(f"{primary} authentic real world documentary video")
        add(f"{primary} close detailed natural environment footage")

    # A visual rejection can reveal the shot-type mismatch even when metadata did not.
    if wants_aerial and feedback_tokens & {
        "ground", "groundlevel", "path", "trail", "closeup", "close", "leaves", "branch"
    }:
        add(f"{primary} drone overhead perspective high altitude wide shot")

    # If the failed clip was an off-topic human activity, bias the next query
    # toward an unpopulated landscape while preserving the original anchors.
    if feedback_tokens & CONTEXT_CONFLICTS.get("military", set()) and wants_rainforest:
        add("remote Amazon rainforest unpopulated natural canopy drone aerial")

    return queries[:MAX_ADAPTIVE_FOOTAGE_QUERIES]


# A verified clip may stand in for at most one other scene, and only when it is
# long enough to show a genuinely different shot. The old fallback reused one
# clip in as many scenes as needed, which is why a finished film repeated the
# same footage scene after scene.
MAX_FOOTAGE_REUSE_PER_CLIP = 1
MIN_REUSE_CLIP_SECONDS = 5.0

# MM17: at most one scene per film may be covered by reused footage. Run #168
# reused clips for two of its five footage scenes (40% of the film), which is
# exactly the "same scenes back to back" repetition the viewer complained
# about; one stand-in scene is the most that stays unnoticeable.
MAX_REUSED_SCENES_PER_FILM = 1


def footage_asset_identity(asset):
    """``source:id`` of a verified asset, for cross-scene reuse accounting."""
    hit = (asset or {}).get("hit") or {}
    return f"{hit.get('source')}:{hit.get('id')}"


def estimate_scene_seconds(scene):
    """Rough narration length of a scene before the voice-over exists.

    Narration in this pipeline measures about 2.5 words per second; the
    footage stage only needs an estimate to judge whether a clip is long
    enough to cover the scene it would stand in for.
    """
    words = len(str((scene or {}).get("narration") or "").split())
    return words / 2.5 if words else 0.0


def footage_reuse_allowed(asset, reuse_counts, min_clip_seconds=MIN_REUSE_CLIP_SECONDS,
                          *, scene_seconds=None, film_reused_scenes=0):
    """Whether an already verified clip may cover one more scene."""
    if not asset or not asset.get("path"):
        return False
    if reuse_counts.get(footage_asset_identity(asset), 0) >= MAX_FOOTAGE_REUSE_PER_CLIP:
        return False
    if film_reused_scenes >= MAX_REUSED_SCENES_PER_FILM:
        return False
    try:
        duration = float((asset.get("hit") or {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    # An unknown duration is allowed: the reuse cap still limits repetition,
    # and the edit engine picks a different segment of the clip.
    if duration and duration < float(min_clip_seconds):
        return False
    if scene_seconds is not None and duration:
        # MM17: non-overlapping shots consume the scene's length in distinct
        # clip material (slowing is capped at MIN_SHOT_SPEED), so a clip
        # shorter than the scene it would cover can only repeat or stretch.
        # Run #168 let a 7.66 s clip cover a 23.29 s scene; that is refused
        # here - the clip must be at least as long as the receiving scene.
        if duration < float(scene_seconds):
            return False
    return True


def footage_identity_signature(hit):
    """Stable clip identity for cross-scene duplicate detection."""
    url = str(hit.get("url") or "")
    filename = unquote(url.rsplit("/", 1)[-1]) if url else ""
    text = " ".join([str(hit.get("title") or ""), filename])
    tokens = [
        token for token in normalize_words(text)
        if token not in {
            "video", "videos", "webm", "mp4", "mov", "ogv", "file", "the",
            "and", "of", "a", "an", "in", "on", "with", "clip", "footage",
        }
    ]
    return " ".join(sorted(set(tokens)))


def visual_query_rescue(scene, rejection_feedback, tried_queries):
    """Re-describe a scene's shot when stock libraries simply do not hold it.

    A writer can ask for a camera setup no stock library has (an aerial view of
    an ant mound), and then every correctly rejected candidate fails the scene.
    The model re-reads the narration and proposes shots that do exist; the same
    visual gate then checks the footage against the narration.
    """
    feedback = "\n".join(
        f"- {str(item.get('reason', ''))[:220]}"
        for item in (rejection_feedback or [])[-4:]
    ) or "- (none recorded)"
    known = {str(value).strip().lower() for value in (tried_queries or [])}
    prompt = (
        "The footage search for one documentary scene kept failing because the "
        "written shot does not exist in stock footage libraries. Suggest "
        "replacement visual queries that illustrate the SAME narration with "
        "footage that stock libraries actually hold. Describe the subject and the "
        "action plainly (macro wildlife, a landscape, people working, weather). "
        "Avoid setups libraries rarely have: aerials of tiny subjects, "
        "cross-sections, cutaways, diagrams, animation, staged reconstructions.\n\n"
        f"NARRATION: {scene.get('narration', '')}\n"
        f"WRITTEN VISUAL QUERY: {scene.get('visual_query', '')}\n"
        f"ALREADY TRIED: {', '.join(list(tried_queries or [])[-10:])}\n"
        f"WHY CANDIDATES WERE REJECTED:\n{feedback}\n\n"
        'Return ONLY JSON: {"queries": ["...", "...", "..."]} with three '
        "distinct literal search phrases of two to six words. No explanation."
    )
    try:
        payload, _provider = call_json_with_providers(prompt, "visual query rescue")
    except Exception as exc:
        print(f"Visual query rescue unavailable: {str(exc)[:200]}")
        return []
    raw = payload.get("queries") if isinstance(payload, dict) else None
    if not isinstance(raw, list):
        return []
    cleaned = []
    for value in raw:
        text = re.sub(r"\s+", " ", str(value or "")).strip()
        if not text or text.lower() in known:
            continue
        if not 1 <= len(text.split()) <= 8 or len(text) > 60:
            continue
        known.add(text.lower())
        cleaned.append(text)
    return cleaned[:3]


# The live OpenRouter catalogue is public: reading it needs no credential and
# confirms a configured model slug still exists. A free slug that was removed
# answers HTTP 404 for every request, which used to burn a retry per candidate.
OPENROUTER_MODEL_CATALOG = {"models": None, "fetched_at": 0.0}
OPENROUTER_CATALOG_TTL_SECONDS = 1800.0
# One real readiness check per route, cached so the two preflight calls in a run
# do not repeat it.
VISUAL_ROUTE_PROBES = {}
VISUAL_ROUTE_PROBE_TTL_SECONDS = 300.0


def openrouter_catalog_models(refresh=False):
    """Live OpenRouter model ids, or None when the catalogue cannot be read."""
    cache = OPENROUTER_MODEL_CATALOG
    fresh = (
        cache.get("models") is not None
        and (time.monotonic() - float(cache.get("fetched_at") or 0.0))
        < OPENROUTER_CATALOG_TTL_SECONDS
    )
    if fresh and not refresh:
        return cache["models"]
    try:
        response = requests.get(
            "https://openrouter.ai/api/v1/models",
            headers={"Accept": "application/json"},
            timeout=15,
        )
        if response.status_code != 200:
            return cache.get("models")
        payload = response.json() or {}
        models = {
            str(item.get("id") or "")
            for item in payload.get("data") or []
            if isinstance(item, dict)
        }
        if models:
            cache["models"] = models
            cache["fetched_at"] = time.monotonic()
        return cache.get("models")
    except Exception as exc:
        print(
            "OpenRouter model catalogue check unavailable "
            f"({type(exc).__name__}); configured vision slugs are used as written."
        )
        return cache.get("models")


def openrouter_model_listed(model):
    """True/False when the catalogue is readable, None when it is unknown."""
    models = openrouter_catalog_models()
    if not models:
        return None
    return str(model or "") in models


def _probe_failure(category, detail):
    return {"status": "failed", "category": category, "detail": str(detail)[:240]}


def _run_visual_probe(provider, route):
    """Make one cheap, real request so readiness is a measurement."""
    name = str(provider or "").lower()
    api_key = str(route.get("probe_key") or "")
    account_id = str(route.get("probe_account_id") or "")
    model = str(route.get("model") or "")
    if not api_key:
        return {"status": "skipped", "category": None, "detail": "no credential for this route"}
    try:
        if name == "groq":
            # One token of text; the documented rate-limit headers on the reply are
            # the point. Without this, a run only learns at the footage stage that
            # its daily request allowance is already gone.
            response = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model or GROQ_VISION_MODEL,
                    "messages": [{"role": "user", "content": "reply ok"}],
                    "max_completion_tokens": 1,
                    "temperature": 0,
                },
                timeout=25,
            )
            _observe_provider_response("Groq", response, api_key=api_key)
            if 200 <= response.status_code < 300:
                return {"status": "ok", "category": None, "detail": "credential and model answered"}
            outcome = classify_failure(
                "Groq", response.status_code, response.text[:300]
            )
            return _probe_failure(
                outcome["category"], f"HTTP {response.status_code}: {outcome['reason']}"
            )

        if name == "openrouter":
            listed = openrouter_model_listed(model)
            if listed is False:
                return _probe_failure(
                    FAILURE_CREDENTIAL,
                    f"model {model} is not in the live OpenRouter catalogue",
                )
            response = requests.get(
                "https://openrouter.ai/api/v1/key",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=20,
            )
            _observe_provider_response("OpenRouter", response, api_key=api_key, model=model)
            if 200 <= response.status_code < 300:
                detail = "credential accepted"
                if listed is None:
                    detail += "; model catalogue could not be checked"
                return {"status": "ok", "category": None, "detail": detail}
            outcome = classify_failure(
                "OpenRouter", response.status_code, response.text[:300]
            )
            return _probe_failure(
                outcome["category"], f"HTTP {response.status_code}: {outcome['reason']}"
            )

        if name == "gemini":
            # Model metadata costs no generation quota and still proves both the
            # key and the configured model name.
            response = requests.get(
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{VISION_MODEL}",
                params={"key": api_key},
                timeout=20,
            )
            _observe_provider_response("Gemini", response, api_key=api_key)
            if 200 <= response.status_code < 300:
                return {"status": "ok", "category": None, "detail": "credential and model answered"}
            outcome = classify_failure(
                "Gemini", response.status_code, response.text[:300]
            )
            return _probe_failure(
                outcome["category"], f"HTTP {response.status_code}: {outcome['reason']}"
            )

        if name == "cloudflare":
            if not account_id:
                return _probe_failure(FAILURE_CREDENTIAL, "account id is missing")
            response = requests.get(
                "https://api.cloudflare.com/client/v4/accounts/"
                f"{account_id}/ai/models/search",
                headers={"Authorization": f"Bearer {api_key}"},
                params={"per_page": 1},
                timeout=20,
            )
            _observe_provider_response(
                "Cloudflare", response, account_id=account_id
            )
            if 200 <= response.status_code < 300:
                return {"status": "ok", "category": None, "detail": "token and account answered"}
            outcome = classify_failure(
                "Cloudflare", response.status_code, response.text[:300]
            )
            return _probe_failure(
                outcome["category"], f"HTTP {response.status_code}: {outcome['reason']}"
            )
    except requests.exceptions.RequestException as exc:
        # Our own transport problem is not evidence that the provider is down.
        return {
            "status": "unknown",
            "category": None,
            "detail": f"probe could not complete: {type(exc).__name__}",
        }
    return {"status": "skipped", "category": None, "detail": "no probe for this provider"}


def probe_visual_route(provider, route):
    """Cached readiness probe for one configured visual route."""
    if not VISUAL_READINESS_PROBE:
        return {"status": "skipped", "category": None, "detail": "readiness probing disabled"}
    route_id = str(route.get("id") or "")
    now = time.monotonic()
    cached = VISUAL_ROUTE_PROBES.get(route_id)
    if cached and now - float(cached.get("at") or 0.0) < VISUAL_ROUTE_PROBE_TTL_SECONDS:
        return {key: value for key, value in cached.items() if key != "at"}
    result = _run_visual_probe(provider, route)
    VISUAL_ROUTE_PROBES[route_id] = {**result, "at": now}
    return result


def _visual_readiness_entries():
    """Build one representative route per configured visual credential."""
    entries = []
    if GROQ_KEYS and provider_supports_job("Groq", JOB_VISUAL_VERIFICATION):
        for index, api_key in enumerate(GROQ_KEYS, 1):
            key_hash = hashlib.sha256(api_key.encode()).hexdigest()[:10]
            entries.append((
                "Groq",
                f"Groq key {index} ({GROQ_VISION_MODEL})",
                _quota_route(
                    "Groq", f"Groq key {index}", api_key, lambda: None,
                    route_id=f"Groq::{key_hash}", jobs={JOB_VISUAL_VERIFICATION},
                ),
            ))
    if OPENROUTER_KEYS and provider_supports_job("OpenRouter", JOB_VISUAL_VERIFICATION):
        for index, api_key in enumerate(OPENROUTER_KEYS, 1):
            key_hash = hashlib.sha256(api_key.encode()).hexdigest()[:10]
            entries.append((
                "OpenRouter",
                f"OpenRouter key {index} ({OPENROUTER_VISION_MODEL})",
                _quota_route(
                    "OpenRouter", f"OpenRouter key {index}", api_key, lambda: None,
                    route_id=f"OpenRouter::{key_hash}::{OPENROUTER_VISION_MODEL}",
                    model=OPENROUTER_VISION_MODEL,
                    jobs={JOB_VISUAL_VERIFICATION},
                ),
            ))
    if GEMINI_KEYS and provider_supports_job("Gemini", JOB_VISUAL_VERIFICATION):
        for index, api_key in enumerate(GEMINI_KEYS, 1):
            key_hash = hashlib.sha256(api_key.encode()).hexdigest()[:10]
            entries.append((
                "Gemini",
                f"Gemini key {index} ({VISION_MODEL})",
                _quota_route(
                    "Gemini", f"Gemini key {index}", api_key, lambda: None,
                    route_id=f"Gemini::{key_hash}", jobs={JOB_VISUAL_VERIFICATION},
                ),
            ))
    if provider_supports_job("Cloudflare", JOB_VISUAL_VERIFICATION):
        for index, credentials in enumerate(CLOUDFLARE_CREDENTIALS, 1):
            pair_hash = hashlib.sha256(
                (credentials["token"] + ":" + credentials["account_id"]).encode()
            ).hexdigest()[:10]
            entries.append((
                "Cloudflare",
                f"Cloudflare Vision key pair {index} ({CLOUDFLARE_VISION_MODEL})",
                _quota_route(
                    "Cloudflare", f"Cloudflare Vision key pair {index}",
                    credentials["token"], lambda: None,
                    account_id=credentials["account_id"],
                    route_id=f"Cloudflare::{pair_hash}",
                    jobs={JOB_VISUAL_VERIFICATION},
                ),
            ))
    return entries


def visual_route_is_warm():
    """True when at least one visual route could answer right now.

    A route in a cooldown is not evidence that the whole stack is down: the
    verifier may simply have rejected the last candidate's frames. Only a stack
    with no usable route at all justifies skipping the remaining scenes.
    """
    now = time.monotonic()
    for _provider, _name, route in _visual_readiness_entries():
        route_id = str(route.get("id") or "")
        if route_id in VISION_DISABLED_PROVIDERS:
            continue
        remaining = _provider_cooldown_remaining(route_id)
        for scope_name in (route.get("scope"), route.get("shared_scope"), route.get("model_scope")):
            if not scope_name:
                continue
            pool_state = QUOTA_ROUTER.pools.get(str(scope_name), {})
            remaining = max(remaining, float(pool_state.get("cooldown_until", 0.0)) - now)
        if remaining <= 0:
            return True
    return False


def visual_outage_blocks_search():
    """True when a verifier outage means more searching cannot help.

    Only the isolating policy may skip a scene, and only after the stack has
    failed for consecutive scenes *and* no visual route is available any more.
    A single candidate that fails verification is a rejected clip, not an
    outage, so the next scene still searches. The skip never approves footage:
    the scene goes to the documented fallback, and the render guard still
    refuses a scene with neither.
    """
    return (
        VISION_OUTAGE_POLICY == "isolate_scene"
        and ENABLE_CODE_VISUALS
        and int(VISION_OUTAGE_STATE.get("streak") or 0) >= VISION_OUTAGE_STREAK_LIMIT
        and not visual_route_is_warm()
    )


def _visual_route_dead_model(provider, route):
    """Reason a configured model slug can no longer serve, or None."""
    if str(provider or "").lower() != "openrouter":
        return None
    model = str(route.get("model") or "")
    if not model:
        return None
    if openrouter_model_listed(model) is False:
        return f"model {model} is not in the live OpenRouter catalogue"
    return None


def visual_readiness_preflight(stage="footage stage", fail_closed=True, probe=False):
    """Report whether any visual route can serve this run before work is spent.

    Called at production start as well as at the footage stage, so a run does not
    write a script and a voice-over only to discover that visual verification has
    no usable route. When every route is genuinely unavailable the stage stops
    with a resumable status instead of silently skipping verification.

    ``probe=True`` makes one real request per route; production start uses it so
    a dead key, a removed model slug or a spent daily allowance is found before
    research and fact-checking spend minutes of quota. Later calls reuse the
    measurements it recorded instead of probing again.
    """
    entries = _visual_readiness_entries()
    usable = []
    blocked = []
    now = time.monotonic()
    for provider, label, route in entries:
        dead_model = _visual_route_dead_model(provider, route) if probe else None
        if dead_model:
            blocked.append({
                "provider": provider, "route": label,
                "reason": dead_model,
                "category": FAILURE_CREDENTIAL,
                "retry_after_seconds": None,
            })
            continue
        if route["id"] in VISION_DISABLED_PROVIDERS:
            blocked.append({
                "provider": provider, "route": label,
                "reason": "disabled during this run",
                "category": FAILURE_CREDENTIAL,
                "retry_after_seconds": None,
            })
            continue
        remaining = max(
            0.0, VISION_PROVIDER_COOLDOWN_UNTIL.get(route["id"], 0.0) - now
        )
        if remaining > 0:
            blocked.append({
                "provider": provider, "route": label,
                "reason": f"cooling down for {remaining:.0f}s",
                "category": FAILURE_RATE_LIMIT,
                "retry_after_seconds": round(remaining, 1),
            })
            continue
        if not QUOTA_ROUTER.route_available(route):
            circuit = QUOTA_ROUTER.circuit_status(route["scope"])
            retry_after = round(circuit.get("retry_after_seconds", 0.0), 1)
            blocked.append({
                "provider": provider, "route": label,
                "reason": circuit.get("reason") or "quota unavailable",
                "category": circuit.get("category"),
                "circuit": circuit.get("state"),
                "retry_after_seconds": retry_after if retry_after > 0 else None,
            })
            continue
        measured_ratio = None
        for scope_name in (
            route.get("scope"), route.get("shared_scope"), route.get("model_scope")
        ):
            if not scope_name:
                continue
            ratio = QUOTA_ROUTER.pools.get(str(scope_name), {}).get("remaining_ratio")
            if ratio is None:
                continue
            measured_ratio = float(ratio) if measured_ratio is None else min(measured_ratio, float(ratio))
        if measured_ratio is not None and measured_ratio < VISUAL_READINESS_MIN_QUOTA_RATIO:
            # A measured allowance below the floor cannot carry a whole footage
            # stage; treating it as usable is what made the old preflight lie.
            blocked.append({
                "provider": provider, "route": label,
                "reason": f"measured remaining allowance {measured_ratio * 100:.1f}% is below the {VISUAL_READINESS_MIN_QUOTA_RATIO * 100:.0f}% floor",
                "category": FAILURE_QUOTA_EXHAUSTED,
                "retry_after_seconds": None,
            })
            continue
        if probe:
            result = probe_visual_route(provider, route)
            if result.get("status") == "failed":
                blocked.append({
                    "provider": provider, "route": label,
                    "reason": "readiness probe failed: " + str(result.get("detail") or ""),
                    "category": result.get("category"),
                    "retry_after_seconds": None,
                })
                continue
        else:
            result = {
                "status": "not_checked",
                "category": None,
                "detail": "used the measurements recorded earlier in this run",
            }
        usable.append({
            "provider": provider, "route": label,
            "probe": result.get("status"),
            "probe_detail": result.get("detail"),
        })

    # A route that is only cooling down is not a reason to abort: the footage
    # stage already waits for a provider reset inside its bounded budget. It is
    # only blocked when nothing can serve within that budget.
    recoverable = [
        item for item in blocked
        if item.get("retry_after_seconds") is not None
        and 0 < float(item["retry_after_seconds"]) <= VISION_FAILOVER_TOTAL_WAIT_SECONDS
    ]
    readiness = {
        "stage": stage,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "usable_routes": len(usable),
        "usable": usable,
        "blocked": blocked,
        "recoverable_routes": len(recoverable),
        "capacity": QUOTA_ROUTER.capacity_report(),
        "job_budgets": {job: job_route_budget(job) for job in PRODUCTION_JOB_BUDGETS},
    }
    PIPELINE_STATE["visual_readiness"] = readiness
    print(
        f"Visual readiness ({stage}): {len(usable)} usable route(s)"
        + (f", {len(blocked)} unavailable." if blocked else ".")
    )
    for item in blocked[:6]:
        print(f"  - {item['route']}: {item['reason']}")
    for item in usable[:6]:
        print(
            f"  + {item['route']}: "
            f"{item.get('probe_detail') or item.get('probe') or 'checked'}"
        )
    if not entries and fail_closed and VISION_REQUIRED:
        raise RuntimeError(
            "Stage 1 requires visual verification, but no visual provider is "
            "configured. Add at least one of GEMINI_API_KEY, GROQ_API_KEY, "
            "OPENROUTER_API_KEY, or a Cloudflare token/account pair under "
            "GitHub Settings > Secrets and variables > Actions."
        )
    if not usable and recoverable:
        print(
            "Every visual route is cooling down; the earliest reset is within "
            f"{VISION_FAILOVER_TOTAL_WAIT_SECONDS:.0f}s, so the stage waits for it "
            "instead of stopping."
        )
    if not usable and fail_closed and entries and not recoverable:
        PIPELINE_STATE["status"] = "blocked"
        PIPELINE_STATE["blocked_reason"] = (
            "visual providers unavailable at " + stage
        )
        raise RuntimeError(
            "Visual services are unavailable for the " + stage + ": every "
            "configured visual route is disabled, cooling down, or out of quota. "
            "The run stops with a resumable status instead of skipping visual "
            "verification. Blocked routes: "
            + "; ".join(
                f"{item['route']} ({item['reason']})" for item in blocked[:6]
            )
        )
    return readiness


def build_visual_failure_reason(
    *,
    checked,
    ranked_total,
    vision_rejections,
    license_rejections,
    download_errors,
    visual_outage=None,
    generic_attempted=False,
):
    """Explain, truthfully, why a scene got no verified footage.

    MM19: the old text listed only download/licence skips and was cut at 600
    characters, so plan.json hid all 9 vision rejections of run #171 scene 2
    (and 17+ of scene 6) and the next diagnosis misread the failure as "no
    archive footage". The vision verdicts are the evidence that matters most,
    so they are named here — count plus the distinct reasons — and the string
    is never truncated.
    """
    rejections = list(vision_rejections or [])
    if not ranked_total:
        reason = "No candidate passed the metadata relevance filter."
    elif checked >= min(ranked_total, VISION_CANDIDATE_LIMIT):
        reason = (
            f"None of the {checked} candidates checked from "
            f"{ranked_total} metadata-ranked candidates passed "
            "visual verification or downloaded successfully."
        )
    else:
        reason = "No candidate could be downloaded and visually verified."
    if rejections:
        distinct = []
        for entry in rejections:
            text = re.sub(r"\s+", " ", str((entry or {}).get("reason") or "")).strip()
            if text and text not in distinct:
                distinct.append(text)
        reason += (
            f" {len(rejections)} candidate(s) rejected by visual "
            f"verification ({checked} checked)"
        )
        if distinct:
            reason += ": " + " | ".join(text[:220] for text in distinct[:3])
            if len(distinct) > 3:
                reason += f" (+{len(distinct) - 3} more distinct reason(s))"
            reason += "."
    if license_rejections:
        reason += (
            f" {len(license_rejections)} candidate(s) rejected "
            "because their reuse licence could not be confirmed."
        )
    if download_errors:
        reason += " Details: " + " | ".join(str(item) for item in download_errors[:4])
    if generic_attempted:
        reason += (
            " The generic-footage tier was also tried and found no "
            "acceptable modern subject footage."
        )
    if visual_outage:
        reason = (
            "Visual verification was unavailable for this scene: "
            + str(visual_outage)[:500]
        )
    return reason


# MM19: generic-footage fallback tier (run #171 scene 2). When the strict
# historic-specific search finds no depiction (9 vision checks, all
# rejected), a modern shot of the same subject beats a static code visual —
# but it sits below historic-specific footage and above code visuals, and it
# is judged against the generic subject, not the 1889 shot.
GENERIC_FOOTAGE_MAX_NEAR_MISS = 4
GENERIC_FOOTAGE_MAX_NEW = 4
PERIOD_MISMATCH_MARKERS = (
    "modern", "historic", "historical", "period", "era", "century",
    "illustration", "contemporary", "today", "nowadays", "present-day",
    "present day",
)
_PERIOD_TERM_RE = re.compile(
    r"\b(1[0-9]{3}|20[0-9]{2})s?\b"
    r"|\b(1[0-9]|20)th century\b"
    r"|\b(19|20)[0-9]0s\b"
    r"|\b(historic|historical|archive|archival|vintage)\b",
    re.IGNORECASE,
)


def _strip_period_terms(query):
    """Drop years and period words from a visual query ("... 1889" -> "...")."""
    cleaned = _PERIOD_TERM_RE.sub(" ", str(query or ""))
    return re.sub(r"\s+", " ", cleaned).strip(" -")


def _is_period_mismatch_rejection(reason):
    """True when a vision rejection is about the period, not the subject.

    "Modern footage of the Eiffel Tower at sunset, not an 1889
    illustration" rejects the depiction, not the subject — that candidate
    is a near-miss for the generic tier. "A gravitational-waves animation"
    rejects the subject itself and must never be re-checked generically.
    """
    lowered = str(reason or "").lower()
    return any(marker in lowered for marker in PERIOD_MISMATCH_MARKERS)


def generic_footage_queries(scene):
    """Generic subject queries for the fallback tier, or [] when inapplicable.

    Only historic-specific scenes qualify: a scene with no period has no
    stricter depiction to fall back from, and its strict search already
    asked for the subject. The queries name the subject itself (entity
    names from the visual research), so the vision gate judges the clip
    against "Eiffel Tower" instead of "Eiffel Tower opening ceremony 1889".
    """
    research = scene.get("visual_research") or {}
    if not str(research.get("period") or "").strip():
        return []
    primary = str(scene.get("visual_query") or "").strip().lower()
    queries = []
    seen = set()
    for entry in (research.get("entities") or [])[:3]:
        name = str(entry.get("name") or "").strip()
        if not name or len(name.split()) > 4:
            continue
        key = name.lower()
        if key == primary or key in seen:
            continue
        seen.add(key)
        queries.append(name)
    if not queries:
        stripped = _strip_period_terms(scene.get("visual_query") or "")
        if stripped and stripped.lower() != primary:
            queries.append(stripped)
    return queries[:2]


def mm20_ladder_first(queries, ladder):
    """Order a Fase B group's searches ladder-first (MM31).

    The group arrives with its query-craft ladder on the scene; the
    expansion and semantic-plan queries keep their relative order behind
    it, de-duplicated on content terms so the primary's layered forms do
    not push the Latin and action rungs out of the searched set.
    """
    seen_keys = set()
    ordered = []
    for candidate in list(ladder or []) + list(queries or []):
        cleaned = str(candidate or "").strip()
        key = " ".join(footage_queries.content_terms(cleaned))
        if not cleaned or not key or key in seen_keys:
            continue
        seen_keys.add(key)
        ordered.append(cleaned)
    return ordered


def fetch_footage(plan):
    global ACTIVE_DISCOVERY_ANALYTICS
    VISUAL_FAILOVER_WAIT["used"] = 0.0
    VISION_EMPTY_ANSWERS.clear()
    VISION_ZERO_VERDICTS.clear()
    VISION_OUTAGE_STATE.update({"streak": 0, "scenes": [], "detail": ""})
    credits = []
    used_ids = set()
    reuse_counts = {}
    film_reused_scenes = 0
    selected_tag_sets = []
    verified_assets = []
    footage_audit = []
    accepted_signatures = set()
    license_rejections = []
    license_required = os.getenv("FOOTAGE_LICENSE_REQUIRED", "true").strip().lower() not in (
        "0", "false", "no", "off"
    )
    configure_footage_budget(len(plan.get("scenes") or []))
    discovery_scene_reports = []
    ACTIVE_DISCOVERY_ANALYTICS = None

    visual_provider_names = []

    if GROQ_KEYS:
        visual_provider_names.append(
            f"Groq ({len(GROQ_KEYS)} key(s), {GROQ_VISION_MODEL})"
        )

    if OPENROUTER_KEYS:
        visual_provider_names.append(
            f"OpenRouter ({len(OPENROUTER_KEYS)} key(s), {OPENROUTER_VISION_MODEL})"
        )
        if OPENROUTER_VISION_FALLBACK_MODEL != OPENROUTER_VISION_MODEL:
            visual_provider_names.append(
                f"OpenRouter backup model ({OPENROUTER_VISION_FALLBACK_MODEL})"
            )

    if GEMINI_KEYS:
        visual_provider_names.append(
            f"Gemini ({len(GEMINI_KEYS)} key(s), {VISION_MODEL})"
        )

    if CLOUDFLARE_CREDENTIALS:
        visual_provider_names.append(
            f"Cloudflare Workers AI ({len(CLOUDFLARE_CREDENTIALS)} key pair(s), {CLOUDFLARE_VISION_MODEL})"
        )

    if VISION_REQUIRED and not visual_provider_names:
        raise RuntimeError(
            "Stage 1 requires visual verification. Add at least one of "
            "GEMINI_API_KEY, GROQ_API_KEY, OPENROUTER_API_KEY, or a Cloudflare token/account pair under "
            "GitHub Settings > Secrets and variables > Actions."
        )

    discovery_priority = (
        "Coverr native-vertical API -> " if ENABLE_COVERR_SOURCE else ""
    ) + (
        "Internet Archive -> Wikimedia Commons -> NASA -> "
        "Google Search direct reusable-video files"
    )
    print(
        "Footage discovery priority: " + discovery_priority + ". "
        + (
            "Coverr vertical/free/non-AI search is enabled via COVERR_API_KEY. "
            if ENABLE_COVERR_SOURCE else
            "Coverr is skipped because COVERR_API_KEY is not configured. "
        )
        + "Pixabay remains disabled unless explicitly enabled."
    )

    if not visual_provider_names:
        print(
            "WARNING: FOOTAGE_VISION_REQUIRED=false and no visual AI keys "
            "are configured; using metadata-only footage checks."
        )

    else:
        print(
            "Visual verification enabled with automatic failover: "
            + " -> ".join(visual_provider_names)
            + f". Minimum confidence={VISION_MIN_CONFIDENCE:.2f}."
        )
        visual_readiness_preflight("footage stage")

    for i, scene in enumerate(plan["scenes"], 1):
        scene["visual_type"] = "footage"

        if visual_outage_blocks_search():
            # Verification already failed for consecutive scenes, so searching and
            # downloading more candidates would spend the footage budget on calls
            # that cannot be answered. The scene is isolated, recorded, and left
            # for the documented fallback; no unchecked clip is ever accepted.
            scene["visual_status"] = "unavailable"
            scene["visual_type"] = "unavailable"
            scene["verification_unavailable"] = True
            scene["visual_failure_reason"] = (
                "Visual verification was unavailable for this scene after "
                + str(VISION_OUTAGE_STATE["detail"])[:400]
            )
            VISION_OUTAGE_STATE["scenes"].append(i)
            # The audit keeps one row per planned scene so a skipped scene can
            # never look like a scene that was never planned (or approved).
            footage_audit.append({
                "scene": i,
                "narration": scene.get("narration", ""),
                "visual_query": scene.get("visual_query", ""),
                "accepted": None,
                "visual_research": scene.get("visual_research", {}),
                "credit": None,
                "verification": {
                    "status": "unavailable",
                    "provider": None,
                    "confidence": None,
                    "reason": scene["visual_failure_reason"],
                    "rejected_candidates": 0,
                },
                "rejected_candidates": [],
                "license_rejections": [],
                "queries_tried": [],
                "reused_from_scene": None,
                "verification_unavailable": True,
            })
            print(
                f"Scene {i}: footage search skipped because visual verification is "
                "unavailable in this run; the scene is left for the documented "
                "code-visual fallback."
            )
            continue

        # A camera instruction inside the written query ("ant colony aerial
        # view") cannot be satisfied by most archive clips, and the reframing
        # stage chooses the final framing anyway. Strip it before searching and
        # before the frames are judged, so a genuinely matching clip is not
        # rejected for a shot type nobody could supply.
        scene["visual_query"] = strip_camera_directives(scene.get("visual_query"))
        raw_queries = [
            scene.get("visual_query", "")
        ]

        raw_queries.extend(
            strip_camera_directives(item)
            for item in list(scene.get("visual_queries", [])[:2])
        )
        raw_queries = [item for item in raw_queries if str(item).strip()]

        # Small subjects (ants, bees, insects) read as dust at 9:16 unless the
        # clip itself is a macro shot. A macro variant is searched first, so the
        # ranking can prefer the close footage the topic needs.
        if wants_macro_footage(scene.get("visual_query"), scene.get("narration"), TOPIC):
            macro_base = str(scene.get("visual_query") or raw_queries[0] or "").strip()
            macro_query = f"{macro_base} macro close up" if macro_base else "macro close up"
            raw_queries = [macro_query] + raw_queries
            scene["wants_macro_footage"] = True
            print(
                f"Scene {i}: small-subject topic; searching a macro variant first "
                f"({macro_query[:90]})."
            )

        queries = expand_visual_queries(
            raw_queries,
            scene.get("narration", ""),
        )

        # MM8 Stage 2: understand the scene before searching it. The plan keeps
        # genuinely different visual needs apart (a portrait, a historical
        # apparatus, a place, modern infrastructure) instead of treating them as
        # synonyms, and contributes one query per need the generic expansion did
        # not already cover.
        documentary_context = " ".join(
            str(item.get("narration", "")) for item in plan.get("scenes") or []
        )
        visual_research = footage_queries.build_visual_research_plan(
            scene,
            topic=str(plan.get("title") or plan.get("topic") or TOPIC or ""),
            documentary_context=documentary_context,
            language=SCRIPT_LANGUAGE,
        )
        scene["visual_research"] = visual_research
        research_queries = footage_queries.queries_from_visual_plan(
            visual_research, limit=VISUAL_RESEARCH_QUERY_LIMIT
        )
        if str(SCRIPT_LANGUAGE).lower() != "en":
            research_queries.extend(
                footage_queries.localized_plan_queries(visual_research, SCRIPT_LANGUAGE, limit=2)
            )
        existing_query_keys = {
            " ".join(footage_queries.content_terms(value)) for value in queries
        }
        # MM14: the semantic plan's need-specific queries are inserted near
        # the front of the expanded list, ahead of the generic lexicon and
        # context expansion. Appending them after the expansion let the
        # expansion and the per-scene cap push the entity queries out of the
        # searched set, so the queries that name the scene's actual subject
        # went last or never ran at all.
        insert_at = len(raw_queries)
        added_research_queries = 0
        for research_entry in research_queries:
            cleaned_query = str(research_entry.get("query") or "")
            key = " ".join(footage_queries.content_terms(cleaned_query))
            if not key or key in existing_query_keys:
                continue
            existing_query_keys.add(key)
            queries.insert(insert_at, cleaned_query)
            insert_at += 1
            added_research_queries += 1
        if added_research_queries:
            print(
                f"Scene {i}: semantic research plan ({len(visual_research['needs'])} "
                f"visual need(s)) added {added_research_queries} need-specific query "
                "variant(s)."
            )
        if scene.get("mm20_sentence_numbers"):
            # MM31: a Fase B group searches its query ladder first; the
            # expansion and research-plan variants follow in their
            # existing order. Monolith scenes keep the historical order.
            queries = mm20_ladder_first(queries, scene.get("visual_queries"))
        if len(queries) > DISCOVERY_MAX_QUERIES_PER_SCENE:
            queries = queries[:DISCOVERY_MAX_QUERIES_PER_SCENE]

        # MM7: if a provider's remaining allowance is nearly spent, search fewer
        # variants for this scene so the last scenes still have discovery budget.
        tight_sources = [
            source for source in (
                "Wikimedia Commons", "Internet Archive", "NASA", "Web Search"
            )
            if 0 < footage_source_budget_remaining(source) < 6
        ]
        if tight_sources and len(queries) > 3:
            queries = queries[:3]
            print(
                f"Scene {i}: request budget is nearly exhausted for "
                f"{', '.join(tight_sources)}; limiting this scene to "
                f"{len(queries)} query variants so later scenes keep their allowance."
            )

        candidates = {}

        print(
            f"Scene {i}: applying metadata anchors independently to "
            f"each of {len(queries)} search variants."
        )

        strict_candidate_count = 0
        relaxed_candidate_count = 0
        rejection_counts = {
            "metadata": 0, "resolution": 0,
            "duration": 0, "relevance": 0, "context": 0,
            "visual_context": 0, "duplicate": 0, "license": 0,
        }
        # MM8 Stage 2: one diagnostic record per scene. The object is appended
        # now and filled in as the scene is searched and downloaded, so the
        # final report explains a thin or failed scene instead of just listing it.
        scene_analytics = footage_discovery.DiscoveryAnalytics(
            scene=i, label=str(scene.get("visual_query") or "")
        )
        for research_entry in research_queries:
            scene_analytics.note_query(
                research_entry.get("query", ""), research_entry.get("need", "")
            )
        ACTIVE_DISCOVERY_ANALYTICS = scene_analytics
        discovery_scene_reports.append(scene_analytics)
        visual_rejection_feedback = []
        scene_vision_rejections = []
        scene_license_rejections = []
        rejected_context_groups = set()
        # Candidates whose metadata only partly names the scene subject. They are
        # not accepted here; they are shown to the visual model, which decides.
        pending_vision = {}

        def collect_query_candidates(
            query, allow_relaxed=False, include_coverr=False
        ):
            nonlocal strict_candidate_count, relaxed_candidate_count
            if include_coverr and ENABLE_COVERR_SOURCE:
                source_hits = search_all_footage_sources(
                    query, include_coverr=True
                )
            else:
                # Keep compatibility with the pre-MM4 search function signature
                # used by downstream test harnesses and local extensions.
                source_hits = search_all_footage_sources(
                    query
                )
            for hit in source_hits:
                identity = f"{hit.get('source')}:{hit.get('id')}"

                if not hit.get("url") or identity in used_ids:
                    continue

                candidate_tokens = set(normalize_words(" ".join([
                    str(hit.get("title", "")),
                    str(hit.get("tags", "")),
                    str(hit.get("metadata", "")),
                ])))
                if any(
                    candidate_tokens & CONTEXT_CONFLICTS.get(group, set())
                    for group in rejected_context_groups
                ):
                    rejection_counts["visual_context"] += 1
                    continue

                strict_match = candidate_matches_visual_anchors(
                    hit, query, primary_query=scene.get("visual_query")
                )
                if not strict_match:
                    if not allow_relaxed or not candidate_matches_relaxed_metadata(
                        hit, query, scene.get("narration", ""), min_score=0.08
                    ):
                        if (
                            visual_provider_names
                            and len(pending_vision) < VISION_CANDIDATE_LIMIT
                            and candidate_partial_subject_match(hit, query)
                        ):
                            pending_vision[identity] = (
                                *relevance_score(hit, query, scene.get("narration", "")),
                                hit,
                                query,
                            )
                        rejection_counts["metadata"] += 1
                        continue
                    relaxed_candidate_count += 1
                else:
                    strict_candidate_count += 1

                duration = float(hit.get("duration") or 0)
                if candidate_metadata_precheck(hit) == "resolution":
                    rejection_counts["resolution"] += 1
                    continue
                # Do not reject catalog-reported landscape dimensions here.
                # Some providers expose encoded dimensions but omit 90-degree
                # display-rotation metadata. ffprobe after download is the
                # authoritative native-9:16 check and still rejects true landscape.
                if duration and duration < 4:
                    rejection_counts["duration"] += 1
                    continue

                score, matched, total = relevance_score(
                    hit, query, scene.get("narration", "")
                )
                minimum_score = 0.10 if not strict_match else 0.20
                if matched < 1 or score < minimum_score:
                    rejection_counts["relevance"] += 1
                    continue

                metadata_tokens = set(normalize_words(
                    str(hit.get("metadata", "")) + " " + str(hit.get("tags", ""))
                ))
                scene_context = (
                    str(scene.get("visual_query", "")) + " "
                    + str(query or "") + " "
                    + str(scene.get("narration", ""))
                )
                context_conflicts = unrequested_context_conflicts(
                    hit, scene_context, scene.get("narration", "")
                )
                if context_conflicts:
                    rejection_counts["context"] += 1
                    continue

                tags = str(hit.get("tags") or hit.get("metadata") or "")
                similarity = max(
                    [tag_similarity(tags, old) for old in selected_tag_sets] or [0.0]
                )
                if similarity > 0.78:
                    rejection_counts["duplicate"] += 1
                    continue

                # MM7: licence confirmation is independent of visual relevance.
                # An unconfirmed licence ("see file page", "verify terms", empty)
                # is never treated as reuse permission.
                license_info = footage_license.resolve_license(hit)
                scene_analytics.record_license(license_info["status"])
                if license_required and license_info["status"] != "confirmed":
                    rejection_counts["license"] += 1
                    license_rejections.append({
                        "scene": i,
                        "source": hit.get("source"),
                        "title": str(hit.get("title") or "")[:160],
                        "status": license_info["status"],
                        "evidence": license_info["evidence"],
                    })
                    if len(scene_license_rejections) < 12:
                        scene_license_rejections.append({
                            "source": hit.get("source"),
                            "id": hit.get("id"),
                            "title": hit.get("title"),
                            "page_url": hit.get("page_url"),
                            "status": license_info["status"],
                            "evidence": license_info["evidence"],
                        })
                    continue
                hit["_license_info"] = license_info

                signature = footage_identity_signature(hit)
                if signature and signature in accepted_signatures:
                    rejection_counts["duplicate"] += 1
                    continue

                previous = candidates.get(identity)
                if previous is None or score > previous[0]:
                    candidates[identity] = (score, hit, query, matched, total)

        for query_index, query in enumerate(queries):
            collect_query_candidates(
                query,
                include_coverr=(query_index == 0),
            )

        # Only sparse strict pools pay for relaxed metadata matching and the
        # larger fallback search wave. Relaxed candidates are never auto-accepted:
        # they must pass the same downloaded-video visual verification below.
        ranked = rank_footage_candidates_by_source(
            candidates.values(),
            prefer_macro=bool(scene.get("wants_macro_footage")),
        )
        targeted_search_threshold = min(12, VISION_CANDIDATE_LIMIT)
        if len(ranked) < targeted_search_threshold:
            print(
                f"Scene {i}: strict metadata produced {len(ranked)} candidates; "
                "running a second, AI-gated discovery pass with softer metadata matching."
            )
            for query in list(queries):
                collect_query_candidates(query, allow_relaxed=True)
                ranked = rank_footage_candidates_by_source(
            candidates.values(),
            prefer_macro=bool(scene.get("wants_macro_footage")),
        )
                if len(ranked) >= VISION_CANDIDATE_LIMIT:
                    break

            extra_queries = fallback_visual_queries(
                raw_queries,
                scene.get("narration", ""),
            )
            existing = {query.lower() for query in queries}
            extra_queries = [q for q in extra_queries if q.lower() not in existing]

            if extra_queries and len(ranked) < VISION_CANDIDATE_LIMIT:
                print(
                    f"Scene {i}: trying {len(extra_queries)} additional "
                    "subject-preserving fallback searches."
                )

            for query in extra_queries:
                queries.append(query)
                collect_query_candidates(query, allow_relaxed=True)
                ranked = rank_footage_candidates_by_source(
            candidates.values(),
            prefer_macro=bool(scene.get("wants_macro_footage")),
        )
                if len(ranked) >= VISION_CANDIDATE_LIMIT:
                    break

        # A candidate is queued only when no admitted candidate already covers
        # it, and it is still subject to the same downloaded-video visual review.
        admitted_identities = {
            f"{item[1].get('source')}:{item[1].get('id')}" for item in ranked
        }
        vision_queue = [
            (hit, query, score, matched, total)
            for identity, (score, matched, total, hit, query) in pending_vision.items()
            if identity not in admitted_identities
        ]
        vision_queue.sort(key=lambda item: -item[2])

        print(
            f"Scene {i}: footage discovery summary — "
            f"strict={strict_candidate_count}, relaxed={relaxed_candidate_count}, "
            f"ranked={len(ranked)}, partial-metadata-for-visual-review={len(vision_queue)}, "
            f"visual-check-limit={VISION_CANDIDATE_LIMIT}; "
            "filtered=" + ", ".join(
                f"{key}:{value}" for key, value in rejection_counts.items() if value
            )
        )
        rejection_stage_map = {
            "metadata": "web_search",
            "relevance": "metadata_extract",
            "resolution": "download_check",
            "duration": "download_check",
            "context": "metadata_extract",
            "visual_context": "metadata_extract",
            "duplicate": "web_search",
            "license": "license_check",
        }
        for reason_name, rejected_count in rejection_counts.items():
            if rejected_count:
                scene_analytics.record_stage(
                    rejection_stage_map.get(reason_name, "metadata_extract"),
                    rejected=rejected_count,
                    reason=reason_name,
                )

        # Semantic relevance is the primary sort signal. Trusted open archives
        # only break close-score ties; a much stronger match can rank first.
        ranked = balance_ranked_footage(
            rank_footage_candidates_by_source(
            candidates.values(),
            prefer_macro=bool(scene.get("wants_macro_footage")),
        )
        )
        portrait_hints = sum(
            1 for item in ranked if has_native_portrait_metadata_hint(item[1])
        )
        deferred_orientation = sum(
            1 for item in ranked
            if item[1].get("width") and item[1].get("height")
            and not has_native_portrait_metadata_hint(item[1])
        )
        print(
            f"Scene {i}: portrait metadata hints={portrait_hints}; "
            f"orientation deferred to downloaded-file ffprobe={deferred_orientation}."
        )

        print(
            f"Scene {i}: {len(candidates)} metadata-qualified "
            f"candidate(s) across {len(queries)} search variants; "
            f"checking up to "
            f"{min(len(ranked), VISION_CANDIDATE_LIMIT)} candidates."
        )

        for preview_index, preview_item in enumerate(
            ranked[:5],
            1
        ):
            (
                preview_score,
                preview_hit,
                preview_query,
                preview_matched,
                preview_total
            ) = preview_item

            print(
                f"  Candidate rank {preview_index}: "
                f"{preview_hit.get('source')} "
                f"ID={preview_hit.get('id')} "
                f"score={preview_score:.2f} "
                f"match={preview_matched}/{preview_total} "
                f"query={preview_query!r} "
                f"metadata={str(preview_hit.get('metadata') or preview_hit.get('tags') or '')[:160]}"
            )

        destination = FOOT / f"scene_{i:02d}.mp4"

        download_errors = []
        selected = None
        checked = 0

        candidate_attempts = list(ranked[:VISION_CANDIDATE_LIMIT])
        # Partial-metadata candidates are appended last so they can never displace
        # a candidate that passed the metadata anchors, but they are still shown
        # to the visual model instead of being discarded unread.
        partial_budget = max(0, VISION_CANDIDATE_LIMIT // 3)
        for hit, query, score, matched, total in vision_queue[:partial_budget]:
            candidate_attempts.append((score, hit, query, matched, total))
        attempted_candidate_ids = set()
        attempt_cursor = 0
        adaptive_search_done = False
        rescue_search_done = False
        generic_search_done = False
        generic_queries = set()
        adaptive_retry_queries_used = []
        visual_outage = None

        def verification_scene_for(candidate_query):
            # MM19: a generic-tier candidate is judged against the generic
            # subject, not the historic-specific shot. The vision prompt's
            # primary query is the scene's visual_query, so a shallow copy
            # carrying the generic query is what relaxes the criterion.
            if candidate_query in generic_queries:
                return {**scene, "visual_query": candidate_query}
            return scene

        # MM27: best-of selection for Fase B groups. Verified passes are
        # stashed aside (the next candidate downloads over the same
        # destination path) until the group's verified cap is reached,
        # a high-confidence pass ends the search early, or the candidate
        # list runs out; the highest-confidence pass then becomes the
        # group's clip. Losing passes stay on the scene's
        # footage_best_of audit record. The monolith keeps first-pass.
        best_of_active = bool(
            scene.get("mm20_sentence_numbers")
        ) and bool(visual_provider_names)
        best_of_passes = []
        best_of_dir = FOOT / f".best_of_scene_{i:02d}"

        def finalize_best_of():
            nonlocal selected, visual_status, crop_status, crop_failure
            if not best_of_passes:
                return False
            best = max(
                best_of_passes,
                key=lambda entry: entry["confidence_key"],
            )
            shutil.copyfile(best["stash"], destination)
            selected = best["selected"]
            visual_status = best["visual_status"]
            crop_status = best["crop_status"]
            crop_failure = best["crop_failure"]
            # MM33: the verified runners-up are KEPT, not deleted with
            # the stash dir — the context veto (Bagian A) promotes one
            # when the winner is dirty, and the cutaway rule (Bagian C)
            # intercuts one into long groups. Each alternate carries
            # the provenance a promotion needs to stay honest.
            alternates = []
            runners = sorted(
                (entry for entry in best_of_passes if entry is not best),
                key=lambda entry: -entry["confidence_key"],
            )[:2]
            for rank, entry in enumerate(runners, 1):
                alt_path = FOOT / f"scene_{i:02d}_alt{rank}.mp4"
                try:
                    shutil.copyfile(entry["stash"], alt_path)
                    alt_hit = entry["selected"][1]
                    alt_license = (
                        alt_hit.get("_license_info")
                        or footage_license.resolve_license(alt_hit)
                    )
                    alternates.append({
                        "file": str(alt_path),
                        "source": entry["source"],
                        "id": entry["candidate_id"],
                        "confidence": entry["confidence_key"],
                        "page_url": alt_hit.get("page_url", ""),
                        "creator": alt_hit.get("creator"),
                        "license": alt_hit.get("license", ""),
                        "license_info": alt_license,
                        "license_reuse_confirmed": bool(
                            alt_license.get("reuse_allowed")
                        ),
                        "vision_reason": entry["selected"][6],
                        "vision_provider": entry["selected"][7],
                        "query": entry["selected"][2],
                    })
                except Exception as exc:
                    print(
                        f"Scene {i}: could not preserve best-of "
                        f"alternate {rank}: {str(exc)[:160]}"
                    )
            scene["footage_best_of"] = {
                "verified_candidates": len(best_of_passes),
                "limit": MM20_BEST_OF_CANDIDATE_LIMIT,
                "early_stop_confidence": MM20_BEST_OF_EARLY_STOP_CONFIDENCE,
                "passes": [
                    {
                        "source": entry["source"],
                        "id": entry["candidate_id"],
                        "confidence": entry["confidence_key"],
                    }
                    for entry in best_of_passes
                ],
                "chosen_confidence": best["confidence_key"],
                "chosen": f"{best['source']}:{best['candidate_id']}",
                "alternates": alternates,
            }
            print(
                f"Scene {i}: best-of picked "
                f"{best['source']}:{best['candidate_id']} "
                f"({best['confidence_key']:.2f}) from "
                f"{len(best_of_passes)} verified pass(es)."
            )
            shutil.rmtree(best_of_dir, ignore_errors=True)
            return True

        while True:
            if attempt_cursor >= len(candidate_attempts):
                if selected is None and best_of_passes:
                    # MM27: the candidate list ran out while verified
                    # passes are stashed — the best of them is the
                    # group's clip; no fallback search is spent.
                    finalize_best_of()
                    break
                if not adaptive_search_done and selected is None:
                    adaptive_search_done = True
                    retry_queries = adaptive_visual_retry_queries(
                        scene, visual_rejection_feedback
                    )
                    existing_queries = {value.lower() for value in queries}
                    retry_queries = [
                        value for value in retry_queries
                        if value.lower() not in existing_queries
                    ]

                    if retry_queries:
                        print(
                            f"Scene {i}: initial candidates exhausted; starting "
                            f"one rejection-guided search retry with "
                            f"{len(retry_queries)} targeted query variant(s)."
                        )
                    for retry_index, retry_query in enumerate(retry_queries):
                        queries.append(retry_query)
                        adaptive_retry_queries_used.append(retry_query)
                        collect_query_candidates(
                            retry_query,
                            allow_relaxed=True,
                            include_coverr=(retry_index == 0),
                        )

                    if retry_queries:
                        ranked = rank_footage_candidates_by_source(
            candidates.values(),
            prefer_macro=bool(scene.get("wants_macro_footage")),
        )
                        new_candidates = [
                            item for item in ranked
                            if f"{item[1].get('source')}:{item[1].get('id')}"
                            not in attempted_candidate_ids
                        ]
                        retry_batch = balance_ranked_footage(
                            new_candidates, limit=MAX_ADAPTIVE_FOOTAGE_CANDIDATES
                        )
                        if retry_batch:
                            print(
                                f"Scene {i}: adaptive retry found "
                                f"{len(new_candidates)} untried candidate(s); "
                                f"checking up to {len(retry_batch)} of them."
                            )
                            candidate_attempts.extend(retry_batch)
                            continue
                        print(f"Scene {i}: adaptive retry added no new eligible candidates.")
                if not rescue_search_done and selected is None:
                    rescue_search_done = True
                    rescue_queries = visual_query_rescue(
                        scene, visual_rejection_feedback, queries
                    )
                    if rescue_queries:
                        # The written shot does not exist in stock libraries, so the
                        # scene's visual description becomes the filmable one. The
                        # narration is untouched and the visual gate still has to
                        # accept the footage against it.
                        scene["visual_query"] = rescue_queries[0]
                        if len(rescue_queries) > 1:
                            scene["visual_queries"] = rescue_queries[:2]
                        scene["visual_query_rescue"] = list(rescue_queries)
                        print(
                            f"Scene {i}: no stock footage matches the written shot; "
                            f"re-described the scene visual as {rescue_queries}."
                        )
                        for rescue_index, rescue_query in enumerate(rescue_queries):
                            queries.append(rescue_query)
                            adaptive_retry_queries_used.append(rescue_query)
                            collect_query_candidates(
                                rescue_query,
                                allow_relaxed=True,
                                include_coverr=(rescue_index == 0),
                            )
                        ranked = rank_footage_candidates_by_source(
            candidates.values(),
            prefer_macro=bool(scene.get("wants_macro_footage")),
        )
                        untried = [
                            item for item in ranked
                            if f"{item[1].get('source')}:{item[1].get('id')}"
                            not in attempted_candidate_ids
                        ]
                        rescue_batch = balance_ranked_footage(
                            untried, limit=MAX_ADAPTIVE_FOOTAGE_CANDIDATES
                        )
                        if rescue_batch:
                            print(
                                f"Scene {i}: rescued query found {len(untried)} "
                                f"candidate(s); checking up to {len(rescue_batch)}."
                            )
                            candidate_attempts.extend(rescue_batch)
                            continue
                        print(f"Scene {i}: the rescued queries returned no candidate.")
                if not generic_search_done and selected is None:
                    generic_search_done = True
                    generic_candidates = generic_footage_queries(scene)
                    if generic_candidates:
                        # MM19: the strict historic-specific search found
                        # nothing usable; a modern shot of the same subject
                        # is still real footage of what the narration is
                        # about, and it beats the static code visual that
                        # would otherwise cover this scene. The vision gate
                        # still has to accept it — against the generic
                        # subject, via verification_scene_for().
                        scene["generic_footage_tier_attempted"] = True
                        print(
                            f"Scene {i}: historic-specific footage exhausted; "
                            f"trying generic subject footage {generic_candidates}."
                        )
                        for generic_index, generic_query in enumerate(generic_candidates):
                            queries.append(generic_query)
                            adaptive_retry_queries_used.append(generic_query)
                            generic_queries.add(generic_query)
                            collect_query_candidates(
                                generic_query,
                                allow_relaxed=True,
                                include_coverr=(generic_index == 0),
                            )
                        ranked = rank_footage_candidates_by_source(
                            candidates.values(),
                            prefer_macro=bool(scene.get("wants_macro_footage")),
                        )
                        # Near-misses first: candidates the strict gate
                        # rejected only because the depiction was modern,
                        # not historic (run #171 scene 2: "modern footage
                        # of the Eiffel Tower at sunset, not an 1889
                        # illustration"). They are re-downloaded and
                        # re-judged against the generic subject; a
                        # wrong-subject rejection stays rejected.
                        near_miss_ids = {
                            f"{entry.get('source')}:{entry.get('id')}"
                            for entry in scene_vision_rejections
                            if _is_period_mismatch_rejection(
                                str(entry.get("reason") or "")
                            )
                        }
                        generic_batch = []
                        for item in ranked:
                            if len(generic_batch) >= GENERIC_FOOTAGE_MAX_NEAR_MISS:
                                break
                            identity = f"{item[1].get('source')}:{item[1].get('id')}"
                            if identity in near_miss_ids:
                                generic_batch.append(item)
                        untried = [
                            item for item in ranked
                            if f"{item[1].get('source')}:{item[1].get('id')}"
                            not in attempted_candidate_ids
                        ]
                        generic_batch.extend(
                            balance_ranked_footage(
                                untried, limit=GENERIC_FOOTAGE_MAX_NEW
                            )
                        )
                        if generic_batch:
                            for item in generic_batch:
                                attempted_candidate_ids.discard(
                                    f"{item[1].get('source')}:{item[1].get('id')}"
                                )
                            print(
                                f"Scene {i}: generic tier found "
                                f"{len(generic_batch)} candidate(s) to check."
                            )
                            candidate_attempts.extend(generic_batch)
                            continue
                        print(f"Scene {i}: generic tier added no new eligible candidates.")
                break

            score, hit, query, matched, total = candidate_attempts[attempt_cursor]
            attempt_cursor += 1
            identity = f"{hit.get('source')}:{hit.get('id')}"
            if identity in attempted_candidate_ids:
                continue
            attempted_candidate_ids.add(identity)

            candidate_source = str(hit.get("source") or "").strip()
            cooldown_remaining = footage_source_cooldown_remaining(candidate_source)
            if cooldown_remaining > 0:
                remaining = max(1, int(cooldown_remaining))
                print(
                    f"Scene {i}: skipping remaining {candidate_source} "
                    f"candidates during its {remaining}s rate-limit cooldown."
                )
                continue

            license_info = hit.get("_license_info") or footage_license.resolve_license(hit)
            scene_analytics.record_license(license_info["status"])
            if license_required and license_info["status"] != "confirmed":
                print(
                    f"Scene {i}: candidate skipped — reuse licence is "
                    f"{license_info['status']} ({license_info['evidence'][:120]})."
                )
                if len(scene_license_rejections) < 12:
                    scene_license_rejections.append({
                        "source": hit.get("source"),
                        "id": hit.get("id"),
                        "title": hit.get("title"),
                        "page_url": hit.get("page_url"),
                        "status": license_info["status"],
                        "evidence": license_info["evidence"],
                    })
                continue
            hit["_license_info"] = license_info

            checked += 1
            visual_status = ASSET_UNVERIFIED
            crop_status = CROP_NOT_REQUIRED
            crop_failure = None

            try:
                download_limit = candidate_download_limit(score, hit)
                print(
                    f"Scene {i}: candidate download budget="
                    f"{download_limit / 1024 / 1024:.0f} MB "
                    f"(metadata relevance {score:.2f})."
                )
                download_stream(
                    hit["url"],
                    destination,
                    source=candidate_source,
                    max_bytes=download_limit,
                )

                source_video_info = ffprobe_video_info(destination)
                native_portrait = is_native_portrait_916(
                    source_video_info["width"], source_video_info["height"],
                    aspect_ratio=source_video_info["aspect_ratio"],
                )
                requires_smart_crop = not native_portrait
                if requires_smart_crop and not is_smart_reframe_eligible(
                    source_video_info["width"], source_video_info["height"],
                    source_video_info["aspect_ratio"],
                ):
                    raise RuntimeError(
                        "Downloaded source is neither native 9:16 nor a supported landscape "
                        "source for content-aware reframing: "
                        f"{source_video_info['width']}x{source_video_info['height']} "
                        f"(aspect {source_video_info['aspect_ratio']:.4f})."
                    )
                hit["_source_video_info"] = source_video_info
                scene_analytics.record_download(True)

                # MM17: a clip whose black-free material cannot cover the
                # scene - even slowed to the edit engine's floor - would put
                # black frames or stretched footage on screen (run #168,
                # scene 5). MM18: the gate runs before visual verification -
                # it is local blackdetect, so a candidate it must reject
                # never spends vision-provider quota first (run #169, scene
                # 2 was rejected here only after provider calls).
                try:
                    clip_duration = ffprobe_duration(destination)
                except Exception:
                    clip_duration = float(hit.get("duration") or 0.0)
                free_seconds = sum(
                    end - start
                    for start, end in footage_black_free_segments(
                        destination, clip_duration
                    )
                )
                scene_need = estimate_scene_seconds(scene)
                if scene_need > 0 and free_seconds < scene_need * editor.MIN_SHOT_SPEED:
                    black_message = (
                        f"only {free_seconds:.1f}s of black-free material "
                        f"for a ~{scene_need:.1f}s scene"
                    )
                    scene_vision_rejections.append({
                        "source": hit.get("source"),
                        "id": hit.get("id"),
                        "title": hit.get("title"),
                        "query": query,
                        "status": "rejected",
                        "provider": "local black-segment gate",
                        "confidence": None,
                        "reason": black_message,
                    })
                    print(
                        f"Scene {i}: candidate rejected by the black-segment "
                        f"gate ({black_message})."
                    )
                    destination.unlink(missing_ok=True)
                    continue

                if visual_provider_names:
                    candidate_metadata = " | ".join([
                        f"TITLE: {hit.get('title', '')}",
                        f"TAGS: {hit.get('tags', '')}",
                        f"DESCRIPTION: {hit.get('metadata', '')}",
                    ])

                    (
                        visually_relevant,
                        confidence,
                        visual_reason,
                        vision_provider
                    ) = verify_footage_visually(
                        destination,
                        verification_scene_for(query),
                        query,
                        candidate_metadata
                    )
                    scene_analytics.record_visual(bool(visually_relevant))

                    print(
                        f"Scene {i}: visual check {checked}/"
                        f"{min(len(ranked), VISION_CANDIDATE_LIMIT)} "
                        f"via {vision_provider} — "
                        f"{'PASS' if visually_relevant else 'REJECT'} "
                        f"({confidence:.2f}): "
                        f"{visual_reason[:220]}"
                    )

                    if not visually_relevant:
                        scene_vision_rejections.append({
                            "source": hit.get("source"),
                            "id": hit.get("id"),
                            "title": hit.get("title"),
                            "query": query,
                            "status": "rejected",
                            "provider": vision_provider,
                            "confidence": round(float(confidence), 3),
                            "reason": str(visual_reason)[:500],
                        })
                        visual_rejection_feedback.append({
                            "reason": visual_reason,
                            "query": query,
                            "metadata": candidate_metadata[:900],
                        })
                        rejected_context_groups.update(
                            visual_rejection_context_groups(
                                [visual_rejection_feedback[-1]],
                                scene.get("visual_query", ""),
                                scene.get("narration", ""),
                            )
                        )
                        destination.unlink(missing_ok=True)
                        continue

                else:
                    confidence = None
                    vision_provider = "Metadata-only"
                    visual_reason = (
                        "Metadata-only fallback explicitly enabled."
                    )

                # The visual verdict is recorded before any framing work, so a
                # later technical framing failure cannot rewrite it.
                visual_status = (
                    ASSET_VISUAL_VERIFIED if confidence is not None else ASSET_UNVERIFIED
                )


                if requires_smart_crop:
                    if not visual_provider_names:
                        raise RuntimeError(
                            "Landscape footage cannot be reframed without AI crop tracking; "
                            "native 9:16 footage is still required in metadata-only mode."
                        )
                    try:
                        crop_plan = analyze_smart_crop(
                            destination,
                            scene,
                            query,
                            candidate_metadata,
                            source_video_info,
                        )
                        crop_status = ASSET_REFRAME_READY
                    except CropCompositionRejected as exc:
                        # The planner's own visual judgement: the requested content
                        # cannot be framed in 9:16. That is a visual rejection of
                        # this shot, not a technical crop outage.
                        visual_status = ASSET_VISUAL_REJECTED
                        message = str(exc)
                        scene_vision_rejections.append({
                            "source": hit.get("source"),
                            "id": hit.get("id"),
                            "title": hit.get("title"),
                            "query": query,
                            "status": ASSET_VISUAL_REJECTED,
                            "provider": "crop planner",
                            "confidence": None,
                            "reason": message[:500],
                        })
                        visual_rejection_feedback.append({
                            "reason": "Crop composition: " + message,
                            "query": query,
                            "metadata": candidate_metadata[:900],
                        })
                        print(
                            f"Scene {i}: the crop planner judged this composition "
                            f"unframable; rejecting the shot ({message[:220]})."
                        )
                        destination.unlink(missing_ok=True)
                        continue
                    except CropReframeError as exc:
                        crop_status = (
                            ASSET_CROP_FAILED_API
                            if isinstance(exc, CropProviderUnavailable)
                            else ASSET_CROP_INVALID
                        )
                        if not WHOLE_FRAME_FIT_ON_CROP_FAILURE:
                            raise
                        # Verified footage is not thrown away because a framing
                        # request failed. The whole frame still shows every
                        # pixel the verifier accepted, so nothing is cut off.
                        print(
                            f"Scene {i}: framing failed ({crop_status}) after the clip "
                            "had already passed visual verification; keeping the "
                            "verified clip and rendering the whole frame. Detail: "
                            f"{str(exc)[:300]}"
                        )
                        crop_plan = whole_frame_fit_plan(
                            source_video_info,
                            scene.get("visual_query") or query,
                            f"Framing failed ({crop_status}): {str(exc)[:200]}. The "
                            "complete frame is shown, so the verified content stays "
                            "visible.",
                        )
                        crop_plan["framing_fallback_from"] = crop_status
                        crop_failure = {
                            "status": crop_status,
                            "detail": str(exc)[:400],
                            "fallback": WHOLE_FRAME_FIT_MODE,
                        }
                        crop_status = ASSET_REFRAME_READY
                    if crop_plan.get("mode") == WHOLE_FRAME_FIT_MODE:
                        # Nothing is cropped in this layout: the frames the
                        # verifier just accepted are exactly what gets rendered.
                        # Asking again would spend vision quota on the same pixels
                        # for the same question.
                        crop_relevant = True
                        crop_confidence = confidence
                        crop_provider = "whole-frame fit (no crop)"
                        crop_reason = (
                            "The complete frame is rendered, so no verified "
                            "content is cut away."
                        )
                    else:
                        cropped_frames = extract_smart_crop_verification_frames(
                            destination,
                            source_video_info,
                            crop_plan,
                        )
                        (
                            crop_relevant,
                            crop_confidence,
                            crop_reason,
                            crop_provider,
                        ) = verify_footage_visually(
                            destination,
                            verification_scene_for(query),
                            query,
                            candidate_metadata + " | Proposed dynamic crop: " + crop_plan.get("subject", ""),
                            frames_override=cropped_frames,
                        )
                    print(
                        f"Scene {i}: post-crop verification via {crop_provider} — "
                        f"{'PASS' if crop_relevant else 'REJECT'} "
                        f"({crop_confidence:.2f}): {crop_reason[:200]}"
                    )
                    if not crop_relevant:
                        visual_rejection_feedback.append({
                            "reason": "Post-crop verification: " + crop_reason,
                            "query": query,
                            "metadata": candidate_metadata[:900],
                        })
                        destination.unlink(missing_ok=True)
                        continue
                    hit["_smart_crop_plan"] = crop_plan
                    framing_label = (
                        "Whole-frame 9:16 fit (nothing cropped)"
                        if crop_plan.get("mode") == WHOLE_FRAME_FIT_MODE
                        else "Smart 9:16 crop"
                    )
                    visual_reason += (
                        f" | {framing_label} verified via {crop_provider} "
                        f"({crop_confidence:.2f}): {crop_reason[:180]}"
                    )
                    vision_provider = f"{vision_provider} + crop tracker {crop_plan.get('vision_provider', '')}"
                    confidence = min(
                        value for value in (confidence, crop_confidence) if value is not None
                    )

                if best_of_active:
                    # MM27: stash this verified pass and keep looking
                    # until the group's cap, an early-stop pass, or the
                    # end of the candidate list — the group's clip is
                    # the best pass, not the first one.
                    best_of_dir.mkdir(parents=True, exist_ok=True)
                    stash = best_of_dir / f"pass_{len(best_of_passes):02d}.mp4"
                    shutil.copyfile(destination, stash)
                    pass_confidence = float(confidence or 0.0)
                    best_of_passes.append({
                        "selected": (
                            score,
                            hit,
                            query,
                            matched,
                            total,
                            confidence,
                            visual_reason,
                            vision_provider,
                        ),
                        "visual_status": visual_status,
                        "crop_status": crop_status,
                        "crop_failure": crop_failure,
                        "stash": stash,
                        "source": hit.get("source"),
                        "candidate_id": hit.get("id"),
                        "confidence_key": pass_confidence,
                    })
                    print(
                        f"Scene {i}: verified pass "
                        f"{len(best_of_passes)}/{MM20_BEST_OF_CANDIDATE_LIMIT} "
                        f"stashed for best-of "
                        f"({hit.get('source')}:{hit.get('id')} "
                        f"at {pass_confidence:.2f})."
                    )
                    if (
                        pass_confidence >= MM20_BEST_OF_EARLY_STOP_CONFIDENCE
                        or len(best_of_passes) >= MM20_BEST_OF_CANDIDATE_LIMIT
                    ):
                        finalize_best_of()
                        break
                    continue

                selected = (
                    score,
                    hit,
                    query,
                    matched,
                    total,
                    confidence,
                    visual_reason,
                    vision_provider,
                )

                break

            except Exception as exc:
                message = str(exc)
                scene_analytics.record_download(False)

                download_errors.append(
                    f"{hit.get('source')} "
                    f"{hit.get('id')}: {message}"
                )
                scene_vision_rejections.append({
                    "source": hit.get("source"),
                    "id": hit.get("id"),
                    "title": hit.get("title"),
                    "query": query,
                    "status": "failed",
                    "provider": "n/a",
                    "confidence": None,
                    "reason": message[:500],
                })

                print(
                    f"Scene {i}: candidate rejected/skipped "
                    f"({hit.get('source')}): {message[:350]}"
                )

                destination.unlink(missing_ok=True)
                destination.with_name(destination.name + ".part").unlink(missing_ok=True)

                if isinstance(exc, VisionVerificationError):
                    visual_outage = str(message)
                    VISION_OUTAGE_STATE["streak"] += 1
                    VISION_OUTAGE_STATE["detail"] = visual_outage[:400]
                    scene["visual_verification_outage"] = {
                        "policy": VISION_OUTAGE_POLICY,
                        "detail": visual_outage[:600],
                        "candidate": f"{hit.get('source')}:{hit.get('id')}",
                    }
                    if VISION_OUTAGE_POLICY != "isolate_scene":
                        raise RuntimeError(
                            "Visual verification cannot continue after automatic "
                            "provider failover. " + message
                        ) from exc
                    print(
                        f"Scene {i}: every visual verifier failed for this "
                        f"candidate (policy {VISION_OUTAGE_POLICY}); the scene is "
                        "isolated instead of ending the run. An outage never turns "
                        "an unchecked clip into approved footage."
                    )
                    # MM27: passes verified before the outage are real
                    # verdicts; the best of them still wins the group.
                    if best_of_passes:
                        finalize_best_of()
                    break

        reused_from_scene = None

        if selected is None and verified_assets and visual_outage is None:
            print(
                f"Scene {i}: no unique candidate passed; checking previously "
                "verified footage as a last-resort related-scene fallback."
            )

            # Prefer a clip that has not stood in for another scene yet, and
            # refuse one that already did: a film that repeats the same shot is
            # the defect this fallback used to cause.
            # MM26: clips from the immediately neighbouring scene sort
            # LAST — the same clip in two adjacent scenes reads as one
            # repeated scene (the MM25 film showed one jellyfish clip
            # across scenes 3-4). An adjacent clip is therefore used
            # only when no non-adjacent candidate passes, and the scene
            # then records adjacent_reuse_forced for QC.
            reuse_candidates = sorted(
                verified_assets,
                key=lambda asset: (
                    abs(int(asset.get("scene") or 0) - i) == 1,
                    reuse_counts.get(footage_asset_identity(asset), 0),
                ),
            )
            # MM17: a verifier REJECT binds to the clip for this scene. The
            # old loop retried the same clip under the next fallback query
            # until some query/provider combination passed it (run #168:
            # scenes 2 and 6 were both rejected once, then passed on a
            # retry) - one PASS must not outvote a REJECT for the same
            # clip and scene.
            reuse_rejected_ids = set()
            for previous_asset in reuse_candidates:
                if footage_asset_identity(previous_asset) in reuse_rejected_ids:
                    continue
                if not footage_reuse_allowed(
                    previous_asset,
                    reuse_counts,
                    scene_seconds=estimate_scene_seconds(scene),
                    film_reused_scenes=film_reused_scenes,
                ):
                    continue
                previous_hit = previous_asset["hit"]
                previous_path = Path(previous_asset["path"])
                if not previous_path.is_file():
                    continue

                for fallback_query in queries:
                    if not candidate_matches_visual_anchors(
                        previous_hit, fallback_query,
                        primary_query=scene.get("visual_query"),
                    ):
                        continue

                    reuse_score, reuse_matched, reuse_total = relevance_score(
                        previous_hit,
                        fallback_query,
                        scene.get("narration", ""),
                    )
                    if reuse_matched < 1 or reuse_score < 0.28:
                        continue

                    candidate_metadata = " | ".join([
                        str(previous_hit.get("metadata", "")),
                        str(previous_hit.get("tags", "")),
                    ])

                    try:
                        if visual_provider_names:
                            (
                                reuse_relevant,
                                reuse_confidence,
                                reuse_reason,
                                reuse_provider,
                            ) = verify_footage_visually(
                                previous_path,
                                scene,
                                fallback_query,
                                candidate_metadata,
                            )
                            print(
                                f"Scene {i}: reuse check of Scene "
                                f"{previous_asset['scene']} via {reuse_provider} — "
                                f"{'PASS' if reuse_relevant else 'REJECT'} "
                                f"({reuse_confidence:.2f}): {reuse_reason[:180]}"
                            )
                        else:
                            reuse_relevant = True
                            reuse_confidence = None
                            reuse_provider = "Metadata-only"
                            reuse_reason = (
                                "Previously accepted clip; metadata-only reuse "
                                "is permitted by the explicit configuration."
                            )

                    except VisionVerificationError as exc:
                        visual_outage = str(exc)
                        VISION_OUTAGE_STATE["streak"] += 1
                        VISION_OUTAGE_STATE["detail"] = visual_outage[:400]
                        print(
                            f"Scene {i}: visual verification became unavailable "
                            "during the related-scene fallback; stopping the reuse "
                            "check instead of accepting an unchecked clip."
                        )
                        break

                    if not reuse_relevant:
                        # Binding reject: do not retry this clip for this
                        # scene under another fallback query.
                        reuse_rejected_ids.add(footage_asset_identity(previous_asset))
                        break

                    shutil.copyfile(previous_path, destination)
                    selected = (
                        reuse_score,
                        previous_hit,
                        fallback_query,
                        reuse_matched,
                        reuse_total,
                        reuse_confidence,
                        reuse_reason,
                        reuse_provider,
                    )
                    reused_from_scene = previous_asset["scene"]
                    reuse_identity = footage_asset_identity(previous_asset)
                    reuse_counts[reuse_identity] = reuse_counts.get(reuse_identity, 0) + 1
                    film_reused_scenes += 1
                    print(
                        f"Scene {i}: reusing the already verified clip from "
                        f"Scene {reused_from_scene}; visual re-check passed."
                    )
                    break

                if selected is not None or visual_outage:
                    break

        if selected is None:
            reason = build_visual_failure_reason(
                checked=checked,
                ranked_total=len(ranked),
                vision_rejections=scene_vision_rejections,
                license_rejections=scene_license_rejections,
                download_errors=download_errors,
                visual_outage=visual_outage,
                generic_attempted=bool(scene.get("generic_footage_tier_attempted")),
            )

            if ENABLE_CODE_VISUALS:
                # Tahap 4: this scene is isolated instead of ending the run. No
                # footage and no diagram is substituted here; the fallback stage
                # may attach a documented, labelled visual for it.
                scene["visual_status"] = "unavailable"
                scene["visual_failure_reason"] = reason
                scene["visual_type"] = "unavailable"
                if visual_outage:
                    scene["verification_unavailable"] = True
                    VISION_OUTAGE_STATE["scenes"].append(i)
                print(
                    f"Scene {i}: no verified relevant footage ({str(reason)[:200]}). "
                    "The scene is left for the documented code-visual fallback; "
                    "available real footage is never replaced."
                )
                continue

            raise RuntimeError(
                f"Scene {i} could not obtain verified relevant footage. "
                f"{reason} Queries tried: {queries}. "
                "No unrelated footage or diagram will be substituted."
            )

        (
            score,
            hit,
            query,
            matched,
            total,
            vision_confidence,
            vision_reason,
            vision_provider,
        ) = selected

        if query in generic_queries:
            # MM19: disclose the tier on the scene itself. The clip is
            # verified real footage of the subject — it is not a historic
            # depiction, and the credits/QC record must say so.
            scene["generic_footage_tier"] = True
            scene["generic_footage_query"] = query
            vision_reason += (
                " | Accepted under the generic-footage tier: modern "
                "subject footage, used because no historic-specific "
                "depiction passed visual verification."
            )

        identity = (
            f"{hit.get('source')}:{hit.get('id')}"
        )

        # The verifier stack is answering again; a later scene may keep trying.
        VISION_OUTAGE_STATE["streak"] = 0

        used_ids.add(identity)

        selected_tag_sets.append(
            str(
                hit.get("tags")
                or hit.get("metadata")
                or ""
            )
        )

        if reused_from_scene is None:
            verified_assets.append({
                "scene": i,
                "hit": hit,
                "path": str(destination),
            })
        else:
            scene["reused_footage_from_scene"] = reused_from_scene
            if abs(int(reused_from_scene) - i) == 1:
                # MM26: the last-resort fallback had to borrow from the
                # neighbouring scene; QC surfaces this as an honest
                # warning instead of a silent repeat.
                scene["adjacent_reuse_forced"] = True

        scene["media_file"] = str(destination)
        scene["visual_type"] = "footage"
        scene["selected_footage_source"] = hit.get("source")
        scene["selected_footage_tags"] = (
            hit.get("tags")
            or hit.get("metadata", "")
        )
        scene["selected_footage_url"] = hit.get(
            "page_url",
            ""
        )
        # Asset provenance for credits.txt / copyright_report.json.
        scene["source"] = hit.get("source")
        scene["creator"] = hit.get("creator")
        scene["page_url"] = hit.get("page_url", "")
        scene["license"] = hit.get("license", "")
        license_info = hit.get("_license_info") or footage_license.resolve_license(hit)
        scene["license_info"] = license_info
        scene["license_reuse_confirmed"] = bool(license_info.get("reuse_allowed"))
        accepted_signatures.add(footage_identity_signature(hit))
        scene["coverr_attribution"] = str(hit.get("source") or "") == "Coverr"
        scene["source_video_dimensions"] = hit.get("_source_video_info", {})
        scene["output_aspect_ratio"] = "9:16"
        # Stage statuses are recorded separately so a framing problem can never
        # read as a visual rejection (or the other way round).
        scene["visual_status"] = visual_status
        scene["crop_status"] = crop_status
        scene["asset_status"] = ASSET_APPROVED
        if crop_failure:
            scene["crop_failure"] = crop_failure
        smart_crop_plan = hit.get("_smart_crop_plan")
        if smart_crop_plan:
            scene["smart_vertical_reframe"] = smart_crop_plan
        else:
            scene["smart_vertical_reframe"] = {"enabled": False, "reason": "Native 9:16 source."}

        scene["footage_search_retry_count"] = len(adaptive_retry_queries_used)
        scene["footage_search_retry_queries"] = list(adaptive_retry_queries_used)
        scene["footage_visual_rejection_count"] = len(visual_rejection_feedback)
        scene["vision_rejections"] = list(scene_vision_rejections)
        scene["license_rejections"] = list(scene_license_rejections)

        # Keep the exact frames the vision model judged, as audit evidence.
        evidence_dir = OUT / "vision" / f"scene_{i:02d}"
        evidence_frames = []
        if vision_confidence is not None:
            for stale in evidence_dir.glob("*.jpg"):
                stale.unlink(missing_ok=True)
            try:
                extract_vision_frames(destination, frame_count=3, save_dir=evidence_dir)
                evidence_frames = sorted(str(path) for path in evidence_dir.glob("*.jpg"))
            except Exception as exc:
                print(f"Scene {i}: could not store verification frames: {str(exc)[:200]}")

        scene["visual_verification"] = {
            "status": "approved" if vision_confidence is not None else "unverified",
            "visual_status": visual_status,
            "crop_status": crop_status,
            "asset_status": ASSET_APPROVED,
            "crop_failure": crop_failure,
            "method": (
                f"{vision_provider} Vision"
                if vision_confidence is not None
                else "metadata-only fallback (no vision provider configured)"
            ),
            "provider": vision_provider,
            "confidence": vision_confidence,
            "reason": vision_reason,
            "query": query,
            "frames": evidence_frames,
            "frame_count": len(evidence_frames),
            "rejected_candidates": len(scene_vision_rejections),
        }
        if vision_confidence is None:
            print(
                f"WARNING: Scene {i} footage is UNVERIFIED — no AI Vision provider "
                "inspected the downloaded clip. It must not be reported as approved."
            )

        footage_audit.append({
            "scene": i,
            "narration": scene.get("narration", ""),
            "visual_query": scene.get("visual_query", ""),
            "accepted": {
                "source": hit.get("source"),
                "id": hit.get("id"),
                "title": hit.get("title"),
                "page_url": hit.get("page_url", ""),
                "file_url": hit.get("url"),
                "media_file": str(destination),
                "license": license_info,
            },
            "visual_research": scene.get("visual_research", {}),
            "credit": footage_license.credit_record({**scene, "scene": i}),
            "verification": scene["visual_verification"],
            "rejected_candidates": list(scene_vision_rejections),
            "license_rejections": list(scene_license_rejections),
            "queries_tried": list(queries),
            "reused_from_scene": reused_from_scene,
        })

        vision_credit = (
            f" | Visual verification: "
            f"{vision_provider} {vision_confidence:.2f} — "
            f"{vision_reason}"
            if vision_confidence is not None
            else (
                " | Visual verification: disabled "
                "(metadata-only fallback)"
            )
        )

        coverr_attribution = ""
        if str(hit.get("source") or "") == "Coverr":
            coverr_creator_url = str(hit.get("creator_url") or "").strip()
            coverr_attribution = (
                " | Coverr API Demo attribution: "
                f"Video by {hit.get('creator', 'Coverr creator')} on Coverr; "
                "Coverr https://coverr.co"
                + (
                    f" | Creator profile: {coverr_creator_url}"
                    if coverr_creator_url.startswith("https://")
                    else f" | Creator/video source: {hit.get('page_url', '')}"
                )
            )

        credits.append(
            f"Scene {i} | {hit.get('source')} | "
            f"Creator: {hit.get('creator', 'Unknown')} | "
            f"Source: {hit.get('page_url', '')} | "
            f"Metadata relevance: {score:.2f} "
            f"({matched}/{total} query concepts)"
            f"{vision_credit} | "
            f"License: {hit.get('license', 'Check source page')}"
            f"{coverr_attribution}"
            + (
                f" | Last-resort reuse of previously verified Scene {reused_from_scene}"
                if reused_from_scene is not None
                else ""
            )
        )

        print(
            f"Scene {i}: accepted {hit.get('source')} "
            f"metadata={score:.2f}, "
            f"visual confidence="
            f"{vision_confidence if vision_confidence is not None else 'not checked'} — "
            f"{str(hit.get('metadata', ''))[:140]}"
        )

    Path("credits.txt").write_text(
        "\n".join(credits) + "\n",
        encoding="utf-8"
    )

    # MM8 Stage 2: credit data for rendering/output, and the discovery report.
    credit_manifest = footage_license.credits_from_scenes(plan.get("scenes") or [])
    Path("credits.json").write_text(
        json.dumps(credit_manifest, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    discovery_payload = write_discovery_report(discovery_scene_reports)
    PIPELINE_STATE["footage_discovery"] = "footage_discovery.json"
    print(
        "Footage discovery report: "
        f"{discovery_payload['overall']['raw_candidates']} raw candidate(s), "
        f"{discovery_payload['overall']['unique_candidates']} unique, "
        f"{discovery_payload['overall']['downloads']['succeeded']} downloaded, "
        f"{discovery_payload['overall']['visual']['approved']} passed visual review."
        + (
            " Flags: " + ", ".join(discovery_payload["overall"]["flags"]) + "."
            if discovery_payload["overall"]["flags"]
            else ""
        )
    )

    if VISION_ZERO_VERDICTS:
        print(
            "Visual verifiers that rejected candidates with confidence 0.00: "
            + ", ".join(
                f"{route.split('::')[0]}={count}"
                for route, count in sorted(VISION_ZERO_VERDICTS.items())
            )
            + "."
        )

    if VISION_OUTAGE_STATE["scenes"]:
        PIPELINE_STATE["visual_outage"] = {
            "policy": VISION_OUTAGE_POLICY,
            "scenes": list(VISION_OUTAGE_STATE["scenes"]),
            "detail": VISION_OUTAGE_STATE["detail"],
        }
        print(
            "Visual verification outage: scene(s) "
            + ", ".join(str(index) for index in VISION_OUTAGE_STATE["scenes"])
            + " could not be verified because no visual route answered. Those "
            "scenes are left to the documented fallback; no clip was approved "
            "without a verdict. Policy: "
            + VISION_OUTAGE_POLICY
            + "."
        )

    unverified_scenes = [
        entry["scene"] for entry in footage_audit
        if entry["verification"].get("status") != "approved"
    ]
    verification_payload = {
        "schema": "mm7-footage-verification",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "vision_required": VISION_REQUIRED,
        "vision_providers": visual_provider_names,
        "license_required": license_required,
        "scene_count": len(footage_audit),
        "approved_scenes": len(footage_audit) - len(unverified_scenes),
        "unverified_scenes": unverified_scenes,
        "scenes": footage_audit,
        "license_rejections": license_rejections[:80],
        "discovery_report": "footage_discovery.json",
        "credits_manifest": "credits.json",
    }
    Path("footage_verification.json").write_text(
        json.dumps(verification_payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    PIPELINE_STATE["footage_verification"] = "footage_verification.json"
    PIPELINE_STATE["unverified_scenes"] = unverified_scenes
    print(
        f"Footage verification report: {verification_payload['approved_scenes']}/"
        f"{verification_payload['scene_count']} approved by AI Vision, "
        f"{len(license_rejections)} candidate(s) rejected for an unconfirmed licence."
    )

    Path("plan.json").write_text(
        json.dumps(
            plan,
            indent=2,
            ensure_ascii=False
        ),
        encoding="utf-8"
    )


# ============================================================
# VOICEOVER AND SUBTITLES
# ============================================================

def ass_time(seconds):
    ticks = max(
        0,
        int(round(seconds * 100))
    )

    return (
        f"{ticks // 360000}:"
        f"{(ticks // 6000) % 60:02}:"
        f"{(ticks // 100) % 60:02}."
        f"{ticks % 100:02}"
    )



def build_caption_groups(events, max_words=CAPTION_MAX_WORDS, max_chars=CAPTION_MAX_CHARS):
    """Chunk timed words from one sentence; never join adjacent sentences."""
    groups = []
    current = []
    for event in events:
        word = str(event.get("text") or "").strip()
        if not word:
            continue
        candidate_chars = sum(len(str(item.get("text") or "")) for item in current)
        candidate_chars += len(word) + max(0, len(current))
        if current and (len(current) >= max_words or candidate_chars > max_chars):
            groups.append(current)
            current = []
        current.append(event)
    if current:
        groups.append(current)

    # Avoid a dangling one-word caption when the previous phrase can be split evenly.
    if len(groups) > 1 and len(groups[-1]) == 1 and len(groups[-2]) > 3:
        groups[-1].insert(0, groups[-2].pop())
    return groups


def wrap_overlay_text(value, width=24, max_lines=4):
    """Wrap an opening hook without dropping any text at the line limit."""
    clean = re.sub(r"[\r\n\t]+", " ", str(value or ""))
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        return ""

    line_width = max(1, int(width))
    max_lines = max(1, int(max_lines))
    while True:
        wrapped = textwrap.wrap(
            clean,
            width=line_width,
            break_long_words=True,
            break_on_hyphens=False,
        )
        if len(wrapped) <= max_lines:
            break
        # Increase width in small steps until every character fits. This is
        # preferable to silently slicing off the final line of a long hook.
        line_width += max(4, int(len(clean) / max_lines / 8) or 4)
    return "\n".join(wrapped)

def _create_silence(path, duration):
    duration = float(duration)
    if duration <= 0.001:
        return None
    run([
        "ffmpeg", "-y",
        "-f", "lavfi",
        "-i", "anullsrc=r=48000:cl=stereo",
        "-t", f"{duration:.4f}",
        "-c:a", "pcm_s16le",
        str(path),
    ])
    return Path(path)


def _speechify_choose_voice(api_keys):
    """Discover the best calm/deep male voice, rotating catalog keys and pages."""
    if SPEECHIFY_VOICE_NAME:
        # A named narrator is a deliberate choice; the calm/deep scoring must
        # not replace it with a different voice.
        return _speechify_voice_named(SPEECHIFY_VOICE_NAME, api_keys) or SPEECHIFY_VOICE_ID

    if isinstance(api_keys, str):
        api_keys = [api_keys]
    api_keys = [str(key).strip() for key in (api_keys or []) if str(key).strip()]
    url = "https://api.speechify.ai/v1/voices"
    preferred = (SPEECHIFY_DOCUMENTED_VOICE_ID, "george", "henry")

    for key_index, api_key in enumerate(api_keys):
        voices = []
        cursor = None
        seen_cursors = set()
        try:
            # The catalog is cursor-paginated. Read enough pages to avoid
            # selecting a random early result when a better-fit voice is later.
            for page_index in range(8):
                params = {
                    "type": "shared",
                    "locale": LANGUAGE["speechify_locale"],
                    "gender": "male",
                    "model": SPEECHIFY_MODEL,
                    "limit": 200,
                }
                if cursor:
                    params["cursor"] = cursor
                response = requests.get(
                    url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    params=params,
                    timeout=(12, 35),
                )
                if response.status_code >= 400:
                    raise RuntimeError(
                        f"Speechify voice catalog HTTP {response.status_code}: {response.text[:250]}"
                    )
                data = response.json()
                page_voices = data.get("voices", data.get("data", []))
                if isinstance(page_voices, dict):
                    page_voices = page_voices.get("voices", [])
                if isinstance(page_voices, list):
                    voices.extend(v for v in page_voices if isinstance(v, dict))

                next_cursor = data.get("next_cursor") or data.get("nextCursor")
                has_more = bool(data.get("has_more", data.get("hasMore", False)))
                if not has_more or not next_cursor or next_cursor in seen_cursors:
                    break
                seen_cursors.add(next_cursor)
                cursor = next_cursor

            scored = []
            for voice in voices:
                voice_id = str(voice.get("id") or voice.get("voice_id") or "").strip()
                if not voice_id:
                    continue
                tags = voice.get("tags", [])
                if isinstance(tags, list):
                    tags_text = " ".join(str(tag) for tag in tags)
                else:
                    tags_text = str(tags or "")
                descriptor = " ".join([
                    str(voice.get("display_name", "")),
                    str(voice.get("name", "")),
                    str(voice.get("description", "")),
                    tags_text,
                    voice_id,
                ]).lower()
                score = 0
                for term, points in (
                    ("calm", 5), ("deep", 5), ("baritone", 6),
                    ("warm", 2), ("narration", 3), ("documentary", 4),
                    ("authoritative", 2), ("grounded", 2), ("low-pitch", 3),
                ):
                    if term in descriptor:
                        score += points
                staff_rank = voice.get("staff_pick_rank")
                try:
                    staff_bonus = max(0, 3 - int(staff_rank)) if staff_rank is not None else 0
                except (TypeError, ValueError):
                    staff_bonus = 0
                scored.append((score + staff_bonus, voice_id))

            if scored:
                scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
                best_score, best_id = scored[0]
                if best_score > 0:
                    print(
                        f"Speechify selected calm/deep voice profile: {best_id} "
                        f"(catalog key slot {key_index + 1})."
                    )
                    return best_id
                for preferred_id in preferred:
                    if any(voice_id.lower() == preferred_id for _, voice_id in scored):
                        return preferred_id
        except Exception as exc:
            print(
                f"Speechify voice catalog key slot {key_index + 1} unavailable; "
                f"trying the next configured key: {str(exc)[:220]}"
            )
            continue

    # The catalog is unreadable with this credential. Returning an empty string
    # lets the caller fall through to the verified documented voice instead of
    # guessing an id the speech endpoint may reject.
    print(
        "Speechify voice catalog is not readable with the configured credential "
        "(403 insufficient_scope is a token scope limit, not a bad key). Falling "
        "back to the documented shared voice id."
    )
    return ""


# Provider ids published for the narrator names this channel uses. The
# catalogue is the authority when it can be read; these ids are what a key
# without the ``voices`` scope has to try instead.
SPEECHIFY_VOICE_NAME_IDS = {
    "keenan": ("ken",),
}
SPEECHIFY_NAMED_VOICE_IDS = []


def _speechify_name_guesses(name):
    """Spellings of one narrator name that the speech endpoint may accept."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")
    if not slug:
        return []
    guesses = [
        *SPEECHIFY_VOICE_NAME_IDS.get(slug, ()),
        f"{slug}_32",
        slug,
        f"{slug}-simba-english",
    ]
    ordered = []
    for candidate in guesses:
        candidate = str(candidate or "").strip()
        if candidate and candidate not in ordered:
            ordered.append(candidate)
    return ordered


def _speechify_named_voice_ids(api_keys):
    """Voice ids for the configured narrator name, best guess first.

    The catalogue is the authority: when it can be read, the id whose
    display name matches is used. The extra spellings cover the documented
    "<name>_32" ids and the community slug, and are only tried when the
    catalogue cannot be read or rejects the request.
    """
    name = re.sub(r"[^a-z0-9]+", "-", SPEECHIFY_VOICE_NAME.lower()).strip("-")
    if not name:
        return []
    resolved = _speechify_voice_named(SPEECHIFY_VOICE_NAME, api_keys)
    guesses = [resolved, *_speechify_name_guesses(SPEECHIFY_VOICE_NAME)]
    ordered = []
    for candidate in guesses:
        candidate = str(candidate or "").strip()
        if candidate and candidate not in ordered:
            ordered.append(candidate)
    return ordered


def _speechify_voice_named(name, api_keys):
    """Id of the catalogue voice whose display name matches ``name``."""
    target = re.sub(r"[^a-z0-9]+", " ", str(name or "").lower()).strip()
    if not target:
        return ""
    if isinstance(api_keys, str):
        api_keys = [api_keys]
    api_keys = [str(key).strip() for key in (api_keys or []) if str(key).strip()]
    for key_index, api_key in enumerate(api_keys):
        cursor = None
        seen_cursors = set()
        try:
            for _page in range(8):
                params = {
                    "type": "shared",
                    "locale": LANGUAGE["speechify_locale"],
                    "model": SPEECHIFY_MODEL,
                    "limit": 200,
                }
                if cursor:
                    params["cursor"] = cursor
                response = requests.get(
                    "https://api.speechify.ai/v1/voices",
                    headers={"Authorization": f"Bearer {api_key}"},
                    params=params,
                    timeout=(12, 35),
                )
                if response.status_code >= 400:
                    raise RuntimeError(f"HTTP {response.status_code}")
                data = response.json()
                voices = data.get("voices", data.get("data", []))
                if isinstance(voices, dict):
                    voices = voices.get("voices", [])
                for voice in voices if isinstance(voices, list) else []:
                    if not isinstance(voice, dict):
                        continue
                    display = re.sub(
                        r"[^a-z0-9]+", " ", str(
                            voice.get("display_name") or voice.get("name") or ""
                        ).lower()
                    ).strip()
                    voice_id = str(voice.get("id") or voice.get("voice_id") or "").strip()
                    if voice_id and display == target:
                        print(
                            f"Speechify narrator matched by name: {voice_id} "
                            f"({SPEECHIFY_VOICE_NAME})."
                        )
                        return voice_id
                next_cursor = data.get("next_cursor") or data.get("nextCursor")
                has_more = bool(data.get("has_more", data.get("hasMore", False)))
                if not has_more or not next_cursor or next_cursor in seen_cursors:
                    break
                seen_cursors.add(next_cursor)
                cursor = next_cursor
        except Exception as exc:
            print(
                f"Speechify catalogue name lookup failed on key slot {key_index + 1}: "
                f"{str(exc)[:160]}"
            )
            continue
    return ""


def _speechify_voice_candidates(api_keys):
    """Ordered voice ids: the named narrator, pinned secret, catalog, fallback."""
    global SPEECHIFY_NAMED_VOICE_IDS
    named = _speechify_named_voice_ids(api_keys)
    SPEECHIFY_NAMED_VOICE_IDS = list(named)
    candidates = []
    for candidate in (
        *named,
        SPEECHIFY_VOICE_ID,
        _speechify_choose_voice(api_keys),
        SPEECHIFY_DOCUMENTED_VOICE_ID,
    ):
        candidate = str(candidate or "").strip()
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    return candidates


def _speechify_invalid_voice_error(error):
    """True when the error means this voice id is unusable, not the account."""
    match = re.search(r"HTTP (\d{3})", str(error or ""))
    return bool(match and match.group(1) in ("400", "404", "422"))


def _speechify_sentence_ssml(sentence, index, total):
    """Create calm, lower-pitched SSML with gentle variation for narrative emphasis."""
    escaped = html.escape(sentence, quote=False)
    if index == 0:
        rate, pitch = "-3%", "-4%"  # restrained hook, still clear
    elif sentence.rstrip().endswith("?"):
        rate, pitch = "-3%", "-3%"  # lift a question slightly
    elif index == total - 1:
        rate, pitch = "-7%", "-10%"  # grounded final thought
    else:
        rate, pitch = "-6%", "-8%"  # calm, deep documentary baseline
    return (
        "<speak><prosody "
        f'rate="{rate}" pitch="{pitch}"'
        f">{escaped}</prosody></speak>"
    )


def _flatten_speechify_word_marks(value):
    marks = []
    def walk(item):
        if isinstance(item, dict):
            has_timing = (
                item.get("start_time") is not None
                and item.get("end_time") is not None
                and (item.get("value") is not None or item.get("text") is not None)
            )
            if has_timing and str(item.get("type", "word")).lower() in ("word", "token", ""):
                try:
                    start_ms = float(item["start_time"])
                    end_ms = float(item["end_time"])
                    word = str(item.get("value", item.get("text", ""))).strip()
                    if word and end_ms >= start_ms:
                        marks.append({
                            "text": word,
                            "start": max(0.0, start_ms / 1000.0),
                            "duration": max(0.01, (end_ms - start_ms) / 1000.0),
                        })
                except (TypeError, ValueError):
                    pass
            for child in item.values():
                if isinstance(child, (dict, list)):
                    walk(child)
        elif isinstance(item, list):
            for child in item:
                walk(child)
    walk(value)
    marks.sort(key=lambda item: item["start"])
    # Avoid accidental duplicates where an API wraps the same word-mark object twice.
    unique = []
    seen = set()
    for mark in marks:
        identity = (mark["text"], round(mark["start"], 4), round(mark["duration"], 4))
        if identity not in seen:
            seen.add(identity)
            unique.append(mark)
    return unique


def _fallback_sentence_word_marks(sentence, duration):
    words = re.findall(r"\S+", sentence)
    if not words:
        return []
    weights = [max(1, len(re.sub(r"\W", "", word))) for word in words]
    total_weight = float(sum(weights))
    cursor = 0.0
    marks = []
    for word, weight in zip(words, weights):
        span = max(0.035, duration * weight / total_weight)
        marks.append({"text": word, "start": cursor, "duration": span})
        cursor += span
    if marks:
        marks[-1]["duration"] = max(0.035, duration - marks[-1]["start"])
    return marks


def caption_words_for_sentence(sentence, marks, duration):
    """Timed caption words that always spell the spoken sentence exactly.

    Provider word marks are used for timing only. Their text is not a reliable
    caption source: it can drop the closing punctuation, change casing, or
    split/merge a word, which made the burned-in subtitles read differently
    from the narration. The sentence's own words are the caption text; when the
    mark count does not match the sentence, timing is redistributed word by
    word so the subtitle still follows the audio.

    Returns a list of ``{"text", "start", "duration"}`` relative to the
    sentence's own audio start.
    """
    words = re.findall(r"\S+", str(sentence or ""))
    if not words:
        return []
    duration = max(0.05, float(duration or 0.0))
    usable = [mark for mark in (marks or []) if isinstance(mark, dict)]
    if len(usable) != len(words):
        return _fallback_sentence_word_marks(sentence, duration)
    aligned = []
    for word, mark in zip(words, usable):
        try:
            start = float(mark.get("start") or 0.0)
        except (TypeError, ValueError):
            start = 0.0
        try:
            span = float(mark.get("duration") or 0.0)
        except (TypeError, ValueError):
            span = 0.0
        start = min(max(0.0, start), max(0.0, duration - 0.02))
        span = min(max(0.035, span), max(0.035, duration - start))
        aligned.append({"text": word, "start": start, "duration": span})
    return aligned


def _request_speechify_audio(sentence, sentence_index, sentence_total, voice_id, api_keys, active_key_index):
    """Try the current Speechify key, then rotate through remaining keys on quota/auth failures."""
    body = {
        "input": _speechify_sentence_ssml(sentence, sentence_index, sentence_total),
        "voice_id": voice_id,
        "audio_format": "wav",
        "language": LANGUAGE["speechify_locale"],
        "model": SPEECHIFY_MODEL,
    }
    last_error = None
    key_order = list(range(active_key_index, len(api_keys))) + list(range(0, active_key_index))
    tried = set()
    for key_index in key_order:
        if key_index in tried:
            continue
        tried.add(key_index)
        response = requests.post(
            "https://api.speechify.ai/v1/audio/speech",
            headers={
                "Authorization": f"Bearer {api_keys[key_index]}",
                "Content-Type": "application/json",
            },
            json=body,
            timeout=(20, 120),
        )
        _observe_provider_response("Speechify", response, api_key=api_keys[key_index])
        if response.status_code >= 400:
            detail = response.text[:400].replace("\n", " ")
            last_error = RuntimeError(
                f"Speechify key {key_index + 1} HTTP {response.status_code}: {detail}"
            )
            if response.status_code in (402, 429):
                print(
                    f"Speechify account quota/rate limit reached (HTTP {response.status_code}); "
                    "all keys on this account share the same budget. Switching to the VO fallback."
                )
                raise last_error
            if response.status_code in (401, 403) or response.status_code >= 500:
                print(
                    f"Speechify key slot {key_index + 1} unavailable "
                    f"(HTTP {response.status_code}); checking whether another credential works."
                )
                continue
            raise last_error
        try:
            data = response.json()
            audio_data = data.get("audio_data") or data.get("audio")
            if not audio_data:
                raise ValueError("Speechify response contains no audio_data.")
            if isinstance(audio_data, str) and ",base64," in audio_data:
                audio_data = audio_data.split(",base64,", 1)[1]
            audio_bytes = base64.b64decode(audio_data)
            marks = _flatten_speechify_word_marks(data.get("speech_marks", []))
            return audio_bytes, marks, key_index
        except Exception as exc:
            raise RuntimeError(f"Could not decode Speechify audio response: {exc}") from exc
    raise RuntimeError(f"All configured Speechify API keys failed: {last_error}")


def _generate_speechify_parts(sentences):
    global SPEECHIFY_VOICE_USED
    api_keys = SPEECHIFY_KEYS
    if not api_keys:
        raise RuntimeError("SPVO_API/SPEECHIFY_API_KEY is not configured.")
    voice_candidates = _speechify_voice_candidates(api_keys)
    if not voice_candidates:
        raise RuntimeError("Speechify has no usable voice id (no pinned, catalog or documented voice).")
    voice_id = voice_candidates[0]
    SPEECHIFY_VOICE_USED = voice_id
    wav_parts = []
    sentence_word_events = []
    sentence_events = []
    cursor = 0.0
    key_index = 0

    opening = _create_silence(OUT / "opening_silence.wav", OPENING_LEAD)
    if opening:
        wav_parts.append(opening)
        cursor += ffprobe_duration(opening)

    for index, sentence in enumerate(sentences):
        if len(sentence) > 1950:
            raise RuntimeError(
                f"Speechify sentence {index + 1} exceeds the safe 1,950-character request budget."
            )
        if index == 0 and len(voice_candidates) > 1:
            # The first sentence proves the voice id. A rejected id rotates to
            # the next candidate instead of aborting the whole narration.
            last_voice_error = None
            for candidate in voice_candidates:
                try:
                    audio_bytes, word_marks, key_index = _request_speechify_audio(
                        sentence, index, len(sentences), candidate, api_keys, key_index
                    )
                except RuntimeError as exc:
                    if not _speechify_invalid_voice_error(exc):
                        raise
                    print(
                        f"Speechify rejected voice {candidate!r}; trying the next "
                        "configured voice id."
                    )
                    last_voice_error = exc
                    continue
                if candidate != voice_id:
                    print(f"Speechify switched to voice {candidate!r} after a voice-id rejection.")
                if SPEECHIFY_VOICE_NAME and candidate not in SPEECHIFY_NAMED_VOICE_IDS:
                    print(
                        "WARNING: the requested narrator "
                        f"{SPEECHIFY_VOICE_NAME!r} could not be used with this "
                        f"credential, so the voice-over uses {candidate!r}. Set "
                        "SPEECHIFY_VOICE_ID to the exact id from the Speechify "
                        "voice catalogue, or grant the key the voices scope."
                    )
                voice_id = candidate
                SPEECHIFY_VOICE_USED = candidate
                break
            else:
                raise last_voice_error or RuntimeError("Every configured Speechify voice id was rejected.")
        else:
            audio_bytes, word_marks, key_index = _request_speechify_audio(
                sentence, index, len(sentences), voice_id, api_keys, key_index
            )
        raw_path = OUT / f"tts_{index:02d}_speechify_raw.wav"
        wav_path = OUT / f"tts_{index:02d}.wav"
        raw_path.write_bytes(audio_bytes)
        run([
            "ffmpeg", "-y", "-i", str(raw_path),
            "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(wav_path),
        ])
        duration = ffprobe_duration(wav_path)
        if duration <= 0.05:
            raise RuntimeError(f"Speechify returned an empty audio segment for sentence {index + 1}.")
        sentence_start = cursor
        # Caption text always comes from the narration sentence itself; the
        # provider's word marks only say when each word is spoken.
        timed_sentence_words = [
            {
                "text": mark["text"],
                "offset": cursor + mark["start"],
                "duration": mark["duration"],
            }
            for mark in caption_words_for_sentence(sentence, word_marks, duration)
        ]
        sentence_word_events.append(timed_sentence_words)
        wav_parts.append(wav_path)
        cursor += duration
        sentence_events.append({"start": sentence_start, "end": cursor, "text": sentence})
        if index < len(sentences) - 1:
            gap = HOOK_GAP if index == 0 else SENTENCE_GAP
            silence = _create_silence(OUT / f"gap_{index:02d}.wav", gap)
            if silence:
                wav_parts.append(silence)
                cursor += ffprobe_duration(silence)
        print(f"Speechify VO sentence {index + 1}/{len(sentences)} rendered ({duration:.2f}s).")

    return sentence_word_events, sentence_events, wav_parts


def _generate_edge_parts(sentences):
    """Sentence-level Edge TTS fallback, retained for resilience."""
    async def generate():
        sentence_word_events = []
        sentence_events = []
        wav_parts = []
        cursor = 0.0
        opening = _create_silence(OUT / "opening_silence.wav", OPENING_LEAD)
        if opening:
            wav_parts.append(opening)
            cursor += ffprobe_duration(opening)
        for index, sentence in enumerate(sentences):
            rate_values = [BASE_RATE, "-5%", "-3%", "-4%"]
            if VO_RATE_OVERRIDE:
                # Duration-recovery retry: a natural, uniformly slower delivery.
                rate_values = [VO_RATE_OVERRIDE] * len(rate_values)
            pitch_values = [BASE_PITCH, "-2Hz", "-4Hz", "-2Hz"]
            mp3_path = OUT / f"tts_{index:02d}.mp3"
            wav_path = OUT / f"tts_{index:02d}.wav"
            boundaries = []
            communicate = edge_tts.Communicate(
                sentence,
                VOICE,
                rate=rate_values[index % len(rate_values)],
                pitch=pitch_values[index % len(pitch_values)],
                boundary="WordBoundary",
            )
            with open(mp3_path, "wb") as audio_file:
                async for message in communicate.stream():
                    if message["type"] == "audio":
                        audio_file.write(message["data"])
                    elif message["type"] == "WordBoundary":
                        boundaries.append({
                            "text": message["text"],
                            "offset": message["offset"] / 10_000_000,
                            "duration": message["duration"] / 10_000_000,
                        })
            if not mp3_path.exists() or mp3_path.stat().st_size < 1000 or not boundaries:
                raise RuntimeError(f"Edge TTS failed on sentence {index + 1}.")
            run([
                "ffmpeg", "-y", "-i", str(mp3_path),
                "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(wav_path),
            ])
            duration = ffprobe_duration(wav_path)
            sentence_start = cursor
            relative_marks = [
                {
                    "text": str(event.get("text") or ""),
                    "start": float(event.get("offset") or 0.0),
                    "duration": float(event.get("duration") or 0.0),
                }
                for event in boundaries
            ]
            timed_sentence_words = [
                {
                    "text": mark["text"],
                    "offset": cursor + mark["start"],
                    "duration": mark["duration"],
                }
                for mark in caption_words_for_sentence(sentence, relative_marks, duration)
            ]
            sentence_word_events.append(timed_sentence_words)
            wav_parts.append(wav_path)
            cursor += duration
            sentence_events.append({"start": sentence_start, "end": cursor, "text": sentence})
            if index < len(sentences) - 1:
                gap = HOOK_GAP if index == 0 else SENTENCE_GAP
                silence = _create_silence(OUT / f"gap_{index:02d}.wav", gap)
                if silence:
                    wav_parts.append(silence)
                    cursor += ffprobe_duration(silence)
        return sentence_word_events, sentence_events, wav_parts
    return asyncio.run(generate())


def validate_voice_audio(path, duration):
    """Reject silent, near-silent or clipped narration before rendering."""
    loudness = qc_module.probe_loudness(path)
    mean_db = loudness.get("mean_db")
    peak_db = loudness.get("peak_db")
    print(
        f"VO audio check: {float(duration):.2f}s, mean {mean_db} dBFS, "
        f"peak {peak_db} dBFS"
    )
    if float(duration) < 1.0:
        raise RuntimeError("The generated voice-over is shorter than one second.")
    if mean_db is None or mean_db <= -45.0:
        raise RuntimeError(
            "The generated voice-over is effectively silent "
            f"(mean {mean_db} dBFS). Rendering stopped."
        )
    if peak_db is None or peak_db <= -30.0:
        raise RuntimeError(
            "The generated voice-over has no usable level "
            f"(peak {peak_db} dBFS). Rendering stopped."
        )
    if peak_db >= 0.0:
        print(
            "VO audio warning: the raw narration peaks at or above 0 dBFS; the "
            "final mix limiter handles it, but the TTS output is hot."
        )
    return loudness


def _spoken_duration(sentence_events, total_duration):
    """Duration of the narration that is actually spoken.

    ``total_duration`` includes the trailing hold and inter-sentence gaps; the
    end of the last spoken sentence is what the voice-over really delivers, and
    that is what the 70 second rule and the CTA check are measured against.
    """
    if sentence_events:
        try:
            return float(sentence_events[-1]["end"])
        except (KeyError, TypeError, ValueError):
            pass
    return float(total_duration or 0.0)


def needs_duration_extension(spoken_duration):
    """True while the measured narration is still under the format minimum."""
    return float(spoken_duration or 0.0) + 0.05 < MIN_VIDEO_DURATION


def verify_cta_in_voiceover(plan, sentence_events, spoken_duration):
    """Fail unless the playlist CTA is the last thing spoken.

    A CTA that only lives in the plan is not a CTA: the generated voice-over must
    end with it, so the last spoken sentence is checked against the narration
    and its measured end time must sit at the end of the spoken timeline.
    """
    cta = (plan or {}).get("cta") or {}
    cta_text = str(cta.get("text") or "").strip()
    if not cta_text or not script_cta.is_cta_sentence(cta_text):
        raise RuntimeError(
            "The narration has no closing CTA that points at the "
            f"{script_cta.PLAYLIST_NAME!r} playlist, so the voice-over cannot "
            "end with one."
        )
    sentences = split_sentences(str((plan or {}).get("script") or ""))
    if not sentences or not script_cta.is_cta_sentence(sentences[-1]):
        raise RuntimeError(
            "The CTA is not the final sentence of the script; the spoken closing "
            "line must be the call to action."
        )
    if not sentence_events:
        raise RuntimeError("No voice-over sentence timings were produced.")
    # A repeated line means the narration was recorded more than once. That is
    # the audio defect that made the closing CTA sound doubled, so it is a hard
    # failure here rather than a note in the report.
    repeated = script_cta.repeated_sentences(sentences)
    if repeated:
        raise RuntimeError(
            "The narration repeats the same line, so the voice-over would speak "
            "it twice. Repeated line(s): " + " | ".join(repeated[:3])
        )
    cta_count = script_cta.playlist_cta_count(plan["script"])
    if cta_count != 1:
        raise RuntimeError(
            f"The closing playlist CTA appears {cta_count} time(s) in the script; "
            "it must be spoken exactly once."
        )
    spoken_keys = {}
    for event in sentence_events:
        key = script_cta.sentence_key(str(event.get("text") or ""))
        if not key:
            continue
        spoken_keys[key] = spoken_keys.get(key, 0) + 1
    doubled = [key for key, count in spoken_keys.items() if count > 1]
    if doubled:
        raise RuntimeError(
            "The generated voice-over speaks the same sentence twice: "
            + " | ".join(doubled[:3])
        )
    last_event = sentence_events[-1]
    spoken_text = str(last_event.get("text") or "")
    if spoken_text and not script_cta.is_cta_sentence(spoken_text):
        raise RuntimeError(
            "The final spoken sentence is not the CTA "
            f"({spoken_text[:120]!r}); the audio does not end with the playlist "
            "call to action."
        )
    end = float(last_event.get("end") or 0.0)
    if abs(end - float(spoken_duration or 0.0)) > 1.0:
        raise RuntimeError(
            f"The CTA ends at {end:.2f}s but the narration runs to "
            f"{float(spoken_duration):.2f}s; the audio does not end with the CTA."
        )
    result = {"text": cta_text, "end": round(end, 3), "source": cta.get("source")}
    PIPELINE_STATE["cta"] = cta_text
    PIPELINE_STATE["cta_verification"] = result
    print(
        f"CTA verified in the audio: final spoken sentence ends at {end:.2f}s "
        f"(playlist {script_cta.PLAYLIST_NAME})."
    )
    return result


def build_voice_and_subs(script, enforce_minimum=True):
    """Speechify-first calm/deep narration, Edge TTS backup, and duration check.

    When ``enforce_minimum`` is False the measured VO is returned even if it is
    shorter than the format minimum, so the orchestrator can extend the script
    or slow the delivery and regenerate instead of padding with silence.
    """
    sentences = split_sentences(script)
    if not sentences:
        raise RuntimeError("The script contains no speakable sentences.")

    # Clear partial artifacts from a previous failed Speechify attempt.
    for pattern in ("tts_*.wav", "tts_*.mp3", "tts_*_speechify_raw.wav", "gap_*.wav"):
        for stale in OUT.glob(pattern):
            stale.unlink(missing_ok=True)

    allow_fallback = os.getenv("ALLOW_VOICE_FALLBACK", "").strip().lower() in (
        "1", "true", "yes", "on"
    )
    voice_id_used = VOICE
    voice_model_used = "edge-tts"

    if SPEECHIFY_KEYS:
        try:
            sentence_word_events, sentence_events, wav_parts = _generate_speechify_parts(sentences)
            voice_provider = "Speechify"
            voice_id_used = SPEECHIFY_VOICE_USED or SPEECHIFY_VOICE_ID or "catalog-default"
            voice_model_used = SPEECHIFY_MODEL
            print(
                f"Voice-over provider: Speechify (model {SPEECHIFY_MODEL}, "
                f"voice {voice_id_used}, locale {LANGUAGE['speechify_locale']})."
            )
        except Exception as exc:
            # MM7: never substitute another TTS engine silently. A Speechify
            # failure is a production failure unless fallback is explicitly
            # authorised for local development.
            for pattern in ("tts_*.wav", "tts_*.mp3", "tts_*_speechify_raw.wav", "gap_*.wav"):
                for stale in OUT.glob(pattern):
                    stale.unlink(missing_ok=True)
            if not allow_fallback:
                raise RuntimeError(
                    "Speechify voice-over failed and no other provider may be "
                    "substituted automatically. Fix the Speechify credential/"
                    "account error and re-run, or set ALLOW_VOICE_FALLBACK=1 for a "
                    "local test only. Original error: " + str(exc)[:600]
                ) from exc
            print(
                "Speechify could not complete the full narration; "
                f"ALLOW_VOICE_FALLBACK is set, restarting the complete VO with Edge TTS: {str(exc)[:500]}"
            )
            sentence_word_events, sentence_events, wav_parts = _generate_edge_parts(sentences)
            voice_provider = "Edge TTS fallback"
            print(f"Voice-over provider: Edge TTS fallback ({VOICE}); Speechify was not used.")
    else:
        print(
            "SPVO_API / SPEECHIFY_API_KEY is not configured, so Speechify cannot "
            "produce the production voice-over. Add the Speechify API key as a "
            "secret; this run uses the local Edge TTS fallback only."
        )
        sentence_word_events, sentence_events, wav_parts = _generate_edge_parts(sentences)
        voice_provider = "Edge TTS fallback (Speechify not configured)"
        print(f"Voice-over provider: Edge TTS fallback ({VOICE}).")

    ending = _create_silence(OUT / "ending_hold.wav", ENDING_HOLD)
    if ending:
        wav_parts.append(ending)

    total_duration = sum(ffprobe_duration(part) for part in wav_parts)
    spoken_duration = _spoken_duration(sentence_events, total_duration)
    PIPELINE_STATE["voice_narration_duration"] = round(spoken_duration, 3)
    if spoken_duration < MIN_VIDEO_DURATION:
        # MM6: never pad the timeline with silence. The orchestrator extends the
        # script or slows delivery naturally, then regenerates the whole VO.
        print(
            f"VO speaks {spoken_duration:.2f}s of narration, below the "
            f"{MIN_VIDEO_DURATION:.0f}s format minimum. No silence padding is added; "
            "the script/delivery must be adjusted and the VO regenerated."
        )

    concat = OUT / "voice_concat.txt"
    concat.write_text(
        "".join(f"file '{part.resolve()}'\n" for part in wav_parts),
        encoding="utf-8",
    )
    run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat),
        "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", str(OUT / "voiceover.wav"),
    ])
    run([
        "ffmpeg", "-y", "-i", str(OUT / "voiceover.wav"),
        "-c:a", "libmp3lame", "-b:a", "192k", str(OUT / "voiceover.mp3"),
    ])

    # Pre-render audio inspection: a silent or clipped narration must never reach
    # the editing stage just because the TTS request returned bytes.
    validate_voice_audio(OUT / "voiceover.wav", total_duration)

    # Reference-style subtitle block: bold, centred, above the Reels UI zone.
    lines = reference_style.caption_ass_header(CAPTION_STYLE)
    for sentence_group in sentence_word_events:
        for group in build_caption_groups(sentence_group):
            start = group[0]["offset"]
            end = max(group[-1]["offset"] + group[-1]["duration"], start + 0.70)
            phrase = " ".join(str(item["text"]) for item in group)
            phrase = reference_style.format_caption_text(
                phrase, uppercase=CAPTION_STYLE["uppercase"]
            )
            phrase = r"\N".join(textwrap.wrap(
                phrase,
                width=CAPTION_MAX_CHARS,
                break_long_words=False,
                break_on_hyphens=False,
            ))
            phrase = phrase.replace("{", r"\{").replace("}", r"\}")
            lines.append(
                f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Default,,0,0,0,,{phrase}"
            )
    (OUT / "captions.ass").write_text("\n".join(lines), encoding="utf-8")
    Path("timing.json").write_text(
        json.dumps({
            "sentences": sentence_events,
            "total_duration": total_duration,
            "minimum_duration": MIN_VIDEO_DURATION,
            "maximum_duration": None,
            "voice_provider": voice_provider,
            "voice": voice_id_used,
            "voice_model": voice_model_used,
            "language": SCRIPT_LANGUAGE,
            "speechify_used": voice_provider == "Speechify",
        }, indent=2),
        encoding="utf-8",
    )

    # MM7: keep a complete record of the narration audio that was generated, so
    # a later audit can prove which provider/voice/model produced which file.
    voice_manifest = {
        "provider": voice_provider,
        "speechify_used": voice_provider == "Speechify",
        "voice": voice_id_used,
        "model": voice_model_used,
        "language": SCRIPT_LANGUAGE,
        "locale": LANGUAGE.get("speechify_locale") or LANGUAGE.get("edge_voice"),
        "script_sha256": hashlib.sha256(script.encode("utf-8")).hexdigest(),
        "script_words": len(script.split()),
        "narration_duration": round(float(spoken_duration), 3),
        "cta": {
            "text": script_cta.last_sentence(script),
            "spoken_until": round(float(spoken_duration), 3),
            "is_final_sentence": bool(
                script_cta.ends_with_cta(script)
            ),
        },
        "total_duration": round(float(total_duration), 3),
        "audio_files": [str(OUT / "voiceover.wav"), str(OUT / "voiceover.mp3")],
        "sentences": [
            {
                "index": index,
                "start": round(float(event["start"]), 3),
                "duration": round(float(event["end"]) - float(event["start"]), 3),
                "text": sentence,
            }
            for index, (event, sentence) in enumerate(
                zip(sentence_events, sentences), 1
            )
        ],
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    (OUT / "voiceover_manifest.json").write_text(
        json.dumps(voice_manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    PIPELINE_STATE["voice_provider"] = voice_provider
    PIPELINE_STATE["voice"] = voice_id_used
    PIPELINE_STATE["voice_model"] = voice_model_used
    PIPELINE_STATE["language"] = SCRIPT_LANGUAGE
    PIPELINE_STATE["voiceover_manifest"] = str(OUT / "voiceover_manifest.json")
    if enforce_minimum and total_duration + 0.001 < MIN_VIDEO_DURATION:
        raise RuntimeError(
            f"Duration invariant failed: final VO timeline is {total_duration:.3f}s; "
            f"minimum is {MIN_VIDEO_DURATION:.0f}s."
        )
    print(
        f"VO timeline ready: {total_duration:.2f}s "
        f"(minimum {MIN_VIDEO_DURATION:.0f}s; no maximum duration)."
    )
    return sentence_events, total_duration


# ============================================================
# SCENE TIMING
# ============================================================

def scene_durations(
    plan,
    sentence_events,
    total_duration
):
    """Each scene owns the pause after its last sentence."""
    result = []

    for index, scene in enumerate(plan["scenes"]):
        start_i = scene["sentence_start"]
        start = sentence_events[start_i]["start"]

        if index + 1 < len(plan["scenes"]):
            next_start_i = (
                plan["scenes"][index + 1]["sentence_start"]
            )

            end = sentence_events[next_start_i]["start"]

        else:
            end = total_duration

        if end <= start:
            raise RuntimeError(
                "Invalid scene timing generated from sentence map."
            )

        result.append((
            start,
            end,
            end - start
        ))

    first_end = result[0][1]

    result[0] = (
        0.0,
        first_end,
        first_end
    )

    return result


# ============================================================
# VIDEO RENDERING
# ============================================================

# A stock clip often opens or closes on a fade to black. Those frames are not
# picture, and using them paints a black gap into the film (the 2026-11-30 run
# failed QC at 30.0 s because of exactly this).
FOOTAGE_EDGE_GUARD_SECONDS = 0.12


_BLACK_SPAN_CACHE = {}


def footage_black_spans(path, min_duration=0.15):
    """Black stretches inside one source clip, measured with FFmpeg."""
    binary = shutil.which("ffmpeg")
    if not binary or not Path(str(path)).is_file():
        return []
    try:
        stat = Path(str(path)).stat()
        cache_key = (str(path), stat.st_size, int(stat.st_mtime), float(min_duration))
    except OSError:
        cache_key = None
    if cache_key is not None and cache_key in _BLACK_SPAN_CACHE:
        return list(_BLACK_SPAN_CACHE[cache_key])
    result = subprocess.run(
        [binary, "-hide_banner", "-nostats", "-i", str(path),
         "-vf", f"blackdetect=d={min_duration}:pix_th=0.10", "-an", "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    text = (result.stderr or "") + (result.stdout or "")
    spans = [
        (float(start), float(end))
        for start, end in re.findall(
            r"black_start:(\d+(?:\.\d+)?) black_end:(\d+(?:\.\d+)?)", text
        )
    ]
    if cache_key is not None:
        _BLACK_SPAN_CACHE[cache_key] = spans
    return list(spans)


# MM17: trimming black only at the edges (footage_visible_window) is not
# enough - run #168's scene 5 clip was bright at both ends and black in the
# middle. Segments are the complement of the black spans, shrunk by a guard
# on each side so a shot never starts inside a fade, and too-short pieces
# are dropped: a shot cannot live in them anyway.
BLACK_FREE_SEGMENT_GUARD_SECONDS = 0.15
MIN_BLACK_FREE_SEGMENT_SECONDS = 1.2


def footage_black_free_segments(path, duration, min_segment=MIN_BLACK_FREE_SEGMENT_SECONDS):
    """Black-free segments of a clip as ``(start, end)`` pairs.

    The complement of :func:`footage_black_spans` over ``[0, duration]``,
    with ``BLACK_FREE_SEGMENT_GUARD_SECONDS`` trimmed from each side of
    every segment and segments shorter than ``min_segment`` dropped.
    """
    duration = float(duration or 0.0)
    if duration <= 0.0:
        return []
    raw = []
    cursor = 0.0
    for black_start, black_end in sorted(footage_black_spans(path)):
        if black_start > cursor:
            raw.append((cursor, min(float(black_start), duration)))
        cursor = max(cursor, float(black_end))
    if cursor < duration:
        raw.append((cursor, duration))
    segments = []
    for start, end in raw:
        start += BLACK_FREE_SEGMENT_GUARD_SECONDS
        end -= BLACK_FREE_SEGMENT_GUARD_SECONDS
        if end - start >= float(min_segment):
            segments.append((round(start, 3), round(end, 3)))
    return segments


def footage_visible_window(path, source_duration):
    """Where the real picture starts and ends inside a source clip.

    Returns ``(start, end)`` in seconds. A black lead-in is skipped and a black
    tail is cut, so a clip that fades in or out from black can never contribute
    a black frame to the finished film. When the whole clip is black the
    original bounds are returned and the normal fallback handles it.
    """
    duration = float(source_duration or 0.0)
    if duration <= 0.0:
        return 0.0, duration
    start, end = 0.0, duration
    for black_start, black_end in footage_black_spans(path):
        if black_start <= 0.05:
            start = max(start, black_end + FOOTAGE_EDGE_GUARD_SECONDS)
        if black_end >= duration - 0.10:
            end = min(end, black_start - FOOTAGE_EDGE_GUARD_SECONDS)
    if end - start < 0.5:
        return 0.0, duration
    return start, end


def footage_clean_window_clip(source, start, end):
    """Cut the picture-only part of a clip so it can be looped without a fade."""
    clean_dir = OUT / "footage_clean"
    clean_dir.mkdir(parents=True, exist_ok=True)
    destination = clean_dir / f"{Path(str(source)).stem}_{start:.2f}_{end:.2f}.mp4"
    if destination.is_file() and destination.stat().st_size > 0:
        return destination
    run([
        "ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", str(source),
        "-t", f"{max(0.2, end - start):.3f}", "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
        "-pix_fmt", "yuv420p", str(destination),
    ])
    return destination


def render_footage_scene(
    source,
    duration,
    output,
    smart_crop_plan=None,
):
    source_info = ffprobe_video_info(source)
    native_portrait = is_native_portrait_916(
        source_info["width"], source_info["height"],
        aspect_ratio=source_info["aspect_ratio"],
    )

    filter_complex = None
    if native_portrait:
        vf = (
            f"scale={W}:{H}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black,"
            f"fps={FPS},setsar=1,format=yuv420p"
        )
    else:
        if not isinstance(smart_crop_plan, dict):
            raise RuntimeError(
                "Render refused non-native-9:16 footage without a verified AI smart-crop plan."
            )
        plan_mode = smart_crop_plan.get("mode")
        if plan_mode == WHOLE_FRAME_FIT_MODE:
            # The subject was wider than a 9:16 window, so the whole frame is kept:
            # full width scaled to the portrait width, centred on a dark letterbox
            # plate. Not one pixel of the original is cropped away, and nothing
            # unclear is invented to fill the empty space.
            filter_complex = (
                f"color=c={WHOLE_FRAME_BACKGROUND}:s={W}x{H}:r={FPS}[bg];"
                f"[0:v]scale={W}:-2:flags=lanczos[fg];"
                "[bg][fg]overlay=(W-w)/2:(H-h)/2:format=auto,"
                "fps=" + f"{FPS},setsar=1,format=yuv420p[v]"
            )
        elif plan_mode == DYNAMIC_CROP_MODE:
            crop_width, crop_height, x_expression = smart_crop_geometry(source_info, smart_crop_plan)
            vf = (
                f"crop={crop_width}:{crop_height}:x='{x_expression}':y=0:exact=1,"
                f"scale={W}:{H}:flags=lanczos,fps={FPS},setsar=1,format=yuv420p"
            )
        else:
            raise RuntimeError(
                "Render refused a vertical reframing plan it does not understand: "
                f"{plan_mode!r}."
            )

    source_duration = ffprobe_duration(source)
    window_start, window_end = footage_visible_window(source, source_duration)
    render_source = source
    seek_args = []
    if window_start > 0.02 and (window_end - window_start) >= duration + 0.1:
        # Enough picture after the fade: seek into it, no extra encode.
        seek_args = ["-ss", f"{window_start:.3f}"]
        print(
            f"Footage window: skipping a {window_start:.2f}s black lead-in in "
            f"{Path(str(source)).name}."
        )
    elif window_start > 0.02 or window_end < source_duration - 0.05:
        render_source = footage_clean_window_clip(source, window_start, window_end)
        print(
            f"Footage window: using {window_start:.2f}s-{window_end:.2f}s of "
            f"{Path(str(source)).name} (black edges removed)."
        )
    usable_duration = ffprobe_duration(render_source) - (
        float(seek_args[1]) if seek_args else 0.0
    )
    loop_args = ["-stream_loop", "-1"] if usable_duration < duration + 0.1 else []

    video_args = (
        ["-filter_complex", filter_complex, "-map", "[v]"]
        if filter_complex
        else ["-vf", vf]
    )

    cmd = [
        "ffmpeg", "-y", *seek_args, *loop_args, "-i", str(render_source),
        "-t", f"{duration:.3f}", *video_args, "-an",
        "-c:v", "libx264", "-preset", X264_PRESET, "-crf", "20",
        "-r", str(FPS), "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(output),
    ]
    run(cmd)


def code_visual_share(plan):
    """Share of scenes covered by a generated visual instead of real footage."""
    scenes = list((plan or {}).get("scenes") or [])
    generated = sum(1 for scene in scenes if isinstance(scene.get("code_visual"), dict))
    footage = sum(
        1 for scene in scenes
        if not isinstance(scene.get("code_visual"), dict) and scene.get("media_file")
    )
    return {
        "scenes": len(scenes),
        "generated": generated,
        "footage": footage,
        "share": (generated / len(scenes)) if scenes else 0.0,
    }


def footage_outage_scenes():
    """Scenes the footage stage could not examine at all.

    ``isolate_scene`` records every scene whose whole verifier stack failed. A
    scene listed here never had its candidates judged: no clip was approved and
    none was rejected on its merits either.
    """
    outage = PIPELINE_STATE.get("visual_outage") or {}
    scenes = list(outage.get("scenes") or [])
    result = []
    for value in scenes:
        try:
            result.append(int(value))
        except (TypeError, ValueError):
            continue
    return result


def enforce_code_visual_share(plan, max_share=None):
    """Stop a film that has become mostly generated visuals.

    The limit is a policy guard, not a quality guess: a documentary whose scenes
    are mostly diagrams is no longer showing the subject. It does not replace
    footage that qualified, and it never approves an unverified clip.

    A documented verifier outage is the one exception. When every visual route
    is down the footage stage cannot judge a single candidate, so ending the run
    at the last gate delivers nothing at all; the film is assembled and labelled
    as degraded instead, and the share stays in the reported state so the
    quality gate and the next run can see it.
    """
    limit = MAX_CODE_VISUAL_SHARE if max_share is None else float(max_share)
    limit = max(0.0, min(1.0, limit))
    summary = code_visual_share(plan)
    summary["max_share"] = limit
    outage_scenes = footage_outage_scenes()
    summary["outage_scenes"] = outage_scenes
    summary["degraded"] = False
    PIPELINE_STATE["code_visual_share"] = summary
    if summary["scenes"] and summary["share"] > limit + 1e-9:
        if outage_scenes:
            summary["degraded"] = True
            summary["degraded_reason"] = (
                "the visual verifier stack was unavailable for scene(s) "
                + ", ".join(str(index) for index in outage_scenes)
            )
            PIPELINE_STATE["code_visual_share"] = summary
            print(
                "Visual mix warning: {generated} of {scenes} scene(s) are "
                "generated visuals ({share:.0%}), above the {limit:.0%} limit, "
                "because {reason}. The film is delivered and marked degraded "
                "instead of being cancelled at the last gate.".format(
                    generated=summary["generated"],
                    scenes=summary["scenes"],
                    share=summary["share"],
                    limit=limit,
                    reason=summary["degraded_reason"],
                )
            )
            return summary
        raise RuntimeError(
            "{generated} of {scenes} scene(s) would be generated visuals "
            "({share:.0%}), above MAX_CODE_VISUAL_SHARE={limit:.0%}. The run stops "
            "instead of shipping a film that is mostly diagrams. Raise "
            "MAX_CODE_VISUAL_SHARE deliberately, or supply topics/footage the "
            "archives can actually match.".format(
                generated=summary["generated"],
                scenes=summary["scenes"],
                share=summary["share"],
                limit=limit,
            )
        )
    return summary


REFERENCE_IMAGES_ENABLED = os.getenv(
    "REFERENCE_IMAGES_ENABLED", "true"
).strip().lower() not in ("0", "false", "no", "off")


def render_reference_image_scene(scene, duration, output):
    """Render a credited still as a slow cinematic push-in.

    The picture is never cropped (the whole frame is shown on the dark plate),
    and the move is a gentle zoom, so a table or a caption inside the source
    image stays readable for the whole scene.
    """
    source = Path(str(scene.get("media_file") or ""))
    if not source.is_file():
        raise RuntimeError(f"Reference image is missing: {source}")
    zoom = "min(1.0+0.0009*on,1.08)"
    filter_complex = (
        f"color=c={WHOLE_FRAME_BACKGROUND}:s={W}x{H}:r={FPS}[bg];"
        f"[0:v]scale={W}:{H}:force_original_aspect_ratio=decrease:flags=lanczos,"
        f"zoompan=z='{zoom}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
        f"d=1:s={W}x{H}:fps={FPS}[fg];"
        "[bg][fg]overlay=(W-w)/2:(H-h)/2:format=auto,"
        f"fps={FPS},setsar=1,format=yuv420p[v]"
    )
    cmd = [
        "ffmpeg", "-y", "-loop", "1", "-i", str(source),
        "-t", f"{float(duration) + 0.35:.3f}",
        "-filter_complex", filter_complex, "-map", "[v]", "-an",
        "-c:v", "libx264", "-preset", X264_PRESET, "-crf", "20",
        "-r", str(FPS), "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(output),
    ]
    run(cmd)
    return output


def _record_reference_image_verifications(plan, records):
    """Fold accepted reference stills into footage_verification.json.

    The footage stage wrote that report before the reference-image stage
    ran, so a scene whose only visual is an accepted still has no entry
    there at all (run #171 scene 6). Without an entry the report's
    approved/unverified counts understate the film. A failure here must
    never break the render, so every step is guarded.
    """
    try:
        path = Path("footage_verification.json")
        if not path.is_file():
            return
        payload = json.loads(path.read_text(encoding="utf-8"))
        scenes = payload.get("scenes")
        if not isinstance(scenes, list):
            return
        plan_scenes = list((plan or {}).get("scenes") or [])
        for record in records or []:
            try:
                index = int(record.get("scene"))
            except (TypeError, ValueError):
                continue
            if not 1 <= index <= len(plan_scenes):
                continue
            scene = plan_scenes[index - 1]
            verification = scene.get("visual_verification") or {}
            if verification.get("status") != "approved":
                continue
            license_info = scene.get("license_info") or {}
            entry = {
                "scene": index,
                "narration": scene.get("narration", ""),
                "visual_query": scene.get("visual_query", ""),
                "accepted": {
                    "source": record.get("source"),
                    "id": record.get("title"),
                    "title": record.get("title"),
                    "page_url": record.get("page_url", ""),
                    "file_url": record.get("image_url", ""),
                    "media_file": scene.get("media_file", ""),
                    "license": license_info,
                },
                "visual_research": scene.get("visual_research", {}),
                "credit": footage_license.credit_record({**scene, "scene": index}),
                "verification": verification,
                "rejected_candidates": [],
                "license_rejections": [],
                "queries_tried": [scene.get("visual_query", "")],
                "reference_image": True,
            }
            existing = next(
                (
                    item for item in scenes
                    if isinstance(item, dict) and item.get("scene") == index
                ),
                None,
            )
            if existing is not None:
                scenes[scenes.index(existing)] = entry
            else:
                scenes.append(entry)
        payload["unverified_scenes"] = [
            item["scene"] for item in scenes
            if isinstance(item, dict)
            and (item.get("verification") or {}).get("status") != "approved"
        ]
        payload["approved_scenes"] = len(scenes) - len(payload["unverified_scenes"])
        path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    except Exception as exc:
        print(f"Reference image verification report warning: {str(exc)[:200]}")


def attach_reference_images(plan, limit_per_scene=4):
    """Give scenes that would be a generated diagram a real, credited picture.

    A still from an open-licence archive beats an invented infographic: the
    viewer sees the actual map, table or photograph the narration is about. The
    picture is verified with the same vision check as footage, so an unrelated
    image can never slip in, and the scene keeps its generated visual when no
    picture passes.
    """
    if not REFERENCE_IMAGES_ENABLED:
        return {"attached": 0, "checked": 0}
    scenes = list((plan or {}).get("scenes") or [])
    attached = 0
    checked = 0
    manifest = []
    for index, scene in enumerate(scenes, 1):
        if scene.get("media_file") or not isinstance(scene.get("code_visual"), dict):
            continue
        queries = []
        for value in (
            scene.get("visual_query"),
            *(scene.get("visual_queries") or [])[:2],
            (scene.get("code_visual") or {}).get("title"),
        ):
            text = strip_camera_directives(value)
            if text and text not in queries:
                queries.append(text)
        if not queries:
            continue
        try:
            candidates = reference_media.find_reference_images(queries, limit=limit_per_scene + 2)
        except Exception as exc:
            print(f"Scene {index}: reference image search failed ({str(exc)[:200]}).")
            continue
        if not candidates:
            print(f"Scene {index}: no licensed reference image matched; keeping the generated visual.")
            continue
        accepted = None
        for entry in candidates[:limit_per_scene]:
            checked += 1
            destination = OUT / "reference" / f"scene_{index:02d}{reference_media.extension_for(entry)}"
            try:
                reference_media.download_image(entry, destination)
                data = Path(destination).read_bytes()
                relevant, confidence, reason, provider = verify_footage_visually(
                    destination,
                    {**scene, "visual_query": queries[0]},
                    queries[0],
                    f"{entry.get('title')} | {entry.get('description')} | {entry.get('license')}",
                    frames_override=[data, data],
                )
            except VisionVerificationError as exc:
                print(
                    f"Scene {index}: reference image verification unavailable "
                    f"({str(exc)[:200]}); keeping the generated visual."
                )
                break
            except Exception as exc:
                print(f"Scene {index}: reference image rejected ({str(exc)[:200]}).")
                continue
            if relevant and confidence is not None and confidence >= VISION_MIN_CONFIDENCE:
                print(
                    f"Scene {index}: reference image accepted via {provider} "
                    f"({confidence:.2f}) — {reference_media.attribution(entry)[:140]}"
                )
                accepted = (entry, destination, confidence, reason, provider)
                break
            print(
                f"Scene {index}: reference image rejected ({confidence}): "
                f"{str(reason)[:160]}"
            )
        if not accepted:
            continue
        entry, destination, confidence, reason, provider = accepted
        record = reference_media.manifest_entry(entry, destination.relative_to(OUT))
        record.update({
            "scene": index,
            "confidence": confidence,
            "verification_reason": str(reason)[:400],
            "vision_provider": provider,
        })
        manifest.append(record)
        scene.pop("code_visual", None)
        scene.pop("code_visual_documentation", None)
        scene["media_file"] = str(destination)
        scene["visual_type"] = "reference_image"
        scene["reference_image"] = record
        scene["visual_status"] = "reference_image"
        scene["visual_reason"] = (
            f"Licensed reference image verified via {provider} ({confidence:.2f}): "
            f"{reference_media.attribution(entry)}"
        )
        scene["credit"] = reference_media.attribution(entry)
        # MM19: a vision-accepted still is verified footage, not an
        # unverified fallback. Record the verdict and the licence on the
        # scene in the same shape the footage stage uses, so QC (which reads
        # plan.json) counts it. Run #171 scene 6 was accepted at 0.93 with
        # a confirmed CC BY 2.0 licence, yet QC listed it unverified and
        # unconfirmed because these records were never written.
        license_info = footage_license.resolve_license({
            **entry,
            "url": entry.get("image_url") or entry.get("image_fallback_url") or "",
        })
        scene["license_info"] = license_info
        scene["license_reuse_confirmed"] = bool(license_info.get("reuse_allowed"))
        scene["visual_verification"] = {
            "status": "approved",
            "visual_status": "reference_image",
            "method": f"{provider} Vision",
            "provider": provider,
            "confidence": confidence,
            "reason": str(reason)[:400],
            "query": queries[0] if queries else "",
            "frames": [],
            "frame_count": 0,
            "rejected_candidates": 0,
        }
        attached += 1
    if manifest:
        try:
            reference_media.write_manifest(manifest, str(OUT / "reference_images.json"))
        except Exception as exc:
            print(f"Reference image manifest warning: {str(exc)[:200]}")
    if attached:
        # MM19: plan.json was last written at the end of the footage stage,
        # before this stage ran — so QC never saw the accepted still at all
        # (run #171: plan.json scene 6 still said visual_type unavailable).
        # Rewrite it now, and refresh footage_verification.json the same
        # way, so both reports agree the still is verified and licensed.
        try:
            Path("plan.json").write_text(
                json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        except Exception as exc:
            print(f"Reference image plan.json warning: {str(exc)[:200]}")
        _record_reference_image_verifications(plan, manifest)
    if attached:
        print(f"Reference images: {attached} scene(s) now use a credited still instead of a diagram.")
    return {"attached": attached, "checked": checked}


def ensure_every_scene_has_a_visual_source(plan):
    """Tahap 4: every scene must have footage or a documented code visual."""
    uncovered = [
        index for index, scene in enumerate((plan or {}).get("scenes") or [], 1)
        if not scene.get("media_file") and not scene.get("code_visual")
    ]
    if uncovered:
        raise RuntimeError(
            "Scenes {} have neither approved footage nor a permitted code visual. "
            "The run stops before rendering instead of shipping a blank or "
            "unrelated scene.".format(uncovered)
        )
    return True


def render_code_visual_scene(scene, duration, output):
    """Render a documented, deterministic code visual for a scene without footage."""
    spec = scene.get("code_visual")
    if not isinstance(spec, dict):
        raise RuntimeError(
            "Scene has no code visual specification; rendering stopped instead of "
            "substituting an unrelated visual."
        )
    record = scene.get("code_visual_documentation") or {}
    missing = code_visuals.documentation_errors(record)
    if missing:
        raise RuntimeError(
            "Refusing to render an undocumented code visual; missing documentation: "
            + ", ".join(missing)
        )
    if record.get("illustrative") and not record.get("disclosure"):
        raise RuntimeError(
            "Refusing to render an illustrative visual without an on-screen disclosure."
        )
    code_visuals.render_scene_video(
        spec,
        output,
        duration,
        fps=FPS,
        width=W,
        height=H,
        preset=X264_PRESET,
        crf="20",
        log=lambda message: print(message),
    )
    return output


# MM31: per-kind SFX levels relative to the stem master gain. The MM17
# in-scene whoosh (and its -7 dB constant) is gone: whooshes mark scene
# transitions only. Chapter hits and the closing sting are punctuation,
# so they sit below the transition whoosh; the riser sits below the hook
# impact it leans into.
SFX_RISER_GAIN_DB = -4.0
SFX_CHAPTER_HIT_GAIN_DB = -7.0
SFX_STING_GAIN_DB = -5.0


def sfx_event_list(total_duration, scene_starts, chapter_starts=None,
                   closing_start=None, fact_starts=None):
    """The typed SFX event list for a film (MM31 sound design grammar).

    Pure and side-effect free so the grammar is unit-testable: a short
    riser leans into the hook impact at 0.55s, a whoosh marks SCENE
    transitions only (MM17 put a quieter whoosh on every in-scene cut as
    well; the sound design spec reserves whooshes for major transitions,
    and a whoosh every four seconds reads as noise, not design), a soft
    sub hit sits under each chapter title, and a gentle sting closes the
    film on the sources card. ``shot_starts`` is deliberately no longer
    an input. Times are seconds; gains are relative dB under the stem's
    master SFX_GAIN_DB, which itself sits under the voice.

    MM32: Fase B has no chapters anymore (user order); its soft sub hit
    moved to the FACT POPS — one ``fact_hit`` per pop, at the pop's
    moment. ``chapter_starts`` remains for monolith plans that still
    carry chapters; a Fase B plan never does.
    """
    total = float(total_duration)

    def _clean(starts):
        cleaned = []
        for start in starts or []:
            try:
                value = float(start)
            except (TypeError, ValueError):
                continue
            if 0.0 <= value < total:
                cleaned.append(round(value, 3))
        return cleaned

    events = []
    hook_at = 0.55
    riser_duration = 0.5
    events.append({
        "kind": "riser", "at": round(hook_at - riser_duration, 3),
        "gain_db": SFX_RISER_GAIN_DB,
    })
    events.append({"kind": "impact", "at": hook_at, "gain_db": 0.0})
    for start in _clean(list(scene_starts or [])[1:]):
        events.append({"kind": "whoosh", "at": start, "gain_db": 0.0})
    for start in _clean(chapter_starts):
        events.append({
            "kind": "chapter_hit", "at": start,
            "gain_db": SFX_CHAPTER_HIT_GAIN_DB,
        })
    for start in _clean(fact_starts):
        events.append({
            "kind": "fact_hit", "at": start,
            "gain_db": SFX_CHAPTER_HIT_GAIN_DB,
        })
    closing = _clean([closing_start])
    if closing:
        events.append({
            "kind": "sting", "at": closing[0],
            "gain_db": SFX_STING_GAIN_DB,
        })
    events.sort(key=lambda event: (event["at"], event["kind"]))
    return events


def build_sfx_track(total_duration, scene_starts, shot_starts=None,
                    chapter_starts=None, closing_start=None,
                    fact_starts=None):
    """Mix the locally synthesised SFX stem for :func:`sfx_event_list`.

    ``shot_starts`` is accepted for call compatibility and ignored: MM31
    removed the in-scene whoosh (see :func:`sfx_event_list`). The events
    actually mixed are recorded on PIPELINE_STATE and written to
    ``sfx_events.json`` so the produce/QC reports count real events
    instead of a plausible-looking list reconstructed afterwards.

    Returns the path of the SFX stem, or None when sound design is disabled or
    FFmpeg's synthesis filters are unavailable.
    """
    if not SFX_ENABLED or not reference_style.music_bed_available():
        return None

    sources = {
        "whoosh": reference_style.build_whoosh(
            OUT / "sfx_whoosh.wav", run_command=run
        ),
        "impact": reference_style.build_impact(
            OUT / "sfx_impact.wav", run_command=run
        ),
        "riser": reference_style.build_riser(
            OUT / "sfx_riser.wav", run_command=run
        ),
        "chapter_hit": reference_style.build_sub_hit(
            OUT / "sfx_chapter_hit.wav", run_command=run
        ),
        "fact_hit": reference_style.build_sub_hit(
            OUT / "sfx_fact_hit.wav", run_command=run
        ),
        "sting": reference_style.build_sting(
            OUT / "sfx_sting.wav", run_command=run
        ),
    }
    events = sfx_event_list(
        total_duration, scene_starts,
        chapter_starts=chapter_starts, closing_start=closing_start,
        fact_starts=fact_starts,
    )

    inputs = []
    labels = []
    graph = []
    for index, event in enumerate(events):
        inputs.append(["-i", str(sources[event["kind"]])])
        delay_ms = int(round(event["at"] * 1000))
        chain = f"[{index}:a]adelay={delay_ms}|{delay_ms}"
        if event["gain_db"]:
            chain += f",volume={event['gain_db']:.1f}dB"
        graph.append(chain + f"[s{index}]")
        labels.append(f"[s{index}]")
    graph.append(
        "".join(labels)
        + f"amix=inputs={len(labels)}:normalize=0,"
        # apad keeps the stem exactly as long as the video; otherwise amix
        # would end at the last whoosh and shorten the final mix.
        + f"volume={SFX_GAIN_DB}dB,apad,aresample=48000[out]"
    )

    output = OUT / "sfx_track.wav"
    command = ["ffmpeg", "-y"]
    for pair in inputs:
        command.extend(pair)
    command += [
        "-filter_complex", ";".join(graph),
        "-map", "[out]",
        "-t", f"{float(total_duration):.3f}",
        "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le",
        str(output),
    ]
    run(command)
    PIPELINE_STATE["sfx_events"] = events
    try:
        (OUT / "sfx_events.json").write_text(
            json.dumps(events, indent=2), encoding="utf-8"
        )
    except OSError:
        pass
    return output


def edit_probe(path):
    """Probe one source for the edit engine (a video clip or a still image)."""
    info = ffprobe_video_info(path)
    try:
        duration = ffprobe_duration(path)
    except Exception:
        duration = 0.0
    window = (0.0, duration)
    segments = None
    if duration > 0.8:
        # Skip a black fade-in/out so no shot opens on empty picture.
        window = footage_visible_window(path, duration)
        # MM17: also hand the editor the clip's black-free segments, so a
        # shot is never placed in a black stretch in the middle of a clip.
        segments = footage_black_free_segments(path, duration)
    result = {
        "duration": duration,
        "width": info["width"],
        "height": info["height"],
        "aspect_ratio": info["aspect_ratio"],
        "window": window,
    }
    if segments is not None:
        result["segments"] = segments
    return result


def _assert_no_black_gap(path, label):
    """MM17 fail-fast: a black stretch >= 0.5 s fails here, not at final QC.

    Run #168 rendered for 43 minutes before QC reported the black frames in
    scene 5. Checking each edited segment (and the picture master) with the
    same blackdetect the QC gate uses turns that into an immediate, located
    failure.
    """
    spans_found = [
        (start, end) for start, end in footage_black_spans(path)
        if end - start >= 0.5
    ]
    if spans_found:
        detail = ", ".join(
            f"{start:.2f}-{end:.2f}s" for start, end in spans_found[:4]
        )
        raise RuntimeError(
            f"{label} contains black stretch(es) over 0.5s: {detail}. "
            "Failing now instead of at the final quality gate."
        )


def render_cinematic_edit(plan, spans, total_duration, sentence_events=None,
                          shot_seconds=None):
    """Cut every scene into moving shots and cross-fade them into one film.

    The narration still owns the timeline: a scene starts exactly at its
    sentence time, the shots inside it are hard cuts, and only scene changes
    overlap. The returned picture master is handed to the existing subtitle and
    audio mix pass, so timing, captions and loudness are unchanged.
    """
    # MM17: in-scene cuts snap to sentence boundaries, so the picture changes
    # when the narration changes sentence. Bounds are relative to each
    # scene's own start; a scene's first sentence starts the scene itself
    # and is not an internal cut point.
    sentence_bounds = {}
    if sentence_events:
        for scene_index, span in enumerate(spans, 1):
            scene_start, scene_end = float(span[0]), float(span[1])
            bounds = sorted({
                round(float(event.get("start") or 0.0) - scene_start, 3)
                for event in sentence_events
                if scene_start + 0.05 < float(event.get("start") or 0.0) < scene_end - 0.05
            })
            if bounds:
                sentence_bounds[scene_index] = bounds
    edit_plan = editor.plan_shots(
        plan,
        spans,
        probe=edit_probe,
        fps=FPS,
        width=W,
        height=H,
        shot_seconds=EDIT_SHOT_SECONDS if shot_seconds is None
        else float(shot_seconds),
        transition=EDIT_TRANSITION_SECONDS,
        sentence_bounds=sentence_bounds,
    )
    editor.write_edit_plan(edit_plan, OUT / "edit_plan.json")
    summary = edit_plan["summary"]
    PIPELINE_STATE["edit"] = summary
    print(
        f"Edit plan: {summary['shots']} shot(s) across {summary['scenes']} scene(s), "
        f"{summary['cuts']} in-scene cut(s), {summary['crossfades']} cross-fade(s), "
        f"{summary['slow_motion_shots']} slowed shot(s), "
        f"{summary['fit_fill_shots']} whole-picture shot(s)."
    )
    reused = [
        row for row in edit_plan["scene_rows"] if row.get("reused_from_scene")
    ]
    if reused:
        print(
            "Edit plan: reused clip in scene(s) "
            + ", ".join(
                f"{row['scene']} (from scene {row['reused_from_scene']})"
                for row in reused
            )
            + "; each starts on a different part of the clip with a different move."
        )

    segment_files = []
    for row in edit_plan["scene_rows"]:
        scene_index = int(row["scene"])
        scene = plan["scenes"][scene_index - 1]
        shots = [
            shot for shot in edit_plan["shots"] if shot["scene"] == scene_index
        ]
        shot_files = []
        for shot in shots:
            output = OUT / f"shot_{scene_index:02d}_{shot['shot_in_scene']:02d}.mp4"
            if shot["kind"] == "code_visual":
                render_code_visual_scene(scene, shot["duration"], output)
            elif shot["kind"] == "reference_image":
                editor.render_still_shot(
                    shot,
                    output,
                    width=W,
                    height=H,
                    fps=FPS,
                    preset=X264_PRESET,
                    crf="20",
                    blur_sigma=WHOLE_FRAME_FIT_BLUR_SIGMA,
                    run_command=run,
                )
            else:
                editor.render_footage_shot(
                    shot,
                    output,
                    width=W,
                    height=H,
                    fps=FPS,
                    preset=X264_PRESET,
                    crf="20",
                    blur_sigma=WHOLE_FRAME_FIT_BLUR_SIGMA,
                    run_command=run,
                )
            shot_files.append(output)
        segment = OUT / f"segment_{scene_index:02d}.mp4"
        editor.concat_clips(
            shot_files,
            segment,
            run_command=run,
            width=W,
            height=H,
            fps=FPS,
            preset=X264_PRESET,
            crf="20",
        )
        _assert_no_black_gap(segment, f"Scene {scene_index} edit segment")
        segment_files.append(segment)
        moves = ", ".join(shot["motion"] for shot in shots)
        print(
            f"Scene {scene_index}/{len(edit_plan['scene_rows'])} edited: "
            f"{len(shots)} shot(s), {row['visual_seconds']:.2f}s ({moves})."
        )

    base = OUT / "video_base.mp4"
    editor.assemble_film(
        segment_files,
        editor.scene_visual_durations(edit_plan),
        base,
        total_duration=total_duration,
        transition=EDIT_TRANSITION_SECONDS,
        fps=FPS,
        preset=X264_PRESET,
        crf="18",
        grade=True,
        run_command=run,
    )
    _assert_no_black_gap(base, "Picture master")
    # MM31 COLOR GRADING: record that the defined creative look was
    # applied to the picture master, so the produce and QC reports carry
    # the grade as a measured fact instead of an assumption.
    PIPELINE_STATE["grade_applied"] = True
    PIPELINE_STATE["grade_look"] = dict(editor.GRADE_LOOK)
    # The SFX pass needs every cut time, not only scene changes: most cuts
    # in an edited film happen inside scenes.
    PIPELINE_STATE["edit_shot_starts"] = [
        float(shot["start"]) for shot in edit_plan["shots"]
    ]
    print(
        f"Picture master assembled with {len(segment_files)} edited scene(s) and "
        "one shared grade; no black bars and no clip played twice from the same "
        "frame."
    )
    return base


def render_straight_cuts(plan, spans):
    """Legacy one-clip-per-scene renderer, kept as a documented opt-out.

    ``CINEMATIC_EDIT=0`` uses this path to compare against the edited
    version; the default pipeline uses render_cinematic_edit().
    """
    segment_files = []

    for i, (scene, (_, _, duration)) in enumerate(
        zip(plan["scenes"], spans),
        1
    ):
        duration = max(0.8, duration)

        output = OUT / f"segment_{i:02d}.mp4"
        source = scene.get("media_file")

        if source and Path(source).exists():
            render_footage_scene(
                source,
                duration,
                output,
                smart_crop_plan=scene.get("smart_vertical_reframe")
                if isinstance(scene.get("smart_vertical_reframe"), dict)
                and scene.get("smart_vertical_reframe", {}).get("mode")
                in (DYNAMIC_CROP_MODE, WHOLE_FRAME_FIT_MODE)
                else None,
            )

        elif scene.get("visual_type") == "reference_image" and scene.get("media_file"):
            print(
                f"Scene {i}: rendering the credited reference image "
                f"({str((scene.get('reference_image') or {}).get('source') or 'open archive')})."
            )
            render_reference_image_scene(scene, duration, output)

        elif isinstance(scene.get("code_visual"), dict):
            # Tahap 4: only a scene that finished footage discovery without an
            # approved clip may be explained by a documented code visual.
            code_visual_type = str((scene.get("code_visual") or {}).get("visual_type") or "visual")
            print(
                f"Scene {i}: no approved footage; rendering documented code visual "
                f"({code_visual_type})."
            )
            render_code_visual_scene(scene, duration, output)

        elif source and not Path(source).exists():
            raise RuntimeError(
                f"Scene {i} points at footage that is missing on disk ({source}). "
                "Rendering stopped instead of silently replacing a verified clip."
            )

        else:
            raise RuntimeError(
                f"Scene {i} has no approved real-world footage. "
                "Rendering stopped rather than substituting a diagram "
                "or unrelated visual."
            )

        segment_files.append(output)

        print(
            f"Scene {i}/8 rendered: {duration:.2f}s"
        )

    concat = OUT / "video_concat.txt"

    concat.write_text(
        "".join(
            f"file '{p.resolve()}'\n"
            for p in segment_files
        ),
        encoding="utf-8"
    )

    base = OUT / "video_base.mp4"

    run([
        "ffmpeg", "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(concat),
        "-c", "copy",
        str(base)
    ])
    return base


def render(plan, sentence_events, total_duration, min_duration=None,
           shot_seconds=None):
    # min_duration defaults to the monolith format floor. Fase B (MM20)
    # passes its own floor: the operator approved the script verbatim, so
    # its length is an editorial choice, not a format violation.
    floor = MIN_VIDEO_DURATION if min_duration is None else float(min_duration)
    if float(total_duration) + 0.001 < floor:
        raise RuntimeError(
            f"Refusing to render a video shorter than {floor:.0f}s."
        )
    # There is deliberately no upper-duration guard: use the complete VO timeline.
    spans = scene_durations(
        plan,
        sentence_events,
        total_duration
    )

    if CINEMATIC_EDIT:
        base = render_cinematic_edit(
            plan, spans, total_duration, sentence_events=sentence_events,
            shot_seconds=shot_seconds,
        )
    else:
        base = render_straight_cuts(plan, spans)

    final = Path("documentary.mp4")

    music_file = None
    if MUSIC_BED_ENABLED:
        try:
            music_file = reference_style.build_music_bed(
                total_duration, OUT / "music_bed.wav", run_command=run
            )
            print(
                f"Music bed ready ({total_duration:.1f}s, original FFmpeg synthesis; "
                "its mix gain is set relative to the narration level below)."
            )
        except Exception as exc:
            print(f"Music bed synthesis failed; continuing with narration only: {exc}")
            music_file = None

    sfx_file = None
    if SFX_ENABLED:
        try:
            # MM31: chapter hits land on the chapter title starts (the
            # same sentence starts the overlays use) and the closing
            # sting on the plan's closing-cue time when one was set.
            chapter_starts = []
            for chapter in plan.get("chapters") or []:
                try:
                    chapter_index = int(chapter.get("sentence")) - 1
                except (TypeError, ValueError, AttributeError):
                    continue
                if 0 <= chapter_index < len(sentence_events):
                    chapter_starts.append(
                        float(sentence_events[chapter_index]["start"])
                    )
            closing_cue = (plan.get("sfx_cues") or {}).get("closing_start")
            # MM32: Fase B plans carry fact pops instead of chapters;
            # each pop gets the soft sub hit at its own moment.
            fact_starts = [
                float(pop["at"])
                for pop in plan.get("fact_pops") or []
                if isinstance(pop, dict) and pop.get("at") is not None
            ]
            sfx_file = build_sfx_track(
                total_duration,
                [span[0] for span in spans],
                shot_starts=PIPELINE_STATE.get("edit_shot_starts"),
                chapter_starts=chapter_starts,
                closing_start=closing_cue,
                fact_starts=fact_starts,
            )
        except Exception as exc:
            print(f"Sound design synthesis failed; continuing without it: {exc}")
            sfx_file = None

    # The opening hook is an ASS event, not drawtext: libass is required for the
    # subtitles anyway and the bundled fonts guarantee identical typography.
    # MM32: a Fase B plan whose captions already carry the KINETIC hook
    # events (produce appended them and flagged the plan) must not get
    # the static block on top — the two hooks would print the same
    # question twice in two grammars.
    hook_text = re.sub(r"\s+", " ", str(plan.get("hook") or "")).strip()
    if hook_text and not (plan.get("mm20") or {}).get("kinetic_hook"):
        reference_style.append_hook_caption(
            OUT / "captions.ass", hook_text, CAPTION_STYLE
        )

    # MM33 Bagian D: set the music and SFX mix gains RELATIVE to the
    # measured narration level — music at 20% of VO, accent SFX (the
    # stem's peak is its loudest accent event) at 50% below VO. The
    # sidechain ducker still dips the bed under speech; in voice-free
    # windows the bed sits at the computed ratio, which is what QC
    # measures. Unmeasurable levels fall back to the old constants.
    vo_level_db = measure_audio_level_db(OUT / "voiceover.wav")
    music_gain_db = MUSIC_GAIN_DB
    if music_file and vo_level_db is not None:
        bed_level_db = measure_audio_level_db(music_file)
        if bed_level_db is not None:
            music_gain_db = round(
                vo_level_db + ratio_to_db(MUSIC_VO_RATIO) - bed_level_db, 2
            )
    sfx_gain_db = 0.0
    if sfx_file and vo_level_db is not None:
        sfx_peak_db = measure_audio_level_db(sfx_file, peak=True)
        if sfx_peak_db is not None:
            sfx_gain_db = round(
                vo_level_db + ratio_to_db(SFX_ACCENT_VO_RATIO) - sfx_peak_db,
                2,
            )
    PIPELINE_STATE["audio_relative"] = {
        "vo_level_db": vo_level_db,
        "music_gain_db": music_gain_db,
        "music_target_ratio": MUSIC_VO_RATIO,
        "sfx_gain_db": sfx_gain_db,
        "sfx_target_ratio": SFX_ACCENT_VO_RATIO,
    }
    print(
        f"Relative audio: VO {vo_level_db} dBFS; music gain "
        f"{music_gain_db:+.2f} dB (target 20% of VO); SFX gain "
        f"{sfx_gain_db:+.2f} dB (accents at 50% below VO)."
    )

    fonts_dir = Path(__file__).with_name("fonts")
    captions_path = str((OUT / "captions.ass").resolve()).replace(":", r"\:")
    fonts_arg = ""
    if fonts_dir.is_dir():
        fonts_arg = ":fontsdir=" + str(fonts_dir).replace(":", r"\:")

    inputs = ["-i", str(base), "-i", str(OUT / "voiceover.wav")]
    # Cinematic bookends: a short fade up from black and a slower fade out at the
    # end, so the film opens and closes instead of cutting in and out.
    assembled_duration = max(0.0, ffprobe_duration(base))
    fade_in_seconds = qc_module.FADE_IN_SECONDS
    fade_out_seconds = qc_module.FADE_OUT_SECONDS
    fade_out_start = max(0.0, assembled_duration - fade_out_seconds)
    graph_parts = [
        "[0:v]subtitles=" + captions_path + fonts_arg
        + f",fade=t=in:st=0:d={fade_in_seconds:.2f}"
        + f",fade=t=out:st={fade_out_start:.2f}:d={fade_out_seconds:.2f}[v]",
        "[1:a]highpass=f=65,lowpass=f=15000,"
        "acompressor=threshold=-22dB:ratio=2.5:attack=15:release=220:makeup=1.1"
        + ("[vo0]" if music_file else "[vo]"),
    ]
    music_index = None
    sfx_index = None
    if music_file:
        music_index = len(inputs) // 2
        inputs += ["-i", str(music_file)]
        # The narration feeds both the mix and the ducker, so it must be split.
        graph_parts.append("[vo0]asplit=2[vo][vosc]")
        graph_parts.append(
            f"[{music_index}:a]volume={music_gain_db:.2f}dB[mus]"
        )
        graph_parts.append(
            "[mus][vosc]sidechaincompress=threshold=0.032:ratio=8:"
            "attack=12:release=320:makeup=1[musduck]"
        )
        graph_parts.append(
            "[vo][musduck]amix=inputs=2:duration=first:normalize=0[mixed]"
        )
        mix_label = "[mixed]"
    else:
        mix_label = "[vo]"

    if sfx_file:
        sfx_index = len(inputs) // 2
        inputs += ["-i", str(sfx_file)]
        graph_parts.append(
            f"[{sfx_index}:a]volume={sfx_gain_db:.2f}dB[sfxg]"
        )
        graph_parts.append(
            f"{mix_label}[sfxg]amix=inputs=2:duration=first:normalize=0[mixedsfx]"
        )
        mix_label = "[mixedsfx]"

    # Loudness normalisation runs before the limiter so the delivered peak is
    # controlled after gain changes (previous order could re-introduce peaks).
    graph_parts.append(
        f"{mix_label}loudnorm=I=-14:TP=-1.5:LRA=9,"
        "alimiter=limit=0.95,aresample=48000[a]"
    )

    run([
        "ffmpeg", "-y",
        *inputs,
        "-filter_complex", ";".join(graph_parts),
        "-map", "[v]",
        "-map", "[a]",
        "-t", f"{total_duration:.3f}",
        "-c:v", "libx264",
        "-preset", X264_PRESET,
        "-crf", X264_CRF,
        "-pix_fmt", "yuv420p",
        "-r", str(FPS),
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", "48000",
        "-ac", "2",
        "-movflags", "+faststart",
        str(final)
    ])
    PIPELINE_STATE["music_bed"] = bool(music_file)
    PIPELINE_STATE["sound_design"] = bool(sfx_file)

    final_duration = ffprobe_duration(final)
    if final_duration + 0.15 < floor:
        raise RuntimeError(
            f"Rendered file is only {final_duration:.2f}s; "
            f"the required minimum is {floor:.0f}s."
        )
    if final_duration + 0.20 < total_duration:
        raise RuntimeError(
            f"Rendered video ({final_duration:.2f}s) ended before the complete "
            f"voice-over timeline ({total_duration:.2f}s)."
        )
    print(
        f"Final video: {final}; duration {final_duration:.2f}s "
        f"(complete VO timeline {total_duration:.2f}s; no upper limit)."
    )


# ============================================================
# MAIN
# ============================================================

def _write_json_report(path, payload):
    try:
        Path(path).write_text(
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception as report_error:
        print(f"Could not write diagnostic report {path}: {report_error}")


def start_pipeline_stage(name):
    PIPELINE_STATE["status"] = "running"
    PIPELINE_STATE["current_stage"] = name
    PIPELINE_STATE["stages"].append({
        "name": name,
        "status": "running",
        "started_at_epoch": time.time(),
    })
    _write_json_report("stage_report.json", PIPELINE_STATE)
    print(f"Pipeline stage started: {name}")


def finish_pipeline_stage():
    if PIPELINE_STATE["stages"]:
        stage = PIPELINE_STATE["stages"][-1]
        stage["status"] = "completed"
        stage["finished_at_epoch"] = time.time()
        stage["duration_seconds"] = round(
            stage["finished_at_epoch"] - stage["started_at_epoch"], 2
        )
    _write_json_report("stage_report.json", PIPELINE_STATE)


def write_failure_diagnostics(exc):
    PIPELINE_STATE["status"] = "failed"
    if PIPELINE_STATE.get("stages"):
        active_stage = PIPELINE_STATE["stages"][-1]
        if active_stage.get("status") == "running":
            active_stage["status"] = "failed"
            active_stage["finished_at_epoch"] = time.time()
            active_stage["failure_type"] = type(exc).__name__
            active_stage["failure_message"] = str(exc)
    failure = {
        "status": "failed",
        "current_stage": PIPELINE_STATE.get("current_stage", "unknown"),
        "error_type": type(exc).__name__,
        "error_message": str(exc),
        "traceback": traceback.format_exc(),
        "finished_at_epoch": time.time(),
        "configuration": {
            "project_release": "MM6",
            "visual_verification_required": VISION_REQUIRED,
            "groq_keys_configured": len(GROQ_KEYS),
            "openrouter_keys_configured": len(OPENROUTER_KEYS),
            "gemini_keys_configured": len(GEMINI_KEYS),
            "cloudflare_key_pairs_configured": len(CLOUDFLARE_CREDENTIALS),
            "speechify_keys_configured": len(SPEECHIFY_KEYS),
            "pixabay_key_configured": bool(PIXABAY_KEY),
            "release": "MM6",
            "source_priority": list(FOOTAGE_SOURCE_PRIORITY),
            "footage_source_requests": dict(FOOTAGE_SOURCE_REQUEST_COUNTS),
            "footage_source_cooldowns_seconds": {
                source: int(footage_source_cooldown_remaining(source))
                for source in FOOTAGE_SOURCE_PRIORITY
                if footage_source_cooldown_remaining(source) > 0
            },
            # Why a visual/crop route was unavailable, without any credential.
            "quota_capacity": QUOTA_ROUTER.capacity_report(),
            "quota_circuits": QUOTA_ROUTER.circuit_status(),
            "visual_readiness": PIPELINE_STATE.get("visual_readiness"),
            "visual_outage": PIPELINE_STATE.get("visual_outage"),
            "visual_outage_policy": VISION_OUTAGE_POLICY,
            "max_code_visual_share": MAX_CODE_VISUAL_SHARE,
            "code_visual_share": PIPELINE_STATE.get("code_visual_share"),
            "visual_zero_verdicts": dict(VISION_ZERO_VERDICTS),
            "frame_image_limits": dict(VISION_IMAGES_PER_REQUEST),
            "job_route_budgets": {
                job: job_route_budget(job) for job in PRODUCTION_JOB_BUDGETS
            },
        },
    }
    PIPELINE_STATE["failure"] = {
        "error_type": type(exc).__name__,
        "error_message": str(exc),
        "finished_at_epoch": failure["finished_at_epoch"],
    }
    _write_json_report("failure_report.json", failure)
    _write_json_report("stage_report.json", PIPELINE_STATE)


class _TeeStream:
    """Write console output to both the Actions log and output/pipeline.log."""
    def __init__(self, *streams):
        self.streams = streams

    def write(self, value):
        for stream in self.streams:
            stream.write(value)
            stream.flush()
        return len(value)

    def flush(self):
        for stream in self.streams:
            stream.flush()

    def isatty(self):
        return False


def cleanup_generated_markdown():
    """Remove generated upgrade/validation Markdown anywhere in the repo.

    Deliberately preserves README.md, SCRIPTWRITER_MASTER_PROMPT.md, and all
    unrelated documentation. Runs from the actual project root, not cwd.
    """
    root = Path(__file__).resolve().parent
    removed = []
    for directory, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in {
            ".git", ".venv", "venv", "node_modules", "__pycache__"
        }]
        for filename in filenames:
            lower = filename.lower()
            if not lower.endswith(".md"):
                continue
            is_upgrade_note = "upgrade" in lower
            is_validation_report = "validation" in lower and "report" in lower
            if not (is_upgrade_note or is_validation_report):
                continue
            path = Path(directory) / filename
            try:
                path.unlink()
                removed.append(str(path.relative_to(root)))
            except OSError as exc:
                print(f"Markdown cleanup could not remove {path.name}: {exc}")
    if removed:
        print("Markdown cleanup removed: " + ", ".join(removed))
    else:
        print("Markdown cleanup: no generated upgrade/validation files found.")
    return removed


def validate_runtime_config():
    if not (GROQ_KEYS or OPENROUTER_KEYS or GEMINI_KEYS or CLOUDFLARE_CREDENTIALS):
        raise RuntimeError(
            "Missing AI provider credentials. Add one or more Groq, OpenRouter, "
            "Gemini, or Cloudflare AI token/account pairs as GitHub Actions secrets."
        )
    if not TOPIC:
        raise RuntimeError("Enter a topic in the Run workflow form.")


def main():
    global VO_RATE_OVERRIDE
    cleanup_generated_markdown()
    validate_runtime_config()
    # Check visual service readiness before spending text quota on research,
    # script and fact-checking. A route that is already known to be unavailable
    # is reported here, not after the whole script has been written.
    # Fail before research, script and fact-checking when every verifier is
    # already known to be unusable: those stages cost minutes and text quota, and
    # the footage stage cannot proceed without a verdict.
    _readiness = visual_readiness_preflight(
        "production start",
        fail_closed=VISION_REQUIRED,
        probe=VISUAL_READINESS_PROBE,
    )
    if not _readiness["usable_routes"]:
        print(
            "WARNING: no visual route is usable at production start; the footage "
            "stage will stop with a resumable status instead of skipping visual "
            "verification unless quota recovers during this run."
        )

    start_pipeline_stage("research")
    print(f"1/8 Researching credible sources for: {TOPIC}")
    research_data = research_module.research_topic(TOPIC)
    research_module.write_research_files(research_data)
    for warning in research_data.get("warnings") or []:
        print(f"Research warning: {warning}")
    print(
        f"Research complete: {research_data['verified_source_count']} "
        f"source article(s) stored in research.json."
    )
    finish_pipeline_stage()

    start_pipeline_stage("documentary_plan_generation")
    print("2/8 Generating documentary plan from the research material...")
    plan = gemini_plan(TOPIC, research_brief=research_data.get("brief"))
    finish_pipeline_stage()

    start_pipeline_stage("fact_checking")
    print("3/8 Fact-checking claims against the research material...")
    verification = fact_check_plan(plan, research_data)
    research_module.write_research_files(research_data, verification)
    plan["fact_check"] = {
        "overall": verification["overall"],
        "checked": verification.get("checked", 0),
        "supported": verification.get("supported", 0),
        "unsupported": verification.get("unsupported", 0),
        "contradicted": verification.get("contradicted", 0),
        "claim_source": verification.get("claim_source"),
    }
    Path("plan.json").write_text(
        json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(
        f"Fact check stored in fact_check.json "
        f"(overall {verification['overall']}, "
        f"{verification.get('checked', 0)} claim(s) checked)."
    )
    finish_pipeline_stage()

    # Tahap 3: centralized scene manifest (single source of truth).
    try:
        _scene_manifest = scene_manifest.create_scene_manifest(plan, project_id=TOPIC, output_dir=str(OUT))
        for _manifest_name in ("scene_manifest.json", "production_manifest.json", "manifest.json"):
            scene_manifest.save_scene_manifest(_scene_manifest, OUT / _manifest_name)
        PIPELINE_STATE["scene_manifest"] = str(OUT / "scene_manifest.json")
    except Exception as _manifest_exc:
        print(f"Scene manifest initialization warning: {str(_manifest_exc)[:300]}")

    # MM7 pipeline order: the voice-over is produced from the verified script
    # *before* footage discovery, so visual search follows the narration that
    # will actually be spoken, and rendering only starts once both exist.
    start_pipeline_stage("voiceover_and_subtitle_generation")
    print("4/8 Generating the verified voice-over and subtitles...")
    sentence_events, total_duration = build_voice_and_subs(
        plan["script"], enforce_minimum=False
    )

    # MM7.5: there is no word minimum or maximum. The narration is judged only by
    # the voice-over it actually produces: extend the script with sourced detail,
    # speak it again, and measure the new audio until the spoken timeline reaches
    # MIN_VIDEO_DURATION.
    spoken_duration = _spoken_duration(sentence_events, total_duration)
    attempts = 0
    while needs_duration_extension(spoken_duration) and attempts < 4:
        attempts += 1
        print(
            f"Voice-over speaks {spoken_duration:.2f}s of narration; extending the "
            f"script (attempt {attempts}/4) instead of padding with silence."
        )
        try:
            # Estimate how much more script the measured rate needs. It is an
            # estimate only: the next voice-over is what decides.
            spoken_words = max(1, len(str(plan.get("script") or "").split()))
            words_per_second = spoken_words / max(0.5, spoken_duration)
            needed_words = int(
                math.ceil(MIN_VIDEO_DURATION * words_per_second * 1.08)
            )
            print(
                f"Duration planning: {spoken_duration:.2f}s for {spoken_words} words "
                f"({words_per_second:.2f} words/s); about {needed_words} words are "
                "needed at this rate (no word limit is enforced)."
            )
            plan = extend_plan_for_duration(
                plan, research_data.get("brief"), target_words=needed_words
            )
        except Exception as exc:
            print(f"Script extension unavailable: {str(exc)[:300]}")
            break
        Path("plan.json").write_text(
            json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        # The deepened wording can introduce new claims: verify it again before
        # it is spoken and rendered.
        try:
            verification = fact_check_plan(plan, research_data)
            research_module.write_research_files(research_data, verification)
            plan["fact_check"] = {
                "overall": verification["overall"],
                "checked": verification.get("checked", 0),
                "supported": verification.get("supported", 0),
                "unsupported": verification.get("unsupported", 0),
                "contradicted": verification.get("contradicted", 0),
                "claim_source": verification.get("claim_source"),
            }
        except Exception as exc:
            print(f"Re-verification of the extended script failed: {str(exc)[:400]}")
            raise
        sentence_events, total_duration = build_voice_and_subs(
            plan["script"], enforce_minimum=False
        )
        spoken_duration = _spoken_duration(sentence_events, total_duration)

    if needs_duration_extension(spoken_duration):
        print(
            "Duration recovery: trying a slower but still natural delivery pace "
            f"({os.getenv('TTS_RATE_RECOVERY', '-12%')})."
        )
        VO_RATE_OVERRIDE = os.getenv("TTS_RATE_RECOVERY", "-12%").strip() or "-12%"
        sentence_events, total_duration = build_voice_and_subs(
            plan["script"], enforce_minimum=False
        )
        spoken_duration = _spoken_duration(sentence_events, total_duration)

    if needs_duration_extension(spoken_duration):
        raise RuntimeError(
            f"Voice-over speaks {spoken_duration:.2f}s after script extension and a "
            f"natural slower delivery; the format requires at least "
            f"{MIN_VIDEO_DURATION:.0f}s of narration. The run is stopped rather than "
            "padding the timeline with silence or empty footage."
        )
    verify_cta_in_voiceover(plan, sentence_events, spoken_duration)
    print(
        f"Voice-over verified: {spoken_duration:.2f}s of narration "
        f"(minimum {MIN_VIDEO_DURATION:.0f}s), ending with the spoken CTA: "
        f"{plan['cta']['text']}"
    )
    finish_pipeline_stage()

    start_pipeline_stage("footage_search_download_and_visual_verification")
    print("5/8 Searching, downloading and visually verifying footage...")
    fetch_footage(plan)
    finish_pipeline_stage()

    # Tahap 4: a scene that finished footage discovery without an approved clip
    # may be explained by a documented code-generated visual. Available real
    # footage is never replaced, and every generated visual is labelled.
    _fallback_summary = {"scenes": 0, "tiers": {}, "code_visuals": 0, "footage_scenes": 0}
    try:
        _visual_spans = scene_durations(plan, sentence_events, total_duration)
        _fallback_plans = visual_fallback.apply_fallbacks(
            plan,
            [span[2] for span in _visual_spans],
            enabled=ENABLE_CODE_VISUALS,
            allow_reconstruction=ALLOW_RECONSTRUCTION_VISUALS,
            fps=FPS,
            width=W,
            height=H,
        )
        visual_fallback.write_visual_plan(_fallback_plans, "visual_plan.json")
        _fallback_summary = visual_fallback.visual_plan_summary(_fallback_plans)
        PIPELINE_STATE["visual_plan"] = _fallback_summary
        print(
            "Visual plan: {} scene(s) covered by footage, {} documented code "
            "visual(s).".format(
                _fallback_summary["footage_scenes"], _fallback_summary["code_visuals"]
            )
        )
    except Exception as _visual_exc:
        print(f"Code visual planning warning: {str(_visual_exc)[:300]}")

    # A scene that would be an invented diagram first gets a real, credited
    # picture from an open-licence archive: the viewer sees the actual map, table
    # or photograph instead of an unclear generated visual.
    try:
        attach_reference_images(plan)
    except Exception as _reference_exc:
        print(f"Reference image stage warning: {str(_reference_exc)[:300]}")

    ensure_every_scene_has_a_visual_source(plan)
    _share = enforce_code_visual_share(plan)
    print(
        "Visual mix: {footage} scene(s) with real footage, {generated} documented "
        "code visual(s) ({share:.0%} of {scenes}; limit {limit:.0%}){degraded}.".format(
            footage=_share["footage"], generated=_share["generated"],
            share=_share["share"], scenes=_share["scenes"],
            limit=_share["max_share"],
            degraded=" — DEGRADED: " + _share["degraded_reason"]
            if _share.get("degraded") else "",
        )
    )

    # Tahap 3: sync footage results into the centralized manifest.
    try:
        for _manifest_name in ("scene_manifest.json", "production_manifest.json", "manifest.json"):
            _manifest_path = OUT / _manifest_name
            if _manifest_path.exists():
                _sm = scene_manifest.load_scene_manifest(_manifest_path)
            else:
                _sm = scene_manifest.create_scene_manifest(plan, project_id=TOPIC, output_dir=str(OUT))
            _sm.sync_from_plan(plan, stage="footage_search_download_and_visual_verification")
            for _i, _scene in enumerate(plan.get("scenes") or [], 1):
                _record = _sm.scene(_i)
                if _record is None:
                    continue
                if _scene.get("media_file") or _scene.get("code_visual"):
                    _sm.set_status(_record["scene_id"], scene_manifest.STATUS_APPROVED)
                elif _scene.get("visual_status") in ("failed", "rejected"):
                    _sm.set_status(_record["scene_id"], "needs_replacement", last_error=str(_scene.get("visual_status")))
            scene_manifest.save_scene_manifest(_sm, _manifest_path)
    except Exception as _manifest_exc:
        print(f"Scene manifest footage sync warning: {str(_manifest_exc)[:300]}")

    start_pipeline_stage("video_rendering")
    print("6/8 Editing scenes, mixing audio and rendering...")
    render(plan, sentence_events, total_duration)
    finish_pipeline_stage()

    # Tahap 3: mark rendered scenes in the centralized manifest.
    try:
        for _manifest_name in ("scene_manifest.json", "production_manifest.json", "manifest.json"):
            _manifest_path = OUT / _manifest_name
            if not _manifest_path.exists():
                continue
            _sm = scene_manifest.load_scene_manifest(_manifest_path)
            _sm.sync_from_plan(plan, stage="video_rendering")
            for _i, _scene in enumerate(plan.get("scenes") or [], 1):
                _record = _sm.scene(_i)
                if _record is not None and (_scene.get("media_file") or _scene.get("code_visual")):
                    _sm.set_status(_record["scene_id"], scene_manifest.STATUS_RENDERED)
            scene_manifest.save_scene_manifest(_sm, _manifest_path)
    except Exception as _manifest_exc:
        print(f"Scene manifest render sync warning: {str(_manifest_exc)[:300]}")

    # Tahap 4: one centralized timeline for footage, code visuals, voice-over,
    # subtitles, music, sound effects, transitions and scene durations.
    _timeline = None
    try:
        _timeline_spans = scene_durations(plan, sentence_events, total_duration)
        _sfx_events = []
        if SFX_ENABLED and PIPELINE_STATE.get("sound_design"):
            _sfx_events = [{"kind": "impact", "at": 0.55}] + [
                {"kind": "whoosh", "at": span[0]} for span in _timeline_spans[1:]
            ]
        _timeline = timeline_module.build_timeline(
            plan,
            _timeline_spans,
            sentence_events,
            total_duration,
            fps=FPS,
            width=W,
            height=H,
            captions_path=OUT / "captions.ass",
            music={"path": OUT / "music_bed.wav", "gain_db": MUSIC_GAIN_DB}
            if PIPELINE_STATE.get("music_bed")
            else None,
            sfx={"path": OUT / "sfx_track.wav", "events": _sfx_events},
            transition="crossfade" if CINEMATIC_EDIT else "cut",
            output_dir=str(OUT),
        )
        timeline_module.save_timeline(_timeline, "timeline.json")
        _timeline_summary = timeline_module.timeline_summary(_timeline)
        PIPELINE_STATE["timeline"] = _timeline_summary
        for _problem in _timeline_summary.get("problems") or []:
            print(f"Timeline warning: {_problem}")
        print(
            "Timeline: {duration:.2f}s, {scenes} scene(s) ({code} code visual(s)), "
            "{subs} subtitle event(s).".format(
                duration=float(_timeline_summary.get("duration") or 0),
                scenes=_timeline_summary.get("scenes", 0),
                code=_timeline_summary.get("code_visual_scenes", 0),
                subs=_timeline_summary.get("subtitle_events", 0),
            )
        )
    except Exception as _timeline_exc:
        print(f"Timeline build warning: {str(_timeline_exc)[:300]}")

    start_pipeline_stage("quality_control")
    print("7/8 Running final quality control...")
    qc_report = qc_module.run_qc(
        "documentary.mp4", plan, total_duration,
        captions_path=str(OUT / "captions.ass"),
        timeline=_timeline,
        fps=FPS,
        output_dir=str(OUT),
        sample_interval=QC_SAMPLE_INTERVAL_SECONDS,
    )
    qc_module.write_qc_report(qc_report)
    copyright_report = reference_style.build_copyright_report(
        plan,
        SCRIPT_LANGUAGE,
        PIPELINE_STATE.get("voice_provider", "unknown"),
        reference_style.MUSIC_BED_PROVENANCE
        if PIPELINE_STATE.get("music_bed")
        else None,
    )
    reference_style.write_copyright_report(
        "copyright_report.json", copyright_report
    )
    finish_pipeline_stage()

    PIPELINE_STATE["status"] = "completed"
    PIPELINE_STATE["current_stage"] = "complete"
    _write_json_report("stage_report.json", PIPELINE_STATE)
    print(
        "8/8 Production complete: documentary.mp4, plan.json, credits.txt, "
        "timing.json, research.json, fact_check.json, copyright_report.json, "
        "qc_report.json, scene manifest, timeline.json, visual_plan.json and the "
        "QC contact sheets"
    )


def run_with_diagnostics():
    log_path = OUT / "pipeline.log"
    original_stdout = sys.stdout
    original_stderr = sys.stderr

    with log_path.open("w", encoding="utf-8", buffering=1) as log_file:
        sys.stdout = _TeeStream(original_stdout, log_file)
        sys.stderr = _TeeStream(original_stderr, log_file)
        try:
            main()
        except BaseException as exc:
            write_failure_diagnostics(exc)
            traceback.print_exc()
            raise
        finally:
            try:
                cleanup_generated_markdown()
            except Exception as cleanup_exc:
                print(f"Markdown cleanup warning: {cleanup_exc}", file=original_stderr)
            sys.stdout = original_stdout
            sys.stderr = original_stderr


if __name__ == "__main__":
    run_with_diagnostics()

