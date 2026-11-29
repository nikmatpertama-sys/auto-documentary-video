"""MM8 Stage 2: open-internet footage discovery, adapters and analytics.

The pipeline used to treat a stock catalogue as the whole internet. This module
adds the missing discovery layer while keeping a strict boundary between
*discovery* and *acceptance*:

  web search -> source page -> page metadata -> direct media URL
             -> download eligibility -> licence

Nothing here approves a clip. Every candidate that survives an adapter is still
downloaded, checked with ffprobe, licence-checked and reviewed by the visual
model in ``main.py``.

Adapters talk to official, documented endpoints only (Library of Congress JSON,
Openverse API, Google Programmable Search JSON API when the operator configured
it). No CAPTCHA bypass, no HTML scraping of a service that forbids it.
"""

from __future__ import annotations

import html as html_module
import re
from urllib.parse import unquote, urljoin, urlparse

DISCOVERY_STAGES = (
    "web_search",
    "page_fetch",
    "metadata_extract",
    "media_url",
    "download_check",
    "license_check",
)

# How much structural trust a source earns when candidates are otherwise close.
# It never outranks a clearly better visual match; it breaks ties and demotes
# anonymous web pages below public archives.
SOURCE_RELIABILITY = {
    "Library of Congress": 0.97,
    "Internet Archive": 0.95,
    "NASA": 0.95,
    "Wikimedia Commons": 0.93,
    "Openverse": 0.85,
    "Web Search": 0.62,
    "Google Search": 0.60,
    "Coverr": 0.80,
    "Pexels": 0.78,
    "Pixabay": 0.75,
}

FAILURE_CLASSES = (
    "rate_limited",
    "blocked",
    "unauthorized",
    "unavailable",
    "empty",
    "invalid_payload",
    "network",
    "unknown",
)

_VIDEO_EXTENSIONS = (".mp4", ".m4v", ".mov", ".webm", ".ogv")
_VIDEO_MIME = re.compile(r"^video/", re.I)
_MEDIA_URL_PATTERN = re.compile(
    r"https?://[^\s\"'<>]+?\.(?:mp4|m4v|mov|webm|ogv)(?:\?[^\s\"'<>]*)?",
    re.IGNORECASE,
)
_EMBED_PATTERN = re.compile(
    r"<(?:video|source)[^>]+src=[\"']([^\"']+)[\"']|"
    r"<meta[^>]+(?:property|name)=[\"'](?:og:video(?::secure_url|:url)?|"
    r"twitter:player:stream)[\"'][^>]+content=[\"']([^\"']+)[\"']",
    re.IGNORECASE,
)
_CONSENT_OR_CAPTCHA = re.compile(
    r"enable javascript|before you continue|consent\.google|"
    r"are you a robot|captcha|unusual traffic|access denied",
    re.IGNORECASE,
)


# ------------------------------------------------------------
# Failure classification
# ------------------------------------------------------------

def classify_failure(status=None, body="", exception=None):
    """Name *why* a provider request failed, using the evidence we have.

    A 429 is a rate limit, a 401/403 is a credential/permission problem, a
    200 with no usable results is an empty search, and a 200 that is a consent
    page is a blocked scrape path - they need different responses and must not
    collapse into one generic "search failed".
    """
    if exception is not None:
        text = f"{type(exception).__name__} {exception}".lower()
        if "json" in text or "decode" in text:
            return "invalid_payload"
        if "timeout" in text or "connection" in text or "network" in text:
            return "network"
        if status is None:
            return "network"
    try:
        code = int(status) if status is not None else 0
    except (TypeError, ValueError):
        code = 0
    body_text = str(body or "")[:4000]
    if code == 429:
        return "rate_limited"
    if code in (401, 403):
        return "unauthorized"
    if code in (408, 425) or 500 <= code <= 599:
        return "unavailable"
    if code >= 400:
        return "unknown"
    if _CONSENT_OR_CAPTCHA.search(body_text):
        return "blocked"
    return "empty" if not body_text or len(body_text) < 200 else "unknown"


