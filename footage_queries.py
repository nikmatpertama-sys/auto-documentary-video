"""Footage query planning.

Stock-archive and web-search APIs treat a multi-word query as an AND of every
term. A natural-language scene query such as "ant colony underground tunnels
macro" therefore returns nothing at all, which is indistinguishable from "no
relevant footage exists". This module builds the missing bridge:

* short, subject-preserving query layers (subject + shot, subject alone),
* synonym variants so a catalog that calls an ant an "insect" is still found,
* provider-side relaxation plans for engines that AND every term.

Nothing here decides whether a clip is acceptable. Every clip produced through a
relaxed query still has to pass the metadata anchors and the AI visual review.
"""

from __future__ import annotations

import re

# Words that describe how a shot is filmed or edited, not what it contains.
SHOT_WORDS = {
    "macro", "closeup", "close", "extreme", "detail", "slowmotion", "slow",
    "motion", "cinematic", "aerial", "drone", "underwater", "timelapse",
    "time", "lapse", "hyperlapse", "broll", "b", "roll", "stock", "clip",
    "footage", "video", "shot", "scene", "wide", "medium", "pov", "4k", "8k",
    "hd", "uhd", "ultra", "high", "quality", "resolution", "footage4k",
}

STOP_WORDS = {
    "the", "and", "for", "with", "from", "into", "that", "this", "over", "of",
    "under", "through", "about", "near", "on", "in", "at", "to", "by", "as",
    "an", "a", "is", "are", "be", "it", "its", "their", "they", "while",
    "during", "inside", "within", "across", "onto", "up", "down", "out",
    "very", "some", "many", "more", "most", "much", "such", "than", "then",
    "also", "into", "over", "around", "between", "behind", "above", "below",
    # MM19: question words are sentence openers, never subjects. Without
    # them the capitalised-phrase fallback turned "How did the tower..."
    # into a fake entity {"name": "How"} and then searched "How close up".
    "how", "what", "when", "where", "who", "why", "which", "whom", "whose",
}

# MM19: words that can never be part of a proper-noun subject in this
# pipeline. Narration prose leaks them into entity lists ("the tower rose"
# became the fake entity "Eiffel Tower Rose"); a generic-type entity
# containing one of them is a sentence fragment, not a subject.
SPURIOUS_ENTITY_WORDS = frozenset({
    "how", "what", "when", "where", "who", "why", "which", "whom", "whose",
    "rose", "rises", "stood", "stands", "became", "began", "begins",
    "opened", "reached", "grew", "grows", "fell", "falls", "built",
    "topped", "changed", "held", "claimed", "called", "showed", "used",
    "made", "took", "went", "came", "gave", "saw", "left", "kept",
    "brought", "designed", "unveiled", "surpassed", "supported",
    "expanded", "swayed", "climbed", "flocked",
})


def is_spurious_entity_name(name):
    """True when a generic-type entity name is prose leakage, not a subject.

    Only ever applied to untyped ("entity") names: a typed entity (person,
    place, event, ...) is trusted, because its type already says what it is.
    """
    words = re.findall(r"[A-Za-z']+", str(name or "").lower())
    if not words:
        return True
    return any(word in SPURIOUS_ENTITY_WORDS for word in words)

# Canonical subject -> search aliases. Deliberately conservative: synonyms only
# widen the search, they never lower the acceptance bar.
SYNONYM_GROUPS = {
    "ant": {"ant", "ants", "formicidae", "ant colony", "ant nest", "insect"},
    "termite": {"termite", "termites", "isoptera", "white ant"},
    "bee": {"bee", "bees", "honeybee", "honey bee", "apis", "pollinator"},
    "wasp": {"wasp", "wasps", "hornet", "vespa"},
    "butterfly": {"butterfly", "butterflies", "moth", "lepidoptera", "caterpillar"},
    "beetle": {"beetle", "beetles", "coleoptera"},
    "spider": {"spider", "spiders", "arachnid", "web", "tarantula"},
    "insect": {"insect", "insects", "bug", "bugs", "arthropod", "invertebrate"},
    "worm": {"worm", "worms", "earthworm", "annelid", "larva"},
    "plankton": {"plankton", "zooplankton", "phytoplankton", "krill"},
    "bird": {"bird", "birds", "avian", "parrot", "macaw", "eagle", "hummingbird"},
    "fish": {"fish", "fishes", "reef fish", "school of fish", "tropical fish"},
    "shark": {"shark", "sharks", "great white", "hammerhead"},
    "whale": {"whale", "whales", "humpback", "orca", "cetacean"},
    "dolphin": {"dolphin", "dolphins", "porpoise"},
    "frog": {"frog", "frogs", "toad", "amphibian", "tadpole"},
    "snake": {"snake", "snakes", "serpent", "python", "cobra"},
    "lizard": {"lizard", "lizards", "gecko", "iguana", "reptile"},
    "mammal": {"mammal", "mammals", "animal", "animals", "wildlife", "fauna"},
    "tree": {"tree", "trees", "trunk", "timber", "woodland"},
    "forest": {"forest", "forests", "woodland", "woods", "jungle", "rainforest"},
    "rainforest": {"rainforest", "rain forest", "jungle", "tropical forest", "amazon"},
    "canopy": {"canopy", "treetop", "treetops", "tree crown", "foliage"},
    "leaf": {"leaf", "leaves", "foliage", "frond"},
    "flower": {"flower", "flowers", "bloom", "blossom", "petal"},
    "orchid": {"orchid", "orchids", "orchidaceae"},
    "moss": {"moss", "mosses", "lichen", "bryophyte"},
    "fungus": {"fungus", "fungi", "mushroom", "mushrooms", "mycelium"},
    "bacteria": {"bacteria", "bacterium", "microbe", "microbes", "microorganism"},
    "cell": {"cell", "cells", "cellular", "microscopic", "microscope"},
    "coral": {"coral", "corals", "reef", "coral reef"},
    "ocean": {"ocean", "sea", "marine", "seawater", "underwater"},
    "river": {"river", "rivers", "stream", "tributary", "waterway"},
    "waterfall": {"waterfall", "waterfalls", "cascade", "falls"},
    "desert": {"desert", "dunes", "arid", "sand"},
    "glacier": {"glacier", "glaciers", "ice", "iceberg", "ice sheet"},
    "volcano": {"volcano", "volcanoes", "lava", "eruption", "magma"},
    "mountain": {"mountain", "mountains", "peak", "summit", "range"},
    "cave": {"cave", "caves", "cavern", "stalactite"},
    "soil": {"soil", "earth", "dirt", "sediment", "ground"},
    "seed": {"seed", "seeds", "germination", "sprout"},
    "root": {"root", "roots", "root system", "rhizome"},
    "nest": {"nest", "nests", "burrow", "burrows", "mound", "tunnel", "tunnels"},
    "colony": {"colony", "colonies", "superorganism", "hive"},
    "larva": {"larva", "larvae", "grub", "caterpillar", "pupa", "pupae", "cocoon"},
    "egg": {"egg", "eggs", "brood"},
    "queen": {"queen", "queens", "queen ant", "monarch"},
    "predator": {"predator", "predators", "hunter", "hunting", "prey"},
    "climate": {"climate", "weather", "atmosphere", "temperature", "climate model"},
    "satellite": {"satellite", "satellites", "spaceborne", "remote sensing"},
    "space": {"space", "cosmos", "orbit", "galaxy", "nebula", "planet"},
    "mars": {"mars", "martian", "red planet", "rover"},
    "moon": {"moon", "lunar", "luna", "crater"},
    "city": {"city", "cities", "urban", "skyline", "street"},
    "ship": {"ship", "ships", "vessel", "cargo ship", "boat"},
    "factory": {"factory", "factories", "industrial", "machinery", "assembly line"},
    "human": {"human", "people", "person", "man", "woman", "crowd"},
    "brain": {"brain", "neuron", "neurons", "nervous system", "synapse"},
    "blood": {"blood", "vein", "veins", "artery", "circulation"},
    "skeleton": {"skeleton", "bone", "bones", "skull", "fossil"},
}

# Groups that name a specific organism or object rather than a habitat or scene.
# Only these get the "metadata must name the subject" rule; a generic forest clip
# is a legitimate answer to a forest scene, but a beetle is not an ant colony.
NARROW_SUBJECTS = {
    "ant", "termite", "bee", "wasp", "butterfly", "beetle", "spider",
    "worm", "fish", "shark", "whale", "dolphin", "frog", "snake", "lizard",
    "orchid", "moss", "fungus", "bacteria", "cell", "coral", "plankton",
    "larva", "queen",
}

