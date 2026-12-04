"""MM20 Fase A — mode naskah (script phase) of the two-phase pipeline.

Flow: topic -> research -> fact-checked draft script -> human checkpoint.

The draft is generated with the operator's own master prompt, stored in
``SCRIPTWRITER_MASTER_PROMPT.md`` so it can be replaced without touching code.
The model must answer in the fixed section format of that prompt
(DOCUMENTARY TITLE / DOCUMENTARY SCRIPT / WORD COUNT / MOOD /
VISUAL PLAN / SOURCES & REFERENCES). MM29 format: the script itself is
unnumbered plain paragraphs separated by blank lines, and the visual
intents and sources live in their own lists below it, numbered by the
paragraph they belong to. This module parses that answer, validates the
contract (<= 250 words including hook and the exact comment CTA,
"What if..." hook, one MOOD word, a source and a visual intent for every
paragraph), derives the internal per-sentence records Fase B consumes
(each sentence inherits its paragraph's visual and source), strips the
fact markup into a clean speakable script, and fact-checks the clean
script with the same claim pipeline the monolith uses
(``main.analyse_script_claims`` + ``main._verify_claims``).

Fact markup is an editing layer only: ``**bold**`` marks a common fact and
``**<u>bold underlined</u>**`` marks a surprising fact. The clean script —
the text that is voice-overed and subtitled in Fase B — never carries it.

Outputs (in the chosen output directory):
- ``draft_package.json`` — the full structured package.
- ``draft_for_chat.md`` — the chat-ready draft (unnumbered paragraphs
  with markup, then per-paragraph visual and source lists, fact-check
  flags on the flagged paragraph's source entry).
- ``script_clean.txt`` — the clean script of the draft.

The phase stops at the draft on purpose: a human edits the script (their own
jokes/pantun/signature) and hands the final text to Fase B
(``mm20_produce.py``). Nothing here renders video.
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

import main
import research as research_module

PROMPT_PATH = Path(__file__).with_name("SCRIPTWRITER_MASTER_PROMPT.md")

COMMENT_CTA = "What would you like to discover next? Let us know in the comments!"
MAX_SCRIPT_WORDS = 250
MOODS = ("tense", "mysterious", "chill", "classic", "wondrous")
_MOOD_ALIASES = {
    "calm": "chill",
    "relaxing": "chill",
    "light": "chill",
    "dark": "mysterious",
    "suspenseful": "tense",
    "suspense": "tense",
    "epic": "wondrous",
    "wonder": "wondrous",
    "classical": "classic",
}

_SECTION_HEADERS = (
    "DOCUMENTARY TITLE",
    "DOCUMENTARY SCRIPT",
    "WORD COUNT",
    "MOOD",
    "VISUAL PLAN",
    "SOURCES & REFERENCES",
)
_SECTION_RE = re.compile(
    r"(?im)^[ \t]*(DOCUMENTARY TITLE|DOCUMENTARY SCRIPT|WORD COUNT|MOOD|"
    r"VISUAL PLAN|SOURCES & REFERENCES)[ \t]*:[ \t]*(.*)$"
)
_URL_RE = re.compile(r"https?://[^\s)\]\"'<>]+")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)


# --------------------------------------------------------------------------
# Prompt loading
# --------------------------------------------------------------------------

def load_master_prompt(topic, research_brief=None):
    """Load the operator's master prompt file and bind topic + research.

    The prompt is data, not code: replacing SCRIPTWRITER_MASTER_PROMPT.md
    changes how scripts are written without any code change. The file must
    keep the ``[[TOPIC]]`` placeholder; ``[[RESEARCH_BRIEF]]`` receives the
    verified research material (or an explicit no-material notice).
    """
    if not PROMPT_PATH.is_file():
        raise RuntimeError(
            "SCRIPTWRITER_MASTER_PROMPT.md is missing. Restore the prompt "
            "file before running the script phase."
        )
    prompt = PROMPT_PATH.read_text(encoding="utf-8").strip()
    if "[[TOPIC]]" not in prompt:
        raise RuntimeError(
            "SCRIPTWRITER_MASTER_PROMPT.md must contain the [[TOPIC]] placeholder."
        )
    brief = str(research_brief or "").strip()
    if not brief:
        brief = (
            "(No external source material was supplied for this run. Keep the "
            "narration to widely established, uncontroversial knowledge and "
            "avoid specific statistics, dates and quotations.)"
        )
    prompt = prompt.replace("[[RESEARCH_BRIEF]]", brief)
    prompt = prompt.replace("[[TOPIC]]", str(topic or "").strip())
    return prompt


# --------------------------------------------------------------------------
# Fact markup
# --------------------------------------------------------------------------

def strip_fact_markup(marked_text):
    """Split a marked script into (clean_text, facts).

    ``facts`` is a list of {"text", "kind"} in order of appearance, kind being
    "common" for **bold** and "surprising" for **<u>bold underlined</u>**.
    The clean text is what gets spoken and subtitled in Fase B.
    """
    facts = []

    def _replace(match):
        inner = match.group(1).strip()
        kind = "common"
        if "<u>" in inner:
            kind = "surprising"
            inner = inner.replace("<u>", "").replace("</u>", "").strip()
        if inner:
            facts.append({"text": inner, "kind": kind})
        return inner

    clean = _BOLD_RE.sub(_replace, str(marked_text or ""))
    clean = clean.replace("<u>", "").replace("</u>", "")
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean, facts


def count_words(clean_text):
    return len(str(clean_text or "").split())


def split_script_sentences(clean_text):
    """Sentences of the clean script, using the pipeline's own splitter."""
    return [s.strip() for s in main.split_sentences(str(clean_text or "")) if s.strip()]


