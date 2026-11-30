"""Licensed still images for scenes that real footage cannot cover.

A documentary scene that explains a place, a map, a table or a historical
moment is better served by an existing, credited picture than by a generated
diagram that only looks like footage. This module finds such pictures in
open-licence archives, keeps their attribution, and rejects anything that may
not be reused commercially.

Only still images are handled here: they are rendered as a slow, cinematic
push-in, and they are never presented as moving archive footage.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import requests

USER_AGENT = os.getenv(
    "REFERENCE_IMAGE_USER_AGENT",
    "auto-documentary-video/1.0 (documentary production pipeline; "
    "+https://github.com/nikmatpertama-sys/auto-documentary-video)",
)
REQUEST_TIMEOUT = (10, 40)
DOWNLOAD_ATTEMPTS = int(os.getenv("REFERENCE_IMAGE_DOWNLOAD_ATTEMPTS", "3"))

WIKIMEDIA_API = "https://commons.wikimedia.org/w/api.php"
OPENVERSE_API = "https://api.openverse.org/v1/images/"

# Commercial reuse is required, so ShareAlike is fine and NonCommercial or
# NoDerivatives are not. "Fair use" and unknown licences are rejected.
BLOCKED_LICENCE = re.compile(
    r"(\bnc\b|non[- ]?commercial|\bnd\b|no[- ]?deriv|fair[- ]?use|"
    r"all rights reserved|copyright(?!\s+expired))",
    re.IGNORECASE,
)
ALLOWED_LICENCE = re.compile(
    r"(public domain|pd-|cc0|cc[- ]?by|creative commons|attribution|"
    r"no known copyright|government work)",
    re.IGNORECASE,
)

MAX_CANDIDATES = int(os.getenv("REFERENCE_IMAGE_MAX_CANDIDATES", "6"))
MAX_WIDTH = int(os.getenv("REFERENCE_IMAGE_MAX_WIDTH", "1800"))


def licence_is_usable(text):
    """True when a licence label allows a credited commercial reuse."""
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if not cleaned:
        return False
    if BLOCKED_LICENCE.search(cleaned):
        return False
    return bool(ALLOWED_LICENCE.search(cleaned))


def _clean_html(value):
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    return re.sub(r"\s+", " ", text).strip()


def _candidate(source, *, title, image_url, page_url, author, licence, licence_url,
               description="", fallback_url=""):
    return {
        "source": source,
        "title": re.sub(r"\s+", " ", str(title or "")).strip()[:200],
        "description": _clean_html(description)[:400],
        "image_url": image_url,
        "image_fallback_url": fallback_url or "",
        "page_url": page_url,
        "author": _clean_html(author)[:160],
        "license": re.sub(r"\s+", " ", str(licence or "")).strip()[:120],
        "license_url": licence_url or "",
    }


def search_wikimedia(query, limit=MAX_CANDIDATES):
    """Search Wikimedia Commons for a bitmap that matches ``query``."""
    params = {
        "action": "query",
        "format": "json",
        "generator": "search",
        "gsrsearch": f"filetype:bitmap {query}",
        "gsrnamespace": "6",
        "gsrlimit": str(max(1, limit)),
        "prop": "imageinfo",
        "iiprop": "url|size|mime|extmetadata",
        "iiurlwidth": str(MAX_WIDTH),
    }
    response = requests.get(
        WIKIMEDIA_API,
        params=params,
        headers={"User-Agent": USER_AGENT},
        timeout=REQUEST_TIMEOUT,
    )
    if response.status_code >= 400:
        raise RuntimeError(
            f"Wikimedia Commons image search HTTP {response.status_code}: "
            f"{response.text[:200]}"
        )
    pages = (response.json().get("query") or {}).get("pages") or {}
    results = []
    for page in pages.values() if isinstance(pages, dict) else []:
        info = (page.get("imageinfo") or [{}])[0]
        mime = str(info.get("mime") or "")
        if not mime.startswith("image/") or mime in ("image/svg+xml", "image/gif"):
            continue
        meta = info.get("extmetadata") or {}
        licence = (meta.get("LicenseShortName") or {}).get("value") or ""
        licence_url = (meta.get("LicenseUrl") or {}).get("value") or ""
        if not licence_is_usable(licence):
            continue
        image_url = info.get("thumburl") or info.get("url")
        if not image_url:
            continue
        results.append(_candidate(
            "Wikimedia Commons",
            title=page.get("title", "").removeprefix("File:"),
            image_url=image_url,
            page_url=info.get("descriptionurl") or "",
            author=(meta.get("Artist") or {}).get("value") or "",
            licence=licence,
            licence_url=licence_url,
            description=(meta.get("ImageDescription") or {}).get("value") or "",
            fallback_url=info.get("url") or "",
        ))
    return results


def search_openverse(query, limit=MAX_CANDIDATES):
    """Search Openverse (aggregated open-licence media) for a picture."""
    params = {
        "q": query,
        "license_type": "commercial",
        "page_size": str(max(1, limit)),
        "mature": "false",
    }
    response = requests.get(
        OPENVERSE_API,
        params=params,
        headers={"User-Agent": USER_AGENT},
        timeout=REQUEST_TIMEOUT,
    )
    if response.status_code >= 400:
        raise RuntimeError(
            f"Openverse image search HTTP {response.status_code}: "
            f"{response.text[:200]}"
        )
    results = []
    for item in (response.json().get("results") or []):
        if not isinstance(item, dict):
            continue
        licence = " ".join(
            part for part in (
                str(item.get("license") or ""),
                str(item.get("license_version") or ""),
            ) if part
        )
        if not licence_is_usable(licence):
            continue
        image_url = item.get("url") or item.get("thumbnail")
        if not image_url:
            continue
        results.append(_candidate(
            "Openverse",
            title=item.get("title") or "",
            image_url=image_url,
            page_url=item.get("foreign_landing_url") or "",
            author=item.get("creator") or "",
            licence=licence,
            licence_url=item.get("license_url") or "",
        ))
    return results


def find_reference_images(queries, limit=MAX_CANDIDATES):
    """Collect usable pictures for the given queries, best source first."""
    collected = []
    seen = set()
    per_query = max(2, limit // max(1, len(list(queries))))
    for query in queries:
        query = re.sub(r"\s+", " ", str(query or "")).strip()
        if not query:
            continue
        for searcher in (search_wikimedia, search_openverse):
            try:
                found = searcher(query, limit=per_query)
            except Exception as exc:  # a dead source must not end the scene
                print(f"Reference image source {searcher.__name__} failed: {str(exc)[:200]}")
                continue
            for entry in found:
                key = entry.get("image_url")
                if not key or key in seen:
                    continue
                seen.add(key)
                collected.append(entry)
                if len(collected) >= limit:
                    return collected
    return collected


def extension_for(entry):
    url = str(entry.get("image_url") or "").split("?")[0].lower()
    for suffix in (".jpg", ".jpeg", ".png", ".webp"):
        if url.endswith(suffix):
            return ".jpg" if suffix == ".jpeg" else suffix
    return ".jpg"


def _get_image(url, source, attempts=DOWNLOAD_ATTEMPTS):
    """Download one picture, backing off when the archive throttles us.

    Wikimedia Commons answers 429 on bursts of thumbnail requests. A single
    attempt used to throw the candidate away and leave the scene on a generated
    diagram, so a throttled request is retried with the server's ``Retry-After``
    (or exponential backoff) instead.
    """
    delay = 2.0
    last_error = None
    attempts = max(1, int(attempts))
    for attempt in range(1, attempts + 1):
        try:
            response = requests.get(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "image/*"},
                timeout=REQUEST_TIMEOUT,
                stream=True,
            )
        except requests.RequestException as exc:
            last_error = RuntimeError(
                f"Reference image download failed from {source}: {str(exc)[:160]}"
            )
        else:
            status = response.status_code
            if status < 400:
                return response
            last_error = RuntimeError(
                f"Reference image download HTTP {status} from {source}"
            )
            if status not in (429, 500, 502, 503, 504):
                raise last_error
            retry_after = response.headers.get("Retry-After")
            try:
                wait = float(retry_after)
            except (TypeError, ValueError):
                wait = delay
            if attempt < attempts:
                time.sleep(min(max(wait, 1.0), 20.0))
        delay = min(delay * 2, 20.0)
    raise last_error or RuntimeError(f"Reference image download failed from {source}")


def download_image(entry, destination):
    """Download one picture and return its path."""
    source = entry.get("source")
    try:
        response = _get_image(entry["image_url"], source)
    except RuntimeError:
        fallback = str(entry.get("image_fallback_url") or "").strip()
        if not fallback or fallback == entry.get("image_url"):
            raise
        response = _get_image(fallback, source)
    body = response.content
    if len(body) < 4000:
        raise RuntimeError("Reference image download was too small to be a picture.")
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(body)
    return destination


def attribution(entry):
    """One-line credit for the end card and the manifest."""
    author = entry.get("author") or "Unknown author"
    licence = entry.get("license") or "unknown licence"
    source = entry.get("source") or "unknown source"
    title = entry.get("title") or "untitled"
    return f"{title} — {author} ({licence}), {source}"


def disclosure(entry):
    return (
        "Reference image, not archive footage — "
        f"{entry.get('source') or 'open archive'}"
    )


def manifest_entry(entry, path):
    payload = dict(entry)
    payload["path"] = str(path)
    payload["attribution"] = attribution(entry)
    payload["disclosure"] = disclosure(entry)
    return payload


def write_manifest(entries, path="reference_images.json"):
    Path(path).write_text(
        json.dumps({"schema": "mm10-reference-images", "images": entries}, indent=2),
        encoding="utf-8",
    )
    return path