def classify_search_response(status, body):
    """Classify a search *response* as usable or blocked/empty."""
    return classify_failure(status, body)


def classify_exception(exc):
    """Classify a raised request/parse exception without its secret details."""
    return classify_failure(getattr(getattr(exc, "response", None), "status_code", None), "", exc)


# ------------------------------------------------------------
# Analytics
# ------------------------------------------------------------

class DiscoveryAnalytics:
    """Per-scene discovery diagnostics.

    Records what was asked, which provider answered, how many raw results came
    back, how many survived de-duplication and each later stage, and why a
    provider failed. ``diagnose`` turns those numbers into an opinion about the
    search itself (too narrow, provider down, selection too strict).
    """

    def __init__(self, scene=None, label=""):
        self.scene = scene
        self.label = str(label or "")
        self.stages = {stage: {"kept": 0, "rejected": 0} for stage in DISCOVERY_STAGES}
        self.queries = []
        self.providers = {}
        self.failures = []
        self.candidates_raw = 0
        self.candidates_unique = 0
        self.downloads = {"attempted": 0, "succeeded": 0}
        self.license = {"checked": 0, "confirmed": 0, "unknown": 0, "restricted": 0}
        self.visual = {"checked": 0, "approved": 0, "rejected": 0}
        self.rejections = {}
        self.notes = []

    # -- recording -------------------------------------------------
    def note_query(self, query, need="", provider="*"):
        query = str(query or "").strip()
        if not query:
            return
        if any(entry["query"] == query and entry["need"] == need for entry in self.queries):
            return
        self.queries.append({"query": query, "need": str(need or ""), "provider": provider})

    def record_query(self, provider, query, status="ok", results=0, failure=None, detail=""):
        provider = str(provider or "unknown")
        entry = self.providers.setdefault(provider, {
            "queries": 0, "results": 0, "failures": 0, "statuses": {},
        })
        entry["queries"] += 1
        entry["results"] += max(0, int(results or 0))
        entry["statuses"][status] = entry["statuses"].get(status, 0) + 1
        if status != "ok":
            entry["failures"] += 1
            failure = failure or "unknown"
            if failure not in FAILURE_CLASSES:
                failure = "unknown"
            self.failures.append({
                "provider": provider,
                "query": str(query or "")[:160],
                "failure": failure,
                "detail": str(detail or "")[:240],
            })
        self.note_query(query, provider=provider)
        self.candidates_raw += max(0, int(results or 0))

    def record_stage(self, stage, kept=0, rejected=0, reason=""):
        stage = stage if stage in self.stages else "metadata_extract"
        self.stages[stage]["kept"] += max(0, int(kept or 0))
        self.stages[stage]["rejected"] += max(0, int(rejected or 0))
        if reason:
            self.rejections[reason] = self.rejections.get(reason, 0) + max(0, int(rejected or 0))

    def record_rejection(self, stage, count=1):
        self.record_stage(stage, rejected=count, reason=stage)

    def record_license(self, status):
        status = str(status or "unknown")
        self.license["checked"] += 1
        if status == "confirmed":
            self.license["confirmed"] += 1
        elif status == "restricted":
            self.license["restricted"] += 1
        else:
            self.license["unknown"] += 1

    def record_visual(self, approved):
        self.visual["checked"] += 1
        if approved:
            self.visual["approved"] += 1
        else:
            self.visual["rejected"] += 1

    def record_download(self, succeeded):
        self.downloads["attempted"] += 1
        if succeeded:
            self.downloads["succeeded"] += 1

    # -- reporting -------------------------------------------------
    def diagnose(self):
        """Explain a weak search from its own numbers."""
        flags = []
        recommendations = []
        raw = self.candidates_raw
        unique = self.candidates_unique or raw
        executed = sum(entry["queries"] for entry in self.providers.values())

        if not executed:
            flags.append("no_search_executed")
            recommendations.append("No provider was contacted; check configuration and budgets.")
        elif raw == 0 and self.providers:
            if all(entry["failures"] >= entry["queries"] for entry in self.providers.values()):
                flags.append("all_providers_failed")
                recommendations.append(
                    "Every contacted provider failed; inspect provider failure classes before re-running."
                )
            elif len(self.queries) >= 3:
                flags.append("queries_too_narrow")
                recommendations.append(
                    "Queries ran successfully but found nothing; broaden the visual need or use a different archive spelling."
                )
        if raw and unique and unique < max(1, raw * 0.2):
            flags.append("duplicate_heavy")
            recommendations.append(
                "Most raw results were duplicates; vary the query per need instead of repeating one phrase."
            )
        checked = self.license["checked"]
        if checked and self.license["confirmed"] == 0:
            flags.append("license_unresolved")
            recommendations.append(
                "No candidate had a verified reusable licence; prefer public archives with explicit rights statements."
            )
        if self.downloads["attempted"] and not self.downloads["succeeded"]:
            flags.append("download_failures")
            recommendations.append(
                "Candidates were found but none downloaded; check media URL eligibility and provider access."
            )
        if self.visual["checked"] and not self.visual["approved"]:
            flags.append("visual_selection_too_strict")
            recommendations.append(
                "Candidates were rejected by visual review; re-describe the shot instead of accepting unrelated footage."
            )
        failing_providers = [
            name for name, entry in self.providers.items()
            if entry["failures"] and entry["failures"] >= entry["queries"]
        ]
        if failing_providers:
            flags.append("provider_down:" + ",".join(sorted(failing_providers)))
        return {
            "flags": flags,
            "recommendations": recommendations,
        }

    def to_dict(self):
        diagnosis = self.diagnose()
        return {
            "scene": self.scene,
            "label": self.label,
            "queries": list(self.queries),
            "providers": {
                name: dict(
                    entry,
                    reliability=SOURCE_RELIABILITY.get(name, 0.5),
                )
                for name, entry in self.providers.items()
            },
            "provider_failures": list(self.failures),
            "unique_queries": len({entry["query"] for entry in self.queries}),
            "raw_candidates": self.candidates_raw,
            "unique_candidates": self.candidates_unique,
            "stages": self.stages,
            "downloads": dict(self.downloads),
            "license": dict(self.license),
            "visual": dict(self.visual),
            "rejections": dict(self.rejections),
            "notes": list(self.notes),
            "flags": diagnosis["flags"],
            "recommendations": diagnosis["recommendations"],
        }


