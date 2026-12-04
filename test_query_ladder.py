"""Query ladder tests (footage query craft distillation).

The Fase B jamur parasit run's mycelium sentence was searched with a bare
"forest" query - the layered expansion promoted environment words over
the sentence's own subject. The ladder fixes the order: exact filmable
intent, subject phrase, Latin name, subject + action, subject + shot
type, subject + habitat; a pure-scenery query may only ever come last.
"""

import unittest

import footage_queries
import main
import mm20_produce as produce


MYCELIUM_VISUAL = (
    "white mycelial threads branching and spreading rapidly across "
    "decomposing forest matter"
)
MYCELIUM_NARRATION = (
    "Unlike plants, fungi lack chlorophyll and cannot perform "
    "photosynthesis - instead, they absorb nutrients through branching "
    "networks called mycelium."
)
MYCELIUM_INTENT = (
    "Time-lapse footage of white mycelial threads branching and "
    "spreading rapidly across decomposing forest matter."
)

ZOMBIE_VISUAL = "carpenter ant biting a leaf vein, fungal stalk erupting from its head"
ZOMBIE_NARRATION = (
    "Its most famous relative, Ophiocordyceps unilateralis, drives "
    "infected carpenter ants out of their nest, forces them to climb a "
    "leaf and lock their jaws onto its vein in a final death grip - and "
    "days after the ant dies, a stalk erupts from its head to release "
    "spores over the ants below."
)
ZOMBIE_INTENT = (
    "Carpenter ant biting down on a leaf vein in a death grip, then a "
    "fungal stalk erupting from the dead ant's head."
)


class LadderOrderTests(unittest.TestCase):
    def test_mycelium_ladder_follows_the_rungs(self):
        ladder = footage_queries.ladder_queries(
            MYCELIUM_VISUAL, narration=MYCELIUM_NARRATION, visual=MYCELIUM_INTENT
        )
        # Rung 1: the exact filmable intent leads, subject phrases follow.
        self.assertEqual(ladder[0], MYCELIUM_VISUAL)
        self.assertIn("fungi", ladder[:3])
        # Rung 3: action variants from the intent's own verbs.
        self.assertTrue(
            any("branch" in query or "spread" in query for query in ladder),
            ladder,
        )
        # Rung 4: the intent says time-lapse, so a timelapse variant exists.
        self.assertTrue(any("timelapse" in query for query in ladder), ladder)
        # Rung 5: habitat is the last rung, never the lead.
        self.assertIn("forest", ladder[-1])
        # No pure-scenery query anywhere but the tail.
        for query in ladder[:-1]:
            self.assertFalse(
                footage_queries.is_generic_scenery_query(query), query
            )

    def test_zombie_ant_ladder_names_the_species(self):
        ladder = footage_queries.ladder_queries(
            ZOMBIE_VISUAL, narration=ZOMBIE_NARRATION, visual=ZOMBIE_INTENT
        )
        self.assertEqual(ladder[0], ZOMBIE_VISUAL)
        latin = [
            index for index, query in enumerate(ladder)
            if "Ophiocordyceps unilateralis" in query
        ]
        self.assertTrue(latin, ladder)
        action = [
            index for index, query in enumerate(ladder)
            if query.startswith("ant ") and ("erupt" in query or "bite" in query)
        ]
        self.assertTrue(action, ladder)
        # The Latin rung precedes the action rung.
        self.assertLess(max(latin), min(action))
        for query in ladder:
            self.assertFalse(
                footage_queries.is_generic_scenery_query(query), query
            )

    def test_generic_scenery_never_leads(self):
        ladder = footage_queries.ladder_queries(
            "capybara grazing in a misty forest meadow",
            narration="A capybara grazes in a misty forest meadow.",
            visual="Capybara grazing in a forest meadow at dawn.",
        )
        self.assertFalse(
            footage_queries.is_generic_scenery_query(ladder[0]), ladder
        )
        generic_at = [
            index for index, query in enumerate(ladder)
            if footage_queries.is_generic_scenery_query(query)
        ]
        anchored_at = [
            index for index, query in enumerate(ladder)
            if not footage_queries.is_generic_scenery_query(query)
        ]
        if generic_at and anchored_at:
            self.assertGreater(min(generic_at), max(anchored_at))


class LadderIntegrationTests(unittest.TestCase):
    def test_build_plan_scene_carries_the_ladder(self):
        package = {
            "sentences": [
                {
                    "number": 1,
                    "text": MYCELIUM_NARRATION,
                    "source": "Wikipedia",
                    "visual": MYCELIUM_INTENT,
                    "search_visual": MYCELIUM_VISUAL,
                },
                {
                    "number": 2,
                    "text": ZOMBIE_NARRATION,
                    "source": "Britannica",
                    "visual": ZOMBIE_INTENT,
                    "search_visual": ZOMBIE_VISUAL,
                },
                {
                    "number": 3,
                    "text": produce.COMMENT_CTA,
                    "source": "",
                    "visual": "Fungi fruiting on a forest log.",
                    "search_visual": "fungi fruiting on a forest log",
                },
            ],
            "sources": [],
        }
        plan = produce.build_plan(
            MYCELIUM_NARRATION + " " + ZOMBIE_NARRATION + " " + produce.COMMENT_CTA,
            package=package,
        )
        first = plan["scenes"][0]["visual_queries"]
        self.assertEqual(first[0], MYCELIUM_VISUAL)
        second = plan["scenes"][1]["visual_queries"]
        self.assertEqual(second[0], ZOMBIE_VISUAL)
        self.assertTrue(
            any("Ophiocordyceps unilateralis" in query for query in second),
            second,
        )

    def test_ladder_first_ordering_keeps_research_queries_behind(self):
        ladder = ["exact intent", "Fungi footage", "fungi spread"]
        expanded = ["fungi", "forest", "exact intent", "mycelium network study"]
        ordered = main.mm20_ladder_first(expanded, ladder)
        self.assertEqual(ordered[:3], ladder)
        self.assertIn("mycelium network study", ordered)
        # De-duplicated on content terms: the expansion's copies of the
        # ladder entries do not reappear.
        self.assertEqual(ordered.count("exact intent"), 1)
        self.assertEqual(len(ordered), len(set(ordered)))


if __name__ == "__main__":
    unittest.main()