GENERIC_ALIASES = {
    "insect", "insects", "bug", "bugs", "arthropod", "invertebrate",
    "animal", "animals", "wildlife", "fauna", "plant", "plants",
    "tree", "trees", "nature", "colony", "colonies", "nest", "nests",
    "burrow", "tunnel", "egg", "eggs", "predator", "hive",
}


def normalize(text):
    return re.findall(r"[a-z0-9']+", str(text or "").lower())


def specific_terms(canonical):
    """Aliases that genuinely name a narrow subject (empty for habitat groups)."""
    if not canonical or canonical not in NARROW_SUBJECTS:
        return set()
    terms = set()
    for alias in SYNONYM_GROUPS.get(canonical, ()):
        parts = normalize(alias)
        if len(parts) == 1 and parts[0] not in GENERIC_ALIASES:
            terms.add(parts[0])
    return terms


# Single-word aliases map directly; multi-word aliases are matched as phrases so
# a shared word cannot mislabel the subject ("tropical fish" must never make
# "tropical rainforest" resolve to the fish group).
_ALIAS_TO_CANONICAL = {}
_PHRASE_ALIASES = []
for _canonical, _aliases in SYNONYM_GROUPS.items():
    for _alias in _aliases:
        _parts = normalize(_alias)
        if len(_parts) == 1:
            _ALIAS_TO_CANONICAL.setdefault(_parts[0], _canonical)
        elif _parts:
            _PHRASE_ALIASES.append((_canonical, _parts))


def content_terms(text):
    """Meaningful query terms, in their original order, de-duplicated."""
    terms = []
    seen = set()
    for token in normalize(text):
        if token in STOP_WORDS or len(token) < 2:
            continue
        if token in seen:
            continue
        seen.add(token)
        terms.append(token)
    return terms


def canonical_subject(terms):
    """Canonical synonym group of the most subject-like term, if any."""
    term_set = set(terms)
    best = ""
    best_length = 0
    for canonical, parts in _PHRASE_ALIASES:
        if len(parts) > best_length and set(parts) <= term_set:
            best, best_length = canonical, len(parts)
    if best:
        return best
    for term in terms:
        if term in SHOT_WORDS:
            continue
        canonical = _ALIAS_TO_CANONICAL.get(term)
        if canonical:
            return canonical
    return ""


def subject_phrases(text, max_alias=4):
    """The subject phrase of a query plus its strongest aliases, in a stable order.

    The phrase that literally appears in the query comes first ("ant colony"
    before "ant"), then the canonical subject, then the remaining aliases. The
    order is deterministic so the generated searches can be reproduced.
    """
    terms = content_terms(text)
    term_set = set(terms)
    canonical = canonical_subject(terms)
    if not canonical:
        # No known synonym group: the first non-shot term is the subject.
        for term in terms:
            if term not in SHOT_WORDS:
                return [term] if term else []
        return []

    aliases = []
    in_query = []
    for alias in SYNONYM_GROUPS.get(canonical, ()):
        cleaned = " ".join(normalize(alias))
        if not cleaned or cleaned in aliases:
            continue
        aliases.append(cleaned)
        if set(normalize(cleaned)) <= term_set:
            in_query.append(cleaned)
    in_query.sort(key=lambda value: (-len(value.split()), len(value)))

    ordered = []
    for phrase in in_query + [canonical] + aliases:
        if phrase and phrase not in ordered:
            ordered.append(phrase)
    return ordered[:max_alias]


def layered_queries(query, narration="", limit=6):
    """Short-to-long query layers that keep the scene's subject intact.

    The full natural-language query is kept first (it is the most precise), and
    truncated/expanded layers follow because providers AND their terms. Every
    layer still names the scene's subject, so a short query never turns into a
    random search.
    """
    base_terms = content_terms(query)
    if not base_terms:
        base_terms = content_terms(narration)[:2]
    if not base_terms:
        return []

    subject = subject_phrases(query) or subject_phrases(narration) or base_terms[:1]
    subject_words = set(normalize(subject[0]))
    shot_terms = [term for term in base_terms if term in SHOT_WORDS][:1]
    qualifiers = [
        term for term in base_terms
        if term not in SHOT_WORDS and term not in subject_words
    ][:2]

    layers = [" ".join(base_terms)]
    for alias in subject[:2]:
        if qualifiers:
            layers.append(" ".join([alias] + qualifiers))
        if shot_terms:
            layers.append(" ".join([alias] + shot_terms))
    # The bare subject phrase is the highest-yield query of all: catalogs index
    # "ant colony" but rarely "ant colony underground tunnels macro".
    layers.append(subject[0])
    layers.append(" ".join(subject[:1] + qualifiers[:1]))
    layers.append(" ".join(subject[:1] + shot_terms[:1]))
    layers.append(" ".join(qualifiers[:2] + subject[:1]))

    ordered = []
    seen = set()
    for layer in layers:
        cleaned = " ".join(content_terms(layer)) if layer else ""
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        ordered.append(cleaned)
        if len(ordered) >= max(1, int(limit)):
            break
    return ordered


# ---------------------------------------------------------------------------
# MM31: the query ladder (footage query craft skill). A group's searches are
# built as a ladder whose rungs keep the sentence's subject and widen one
# step at a time: exact filmable intent -> subject phrase -> Latin name ->
# subject + action verb -> subject + shot type -> subject + habitat. A query
# made only of scenery words ("forest", "misty mountain") illustrates
# nothing; when one is produced at all it is demoted to the tail, never the
# lead - the MM29-era layered expansion let a bare "forest" outrank the
# mycelium subject of its own sentence.
# ---------------------------------------------------------------------------

GENERIC_SCENERY_TERMS = frozenset({
    "nature", "forest", "forests", "rainforest", "jungle", "woodland",
    "woods", "ocean", "sea", "mountain", "mountains", "landscape",
    "scenery", "sky", "sunset", "sunrise", "trees", "tree", "leaves",
    "leaf", "water", "river", "desert", "valley", "hills", "hill",
    "meadow", "wilderness", "earth", "planet", "world", "background",
    "undergrowth", "canopy", "treetops", "foliage", "greenery", "mist",
    "misty", "fog", "foggy", "clouds", "beach", "coast", "island",
    "lake", "snow", "rain", "storm", "field", "fields", "garden",
    "park", "wild", "outdoors", "environment", "habitat", "ecosystem",
    "tropical", "savanna", "savannah", "grassland", "wetland", "marsh",
    "swamp", "cave", "cliff", "waterfall", "valley",
})


def is_generic_scenery_query(query):
    """True when every content term of the query is scenery or shot filler.

    Such a query could illustrate a different documentary unchanged, which
    is the query craft skill's definition of too generic.
    """
    terms = content_terms(query)
    if not terms:
        return False
    return all(
        term in GENERIC_SCENERY_TERMS or term in SHOT_WORDS for term in terms
    )


def _gerund_base(token):
    """Approximate base form of an -ing verb for catalogue search."""
    stem = token[:-3]
    if len(stem) >= 2 and stem[-1] == stem[-2] and stem[-1] not in "aeiou":
        return stem[:-1]  # hopping -> hop
    if stem.endswith(("s", "x", "z", "c")) or len(stem) <= 3:
        return stem + "e"  # releasing -> release, biting -> bite
    return stem  # erupting -> erupt, growing -> grow


def _intent_action_verbs(*texts):
    """Action verbs a visual intent actually names, lexicon actions first.

    ``detect_actions`` matches whole tokens, so inflected narration
    ("erupts", "erupting") never fires it; the ladder de-inflects before
    matching, then adds the intent's own gerunds in base form.
    """
    tokens = []
    for text in texts:
        tokens.extend(normalize(text))
    bases = set(tokens)
    for token in tokens:
        if token.endswith("ing") and len(token) > 4:
            bases.add(_gerund_base(token))
        elif token.endswith("s") and len(token) > 3:
            bases.add(token[:-1])
    verbs = []
    for action, terms in ACTION_LEXICON.items():
        if action in bases or bases & terms:
            verbs.append(action)
    for token in tokens:
        if token.endswith("ing") and len(token) > 4:
            base = _gerund_base(token)
            if base and base not in verbs:
                verbs.append(base)
    return verbs


_SHOT_RUNG_WORDS = {
    "close_up": "macro close up",
    "aerial": "aerial",
    "archive": "archive footage",
    "process": "close up",
}


