"""Closing call to action for every documentary narration.

The CTA is part of the spoken script, not metadata: it has to be the last
sentence the narration says, and it must invite the viewer to the channel's
playlist. The channel's playlist is called *The Bigger Picture in 1 Minute*, so
the spoken line names that playlist instead of asking for a follow or a comment.

Kept in its own module so the scriptwriter (``main.py``) and the final quality
control (``qc.py``) apply exactly the same rule.
"""

import hashlib
import re

PLAYLIST_NAME = "The Bigger Picture in 1 Minute"

# A CTA counts when it points at the playlist. Older scripts that asked for a
# follow or a comment are not accepted any more: the closing line changed.
PLAYLIST_PATTERN = re.compile(r"\bplaylist\b", re.IGNORECASE)
BIGGER_PICTURE_PATTERN = re.compile(
    r"\bbigger\s+picture\b", re.IGNORECASE
)
LEGACY_PATTERN = re.compile(
    r"\b(follow|follows|following|subscribe|subscribed|subscribing|"
    r"comment|comments|commented|reply|replies|"
    r"ikuti|ikut|langganan|komentar)\b",
    re.IGNORECASE,
)

CTA_TEMPLATES = {
    "en": [
        f"Check out our playlist {PLAYLIST_NAME} for the next story.",
        f"Watch the playlist {PLAYLIST_NAME} for more of these one minute stories.",
        f"Keep going with the playlist {PLAYLIST_NAME}.",
        f"The next one is waiting in our playlist {PLAYLIST_NAME}.",
        f"See the rest of the series in our playlist {PLAYLIST_NAME}.",
    ],
    "id": [
        f"Cek playlist {PLAYLIST_NAME} untuk cerita berikutnya.",
        f"Lanjutkan ke playlist {PLAYLIST_NAME} untuk kisah satu menit lainnya.",
        f"Cerita selanjutnya ada di playlist {PLAYLIST_NAME}.",
        f"Tonton kelanjutannya di playlist {PLAYLIST_NAME}.",
    ],
}

DEFAULT_TEMPLATES = CTA_TEMPLATES["en"]


def split_sentences(text):
    return [
        item.strip()
        for item in re.findall(r"[^.!?]+[.!?]+|[^.!?]+$", str(text or ""))
        if item.strip()
    ]


def is_cta_sentence(sentence):
    """True only for a sentence that points the viewer at the playlist."""
    text = str(sentence or "")
    if not PLAYLIST_PATTERN.search(text):
        return False
    # Naming the playlist keeps the CTA specific; a generic "check the playlist"
    # would not tell the viewer which one.
    return bool(BIGGER_PICTURE_PATTERN.search(text))


def ends_with_cta(script):
    sentences = split_sentences(script)
    return bool(sentences) and is_cta_sentence(sentences[-1])


def last_sentence(script):
    sentences = split_sentences(script)
    return sentences[-1] if sentences else ""


def sentence_key(text):
    """Comparison key for a spoken line: case, punctuation and spacing ignored."""
    return " ".join(
        re.sub(r"[^0-9a-z\u00c0-\u024f]+", " ", str(text or "").lower()).split()
    )


def repeated_sentences(sentences):
    """Lines that appear more than once, longest first.

    A line spoken twice is the audio defect this guards against: the narration
    is generated sentence by sentence, so a duplicated sentence is literally
    recorded twice.
    """
    counts = {}
    for sentence in sentences:
        key = sentence_key(sentence)
        if len(key.split()) < 3:
            continue
        counts[key] = counts.get(key, 0) + 1
    repeated = [key for key, count in counts.items() if count > 1]
    return sorted(repeated, key=len, reverse=True)


def playlist_cta_count(script):
    """How many sentences of the narration point at the playlist."""
    return sum(1 for sentence in split_sentences(script) if is_cta_sentence(sentence))


def dedupe_narration(narrations):
    """Remove sentences that would be spoken more than once.

    Returns ``(narrations, removed_sentences, scenes_with_kept_duplicates)``.
    A scene whose entire narration repeats is kept as-is (its timing and its
    visual depend on it) and reported, because dropping it would leave an empty
    scene that the renderer cannot time.
    """
    narrations = [str(item or "").strip() for item in narrations]
    seen = set()
    cleaned = []
    removed = []
    kept_duplicate_scenes = []
    for index, narration in enumerate(narrations):
        kept = []
        for sentence in split_sentences(narration):
            key = sentence_key(sentence)
            if key and key in seen:
                removed.append(sentence)
                continue
            if key:
                seen.add(key)
            kept.append(sentence)
        text = " ".join(kept).strip()
        if not text:
            text = narration
            if narration:
                kept_duplicate_scenes.append(index + 1)
                key = sentence_key(narration)
                if key:
                    seen.add(key)
        cleaned.append(text)
    return cleaned, removed, kept_duplicate_scenes


