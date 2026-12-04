"""MM27 regression tests: the YouTube footage source (CC only).

Part of the MM27 round (user order, 2026-12-04): footage search gains
YouTube via yt-dlp, but ONLY Creative Commons material. Candidates
whose yt-dlp metadata does not verify a Creative Commons licence are
rejected at discovery and never downloaded; survivors carry title,
channel and page URL into the same licence/credit structures as every
other source, and a blocked/broken YouTube degrades to "source
unavailable" without disturbing the other sources.
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import footage_license
import main

CC_INFO = {
    "id": "ccvid123",
    "title": "Giant jellyfish drifting",
    "license": "Creative Commons Attribution license (reuse allowed)",
    "uploader": "Ocean Films",
    "uploader_url": "https://www.youtube.com/@OceanFilms",
    "webpage_url": "https://www.youtube.com/watch?v=ccvid123",
    "duration": 42,
    "description": "A giant jellyfish in open water.",
    "tags": ["jellyfish", "ocean"],
    "formats": [{
        "url": "https://rr.example.invalid/videoplayback?cc",
        "ext": "mp4", "vcodec": "avc1.64001F", "acodec": "mp4a",
        "width": 1280, "height": 720,
    }],
}
STANDARD_INFO = dict(
    CC_INFO,
    id="stdvid456",
    title="Jellyfish stock clip",
    license="Standard YouTube License",
    webpage_url="https://www.youtube.com/watch?v=stdvid456",
)
NO_LICENSE_INFO = dict(CC_INFO, id="novid789", license=None)


class YouTubeCcSourceTests(unittest.TestCase):
    """Point 4: YouTube is a footage source for CC-verified videos only."""

    def _extract(self, url, options):
        if "results?search_query=" in url:
            return {"entries": [
                {"id": "ccvid123"}, {"id": "stdvid456"}, {"id": "novid789"},
            ]}
        if "ccvid123" in url:
            return dict(CC_INFO)
        if "stdvid456" in url:
            return dict(STANDARD_INFO)
        if "novid789" in url:
            return dict(NO_LICENSE_INFO)
        raise AssertionError(f"unexpected yt-dlp URL: {url}")

    def _search(self):
        with patch.object(main, "_yt_dlp_extract", side_effect=self._extract), \
                patch.object(main, "FOOTAGE_SOURCE_REQUEST_COUNTS", {}), \
                patch.object(main, "FOOTAGE_SOURCE_COOLDOWN_UNTIL", {}), \
                patch.object(
                    main, "FOOTAGE_SOURCE_MIN_INTERVAL",
                    {**main.FOOTAGE_SOURCE_MIN_INTERVAL, "YouTube": 0.0},
                ):
            return main.youtube_cc_search("giant jellyfish")

    def test_cc_candidate_is_accepted_with_attribution(self):
        hits = self._search()
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual(hit["source"], "YouTube")
        self.assertEqual(hit["id"], "ccvid123")
        self.assertEqual(hit["creator"], "Ocean Films")
        self.assertEqual(
            hit["page_url"], "https://www.youtube.com/watch?v=ccvid123"
        )
        # The licence resolves through the same resolver as every other
        # source: confirmed CC BY, attribution required, credit complete.
        info = footage_license.resolve_license(hit)
        self.assertEqual(info["status"], "confirmed")
        self.assertEqual(info["name"], "Creative Commons Attribution")
        self.assertTrue(info["attribution_required"])
        credit = footage_license.credit_record(hit)
        self.assertEqual(credit["creator"], "Ocean Films")
        self.assertEqual(credit["title"], "Giant jellyfish drifting")
        self.assertEqual(
            credit["page_url"], "https://www.youtube.com/watch?v=ccvid123"
        )

    def test_non_cc_candidates_are_rejected_before_download(self):
        hits = self._search()
        ids = [hit["id"] for hit in hits]
        self.assertNotIn("stdvid456", ids)
        self.assertNotIn("novid789", ids)
        self.assertIsNone(main.youtube_cc_license_label(STANDARD_INFO))
        self.assertIsNone(main.youtube_cc_license_label(NO_LICENSE_INFO))
        self.assertIsNone(main.youtube_cc_license_label(
            {"license": "Creative Commons Attribution-NonCommercial"}
        ))

    def test_youtube_failure_degrades_without_breaking_discovery(self):
        def boom(url, options):
            raise RuntimeError("Sign in to confirm you are not a bot")

        with patch.object(main, "_yt_dlp_extract", side_effect=boom), \
                patch.object(main, "FOOTAGE_SOURCE_REQUEST_COUNTS", {}), \
                patch.object(main, "FOOTAGE_SOURCE_COOLDOWN_UNTIL", {}), \
                patch.object(
                    main, "FOOTAGE_SOURCE_MIN_INTERVAL",
                    {**main.FOOTAGE_SOURCE_MIN_INTERVAL, "YouTube": 0.0},
                ), \
                patch.object(
                    main, "mark_footage_source_temporarily_unavailable",
                ) as marked:
            self.assertEqual(main.youtube_cc_search("giant jellyfish"), [])
            marked.assert_called_once()

        # And inside the combined discovery, a dead YouTube leaves the
        # other sources' (empty) result untouched instead of raising.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            empty = lambda query: []
            with patch.object(main, "CACHE", root / ".api-cache"), \
                    patch.object(main, "internet_archive_search", empty), \
                    patch.object(main, "commons_search", empty), \
                    patch.object(main, "nasa_search", empty), \
                    patch.object(main, "library_of_congress_search", empty), \
                    patch.object(main, "openverse_search", empty), \
                    patch.object(main, "web_page_video_search", empty), \
                    patch.object(main, "google_open_web_video_search", empty), \
                    patch.object(
                        main, "youtube_cc_search",
                        side_effect=RuntimeError("bot check"),
                    ):
                self.assertEqual(
                    main.search_all_footage_sources("giant jellyfish"), []
                )


if __name__ == "__main__":
    unittest.main()