def _implied_shot_words(actions, *texts):
    """Shot-type words the intent implies (never the default 'wide')."""
    tokens = set()
    for text in texts:
        tokens.update(normalize(text))
    words = []
    for shot, terms in SHOT_TYPE_TERMS.items():
        if shot in ("wide", "portrait"):
            # Wide is the filler default; portrait footage is what the
            # portrait gate rejects anyway.
            continue
        if tokens & terms and _SHOT_RUNG_WORDS[shot] not in words:
            words.append(_SHOT_RUNG_WORDS[shot])
    if (
        "timelapse" in tokens
        or ("time" in tokens and "lapse" in tokens)
        or "grow" in actions
    ):
        if "timelapse" not in words:
            words.append("timelapse")
    return words


# Sentence prose defeats the lexicon's phrase matching whenever a name is
# followed by punctuation ("Ophiocordyceps unilateralis, drives ..."), so
# the ladder also reads Latin binomials straight from the text. The stop
# lists keep sentence furniture ("Unlike plants", "Carpenter ant") out of
# the Latin rung.
_BINOMIAL_STOP_GENERA = frozenset({
    "the", "its", "what", "when", "this", "that", "some", "many", "most",
    "unlike", "according", "their", "there", "these", "those", "about",
    "after", "before", "while", "where", "which", "would", "could",
    "should", "every", "other", "first", "second", "under", "over",
    "into", "from", "with", "without", "time",
})
_BINOMIAL_STOP_SPECIES = frozenset({
    "species", "plants", "animals", "people", "fungi", "insects",
    "years", "year", "world", "part", "kind", "type", "group", "family",
    "genus", "order", "class", "water", "land", "ant", "ants", "bee",
    "wasp", "fish", "bird", "tree", "leaf", "leaves",
})


def _text_binomials(text):
    """Latin binomials named in prose, in mention order."""
    names = []
    for match in re.finditer(r"\b([A-Z][a-z]{3,})\s+([a-z]{3,})\b", str(text or "")):
        genus, species = match.group(1), match.group(2)
        if genus.lower() in _BINOMIAL_STOP_GENERA:
            continue
        if species in _BINOMIAL_STOP_SPECIES:
            continue
        name = f"{genus} {species}"
        if name not in names:
            names.append(name)
    return names


def ladder_queries(search_visual, narration="", visual="", limit=10):
    """The ordered query ladder for one Fase B sentence group.

    Rungs: the exact filmable intent, the subject phrase(s), Latin-name
    queries, subject + action variants, subject + shot-type variants and
    finally subject + habitat. Pure-scenery queries are demoted to the
    tail wherever they were produced.
    """
    intent = " ".join(str(search_visual or "").split()).strip().rstrip(".")
    narration = str(narration or "")
    visual = str(visual or "")
    combined = " ".join(part for part in (intent, narration, visual) if part)

    subjects = []
    for text in (intent, narration):
        for phrase in subject_phrases(text):
            if (
                phrase
                and not is_generic_scenery_query(phrase)
                and phrase not in subjects
            ):
                subjects.append(phrase)
    if not subjects:
        terms = [
            term for term in content_terms(intent)
            if term not in GENERIC_SCENERY_TERMS and term not in SHOT_WORDS
        ]
        if terms:
            subjects.append(" ".join(terms[:2]))
    subject = subjects[0] if subjects else ""

    rungs = []
    seen_keys = set()

    def add(query):
        cleaned = " ".join(str(query or "").split()).strip()
        key = " ".join(content_terms(cleaned))
        if cleaned and key and key not in seen_keys:
            seen_keys.add(key)
            rungs.append(cleaned)

    add(intent)
    for phrase in subjects[:2]:
        add(phrase)
    # Binomials the narration literally names lead the Latin rung; the
    # lexicon's names for the matched entities follow.
    latin_names = _text_binomials(combined)
    for name in scientific_names_for(combined):
        if name not in latin_names:
            latin_names.append(name)
    for name in latin_names:
        add(f"{name} footage")
    actions = _intent_action_verbs(intent, visual, narration)
    if subject:
        for verb in actions[:2]:
            add(f"{subject} {verb}")
        for word in _implied_shot_words(actions, intent, visual)[:2]:
            add(f"{subject} {word}")
        environment = _environment_phrase(combined)
        if environment:
            add(f"{subject} {environment}")

    anchored = [query for query in rungs if not is_generic_scenery_query(query)]
    generic = [query for query in rungs if is_generic_scenery_query(query)]
    return (anchored + generic)[: max(1, int(limit))]


def provider_query_variants(query, max_variants=4):
    """Progressively shorter variants for engines that AND every term."""
    terms = content_terms(query)
    if not terms:
        return []
    variants = [" ".join(terms)]
    if len(terms) > 3:
        variants.append(" ".join(terms[:3]))
    if len(terms) > 2:
        variants.append(" ".join(terms[:2]))
    subject = subject_phrases(query)
    if subject:
        variants.append(subject[0])
    variants.append(terms[0])

    ordered = []
    seen = set()
    for variant in variants:
        if not variant or variant in seen:
            continue
        seen.add(variant)
        ordered.append(variant)
        if len(ordered) >= max(1, int(max_variants)):
            break
    return ordered

# ============================================================
# MM8 STAGE 2: SEMANTIC SCENE UNDERSTANDING
# ============================================================
#
# A scene is not one keyword. "Tesla and the war of the currents" needs a
# portrait of the man, a historical AC generator, a laboratory, an early power
# station and a modern grid: five different visual needs, not five synonyms of
# one phrase. This section turns a scene (AI-written narration and visual
# queries plus the documentary topic) into a structured research plan that the
# discovery layer can execute one need at a time.
#
# The lexicon is deliberately small and conservative: it only names entities
# whose historical, scientific and common spellings are actually known to this
# project. Unknown subjects still get a plan, built from the scene's own words.

