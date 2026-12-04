---
name: auto_documentary_footage_query_craft
description: "Craft per-sentence stock footage search queries for the auto-documentary-video pipeline, and use it when footage comes back generic, off-subject or unverifiable."
---

# Auto Documentary Footage Query Craft

## Query per sentence, never per topic

- Every query serves one narrated sentence and names that sentence's visible
  subject. A topic-level query ("parasitic fungi", "volcano") fills the
  candidate pool with scenery; a sentence-level query ("cordyceps fruiting
  body erupting from ant head") gives the verifier something it can pass
  honestly. MM27 made the verifier judge per sentence — the queries must
  meet it there.

## Climb the query ladder

- Start exact and widen one rung at a time, keeping the subject in every
  rung: exact subject → Latin name → subject + action verb → subject + shot
  type → subject + habitat context.
- Use the Latin name early for species subjects. `footage_queries.py`'
  `ENTITY_LEXICON` already maps subjects to Latin names (Stygiomedusa
  gigantea, Nemopilema nomurai); a subject missing from the lexicon is a
  lexicon gap to fix, not a reason to search the common name alone.
- Add an action verb when the sentence describes behaviour: "ant climbing
  leaf", "fungus releasing spores", "lava entering ocean". Stock catalogues
  index actions poorly, so keep the verb adjacent to the subject.
- Add a shot type when the sentence implies one: macro for insects and
  fungi, aerial for landscapes and eruptions, timelapse for growth and
  decay, underwater for marine subjects. Shot-type words filter out the
  portrait and interview clips the portrait gate would reject anyway.

## Use English synonyms deliberately

- Search in English first — the catalogues (Pixabay, Wikimedia Commons,
  Openverse, Internet Archive, YouTube CC) index English metadata deepest.
- Vary one word at a time across attempts: fungus/fungi/mushroom,
  eruption/explosion/lava flow, jellyfish/medusa. Catalogue search ANDs the
  terms, so a long specific query that returns nothing is shortened, never
  reworded wholesale (the licence skill's layering rule).

## Avoid the generic-scenery trap

- Bare queries like "nature", "forest", "ocean" or "mountain" return
  beautiful footage that illustrates nothing. They are the direct cause of
  lemah verdicts in the visual audit: the verifier passes them at high
  confidence because the mood matches while the subject is absent.
- A query that could illustrate a different documentary unchanged is too
  generic. Rewrite it until it names something only this sentence needs.

## Know when to stop

- After the ladder's last rung plus the generic-topical fallback tier, stop
  searching and let the sentence fall to the licensed-still ladder in
  `mm20_produce.py` (exact footage → generic topical footage → licensed
  still with Ken Burns → share the neighbour's clip). A truthful still
  beats a confident-but-wrong clip.
- Record which rung produced the accepted clip in the scene's diagnostics;
  a subject that repeatedly lands on the bottom rung is a lexicon or
  query-craft fix, not bad luck.