# --------------------------------------------------------------------------
# Filmable search visual (MM26)
# --------------------------------------------------------------------------
# The master prompt's visual plan is written as stage direction ("Split-
# screen: Nomura's jellyfish next to an adult human silhouette for
# scale", "lower-third cites detikInet", "animated neurotoxin warning
# icon appears"). No archive or stock catalogue contains such a shot, so
# searching with the raw intent — and verifying candidates against it —
# produced the MM25 run's nonsense matches (a bearded man's portrait
# passed as "human scale"; a hydra microscopy still passed as tentacles).
# The intent stays on the record for the human editor, but search and
# verification use a normalised, filmable form: concrete subject +
# movement + setting, with the staging vocabulary removed.

_STAGE_META_RE = re.compile(
    r"\b(split[- ]screen|overlay|lower[- ]third|graphics?|icons?|captions?|"
    r"diagrams?|animat\w*|markers?|on[- ]screen|prompts?|cites?|citations?|"
    r"match\s+cut)\b",
    re.IGNORECASE,
)
_OVERLAY_BESIDE_RE = re.compile(
    r"overlay\s+beside\s+(.+?)(?:\s+footage)?\s*$", re.IGNORECASE
)
_SHOT_OF_RE = re.compile(
    r"^(?:[a-z][a-z-]*\s+){0,3}?(?:shot|clip|footage|video)\s+of\s+",
    re.IGNORECASE,
)
_CAMERA_MOVE_RE = re.compile(
    r"^(?:slow\s+)?(?:push[- ]in|pull[- ]out|zoom(?:\s+in|\s+out)?|orbit|"
    r"pan|dolly|tracking)\s+(?:on|around|to|across)\s+",
    re.IGNORECASE,
)
_RETURN_TO_RE = re.compile(r"^return\s+to\s+", re.IGNORECASE)
_LEAD_PREFIX_RE = re.compile(
    r"^(?:split[- ]screen\s*:\s*|news[- ]style\s+)", re.IGNORECASE
)
_SCALE_TAIL_RE = re.compile(
    r"\s+(?:next\s+to|beside)\s+.*?\bfor\s+(?:scale|comparison)\b.*$"
    r"|\s+for\s+(?:scale|comparison)\b.*$",
    re.IGNORECASE,
)
_MUSIC_TAIL_RE = re.compile(r"\s+as\s+the\s+music\b.*$", re.IGNORECASE)