# ------------------------------------------------------------
# Candidate pipeline
# ------------------------------------------------------------

def normalize_candidate(source, item, defaults=None):
    """Give every adapter's result the same, complete candidate shape."""
    defaults = defaults if isinstance(defaults, dict) else {}
    item = item if isinstance(item, dict) else {}
    candidate = {
        "source": str(item.get("source") or source or defaults.get("source") or "Unknown"),
        "id": str(item.get("id") or ""),
        "url": str(item.get("url") or ""),
        "title": str(item.get("title") or ""),
        "width": _safe_int(item.get("width")),
        "height": _safe_int(item.get("height")),
        "duration": _safe_float(item.get("duration")),
        "metadata": str(item.get("metadata") or ""),
        "tags": str(item.get("tags") or ""),
        "creator": str(item.get("creator") or "See source page"),
        "page_url": str(item.get("page_url") or ""),
        "license": str(item.get("license") or ""),
    }
    for key, value in item.items():
        if key not in candidate and not key.startswith("_"):
            candidate[key] = value
    for key, value in defaults.items():
        candidate.setdefault(key, value)
    if not candidate["id"]:
        candidate["id"] = candidate_key(candidate)
    return candidate


def candidate_key(item):
    """Stable identity from the direct URL, then the identifier, then a title hash."""
    item = item if isinstance(item, dict) else {}
    url = str(item.get("url") or "").strip()
    if url:
        parsed = urlparse(url)
        return f"{parsed.netloc.lower()}{parsed.path.lower()}"
    identifier = str(item.get("id") or "").strip()
    if identifier:
        return f"{str(item.get('source') or '').lower()}:{identifier.lower()}"
    page_url = str(item.get("page_url") or "").strip()
    title = " ".join(re.findall(r"[a-z0-9]+", (str(item.get("title") or "") + " " + page_url).lower()))
    return f"title:{title}" if title else ""