ENTITY_LEXICON = {
    # People
    "nikola tesla": {
        "type": "person",
        "aliases": ["Nikola Tesla", "Tesla"],
        "historic_names": ["Nikola Tesla 1890", "Tesla in his laboratory"],
        "local_names": {"id": "Nikola Tesla"},
        "disambiguation": ["Serbian American inventor", "electrical engineer"],
        "archive_terms": ["Nikola Tesla portrait photograph", "Tesla laboratory archive"],
    },
    "thomas edison": {
        "type": "person",
        "aliases": ["Thomas Edison", "Edison"],
        "historic_names": ["Thomas Edison 1880s", "Edison Menlo Park laboratory"],
        "local_names": {"id": "Thomas Edison"},
        "disambiguation": ["American inventor", "electric light pioneer"],
        "archive_terms": ["Thomas Edison portrait photograph"],
    },
    "george westinghouse": {
        "type": "person",
        "aliases": ["George Westinghouse", "Westinghouse"],
        "historic_names": ["George Westinghouse 1890s"],
        "local_names": {"id": "George Westinghouse"},
        "disambiguation": ["American engineer", "Westinghouse Electric founder"],
        "archive_terms": ["George Westinghouse portrait photograph"],
    },
    "marie curie": {
        "type": "person",
        "aliases": ["Marie Curie", "Curie"],
        "historic_names": ["Marie Curie laboratory 1900s"],
        "local_names": {"id": "Marie Curie"},
        "disambiguation": ["physicist", "radiochemistry pioneer"],
        "archive_terms": ["Marie Curie portrait photograph"],
    },
    "ada lovelace": {
        "type": "person",
        "aliases": ["Ada Lovelace", "Lovelace"],
        "historic_names": ["Ada Lovelace portrait 1840s"],
        "local_names": {"id": "Ada Lovelace"},
        "disambiguation": ["mathematician", "first computer programmer"],
        "archive_terms": ["Ada Lovelace portrait engraving"],
    },
    "charles darwin": {
        "type": "person",
        "aliases": ["Charles Darwin", "Darwin"],
        "historic_names": ["Charles Darwin 1850s", "Darwin voyage Beagle"],
        "local_names": {"id": "Charles Darwin"},
        "disambiguation": ["naturalist", "evolution author"],
        "archive_terms": ["Charles Darwin portrait photograph"],
    },
    # Places
    "niagara falls": {
        "type": "place",
        "aliases": ["Niagara Falls", "Niagara"],
        "historic_names": ["Niagara Falls power station 1895", "Adams Power Plant Niagara"],
        "modern_terms": ["Niagara hydroelectric generating station"],
        "local_names": {"id": "Air Terjun Niagara"},
        "disambiguation": ["New York Canada border waterfall"],
        "archive_terms": ["Niagara Falls historical photograph"],
    },
    "colorado springs": {
        "type": "place",
        "aliases": ["Colorado Springs"],
        "historic_names": ["Tesla experimental station Colorado Springs 1899"],
        "local_names": {"id": "Colorado Springs"},
        "disambiguation": ["Colorado city", "Tesla experiment site"],
        "archive_terms": ["Colorado Springs historical photograph"],
    },
    "new york city": {
        "type": "place",
        "aliases": ["New York City", "New York", "Manhattan"],
        "historic_names": ["New York City 1900s street"],
        "modern_terms": ["New York City skyline"],
        "local_names": {"id": "New York City"},
        "disambiguation": ["American city"],
        "archive_terms": ["New York City historical film"],
    },
    "krakatoa": {
        "type": "place",
        "aliases": ["Krakatoa", "Krakatau"],
        "historic_names": ["Krakatoa eruption 1883 lithograph"],
        "modern_terms": ["Anak Krakatau volcano"],
        "local_names": {"id": "Krakatau"},
        "disambiguation": ["Indonesian volcanic island", "1883 eruption"],
        "archive_terms": ["Krakatoa 1883 eruption archive"],
    },
    "mount tambora": {
        "type": "place",
        "aliases": ["Mount Tambora", "Tambora"],
        "historic_names": ["Tambora eruption 1815 painting"],
        "modern_terms": ["Tambora caldera"],
        "local_names": {"id": "Gunung Tambora"},
        "disambiguation": ["Sumbawa volcano", "year without a summer"],
        "archive_terms": ["Tambora 1815 eruption archive"],
    },
    "amazon basin": {
        "type": "place",
        "aliases": ["Amazon basin", "Amazon rainforest", "Amazon"],
        "modern_terms": ["Amazon rainforest aerial"],
        "local_names": {"id": "Cekungan Amazon"},
        "disambiguation": ["South American rainforest"],
        "archive_terms": ["Amazon rainforest archival film"],
    },
    "galapagos islands": {
        "type": "place",
        "aliases": ["Galapagos Islands", "Galapagos", "Galápagos"],
        "historic_names": ["Galapagos expedition 1835"],
        "modern_terms": ["Galapagos volcanic landscape"],
        "local_names": {"id": "Kepulauan Galapagos"},
        "disambiguation": ["Ecuadorian Pacific islands"],
        "archive_terms": ["Galapagos islands historical expedition"],
    },
    "antarctica": {
        "type": "place",
        "aliases": ["Antarctica", "Antarctic"],
        "historic_names": ["Antarctic expedition 1910s"],
        "modern_terms": ["Antarctic ice sheet"],
        "local_names": {"id": "Antartika"},
        "disambiguation": ["southern polar continent"],
        "archive_terms": ["Antarctica historical expedition film"],
    },
    # Technology and objects
    "alternating current": {
        "type": "technology",
        "aliases": ["alternating current", "AC electricity", "AC power"],
        "historic_names": ["alternating current generator 1890s", "AC dynamo Westinghouse"],
        "modern_terms": ["high voltage transmission line", "electrical substation transformer"],
        "local_names": {"id": "arus bolak-balik"},
        "disambiguation": ["AC electrical system", "polyphase current"],
        "archive_terms": ["early alternating current machinery photograph"],
    },
    "direct current": {
        "type": "technology",
        "aliases": ["direct current", "DC electricity"],
        "historic_names": ["Edison direct current dynamo 1880s"],
        "modern_terms": ["DC battery bank", "solar inverter"],
        "local_names": {"id": "arus searah"},
        "disambiguation": ["DC electrical system"],
        "archive_terms": ["Edison dynamo historical photograph"],
    },
    "tesla coil": {
        "type": "technology",
        "aliases": ["Tesla coil", "resonant transformer"],
        "historic_names": ["Tesla coil 1891"],
        "modern_terms": ["Tesla coil electrical discharge demonstration"],
        "local_names": {"id": "kumparan Tesla"},
        "disambiguation": ["resonant electrical transformer"],
        "archive_terms": ["Tesla coil historical photograph"],
    },
    "transformer": {
        "type": "technology",
        "aliases": ["transformer", "electrical transformer"],
        "historic_names": ["early electrical transformer 1890s"],
        "modern_terms": ["power transformer substation"],
        "local_names": {"id": "transformator"},
        "disambiguation": ["electrical device"],
        "archive_terms": ["historical electrical transformer"],
    },
    "transistor": {
        "type": "technology",
        "aliases": ["transistor", "semiconductor device"],
        "historic_names": ["first transistor 1947 Bell Labs"],
        "modern_terms": ["microchip wafer", "circuit board close up"],
        "local_names": {"id": "transistor"},
        "disambiguation": ["semiconductor component"],
        "archive_terms": ["Bell Labs transistor 1947 photograph"],
    },
    "internet": {
        "type": "technology",
        "aliases": ["internet", "world wide web"],
        "historic_names": ["ARPANET 1969 interface message processor"],
        "modern_terms": ["data center server racks", "fibre optic cables"],
        "local_names": {"id": "internet"},
        "disambiguation": ["global computer network"],
        "archive_terms": ["ARPANET historical photograph"],
    },
    "telegraph": {
        "type": "technology",
        "aliases": ["telegraph", "telegraphy"],
        "historic_names": ["telegraph key 19th century"],
        "modern_terms": ["telecommunications equipment"],
        "local_names": {"id": "telegraf"},
        "disambiguation": ["electrical messaging system"],
        "archive_terms": ["telegraph office historical photograph"],
    },
    "hydroelectric power station": {
        "type": "technology",
        "aliases": ["hydroelectric power station", "hydroelectric plant", "power station"],
        "historic_names": ["early hydroelectric power house 1900s"],
        "modern_terms": ["hydroelectric dam turbine hall"],
        "local_names": {"id": "pembangkit listrik tenaga air"},
        "disambiguation": ["water powered generating station"],
        "archive_terms": ["early hydroelectric power house photograph"],
    },
    # Organisms (with scientific names and common archive spellings)
    "leafcutter ant": {
        "type": "organism",
        "aliases": ["leafcutter ant", "leaf cutter ant", "Atta"],
        "scientific_names": ["Atta cephalotes", "Atta sexdens", "Acromyrmex"],
        "local_names": {"id": "semut pemotong daun"},
        "disambiguation": ["fungus farming ant"],
        "archive_terms": ["leafcutter ants carrying leaves"],
    },
    "ant": {
        "type": "organism",
        "aliases": ["ant", "ants"],
        "scientific_names": ["Formicidae", "Camponotus", "Formica"],
        "local_names": {"id": "semut"},
        "disambiguation": ["eusocial insect"],
        "archive_terms": ["ant colony macro"],
    },
    "cordyceps": {
        "type": "organism",
        "aliases": ["Cordyceps", "cordyceps fungus", "caterpillar fungus"],
        "scientific_names": ["Cordyceps", "Ophiocordyceps"],
        "local_names": {"id": "jamur cordyceps"},
        "disambiguation": ["entomopathogenic fungus parasitising insects"],
        "archive_terms": ["cordyceps fungus infected insect"],
    },
    "ophiocordyceps unilateralis": {
        "type": "organism",
        "aliases": ["Ophiocordyceps unilateralis", "zombie ant fungus",
                    "zombie-ant fungus"],
        "scientific_names": ["Ophiocordyceps unilateralis"],
        "local_names": {"id": "jamur semut zombie"},
        "disambiguation": ["parasitic fungus that manipulates carpenter ants"],
        "archive_terms": ["zombie ant fungus infected ant"],
    },
    "axolotl": {
        "type": "organism",
        "aliases": ["axolotl", "Mexican salamander"],
        "scientific_names": ["Ambystoma mexicanum"],
        "local_names": {"id": "ajolote"},
        "disambiguation": ["neotenic salamander"],
        "archive_terms": ["axolotl underwater footage"],
    },
    "monarch butterfly": {
        "type": "organism",
        "aliases": ["monarch butterfly", "monarch"],
        "scientific_names": ["Danaus plexippus"],
        "local_names": {"id": "kupu-kupu monarch"},
        "disambiguation": ["migratory butterfly"],
        "archive_terms": ["monarch butterfly migration"],
    },
    "honey bee": {
        "type": "organism",
        "aliases": ["honey bee", "honeybee", "bee"],
        "scientific_names": ["Apis mellifera"],
        "local_names": {"id": "lebah madu"},
        "disambiguation": ["pollinating insect"],
        "archive_terms": ["honey bee hive close up"],
    },
    "giant squid": {
        "type": "organism",
        "aliases": ["giant squid", "squid"],
        "scientific_names": ["Architeuthis dux"],
        "local_names": {"id": "cumi-cumi raksasa"},
        "disambiguation": ["deep sea cephalopod"],
        "archive_terms": ["giant squid specimen"],
    },
    "lion's mane jellyfish": {
        "type": "organism",
        "aliases": ["lion's mane jellyfish", "lion’s mane jellyfish",
                    "lion's mane", "lion’s mane", "hair jelly"],
        "scientific_names": ["Cyanea capillata"],
        "local_names": {"id": "ubur-ubur surai singa"},
        "disambiguation": ["giant scyphozoan jellyfish"],
        "archive_terms": ["lion's mane jellyfish underwater"],
    },
    "nomura's jellyfish": {
        "type": "organism",
        "aliases": ["nomura's jellyfish", "nomura’s jellyfish",
                    "nomura jellyfish", "echizen jellyfish"],
        "scientific_names": ["Nemopilema nomurai"],
        "local_names": {"id": "ubur-ubur nomura"},
        "disambiguation": ["giant rhizostome jellyfish"],
        "archive_terms": ["Nomura jellyfish bloom"],
    },
    "giant phantom jellyfish": {
        "type": "organism",
        "aliases": ["giant phantom jellyfish", "giant jellyfish"],
        "scientific_names": ["Stygiomedusa gigantea"],
        "local_names": {"id": "ubur-ubur raksasa"},
        "disambiguation": ["deep sea scyphozoan"],
        "archive_terms": ["giant jellyfish deep sea"],
    },
    "jellyfish": {
        "type": "organism",
        "aliases": ["jellyfish", "medusa"],
        "scientific_names": ["Scyphozoa"],
        "local_names": {"id": "ubur-ubur"},
        "disambiguation": ["scyphozoan jellyfish"],
        "archive_terms": ["jellyfish underwater"],
    },
    "tardigrade": {
        "type": "organism",
        "aliases": ["tardigrade", "water bear"],
        "scientific_names": ["Hypsibius dujardini", "Milnesium tardigradum"],
        "local_names": {"id": "tardigrada"},
        "disambiguation": ["microscopic extremophile"],
        "archive_terms": ["tardigrade microscope footage"],
    },
    "coral": {
        "type": "organism",
        "aliases": ["coral", "coral reef"],
        "scientific_names": ["Anthozoa", "Acropora"],
        "local_names": {"id": "karang"},
        "disambiguation": ["reef building animal"],
        "archive_terms": ["coral reef underwater"],
    },
    "rafflesia": {
        "type": "organism",
        "aliases": ["rafflesia", "corpse flower"],
        "scientific_names": ["Rafflesia arnoldii"],
        "local_names": {"id": "bunga rafflesia"},
        "disambiguation": ["parasitic rainforest flower"],
        "archive_terms": ["Rafflesia arnoldii bloom"],
    },
    # Organisations and events
    "nasa": {
        "type": "organization",
        "aliases": ["NASA", "National Aeronautics and Space Administration"],
        "historic_names": ["NASA Apollo era"],
        "local_names": {"id": "NASA"},
        "disambiguation": ["United States space agency"],
        "archive_terms": ["NASA archive footage"],
    },
    "bell labs": {
        "type": "organization",
        "aliases": ["Bell Labs", "Bell Telephone Laboratories"],
        "historic_names": ["Bell Labs 1950s laboratory"],
        "local_names": {"id": "Bell Labs"},
        "disambiguation": ["American research laboratory"],
        "archive_terms": ["Bell Labs historical photograph"],
    },
    "volcanic eruption": {
        "type": "event",
        "aliases": ["volcanic eruption", "eruption", "lava flow"],
        "historic_names": ["historical volcanic eruption archive"],
        "modern_terms": ["volcano eruption lava fountain"],
        "local_names": {"id": "letusan gunung berapi"},
        "disambiguation": ["volcanic activity"],
        "archive_terms": ["volcanic eruption archive footage"],
    },
    "earthquake": {
        "type": "event",
        "aliases": ["earthquake", "seismic activity"],
        "historic_names": ["historical earthquake archive"],
        "modern_terms": ["seismograph recording earthquake"],
        "local_names": {"id": "gempa bumi"},
        "disambiguation": ["seismic event"],
        "archive_terms": ["earthquake damage archive footage"],
    },
    "tsunami": {
        "type": "event",
        "aliases": ["tsunami", "tidal wave"],
        "historic_names": ["historical tsunami archive"],
        "modern_terms": ["tsunami wave simulation"],
        "local_names": {"id": "tsunami"},
        "disambiguation": ["seismic sea wave"],
        "archive_terms": ["tsunami archive footage"],
    },
    "aurora": {
        "type": "event",
        "aliases": ["aurora", "northern lights", "aurora borealis"],
        "scientific_names": ["Aurora borealis", "Aurora australis"],
        "modern_terms": ["aurora timelapse night sky"],
        "local_names": {"id": "aurora"},
        "disambiguation": ["polar light phenomenon"],
        "archive_terms": ["aurora night sky footage"],
    },
}