def _clean_search_part(part):
    """One comma/semicolon part of a visual intent, staging removed."""
    part = part.strip(" .")
    if not part:
        return ""
    if re.match(r"^with\s+", part, flags=re.IGNORECASE) and (
        _STAGE_META_RE.search(part)
        or re.search(r"\bfor\s+(?:scale|comparison)\b", part, flags=re.IGNORECASE)
    ):
        # A ", with ..." tail that only adds staging (a shadow for
        # comparison, a marker across the screen) is not footage.
        return ""
    part = _LEAD_PREFIX_RE.sub("", part)
    beside = _OVERLAY_BESIDE_RE.search(part)
    if beside:
        # "Measured graphic overlay beside lion's mane jellyfish footage"
        # stages a graphic, but names a filmable subject: keep the subject.
        part = beside.group(1).strip()
    elif _STAGE_META_RE.search(part):
        # A part that stages something unfilmable is dropped — unless
        # only its "with ..." tail does ("Calm ocean surface with a
        # comment icon overlay ..."), in which case the head survives.
        head = re.split(r"\s+with\s+", part, maxsplit=1)[0]
        if head != part and not _STAGE_META_RE.search(head):
            part = head
        else:
            return ""
    part = _SCALE_TAIL_RE.sub("", part)
    part = _MUSIC_TAIL_RE.sub("", part)
    part = re.sub(r"\s+out\s+of\s+frame\b", "", part)
    part = re.sub(r"\bsilhouettes?\b", "", part)
    for pattern in (_SHOT_OF_RE, _CAMERA_MOVE_RE, _RETURN_TO_RE):
        part = pattern.sub("", part)
    part = re.sub(r"^(?:the|a|an)\s+", "", part.strip(), flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", part).strip(" .,")


def normalize_search_visual(visual, sentence=""):
    """Normalise one sentence's stage-direction intent into a filmable
    search phrase: concrete subject + movement + setting.

    Pure and deterministic. The original intent is never modified; the
    caller stores this alongside it as ``search_visual``. Returns "" when
    the intent stages nothing filmable at all (an animated diagram, an
    icon) — the footage stage then works from the narration itself.
    """
    text = re.sub(r"\s+", " ", str(visual or "")).strip()
    if not text:
        return ""
    parts = []
    for clause in re.split(r"[.;]", text):
        for raw in clause.split(","):
            cleaned = _clean_search_part(raw)
            if cleaned:
                parts.append(cleaned)
    return ", ".join(parts)


_SEARCH_FALLBACK_STOPWORDS = frozenset(
    "a an the and or of to in on for with from by at as is are was were be "
    "been it its this that these those their they them then than into over "
    "under before after when while can could will would has have had not "
    "no so such".split()
)


def _sentence_search_fallback(sentence, topic=""):
    """Content words of the narration itself (or, failing that, the topic).

    MM28: a sentence whose intent stages only a diagram normalises to ""
    (sentences 3 and 8 of the "jamur parasit" package), and Fase B then
    had no visual query for it at all. The narration's own content words
    are a worse query than a filmable intent but a far better one than
    nothing.
    """
    for text in (sentence, topic):
        words = []
        for word in re.findall(r"[a-z0-9]+", str(text or "").lower()):
            if (
                len(word) > 3
                and word not in _SEARCH_FALLBACK_STOPWORDS
                and word not in words
            ):
                words.append(word)
            if len(words) >= 6:
                break
        if words:
            return " ".join(words)
    return ""


def search_visual_for(visual, sentence="", topic=""):
    """The footage-stage query for one sentence.

    The filmable normalisation of the intent; when the intent stages
    nothing filmable (a diagram, a map, an icon) the query falls back to
    the narration's content words, so a sentence that HAS a visual intent
    never reaches Fase B with an empty search_visual.
    """
    search_visual = normalize_search_visual(visual, sentence)
    if not search_visual and str(visual or "").strip():
        search_visual = _sentence_search_fallback(sentence, topic)
    return search_visual


# --------------------------------------------------------------------------
# Parsing the model's sectioned answer
# --------------------------------------------------------------------------

def _split_sections(raw_text):
    matches = list(_SECTION_RE.finditer(str(raw_text or "")))
    sections = {}
    for index, match in enumerate(matches):
        name = match.group(1).upper()
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(raw_text)
        body = (match.group(2) + str(raw_text)[start:end]).strip()
        sections[name] = body
    return sections


def _split_script_paragraphs(body):
    """Split the DOCUMENTARY SCRIPT body into marked paragraphs (MM29).

    The script is plain paragraphs without numbers, separated by blank
    lines. A body written one paragraph per line (no blank lines) is
    split per line instead; a single wrapped block stays one paragraph.
    """
    text = str(body or "").strip()
    # Models sometimes wrap the whole script in straight quotes.
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1].strip()
    blocks = [block for block in re.split(r"\n\s*\n", text) if block.strip()]
    if len(blocks) == 1 and "\n" in blocks[0]:
        blocks = [line for line in blocks[0].splitlines() if line.strip()]
    return [re.sub(r"\s+", " ", block).strip() for block in blocks]