def deduplicate_candidates(items, analytics=None, identity_fn=None):
    """Remove duplicates by URL, identifier or title/page hash, in that order."""
    identity_fn = identity_fn or candidate_key
    kept = []
    seen = set()
    seen_titles = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        key = identity_fn(item)
        title_key = " ".join(re.findall(
            r"[a-z0-9]+",
            (str(item.get("title") or "") + " " + str(item.get("page_url") or "")).lower(),
        ))
        if not key or key in seen or (title_key and title_key in seen_titles):
            continue
        seen.add(key)
        if title_key:
            seen_titles.add(title_key)
        kept.append(item)
    if analytics is not None:
        analytics.candidates_unique = len(kept)
        analytics.record_stage("web_search", kept=len(kept), rejected=max(0, len(items) - len(kept)))
    return kept


def is_video_media(item):
    """True only for a candidate that really is a video file."""
    item = item if isinstance(item, dict) else {}
    mime = str(item.get("mime_type") or item.get("mime") or "").lower()
    if mime:
        return bool(_VIDEO_MIME.match(mime))
    url = str(item.get("url") or "")
    path = urlparse(url).path.lower()
    return path.endswith(_VIDEO_EXTENSIONS)


def media_url_eligible(url):
    """Cheap pre-download check: transport, host and file type.

    The authoritative check stays the real download plus ffprobe. This stage
    rejects URLs that cannot be video at all or need a session, so discovery
    does not hand login walls or HTML pages to the renderer.
    """
    url = str(url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    if not parsed.path.lower().endswith(_VIDEO_EXTENSIONS):
        return False
    host = parsed.hostname.lower()
    if any(token in host for token in ("localhost", "127.0.0.1", "0.0.0.0")):
        return False
    lowered = url.lower()
    if any(token in lowered for token in ("/login", "/signin", "requires-auth", "preview-only")):
        return False
    return True


def probe_media_access(url, http_get, source="Web Search", timeout=20):
    """Ask for the first bytes of a media URL and report whether it is served.

    Used where a provider does not state the file type; an explicit 4xx means
    the URL is not usable without a session or the file is gone.
    """
    try:
        response = http_get(
            source,
            url,
            headers={"Range": "bytes=0-1024", "User-Agent": "AutoDocumentaryVideo/8.0"},
            timeout=timeout,
            stream=True,
        )
    except Exception as exc:
        return {"usable": False, "status": None, "failure": classify_exception(exc)}
    status = _safe_int(getattr(response, "status_code", 0))
    headers = getattr(response, "headers", {}) or {}
    try:
        content_type = str(headers.get("Content-Type") or "").lower()
    except Exception:
        content_type = ""
    try:
        close = getattr(response, "close", None)
        if callable(close):
            close()
    except Exception:
        pass
    if status >= 400:
        return {"usable": False, "status": status, "failure": classify_failure(status)}
    if content_type and not (_VIDEO_MIME.match(content_type) or "octet-stream" in content_type):
        return {"usable": False, "status": status, "failure": "invalid_payload"}
    return {"usable": True, "status": status, "failure": None}


def balanced_candidates(items, per_source_limit=4, limit=40):
    """Round-robin across providers so one chatty source cannot fill the queue."""
    by_source = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        by_source.setdefault(str(item.get("source") or "Unknown"), []).append(item)
    for source_items in by_source.values():
        source_items.sort(
            key=lambda item: float(item.get("_discovery_score") or 0.0),
            reverse=True,
        )
    ordered = []
    cursor = 0
    while len(ordered) < max(1, int(limit)):
        added = False
        for source in sorted(by_source):
            source_items = by_source[source]
            index = min(cursor, per_source_limit - 1)
            if cursor < per_source_limit and index < len(source_items):
                ordered.append(source_items[index])
                added = True
                if len(ordered) >= limit:
                    break
        if not added:
            break
        cursor += 1
    return ordered


def candidate_quality(hit):
    """Resolution, duration and reframing potential on a 0..1 scale."""
    width = _safe_int((hit or {}).get("width"))
    height = _safe_int((hit or {}).get("height"))
    duration = _safe_float((hit or {}).get("duration"))

    resolution = 0.35
    if width and height:
        short_side = min(width, height)
        if short_side >= 1080:
            resolution = 1.0
        elif short_side >= 720:
            resolution = 0.85
        elif short_side >= 480:
            resolution = 0.65
        else:
            resolution = 0.35

    if not duration:
        duration_score = 0.6
    elif duration < 4:
        duration_score = 0.0
    elif duration <= 30:
        duration_score = 1.0
    elif duration <= 90:
        duration_score = 0.8
    else:
        duration_score = 0.6

    reframe = 0.5
    if width and height:
        ratio = width / max(1, height)
        if 1.5 <= ratio <= 2.1:
            reframe = 0.85  # landscape source with room for a 9:16 reframe
        elif ratio < 1:
            reframe = 0.35  # already vertical, no reframing needed but less width
        elif ratio > 2.1:
            reframe = 0.4
    return {
        "resolution": round(resolution, 3),
        "duration": round(duration_score, 3),
        "reframe": round(reframe, 3),
    }


def score_candidate(hit, need=None):
    """Score a candidate against one visual need, with its components exposed."""
    hit = hit if isinstance(hit, dict) else {}
    need = need if isinstance(need, dict) else {}
    terms = {
        word for word in re.findall(
            r"[a-z0-9']+",
            " ".join([
                str(need.get("subject") or ""),
                str(need.get("action") or ""),
                str(need.get("period") or ""),
                " ".join(need.get("query_terms") or []),
                str(need.get("label") or ""),
            ]).lower(),
        )
        if len(word) > 2
    }
    title_tokens = set(re.findall(r"[a-z0-9']+", str(hit.get("title") or "").lower()))
    tag_tokens = set(re.findall(r"[a-z0-9']+", str(hit.get("tags") or "").lower()))
    body_tokens = set(re.findall(
        r"[a-z0-9']+",
        (str(hit.get("metadata") or "") + " " + unquote(urlparse(str(hit.get("url") or "")).path.replace("_", " "))).lower(),
    ))

    def coverage(tokens):
        if not terms:
            return 0.0
        return len(terms & tokens) / max(1, len(terms))

    subject_match = (
        0.55 * coverage(title_tokens)
        + 0.80 * coverage(tag_tokens)
        + 0.35 * coverage(body_tokens)
    )
    quality = candidate_quality(hit)
    reliability = SOURCE_RELIABILITY.get(str(hit.get("source") or ""), 0.5)

    negatives = [
        str(term).lower() for term in (need.get("negative_terms") or [])
        if str(term).strip()
    ]
    haystack = " ".join([str(hit.get("title") or ""), str(hit.get("tags") or ""), str(hit.get("metadata") or "")]).lower()
    negative_hits = sum(1 for term in negatives if term and term in haystack)
    penalty = min(0.6, 0.2 * negative_hits)

    score = (
        0.46 * min(1.0, subject_match)
        + 0.18 * quality["resolution"]
        + 0.12 * quality["duration"]
        + 0.10 * quality["reframe"]
        + 0.14 * reliability
        - penalty
    )
    return {
        "score": round(max(0.0, min(1.0, score)), 4),
        "subject_match": round(min(1.0, subject_match), 4),
        "negative_hits": negative_hits,
        "reliability": reliability,
        **quality,
    }


def rank_for_need(items, need=None, limit=None):
    """Order candidates by scored fit for one need, keeping the components."""
    scored = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        components = score_candidate(item, need)
        item = dict(item)
        item["_discovery_score"] = components["score"]
        item["_discovery_components"] = components
        scored.append(item)
    scored.sort(key=lambda item: item.get("_discovery_score", 0.0), reverse=True)
    if limit:
        return scored[: max(1, int(limit))]
    return scored


# ------------------------------------------------------------
# Web page discovery: the six separated stages
# ------------------------------------------------------------

def extract_page_metadata(page_url, page_html):
    """Stage 3: title, visible text and embedded media URLs from a source page."""
    page_html = str(page_html or "")[:500000]
    title = ""
    match = re.search(r"<title[^>]*>(.*?)</title>", page_html, re.IGNORECASE | re.DOTALL)
    if match:
        title = re.sub(r"\s+", " ", html_module.unescape(match.group(1))).strip()[:200]
    text = re.sub(
        r"\s+",
        " ",
        html_module.unescape(re.sub(r"<[^>]+>", " ", page_html)),
    )[:60000]

    raw_urls = []
    for embed in _EMBED_PATTERN.finditer(page_html):
        candidate = embed.group(1) or embed.group(2)
        if candidate:
            raw_urls.append(candidate)
    raw_urls.extend(_MEDIA_URL_PATTERN.findall(page_html[:400000]))

    media_urls = []
    seen = set()
    for raw in raw_urls:
        absolute = urljoin(page_url, html_module.unescape(str(raw or "").strip()))
        if not media_url_eligible(absolute) or absolute in seen:
            continue
        seen.add(absolute)
        media_urls.append(absolute)
        if len(media_urls) >= 4:
            break
    return {"title": title, "text": text, "media_urls": media_urls}


def web_page_video_candidates(
    query,
    search_pages,
    http_get,
    license_note,
    analytics=None,
    limit=12,
    probe_media=False,
):
    """Run the six discovery stages over ordinary web pages.

    ``search_pages`` returns ``[(engine, page_url, title)]``;
    ``http_get(source, url, **kwargs)`` is the rate-governed fetch;
    ``license_note(page_url, page_text)`` returns a licence statement or "".
    Every stage records its own counts so a thin result can be explained.
    """
    results = []
    if not str(query or "").strip():
        return results
    try:
        pages = search_pages(query) or []
    except Exception as exc:
        if analytics is not None:
            analytics.record_query("Web Search", query, status="failed", failure=classify_exception(exc))
        return results
    if analytics is not None:
        analytics.record_stage("web_search", kept=len(pages))
    if not pages:
        if analytics is not None:
            analytics.record_query("Web Search", query, status="empty", failure="empty")
        return results

    seen_media = set()
    for engine, page_url, title in pages:
        if len(results) >= limit:
            break
        try:
            page = http_get(
                "Web Search",
                page_url,
                headers={
                    "User-Agent": "AutoDocumentaryVideo/8.0 (+https://github.com/nikmatpertama-sys/auto-documentary-video)",
                    "Accept": "text/html,application/xhtml+xml",
                },
                timeout=25,
            )
            page.raise_for_status()
        except Exception as exc:
            if analytics is not None:
                analytics.record_query(
                    "Web Search", query, status="failed",
                    failure=classify_exception(exc), detail=page_url,
                )
                analytics.record_stage("page_fetch", rejected=1, reason="page_fetch")
            continue
        content_type = str(getattr(page, "headers", {}).get("Content-Type") or "").lower()
        if "html" not in content_type and "xml" not in content_type:
            if analytics is not None:
                analytics.record_stage("page_fetch", rejected=1, reason="not_html")
            continue

        metadata = extract_page_metadata(page_url, getattr(page, "text", ""))
        if analytics is not None:
            analytics.record_stage(
                "metadata_extract",
                kept=1 if metadata["media_urls"] else 0,
                rejected=0 if metadata["media_urls"] else 1,
                reason="metadata_extract",
            )
        if not metadata["media_urls"]:
            continue

        license_statement = license_note(page_url, metadata["text"])
        if analytics is not None:
            analytics.record_stage(
                "license_check",
                kept=1 if license_statement else 0,
                rejected=0 if license_statement else 1,
                reason="license_check",
            )
        if not license_statement:
            continue

        for video_url in metadata["media_urls"][:2]:
            if len(results) >= limit:
                break
            if video_url in seen_media:
                if analytics is not None:
                    analytics.record_stage("media_url", rejected=1, reason="duplicate_media")
                continue
            seen_media.add(video_url)
            if probe_media:
                probe = probe_media_access(video_url, http_get)
                if analytics is not None:
                    analytics.record_stage(
                        "download_check",
                        kept=1 if probe["usable"] else 0,
                        rejected=0 if probe["usable"] else 1,
                        reason="download_check",
                    )
                if not probe["usable"]:
                    continue
            results.append(normalize_candidate("Web Search", {
                "id": _short_hash(video_url),
                "url": video_url,
                "width": 0,
                "height": 0,
                "duration": 0,
                "title": title or metadata["title"] or page_url,
                "metadata": f"{metadata['title']} {title} {metadata['text'][:900]}",
                "tags": f"{metadata['title']} {title}",
                "creator": "See source page",
                "page_url": page_url,
                "license": license_statement,
                "engine": engine,
            }))
    if analytics is not None:
        analytics.record_stage("media_url", kept=len(results))
    return results[:limit]


# ------------------------------------------------------------
# Archive adapters (official JSON endpoints only)
# ------------------------------------------------------------

def _walk_strings(value, depth=0):
    if depth > 6:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for nested in value.values():
            yield from _walk_strings(nested, depth + 1)
    elif isinstance(value, (list, tuple)):
        for nested in value:
            yield from _walk_strings(nested, depth + 1)


def loc_search(query, http_get, limit=8):
    """Library of Congress: the largest US documentary archive.

    Uses the documented ``fo=json`` endpoint and only admits items whose
    record exposes a real video file and a rights statement. Restricted items
    stay out of the candidate pool; an unknown rights statement is left for the
    licence gate to reject rather than being silently upgraded.
    """
    query = str(query or "").strip()
    if not query:
        return []
    response = http_get(
        "Library of Congress",
        "https://www.loc.gov/search/",
        params={
            "q": query,
            "fo": "json",
            "fa": "online-format:video",
            "c": max(1, min(25, int(limit))),
        },
        headers={"User-Agent": "AutoDocumentaryVideo/8.0 (+https://github.com/nikmatpertama-sys/auto-documentary-video)"},
        timeout=35,
    )
    response.raise_for_status()
    payload = response.json()
    items = payload.get("results") if isinstance(payload, dict) else []
    if not isinstance(items, list):
        items = []

    results = []
    for item in items[: max(1, int(limit))]:
        if not isinstance(item, dict):
            continue
        if item.get("access_restricted") is True or item.get("restricted") is True:
            continue
        media_urls = [
            value for value in _walk_strings(item)
            if media_url_eligible(value)
        ]
        if not media_urls:
            continue
        title = str(item.get("title") or "")
        description = item.get("description")
        if isinstance(description, list):
            description = " ".join(str(part) for part in description)
        rights = " ".join(
            str(item.get(key) or "") for key in ("rights", "rights_advisory", "rights_information")
        ).strip()
        page_url = str(item.get("id") or item.get("url") or "")
        if page_url and not page_url.startswith("http"):
            page_url = "https://www.loc.gov" + page_url
        results.append(normalize_candidate("Library of Congress", {
            "id": str(item.get("id") or _short_hash(media_urls[0])),
            "url": media_urls[0],
            "width": 0,
            "height": 0,
            "duration": _safe_float(item.get("duration")),
            "title": title,
            "metadata": " ".join(filter(None, [
                title,
                str(description or ""),
                " ".join(str(part) for part in (item.get("subject") or [])),
                str(item.get("date") or ""),
            ])),
            "tags": " ".join(str(part) for part in (item.get("subject") or [])),
            "creator": str(item.get("contributor") or item.get("creator") or "Library of Congress"),
            "page_url": page_url,
            "license": rights or "",
        }))
    return results


def openverse_search(query, http_get, limit=10):
    """Openverse video search: openly licensed media with its licence metadata.

    The request asks only for licences that allow commercial use *and*
    modification, because every clip is re-framed and monetised. Attribution
    text is preserved verbatim for credits.
    """
    query = str(query or "").strip()
    if not query:
        return []
    response = http_get(
        "Openverse",
        "https://api.openverse.org/v1/videos/",
        params={
            "q": query,
            "page_size": max(1, min(20, int(limit))),
            "license_type": "commercial,modification",
        },
        headers={"User-Agent": "AutoDocumentaryVideo/8.0 (+https://github.com/nikmatpertama-sys/auto-documentary-video)"},
        timeout=35,
    )
    response.raise_for_status()
    payload = response.json()
    items = payload.get("results") if isinstance(payload, dict) else []
    if not isinstance(items, list):
        items = []

    results = []
    for item in items[: max(1, int(limit))]:
        if not isinstance(item, dict):
            continue
        media_url = str(item.get("url") or "")
        if not media_url_eligible(media_url):
            continue
        license_code = str(item.get("license") or "").strip().lower()
        version = str(item.get("license_version") or "").strip()
        if license_code in ("cc0", "pdm"):
            license_name = "CC0" if license_code == "cc0" else "Public domain"
        elif license_code:
            license_name = f"CC {license_code.upper()} {version}".strip()
        else:
            license_name = ""
        duration = _safe_float(item.get("duration"))
        if duration > 1000:  # Openverse reports milliseconds
            duration = duration / 1000.0
        tags = item.get("tags") or []
        tag_names = " ".join(
            str(tag.get("name") if isinstance(tag, dict) else tag) for tag in tags
        ) if isinstance(tags, list) else str(tags)
        results.append(normalize_candidate("Openverse", {
            "id": str(item.get("id") or _short_hash(media_url)),
            "url": media_url,
            "width": _safe_int(item.get("width")),
            "height": _safe_int(item.get("height")),
            "duration": duration,
            "title": str(item.get("title") or ""),
            "metadata": " ".join(filter(None, [
                str(item.get("title") or ""),
                str(item.get("description") or ""),
                tag_names,
                str(item.get("source") or ""),
            ])),
            "tags": tag_names,
            "creator": str(item.get("creator") or "Unknown"),
            "page_url": str(item.get("foreign_landing_url") or ""),
            "license": license_name,
            "attribution": str(item.get("attribution") or ""),
            "license_url": str(item.get("license_url") or ""),
        }))
    return results


def google_cse_pages(query, http_get, api_key, engine_id, limit=10):
    """Google Programmable Search, only when the operator configured it.

    This is the supported Google path. Without a key and engine id the pipeline
    uses its other engines; it never invents credentials or scrapes Google.
    """
    query = str(query or "").strip()
    if not query or not api_key or not engine_id:
        return []
    response = http_get(
        "Google Search",
        "https://www.googleapis.com/customsearch/v1",
        params={
            "key": api_key,
            "cx": engine_id,
            "q": query,
            "num": max(1, min(10, int(limit))),
        },
        timeout=25,
    )
    response.raise_for_status()
    payload = response.json()
    items = payload.get("items") if isinstance(payload, dict) else []
    if not isinstance(items, list):
        return []
    pages = []
    for item in items:
        link = str(item.get("link") or "")
        if not link.startswith("https://"):
            continue
        host = (urlparse(link).hostname or "").lower()
        if not host or "google." in host:
            continue
        pages.append(("Google CSE", link, str(item.get("title") or "")))
    return pages


# ------------------------------------------------------------
# Small helpers
# ------------------------------------------------------------

def _short_hash(value):
    import hashlib

    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()[:20]


def _safe_int(value):
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def _safe_float(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0