# Actions that a documentary scene commonly needs to *see*, not merely mention.
ACTION_LEXICON = {
    "build": {"build", "built", "construct", "constructed", "assembled", "assembly"},
    "demonstrate": {"demonstrate", "demonstrated", "experiment", "experiments", "test", "tested"},
    "discover": {"discover", "discovered", "discovery", "observed", "identified"},
    "invent": {"invent", "invented", "invention", "patented", "designed"},
    "generate": {"generate", "generated", "produce", "produced", "power", "powered"},
    "transmit": {"transmit", "transmitted", "carried", "distribute", "distributed"},
    "measure": {"measure", "measured", "record", "recorded", "monitor", "monitored", "sampled"},
    "migrate": {"migrate", "migrated", "migration", "travel", "travelled", "traveled"},
    "hunt": {"hunt", "hunted", "hunting", "feed", "feeding", "predator", "prey"},
    "grow": {"grow", "grew", "growing", "germinate", "germinated", "bloom", "bloomed"},
    "erupt": {"erupt", "erupted", "eruption", "lava", "ash"},
    "collapse": {"collapse", "collapsed", "destroy", "destroyed", "devastated"},
    "launch": {"launch", "launched", "lift", "liftoff", "rocket"},
    "illuminate": {"illuminate", "illuminated", "light", "lit", "glow", "glowing"},
}

SHOT_TYPE_TERMS = {
    "portrait": {"portrait", "headshot", "face", "bust"},
    "close_up": {"closeup", "close", "macro", "detail", "detailed"},
    "wide": {"wide", "landscape", "panorama", "establishing"},
    "aerial": {"aerial", "drone", "overhead", "birdseye", "topdown"},
    "archive": {"archive", "archival", "historical", "vintage", "historic"},
    "process": {"process", "machine", "machinery", "working", "mechanism", "inside"},
}

# Terms that make ordinary search results wrong for the scene rather than
# merely imperfect. They are passed to providers that support negatives and
# used by the ranking layer to demote obvious mismatches.
BASE_NEGATIVE_TERMS = (
    "cartoon", "animation", "cgi", "illustration", "slideshow", "logo",
    "meme", "video game", "green screen", "template",
)

NEGATIVE_TERMS_BY_TYPE = {
    "person": ("statue", "wax figure", "banknote", "costume party"),
    "technology": ("toy", "cartoon diagram", "whiteboard drawing"),
    "organism": ("zoo enclosure", "cartoon", "cgi", "toy"),
    "place": ("map", "cartoon map", "green screen"),
    "event": ("simulation only", "video game", "disaster movie"),
    "organization": ("logo", "corporate advertisement"),
}

# Archives that actually hold material for each kind of need. This is a
# preference order, never an exclusivity rule: the discovery layer still asks
# every enabled source.
ARCHIVE_PREFERENCE = {
    "person": ("Library of Congress", "Internet Archive", "Wikimedia Commons"),
    "place": ("Library of Congress", "Internet Archive", "Wikimedia Commons"),
    "technology": ("Internet Archive", "Wikimedia Commons", "Library of Congress"),
    "organization": ("Internet Archive", "Wikimedia Commons"),
    "event": ("Internet Archive", "Wikimedia Commons", "Openverse"),
    "organism": ("Wikimedia Commons", "Internet Archive", "Openverse"),
    "entity": ("Wikimedia Commons", "Internet Archive", "Openverse"),
}