def _parse_sources(body):
    """Parse SOURCES & REFERENCES into per-paragraph source records."""
    sources = []
    for line in str(body or "").splitlines():
        line = line.strip(" -\t")
        if not line:
            continue
        url_match = _URL_RE.search(line)
        url = url_match.group(0).rstrip(".,") if url_match else ""
        numbers = [
            int(n) for n in re.findall(
                r"(?:kalimat|sentence|sentences?|paragraf|paragraphs?)\s*([0-9]+(?:\s*[-,danand]+\s*[0-9]+)*)",
                line, flags=re.IGNORECASE,
            )
            for n in re.findall(r"[0-9]+", n)
        ]
        if not numbers:
            lead = re.match(r"^\[?([0-9]+)[\]\)\.\:]", line)
            if lead:
                numbers = [int(lead.group(1))]
        name = _URL_RE.sub("", line).strip(" -—:0123456789.)[](")
        name = re.sub(r"^(kalimat|sentence|paragraf|paragraph)\s*[0-9,\s\-danand]*[:\-]?", "", name, flags=re.IGNORECASE).strip(" -—:")
        sources.append({
            "paragraphs": numbers,
            "name": name or (url or line)[:120],
            "url": url,
            "raw": line,
        })
    return sources


_SHARE_MARKERS = ("berbagi klip", "shares the clip", "same clip as")