def _cta_info(text, source, removed_duplicates, kept_duplicate_scenes):
    return {
        "text": text,
        "source": source,
        "removed_duplicate_sentences": list(removed_duplicates or []),
        "scenes_with_kept_duplicates": list(kept_duplicate_scenes or []),
    }


def build_cta(language, topic=None, seed=None):
    """Pick a natural, varied CTA in the narration's language.

    The choice is deterministic for one topic so a re-run does not swap the
    closing line under an already approved script.
    """
    code = str(language or "en").lower()
    templates = CTA_TEMPLATES.get(code)
    if not templates:
        raise RuntimeError(
            f"No closing CTA template exists for the narration language {code!r}. "
            "Add one to script_cta.py; speaking the CTA in another language is "
            "not an acceptable fallback."
        )
    key = f"{topic or ''}|{seed or ''}|{code}".encode("utf-8")
    index = int(hashlib.sha256(key).hexdigest()[:8], 16) % len(templates)
    return templates[index]


def strip_cta_sentences(text):
    """Remove CTA and legacy follow/comment sentences from a narration.

    A scriptwriter may still close with the old follow/comment line, or with a
    playlist mention in the middle of the film. Only the final playlist CTA is
    spoken, so both forms are removed here.
    """
    sentences = split_sentences(text)
    kept = [
        sentence for sentence in sentences
        if not is_cta_sentence(sentence)
        and not (PLAYLIST_PATTERN.search(sentence) or LEGACY_PATTERN.search(sentence))
    ]
    return " ".join(kept).strip()


def enforce_cta(narrations, language, topic=None, seed=None):
    """Guarantee the narration ends with exactly one playlist CTA.

    ``narrations`` is the per-scene narration text. A script that already ends
    with a CTA keeps it verbatim; otherwise any stray CTA is removed and a
    natural closing sentence is appended to the last scene.

    Returns ``(narrations, cta_info)``.
    """
    narrations = [str(item or "").strip() for item in narrations]
    if not narrations:
        return narrations, {"text": "", "source": "missing"}

    # A repeated sentence is spoken twice because the voice-over is generated
    # sentence by sentence, and a repeated closing line is the worst case: the
    # CTA is heard again over the end of the film. De-duplicate first, then
    # apply the one-CTA rule to the remaining narration.
    narrations, removed_duplicates, kept_duplicate_scenes = dedupe_narration(narrations)
    if removed_duplicates:
        print(
            "Narration de-duplication removed "
            f"{len(removed_duplicates)} repeated sentence(s): "
            + " | ".join(item[:80] for item in removed_duplicates[:3])
        )
    if kept_duplicate_scenes:
        print(
            "Narration warning: scene(s) "
            + ", ".join(str(item) for item in kept_duplicate_scenes)
            + " repeated themselves completely; one line was kept so the scene "
            "still has narration, and the visual will not repeat the same clip. "
        )

    script = " ".join(narrations).strip()
    if ends_with_cta(script):
        final = last_sentence(script)
        # The closing line is right, but an earlier follow/comment ask may still
        # sit in the middle of the film. Only the final playlist CTA is spoken.
        cleaned = []
        for narration in narrations:
            kept = [
                sentence for sentence in split_sentences(narration)
                if (sentence == final or not is_cta_sentence(sentence))
                and not LEGACY_PATTERN.search(sentence)
            ]
            cleaned.append(" ".join(kept).strip() or narration)
        if cleaned and final not in split_sentences(cleaned[-1]):
            cleaned[-1] = f"{cleaned[-1].rstrip()} {final}".strip()
        return cleaned, _cta_info(
            final, "script", removed_duplicates, kept_duplicate_scenes
        )

    cleaned = [strip_cta_sentences(item) for item in narrations]
    cleaned = [item for item in cleaned if item] or narrations
    cta = build_cta(language, topic=topic, seed=seed)
    cleaned[-1] = f"{cleaned[-1].rstrip()} {cta}".strip()
    return cleaned, _cta_info(
        cta, "appended", removed_duplicates, kept_duplicate_scenes
    )