_PERIOD_PATTERN = re.compile(
    r"\b(1[5-9]\d{2}s?|20[0-2]\d)\b|\b(\d{1,2})(?:st|nd|rd|th)\s+century\b",
    re.IGNORECASE,
)


def _tokens(text):
    return re.findall(r"[a-z0-9']+", str(text or "").lower())


def _clean_phrase(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _unique(values):
    ordered = []
    seen = set()
    for value in values:
        cleaned = _clean_phrase(value)
        key = " ".join(_tokens(cleaned))
        if not cleaned or not key or key in seen:
            continue
        seen.add(key)
        ordered.append(cleaned)
    return ordered


def detect_entities(text):
    """Recognise people, places, technology, organisms and organisations.

    Matching is phrase based and case insensitive, longest phrase first, so
    "leafcutter ant" never degrades to the generic "ant" entry and "Tesla"
    resolves to Nikola Tesla rather than to a unit of measurement.
    """
    collapsed = re.sub(r"\s+", " ", str(text or "")).lower()
    lowered = " " + collapsed + " "
    candidates = []
    for canonical, entry in ENTITY_LEXICON.items():
        phrases = {canonical, *(alias.lower() for alias in entry.get("aliases", ()))}
        for phrase in phrases:
            if phrase and " " + phrase + " " in lowered:
                candidates.append((len(phrase), phrase, canonical, entry))
    candidates.sort(key=lambda item: (-item[0], item[2]))

    found = []
    claimed = []
    for _length, phrase, canonical, entry in candidates:
        # Overlapping matches: keep the longest, most specific entity only.
        if any(phrase in existing or existing in phrase for existing in claimed):
            continue
        claimed.append(phrase)
        aliases = list(entry.get("aliases") or [canonical])
        found.append({
            "name": aliases[0],
            "canonical": canonical,
            "type": entry.get("type", "entity"),
            "matched": phrase,
            # Where the entity first appears: the most salient subject of a scene
            # is the one the narration introduces first, not the longest name.
            "position": lowered.find(phrase),
            "aliases": [canonical, *aliases],
            "historic_names": list(entry.get("historic_names") or ()),
            "scientific_names": list(entry.get("scientific_names") or ()),
            "modern_terms": list(entry.get("modern_terms") or ()),
            "local_names": dict(entry.get("local_names") or {}),
            "disambiguation": list(entry.get("disambiguation") or ()),
            "archive_terms": list(entry.get("archive_terms") or ()),
        })
    # Unknown proper nouns supplement the lexicon instead of only replacing
    # it: a scene about a lexicon subject and an unlisted co-subject (a person,
    # a place, a machine the lexicon never heard of) still gets an entity need
    # for both. Before MM15 the capitalised-phrase fallback ran only when the
    # lexicon matched nothing at all, so any topic outside the hand-written
    # list silently lost its named subjects whenever one known word appeared.
    claimed_names = {entry["canonical"] for entry in found}
    for phrase in re.findall(r"\b[A-Z][a-zA-Z'-]+(?:\s+[A-Z][a-zA-Z'-]+){0,2}\b", str(text or "")):
        words = phrase.split()
        while words and words[0].lower() in STOP_WORDS:
            words.pop(0)
        phrase = " ".join(words)
        if phrase.lower() in STOP_WORDS or len(phrase) < 3:
            continue
        # MM19: a capitalised verb phrase ("Eiffel Tower Rose" from "the
        # tower rose") is narration prose, not a proper noun.
        if is_spurious_entity_name(phrase):
            continue
        canonical = phrase.lower()
        if canonical in claimed_names or any(
            canonical in existing or existing in canonical for existing in claimed
        ):
            continue
        claimed.append(canonical)
        claimed_names.add(canonical)
        found.append({
            "name": phrase,
            "canonical": canonical,
            "type": "entity",
            "matched": canonical,
            "position": lowered.find(" " + canonical + " ")
            if (" " + canonical + " ") in lowered else 10 ** 9,
            "aliases": [phrase],
            "historic_names": [],
            "scientific_names": [],
            "modern_terms": [],
            "local_names": {},
            "disambiguation": [],
            "archive_terms": [],
        })
        if len(found) >= 6:
            break
    return found[:6]


def scientific_names_for(text):
    """Latin names of the known organisms a text names, in mention order.

    Archive and stock catalogues tag organisms by binomial, so a scene
    that names a species the lexicon knows should be searched by that
    name as well as by the common one (MM26: the jellyfish film searched
    "giant jellyfish" but never "Stygiomedusa gigantea").
    """
    names = []
    for entry in detect_entities(text):
        if entry.get("type") != "organism":
            continue
        for name in entry.get("scientific_names") or []:
            if name and name not in names:
                names.append(name)
    return names


def extract_historical_period(text):
    """Return the period a scene talks about, with its archive search wording."""
    raw = str(text or "")
    years = []
    for match in _PERIOD_PATTERN.finditer(raw):
        value = match.group(1) or ""
        digits = re.sub(r"[^0-9]", "", value)
        if len(digits) == 4:
            years.append(int(digits))
    years = sorted(set(years))
    if years:
        year = years[0]
        decade = (year // 10) * 10
        return {
            "label": f"{decade}s",
            "years": years,
            "search_terms": [str(year), f"{decade}s", f"{decade}s archive footage"],
        }
    century = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)\s+century\b", raw, re.IGNORECASE)
    if century:
        number = century.group(1)
        return {
            "label": f"{number}th century",
            "years": [],
            "search_terms": [f"{number}th century", f"{number}th century archive footage"],
        }
    return {"label": "", "years": [], "search_terms": []}


def detect_shot_types(text):
    tokens = set(_tokens(text))
    detected = [
        shot for shot, terms in SHOT_TYPE_TERMS.items() if tokens & terms
    ]
    return detected or ["wide"]


def detect_actions(text):
    tokens = set(_tokens(text))
    actions = [name for name, terms in ACTION_LEXICON.items() if tokens & terms]
    return actions[:3]


def _entity_need(entry, period):
    """Queries for one entity, separated into genuinely different visual needs."""
    needs = []
    name = entry["name"]
    entity_type = entry.get("type", "entity")
    year_hint = (period.get("search_terms") or [""])[0]

    if entity_type == "person":
        needs.append({
            "id": "entity:" + entry["canonical"],
            "label": f"Portrait or appearance of {name}",
            "relation": "the person named by the narration",
            "queries": _unique([
                f"{name} portrait",
                f"{name} historical photograph",
                *entry.get("historic_names", []),
                *[f"{name} {year}" for year in period.get("years", [])[:1]],
            ])[:4],
        })
    elif entity_type == "technology":
        needs.append({
            "id": "historic_device:" + entry["canonical"],
            "label": f"Historical equipment for {name}",
            "relation": "the historical apparatus the narration describes",
            "queries": _unique([
                *entry.get("historic_names", []),
                *entry.get("archive_terms", []),
                f"{name} machine close up",
                f"early {name} apparatus",
            ])[:4],
        })
        if entry.get("modern_terms"):
            needs.append({
                "id": "modern_infrastructure:" + entry["canonical"],
                "label": f"Modern form of {name}",
                "relation": "the present-day infrastructure that grew out of it",
                "queries": _unique([
                    *entry.get("modern_terms", []),
                    f"{name} infrastructure today",
                ])[:3],
            })
    elif entity_type == "organism":
        scientific = [term for term in entry.get("scientific_names", []) if term]
        needs.append({
            "id": "organism:" + entry["canonical"],
            "label": f"Close view of {name}",
            "relation": "the organism itself",
            "queries": _unique([
                # MM26: the Latin binomial leads — archive and stock
                # catalogues tag organisms by scientific name, and a
                # need's first query is the one the first search wave
                # actually runs (queries_from_visual_plan).
                *[f"{term} footage" for term in scientific[:2]],
                f"{name} close up",
                *entry.get("archive_terms", []),
                f"{name} in natural habitat",
            ])[:5],
        })
        needs.append({
            "id": "habitat:" + entry["canonical"],
            "label": f"Habitat around {name}",
            "relation": "the environment the organism lives in",
            "queries": _unique([
                f"{name} habitat wide shot",
                f"{name} colony in nature",
            ])[:3],
        })
    elif entity_type == "place":
        # Locations get one location need below; a generic "close up" of a
        # place is a duplicate of it, not a second visual option.
        pass
    elif entity_type == "organization":
        needs.append({
            "id": "organization:" + entry["canonical"],
            "label": f"Institution or facility of {name}",
            "relation": "the organisation named by the narration",
            "queries": _unique([
                *entry.get("archive_terms", []),
                f"{name} facility",
                f"{name} historical building",
            ])[:3],
        })
    elif entity_type == "event":
        needs.append({
            "id": "event:" + entry["canonical"],
            "label": f"The event itself: {name}",
            "relation": "the narrated event, shown as it happened",
            "queries": _unique([
                *entry.get("archive_terms", []),
                *entry.get("modern_terms", []),
                f"{name} footage",
            ])[:4],
        })
    else:
        # MM19: a generic entity gets no invented "close up" query. The old
        # "{name} close up" turned fake entities into junk searches ("How
        # close up" pulled NASA gravitational-wave clips); a plain subject
        # query is the honest search for an untyped subject.
        needs.append({
            "id": "entity:" + entry["canonical"],
            "label": f"Subject: {name}",
            "relation": "the named subject of the scene",
            "queries": _unique([
                f"{name} footage",
                *entry.get("archive_terms", []),
                f"{name} {year_hint}".strip(),
            ])[:3],
        })

    if entity_type == "place":
        needs.append({
            "id": "place:" + entry["canonical"],
            "label": f"Location: {name}",
            "relation": "the place the narration names",
            "queries": _unique([
                *entry.get("historic_names", []),
                f"{name} aerial view",
                *entry.get("modern_terms", []),
                f"{name} landscape",
            ])[:4],
        })
    return needs


def _action_need(subject, action):
    templates = {
        "build": ["construction site workers", "machine assembly line close up"],
        "demonstrate": ["scientist laboratory experiment", "hands adjusting instrument"],
        "discover": ["researcher examining specimen", "microscope laboratory work"],
        "invent": ["workshop inventor tools", "engineering drawing workshop"],
        "generate": ["turbine generator spinning", "power plant machinery"],
        "transmit": ["power lines transmission tower", "cables carrying electricity"],
        "measure": ["researcher measuring instrument field", "digital meter reading close up"],
        "migrate": ["animal migration herd", "birds flying in formation"],
        "hunt": ["predator hunting prey nature", "animal catching food"],
        "grow": ["plant growing timelapse", "seedling sprouting soil"],
        "erupt": ["volcano erupting ash plume", "lava flowing down slope"],
        "collapse": ["building collapsing rubble", "storm damage aftermath"],
        "launch": ["rocket launch pad ignition", "spacecraft lift off"],
        "illuminate": ["electric lights switching on", "glowing filament bulb close up"],
    }
    # The subject-anchored query leads: queries_from_visual_plan takes the
    # first query of a need as its representative, so a generic stock phrase
    # ("construction site workers") must never outrank the query that names
    # what this scene is actually about. The stock phrases stay as fallbacks.
    anchored = f"{subject} {action}".strip() if subject else ""
    queries = _unique([anchored, *templates.get(action, [])])[:3]
    return {
        "id": "action:" + action,
        "label": f"Visible action: {action}",
        "relation": "what is happening in the scene, shown as an action",
        "queries": queries,
    }


def _prioritize_entities(entities, per_type_limit=2):
    """Order entities by how directly they define the scene's visible subject."""
    priority = {
        "person": 0, "organism": 1, "event": 2, "technology": 3,
        "place": 4, "organization": 5, "entity": 6,
    }
    ordered = sorted(
        [entry for entry in entities if isinstance(entry, dict)],
        key=lambda entry: (
            priority.get(entry.get("type", "entity"), 6),
            entry.get("position", 10 ** 9),
        ),
    )
    kept = []
    per_type = {}
    for entry in ordered:
        entity_type = entry.get("type", "entity")
        if per_type.get(entity_type, 0) >= per_type_limit:
            continue
        per_type[entity_type] = per_type.get(entity_type, 0) + 1
        kept.append(entry)
    return kept


def build_visual_research_plan(scene, topic="", documentary_context="", language="en"):
    """Turn one scene into a structured visual research plan.

    An AI-written ``visual_research`` block (produced by the scriptwriter in the
    same request as the narration) is used when present and valid; every field
    it leaves out is completed deterministically from the narration and the
    project lexicon. The plan is not a keyword bag: each visual *need* keeps its
    own queries, relation to the narration and negative terms, so "a portrait of
    Tesla" and "an early AC generator" stay separate searches.
    """
    scene = scene if isinstance(scene, dict) else {}
    ai_block = scene.get("visual_research")
    ai_block = normalize_visual_research(ai_block) if ai_block else {}
    narration = _clean_phrase(scene.get("narration"))
    primary_query = _clean_phrase(scene.get("visual_query"))
    alternates = [
        _clean_phrase(value) for value in (scene.get("visual_queries") or [])
        if _clean_phrase(value)
    ]
    context = " ".join([topic, documentary_context, primary_query, " ".join(alternates), narration])
    period = extract_historical_period(context)
    if ai_block.get("period"):
        period = {
            "label": ai_block["period"],
            "years": period.get("years", []),
            "search_terms": _unique([ai_block["period"], *period.get("search_terms", [])]),
        }

    entities = detect_entities(context)
    if ai_block.get("entities"):
        merged = []
        seen = set()
        lowered_context = context.lower()
        for entry in ai_block["entities"]:
            key = entry.get("canonical") or entry.get("name", "").lower()
            if key and key not in seen:
                # MM19: a generic-type AI entity must actually be named in
                # the scene's own wording (narration, topic or queries).
                # "Eiffel Tower Rose" never appears as a phrase anywhere in
                # the scene; the narration only says "the tower rose".
                if entry.get("type", "entity") == "entity" and key not in lowered_context:
                    continue
                seen.add(key)
                merged.append(entry)
        for entry in entities:
            if entry.get("canonical") not in seen:
                merged.append(entry)
        entities = merged[:6]
    entities = _prioritize_entities(entities)

    subject = ai_block.get("subject") or primary_query or _default_subject(narration, entities)
    actions = detect_actions(context)
    action = ai_block.get("action") or " ".join(actions) or ""
    environment = ai_block.get("environment") or _environment_phrase(context)
    shot_types = _unique([*(ai_block.get("shot_types") or []), *detect_shot_types(context)])[:5]

    needs = []
    for entry in entities:
        needs.extend(_entity_need(entry, period))
    if action or actions:
        needs.append(_action_need(subject or primary_query, (actions or [action])[0]))
    if environment:
        needs.append({
            "id": "environment",
            "label": f"Setting: {environment}",
            "relation": "the environment around the scene's subject",
            "queries": _unique([
                f"{environment} wide shot",
                f"{environment} documentary footage",
            ])[:2],
        })
    if period.get("label"):
        needs.append({
            "id": "period_archive",
            "label": f"Period material: {period['label']}",
            "relation": "archival material from the narrated period",
            "queries": _unique([
                f"{subject} {period['label']} archive",
                f"{period['label']} archive footage",
            ])[:2],
        })
    if ai_block.get("alternatives"):
        needs.append({
            "id": "alternatives",
            "label": "Factually related alternatives",
            "relation": "different shots that still illustrate the same narration",
            "queries": _unique(ai_block["alternatives"])[:4],
        })
    if not needs:
        needs.append({
            "id": "subject",
            "label": f"Subject: {subject or primary_query or narration[:60]}",
            "relation": "the scene's main visible subject",
            "queries": _unique([
                primary_query, *alternates, narration[:80],
            ])[:3],
        })

    # Merge duplicate needs by id while keeping the first (strongest) queries.
    merged_needs = []
    needs_by_id = {}
    for need in needs:
        queries = _unique(need.get("queries") or [])
        if not queries:
            continue
        need_id = need["id"]
        if need_id in needs_by_id:
            existing = needs_by_id[need_id]
            existing["queries"] = _unique([*existing["queries"], *queries])[:6]
            continue
        entry = {**need, "queries": queries}
        needs_by_id[need_id] = entry
        merged_needs.append(entry)

    entity_types = {entry.get("type") for entry in entities}
    negative_terms = _unique([
        *(ai_block.get("negative_terms") or []),
        *BASE_NEGATIVE_TERMS,
        *[term for entity_type in entity_types for term in NEGATIVE_TERMS_BY_TYPE.get(entity_type, ())],
    ])

    keywords = _unique([
        *(ai_block.get("keywords") or []),
        *[entry.get("name", "") for entry in entities],
        *[word for word in _tokens(primary_query + " " + subject) if word not in STOP_WORDS][:8],
    ])[:12]

    disambiguation = _unique([
        *(ai_block.get("disambiguation") or []),
        *[value for entry in entities for value in entry.get("disambiguation", [])],
    ])[:6]

    source_preference = []
    for entity_type in [*(sorted(entity_types)), "entity"]:
        for source in ARCHIVE_PREFERENCE.get(entity_type, ()):
            if source not in source_preference:
                source_preference.append(source)

    plan = {
        "scene": scene.get("index") or scene.get("scene"),
        "subject": subject,
        "entities": entities,
        "action": action,
        "environment": environment,
        "period": period.get("label", ""),
        "period_terms": period.get("search_terms", []),
        "shot_types": shot_types,
        "needs": merged_needs,
        "keywords": keywords,
        "disambiguation": disambiguation,
        "negative_terms": negative_terms,
        "alternatives": _unique([*alternates, *(ai_block.get("alternatives") or [])])[:4],
        "source_preference": source_preference,
        "language": str(language or "en").lower(),
    }
    if language and str(language).lower() != "en":
        plan["localized_queries"] = localized_plan_queries(plan, language)
    return plan


def _default_subject(narration, entities):
    if entities:
        return entities[0].get("name", "")
    words = [word for word in _tokens(narration) if word not in STOP_WORDS and len(word) > 2]
    return " ".join(words[:3])


def _environment_phrase(text):
    for phrase in (
        "laboratory", "power station", "power plant", "city street", "rainforest",
        "desert", "ocean", "underwater", "space", "factory", "museum", "archive",
        "mountain", "volcano", "river", "forest", "harbour", "harbor",
    ):
        if phrase in str(text or "").lower():
            return phrase
    return ""


def normalize_visual_research(block):
    """Validate an AI-written ``visual_research`` block without trusting it.

    A scriptwriter model can return prose where a list belongs, or invent an
    entity type. Unknown or malformed fields are dropped, never guessed into
    the plan; the deterministic builder then fills the gap.
    """
    if not isinstance(block, dict):
        return {}
    cleaned = {}
    for key in ("subject", "action", "environment", "period"):
        value = block.get(key)
        if isinstance(value, str) and value.strip():
            cleaned[key] = _clean_phrase(value)[:200]
    for key in ("shot_types", "alternatives", "keywords", "disambiguation", "negative_terms"):
        value = block.get(key)
        if isinstance(value, str):
            value = [value]
        if isinstance(value, list):
            items = [
                _clean_phrase(item)[:120]
                for item in value
                if isinstance(item, (str, int, float)) and not isinstance(item, bool)
            ]
            items = _unique(items)[:8]
            if items:
                cleaned[key] = items
    raw_entities = block.get("entities")
    if isinstance(raw_entities, list):
        entities = []
        for item in raw_entities[:6]:
            if isinstance(item, str):
                item = {"name": item}
            if not isinstance(item, dict):
                continue
            name = _clean_phrase(item.get("name"))[:120]
            if not name:
                continue
            entity_type = str(item.get("type") or "entity").strip().lower()
            if entity_type not in {
                "person", "place", "object", "technology", "organism",
                "organization", "event", "entity",
            }:
                entity_type = "entity"
            # MM19: the scriptwriter's AI block invents entities out of
            # narration prose ("How", "Eiffel Tower Rose"). A generic-type
            # name carrying a question word or a narration verb is dropped
            # here, so it can never become a search query.
            if entity_type == "entity" and is_spurious_entity_name(name):
                continue
            entity = {
                "name": name,
                "canonical": name.lower(),
                "type": entity_type,
                "matched": name.lower(),
                "aliases": [name],
                "historic_names": [],
                "scientific_names": [],
                "modern_terms": [],
                "local_names": {},
                "disambiguation": [],
                "archive_terms": [],
            }
            for field in (
                "aliases", "historic_names", "scientific_names", "modern_terms",
                "disambiguation", "archive_terms",
            ):
                values = item.get(field)
                if isinstance(values, str):
                    values = [values]
                if isinstance(values, list):
                    entity[field] = _unique([
                        _clean_phrase(value)[:120]
                        for value in values
                        if isinstance(value, str)
                    ])[:6]
            entities.append(entity)
        if entities:
            cleaned["entities"] = entities
    return cleaned


def queries_from_visual_plan(plan, limit=4):
    """One query per distinct visual need, never a synonym flood.

    Each entry carries the need it answers and the narration relation, so a
    candidate found by it can be judged against the right intent instead of
    against the scene's keyword soup.
    """
    plan = plan if isinstance(plan, dict) else {}
    entries = []
    seen_queries = set()
    for need in plan.get("needs") or []:
        if not isinstance(need, dict):
            continue
        for query in need.get("queries") or []:
            cleaned = _clean_phrase(query)
            key = " ".join(_tokens(cleaned))
            if not cleaned or not key or key in seen_queries:
                continue
            seen_queries.add(key)
            entries.append({
                "query": cleaned,
                "need": need.get("id", ""),
                "need_label": need.get("label", ""),
                "relation": need.get("relation", ""),
                "negative_terms": list(plan.get("negative_terms") or []),
            })
            break  # one representative query per need in the first wave
        if limit and len(entries) >= int(limit):
            break
    return entries[: max(1, int(limit))]


def localized_plan_queries(plan, language="id", limit=4):
    """Native-language queries for entities whose local name is known."""
    if str(language or "").lower() not in ("id", "in"):
        return []
    queries = []
    seen = set()
    for entry in plan.get("entities") or []:
        local = (entry.get("local_names") or {}).get("id")
        if not local:
            continue
        wants_archive = entry.get("type") in ("person", "place", "event")
        for query in (
            f"{local} dokumenter",
            f"{local} arsip sejarah" if wants_archive else f"{local} close up",
        ):
            key = " ".join(_tokens(query))
            if key and key not in seen:
                seen.add(key)
                queries.append({
                    "query": query,
                    "need": "localized:" + str(entry.get("canonical", "")),
                    "language": "id",
                })
            if len(queries) >= int(limit):
                return queries
    return queries


def adaptive_query_expansion(plan, results_by_query, tried_queries=()):
    """Re-plan needs that returned nothing, using a *different* strategy.

    Re-running a query that already failed is not discovery. For an empty need
    this returns either the next query of the same need, the entity's archive
    spelling, or the subject alone, while never repeating a query already tried.
    """
    plan = plan if isinstance(plan, dict) else {}
    results_by_query = results_by_query if isinstance(results_by_query, dict) else {}
    tried = {" ".join(_tokens(query)) for query in (tried_queries or [])}
    expansions = []
    empty_needs = []

    for need in plan.get("needs") or []:
        if not isinstance(need, dict):
            continue
        queries = need.get("queries") or []
        if not queries:
            continue
        produced = sum(int(results_by_query.get(query, 0) or 0) for query in queries)
        if produced > 0:
            continue
        empty_needs.append(need.get("id", ""))
        for query in queries:
            key = " ".join(_tokens(query))
            if key in tried:
                continue
            tried.add(key)
            expansions.append({
                "query": _clean_phrase(query),
                "need": need.get("id", ""),
                "strategy": "next_query_for_empty_need",
            })
            break

    # Still empty? Broaden with the entity's archival spellings and the subject
    # alone, which are different searches, not repetitions.
    if not expansions:
        for entry in plan.get("entities") or []:
            for query in [*entry.get("archive_terms", []), entry.get("name", "")]:
                key = " ".join(_tokens(query))
                if not key or key in tried:
                    continue
                tried.add(key)
                expansions.append({
                    "query": _clean_phrase(query),
                    "need": "broaden:" + str(entry.get("canonical", "")),
                    "strategy": "entity_archive_spelling",
                })
                break
            if len(expansions) >= 2:
                break

    if not expansions and plan.get("subject"):
        key = " ".join(_tokens(plan["subject"]))
        if key and key not in tried:
            expansions.append({
                "query": _clean_phrase(plan["subject"]),
                "need": "subject_only",
                "strategy": "subject_only",
            })

    return {
        "queries": expansions[:4],
        "empty_needs": empty_needs,
        "strategy": expansions[0]["strategy"] if expansions else "none",
    }