def _parse_paragraph_visuals(body):
    """Parse VISUAL PLAN into per-paragraph visual records (MM29).

    Entries are numbered by the paragraph they illustrate
    ("1. <visual intent>"); an entry that wraps continues on the
    following unnumbered lines.
    """
    entries = []
    current = None
    for raw_line in str(body or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        probe = line.lstrip("-* ").strip()
        start = re.match(r"^(\d{1,2})[\.\)]\s*(.*)$", probe)
        if start:
            if current:
                entries.append(current)
            current = {
                "number": int(start.group(1)),
                "visual": start.group(2).lstrip("* ").strip(),
                "share_with_previous": False,
            }
        elif current is not None:
            current["visual"] = (current["visual"] + " " + line).strip()
    if current:
        entries.append(current)
    for entry in entries:
        lowered = entry["visual"].lower()
        entry["share_with_previous"] = any(
            marker in lowered for marker in _SHARE_MARKERS
        )
    entries.sort(key=lambda item: item["number"])
    return entries


def parse_script_package(raw_text, topic=""):
    """Parse one model answer into the draft package (no validation yet).

    MM29: the model's unit is the paragraph. The internal per-sentence
    records Fase B consumes are derived by splitting each paragraph into
    sentences; every sentence inherits its paragraph's visual intent and
    source, and sentences after the first in a paragraph ride on the
    paragraph's clip (``share_with_previous``), exactly as if the plan
    had marked them so.
    """
    sections = _split_sections(raw_text)
    marked_paragraphs = _split_script_paragraphs(
        sections.get("DOCUMENTARY SCRIPT", "")
    )
    mood_raw = str(sections.get("MOOD", "") or "").strip().lower()
    mood_word = re.split(r"[^a-z]+", mood_raw)[0] if mood_raw else ""
    mood = _MOOD_ALIASES.get(mood_word, mood_word)
    sources = _parse_sources(sections.get("SOURCES & REFERENCES", ""))
    visual_entries = _parse_paragraph_visuals(sections.get("VISUAL PLAN", ""))
    visuals_by_paragraph = {e["number"]: e for e in visual_entries}
    sources_by_paragraph = {}
    for source in sources:
        for number in source.get("paragraphs") or []:
            current = sources_by_paragraph.get(number)
            if current is None or (not current.get("url") and source.get("url")):
                sources_by_paragraph[number] = source

    facts = []
    paragraphs = []
    sentence_records = []
    for p_index, marked_p in enumerate(marked_paragraphs, 1):
        clean_p, p_facts = strip_fact_markup(marked_p)
        facts.extend(p_facts)
        entry = visuals_by_paragraph.get(p_index, {})
        visual = entry.get("visual", "")
        paragraph_share = bool(entry.get("share_with_previous"))
        source = sources_by_paragraph.get(p_index, {})
        numbers = []
        for position, sentence in enumerate(split_script_sentences(clean_p)):
            number = len(sentence_records) + 1
            # The paragraph's first sentence shares only when the plan
            # marks the paragraph itself as sharing; later sentences of
            # the paragraph always ride on the paragraph's clip.
            share = paragraph_share if position == 0 else True
            if number == 1:
                share = False
            sentence_records.append({
                "number": number,
                "sentence": sentence,
                "paragraph": p_index,
                "source_name": source.get("name", ""),
                "source_url": source.get("url", ""),
                "visual": visual,
                # MM26: the filmable form of the intent, used for footage
                # search and vision verification; "visual" stays untouched
                # as the human-facing stage direction. MM28: a diagram-only
                # intent falls back to the narration's content words instead
                # of leaving the sentence without any query.
                "search_visual": search_visual_for(visual, sentence, topic=topic),
                "share_with_previous": share,
            })
            numbers.append(number)
        paragraphs.append({
            "number": p_index,
            "text": clean_p,
            "marked": marked_p,
            "sentence_numbers": numbers,
            "visual": visual,
            "source_name": source.get("name", ""),
            "source_url": source.get("url", ""),
            "search_visual": search_visual_for(visual, clean_p, topic=topic),
        })

    clean = " ".join(paragraph["text"] for paragraph in paragraphs)
    return {
        "title": str(sections.get("DOCUMENTARY TITLE", "") or "").strip().strip('"'),
        "script_marked": " ".join(marked_paragraphs),
        "script_clean": clean,
        "facts": facts,
        "word_count": count_words(clean),
        "word_count_claimed": sections.get("WORD COUNT", "").strip(),
        "mood": mood,
        "mood_raw": mood_raw,
        "sources": sources,
        "paragraphs": paragraphs,
        "paragraph_count": len(paragraphs),
        "sentences": sentence_records,
        "sentence_count": len(sentence_records),
    }


def _paragraphs_of(package):
    """Paragraph records of a package, derived from sentences if absent.

    Packages parsed before MM29 (and hand-built test packages) carry no
    "paragraphs" list; each sentence then stands as its own paragraph so
    validation and chat rendering keep working on them.
    """
    paragraphs = package.get("paragraphs")
    if paragraphs:
        return paragraphs
    marked = _marked_sentences(package) if package.get("sentences") else {}
    derived = []
    for record in package.get("sentences", []):
        derived.append({
            "number": record.get("paragraph") or record["number"],
            "text": record["sentence"],
            "marked": marked.get(record["number"], record["sentence"]),
            "sentence_numbers": [record["number"]],
            "visual": record.get("visual", ""),
            "source_name": record.get("source_name", ""),
            "source_url": record.get("source_url", ""),
        })
    return derived


def validate_script_package(package):
    """Structural contract checks. Returns a list of problems (empty = ok)."""
    problems = []
    clean = package.get("script_clean", "")
    sentences = split_script_sentences(clean)
    if not package.get("title"):
        problems.append("DOCUMENTARY TITLE is empty.")
    if package.get("word_count", 0) > MAX_SCRIPT_WORDS:
        problems.append(
            f"Script is {package['word_count']} words; the limit is "
            f"{MAX_SCRIPT_WORDS} including hook and CTA."
        )
    if package.get("word_count", 0) < 10:
        problems.append("Script is implausibly short (< 10 words).")
    if not sentences:
        problems.append("DOCUMENTARY SCRIPT produced no sentences.")
        return problems
    first = sentences[0]
    if "what if" not in first.lower():
        problems.append("The opening hook does not use the required 'What if...' framing.")
    if not first.rstrip().endswith("?"):
        problems.append("The opening hook is not a question.")
    if not clean.rstrip().rstrip('"').endswith(COMMENT_CTA):
        problems.append(
            "The script does not end with the exact comment CTA: " + COMMENT_CTA
        )
    if package.get("mood") not in MOODS:
        problems.append(
            f"MOOD must be one of {', '.join(MOODS)}; got {package.get('mood_raw')!r}."
        )
    if not package.get("sources"):
        problems.append("SOURCES & REFERENCES is empty.")
    for paragraph in _paragraphs_of(package):
        if not paragraph.get("visual"):
            problems.append(
                f"Paragraph {paragraph['number']} has no visual intent "
                "in the plan."
            )
        if not (paragraph.get("source_url") or paragraph.get("source_name")):
            problems.append(
                f"Paragraph {paragraph['number']} has no mapped source."
            )
    return problems


# --------------------------------------------------------------------------
# Fact-check attachment
# --------------------------------------------------------------------------

def _sentence_index_for_claim(claim, sentences):
    claim_norm = main._normalise_for_match(claim)
    if not claim_norm:
        return None
    claim_words = {w for w in claim_norm.split() if len(w) > 3}
    best, best_ratio = None, 0.0
    for index, sentence in enumerate(sentences, 1):
        sentence_norm = main._normalise_for_match(sentence)
        if claim_norm in sentence_norm:
            return index
        words = {w for w in sentence_norm.split() if len(w) > 3}
        if claim_words:
            ratio = len(claim_words & words) / float(len(claim_words))
            if ratio > best_ratio:
                best, best_ratio = index, ratio
    return best if best_ratio >= main.CLAIM_PRESENCE_RATIO else None


def fact_check_package(package, research_data):
    """Verify the clean script's claims and attach per-sentence verdicts.

    Uses the monolith's own claim analysis + verification so Fase A can never
    be weaker than the old pipeline. Returns the fact_check record; the
    package gains a ``fact_check`` key and per-sentence ``fact_check`` fields.
    """
    clean = package["script_clean"]
    sentences = [record["sentence"] for record in package["sentences"]]
    analysis = main.analyse_script_claims(clean)
    claims = analysis.get("claims") or []
    if not claims:
        record = {
            "overall": "pass" if not analysis.get("error") else "unknown",
            "checked": 0, "supported": 0, "unsupported": 0, "contradicted": 0,
            "provider": analysis.get("provider"),
            "note": "No factual claims were extracted from the script.",
        }
        package["fact_check"] = record
        return record
    verification = main._verify_claims(clean, claims, research_data, label="MM20 fact check")
    per_sentence = {}
    for item in verification.get("claims", []):
        index = _sentence_index_for_claim(item.get("claim", ""), sentences)
        if index is None:
            continue
        slot = per_sentence.setdefault(index, {"verdict": "supported", "claims": []})
        slot["claims"].append({
            "claim": item.get("claim", ""),
            "verdict": item.get("verdict", "unsupported"),
            "evidence": item.get("evidence", ""),
        })
        rank = {"supported": 0, "unsupported": 1, "contradicted": 2}
        if rank[item.get("verdict", "unsupported")] > rank[slot["verdict"]]:
            slot["verdict"] = item.get("verdict", "unsupported")
    for record in package["sentences"]:
        record["fact_check"] = per_sentence.get(record["number"])
    record = {
        "overall": verification.get("overall", "fail"),
        "checked": verification.get("checked", 0),
        "supported": verification.get("supported", 0),
        "unsupported": verification.get("unsupported", 0),
        "contradicted": verification.get("contradicted", 0),
        "provider": verification.get("provider"),
        "per_sentence": {str(k): v for k, v in sorted(per_sentence.items())},
    }
    package["fact_check"] = record
    return record


# --------------------------------------------------------------------------
# Generation + phase runner
# --------------------------------------------------------------------------

# MM28: the draft is the one call whose output quality is the product, so
# it asks the text router for the writing routes first (OpenRouter's and
# Groq's larger models, then Gemini). Cloudflare — whose small chat model
# produced the generic "jamur parasit" draft while its quota pool looked
# healthiest — remains only as the fallback tier.
DRAFT_ROUTE_PREFERENCE = ("OpenRouter", "Groq", "Gemini")


def generate_script_package(topic, research_data, attempts=3):
    """Generate + parse + validate a draft, retrying with feedback.

    Structural contract failures and fact-check contradictions are fed back
    into one regeneration, mirroring the monolith's repair-loop discipline.
    A "revise" fact-check verdict (claims the research could not support)
    earns ONE targeted regeneration naming the unsupported claims (MM28);
    a draft that is still revised after that does not block: the human
    checkpoint is exactly where flagged sentences get decided.
    """
    brief = (research_data or {}).get("brief")
    feedback = ""
    last_problems = []
    revise_regen_used = False
    for attempt in range(1, attempts + 1):
        prompt = load_master_prompt(topic, research_brief=brief)
        if feedback:
            prompt += (
                "\n\nPERBAIKAN WAJIB dari percobaan sebelumnya:\n" + feedback
                + "\nTulis ulang naskah dari awal dan patuhi seluruh ketentuan."
            )
        # The master prompt's contract is a sectioned TEXT document, so this
        # must go through the text-mode provider call: the JSON helper's
        # system prompt forces a JSON object, which the section parser
        # (correctly) reads as an empty draft (production run 47144019001).
        raw_text, provider = main.call_text_with_providers(
            prompt, label="MM20 script draft", prefer=DRAFT_ROUTE_PREFERENCE
        )
        package = parse_script_package(raw_text, topic=topic)
        package["provider"] = provider
        package["topic"] = topic
        problems = validate_script_package(package)
        if not problems:
            record = fact_check_package(package, research_data)
            if record["overall"] == "revise":
                unsupported = [
                    item["claim"][:120]
                    for items in record["per_sentence"].values()
                    for item in items["claims"]
                    if item["verdict"] == "unsupported"
                ]
                if not unsupported or revise_regen_used or attempt >= attempts:
                    package["attempt"] = attempt
                    return package
                revise_regen_used = True
                problems = [
                    "Fact-check could not support these claims from the "
                    "research material; rewrite them so the research "
                    "supports them, or drop them: "
                    + "; ".join(unsupported)
                ]
            elif record["overall"] != "fail":
                package["attempt"] = attempt
                return package
            else:
                problems = [
                    "Fact-check contradicted these claims; rewrite them from the "
                    "research material or drop them: "
                    + "; ".join(
                        item["claim"][:120]
                        for items in record["per_sentence"].values()
                        for item in items["claims"]
                        if item["verdict"] == "contradicted"
                    )
                ]
        last_problems = problems
        feedback = "\n".join(f"- {problem}" for problem in problems)
        print(f"MM20 script draft attempt {attempt} rejected: {feedback}")
        # Diagnosability: the validation problems alone do not show what the
        # provider actually answered (a JSON object, an apology, an empty
        # reply all parse to the same empty draft). Log the head of the raw
        # reply so the next failure is readable from the log, not guessed.
        print(
            "MM20 script draft raw reply (first 500 chars): "
            + repr(str(raw_text or "")[:500])
        )
    raise RuntimeError(
        "The script draft could not satisfy the contract after "
        f"{attempts} attempt(s): " + "; ".join(last_problems)
    )


def _paragraph_fact_check_verdicts(package):
    """Worst fact-check verdict per paragraph, from the sentence records."""
    rank = {"supported": 0, "unsupported": 1, "contradicted": 2}
    worst = {}
    for record in package.get("sentences", []):
        check = record.get("fact_check")
        if not check:
            continue
        number = record.get("paragraph") or record["number"]
        verdict = check.get("verdict", "supported")
        if number not in worst or rank.get(verdict, 0) > rank.get(worst[number], 0):
            worst[number] = verdict
    return worst


def render_chat_draft(package):
    """The chat-ready draft text: what the operator pastes to the user.

    MM29 layout (the operator's editing format): the script as unnumbered
    plain paragraphs with their fact markup, then the visual intents and
    the sources as two separate lists below it, each numbered by the
    paragraph it belongs to. A fact-check warning rides on the flagged
    paragraph's source-list entry, keeping the script itself clean.
    """
    fact_check = package.get("fact_check") or {}
    lines = [
        f"# {package['title']}",
        "",
        f"MOOD: {package['mood']} · {package['word_count']} kata · "
        f"Fact-check: {fact_check.get('overall', 'unknown')} "
        f"({fact_check.get('supported', 0)}/{fact_check.get('checked', 0)} klaim didukung)",
        "",
    ]
    paragraphs = _paragraphs_of(package)
    for paragraph in paragraphs:
        lines.append(paragraph.get("marked") or paragraph.get("text", ""))
        lines.append("")
    lines.append("**Visual per paragraf:**")
    for paragraph in paragraphs:
        lines.append(f"{paragraph['number']}. {paragraph.get('visual') or '—'}")
    lines.append("")
    lines.append("**Sumber per paragraf:**")
    verdicts = _paragraph_fact_check_verdicts(package)
    for paragraph in paragraphs:
        source = paragraph.get("source_name") or ""
        if paragraph.get("source_url"):
            source = f"{source} ({paragraph['source_url']})".strip()
        line = f"{paragraph['number']}. {source or '—'}"
        verdict = verdicts.get(paragraph["number"])
        if verdict and verdict != "supported":
            line += f" ⚠️ Fact-check: {verdict} — periksa paragraf ini."
        lines.append(line)
    lines.append("")
    lines.append("**Sumber (frame penutup video):**")
    seen = set()
    for record in package["sentences"]:
        key = record.get("source_url") or record.get("source_name")
        if key and key not in seen:
            seen.add(key)
            label = record.get("source_name") or record.get("source_url")
            lines.append(f"- {label} — {record.get('source_url', '')}".rstrip(" —"))
    return "\n".join(lines).strip() + "\n"


_MARKUP_TOKENS = ("**", "<u>", "</u>")


def _offset_map(marked_text):
    """Map every plain-text offset to its offset in the marked text.

    Markup tokens contribute no plain characters, so a single pass builds
    ``plain_to_marked`` where index i is the marked offset at which plain
    character i begins, plus a final entry for the end of the plain text.
    Whitespace runs are collapsed exactly as in strip_fact_markup, so the
    plain text here equals the clean script.
    """
    plain_chars = []
    plain_to_marked = []
    i = 0
    pending_space = False
    space_marked_at = 0
    while i < len(marked_text):
        token = next((t for t in _MARKUP_TOKENS if marked_text.startswith(t, i)), None)
        if token:
            i += len(token)
            continue
        char = marked_text[i]
        if char.isspace():
            if plain_chars and not pending_space:
                pending_space = True
                space_marked_at = i
            i += 1
            continue
        if pending_space:
            plain_chars.append(" ")
            plain_to_marked.append(space_marked_at)
            pending_space = False
        plain_chars.append(char)
        plain_to_marked.append(i)
        i += 1
    plain_to_marked.append(len(marked_text.rstrip()) if plain_chars else 0)
    return "".join(plain_chars), plain_to_marked


def _marked_sentences(package):
    """Map sentence numbers to their marked (annotated) sentence text."""
    marked = package.get("script_marked", "")
    clean_sentences = [r["sentence"] for r in package["sentences"]]
    plain, plain_to_marked = _offset_map(marked)
    result = {}
    cursor = 0
    for index, sentence in enumerate(clean_sentences, 1):
        position = plain.find(sentence, cursor)
        if position < 0:
            result[index] = sentence
            continue
        start = plain_to_marked[position]
        end = plain_to_marked[position + len(sentence)]
        # Include markup tokens that hug the sentence on either side (the
        # opening ** of a fact span sits just before its first plain char).
        moved = True
        while moved:
            moved = False
            for token in _MARKUP_TOKENS:
                if start >= len(token) and marked[start - len(token):start] == token:
                    start -= len(token)
                    moved = True
                if marked[end:end + len(token)] == token:
                    end += len(token)
                    moved = True
        result[index] = marked[start:end].strip()
        cursor = position + len(sentence)
    return result


def translate_topic_to_english(topic):
    """English rendering of a topic for the research stage (MM28).

    Goes through the pipeline's existing text-provider path — no new
    dependency. Any provider failure degrades to "", and research then
    runs exactly as it did before MM28.
    """
    topic = str(topic or "").strip()
    if not topic:
        return ""
    try:
        raw, _provider = main.call_text_with_providers(
            "Translate this documentary topic into English. Reply with ONLY "
            "the translated topic phrase: no quotes, no explanation, no "
            "trailing punctuation.\n\nTOPIC: " + topic,
            label="MM28 topic translation",
        )
    except Exception:
        return ""
    text = str(raw or "").strip()
    if not text:
        return ""
    line = " ".join(text.splitlines()[0].split()).strip("\"'").rstrip(".")
    return line[:120].strip()


def run_script_phase(topic, out_dir, attempts=3):
    """Run Fase A end to end and write the draft package. Stops at the draft."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    previous_cwd = os.getcwd()
    os.chdir(out)
    try:
        research_data = research_module.research_topic(
            topic, translator=translate_topic_to_english
        )
        research_module.write_research_files(research_data)
        package = generate_script_package(topic, research_data, attempts=attempts)
        research_module.write_research_files(research_data, {
            "overall": package["fact_check"]["overall"],
            "checked": package["fact_check"]["checked"],
            "supported": package["fact_check"]["supported"],
            "unsupported": package["fact_check"]["unsupported"],
            "contradicted": package["fact_check"]["contradicted"],
            "claims": [],
        })
    finally:
        os.chdir(previous_cwd)
    (out / "draft_package.json").write_text(
        json.dumps(package, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (out / "draft_for_chat.md").write_text(render_chat_draft(package), encoding="utf-8")
    (out / "script_clean.txt").write_text(package["script_clean"] + "\n", encoding="utf-8")
    print(
        f"MM20 script draft ready: {package['word_count']} words, "
        f"{package['sentence_count']} sentences, fact-check "
        f"{package['fact_check']['overall']} — waiting for the human edit."
    )
    return package


def main_cli(argv=None):
    parser = argparse.ArgumentParser(description="MM20 Fase A — script draft phase")
    parser.add_argument("--topic", required=True)
    parser.add_argument("--out", default="output/mm20_script")
    parser.add_argument("--attempts", type=int, default=3)
    args = parser.parse_args(argv)
    run_script_phase(args.topic, args.out, attempts=args.attempts)
    return 0


if __name__ == "__main__":
    sys.exit(main_cli())
