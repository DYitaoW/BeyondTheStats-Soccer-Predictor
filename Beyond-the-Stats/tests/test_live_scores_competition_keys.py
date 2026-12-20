"""Live scores: canonical competition keys (no duplicate WSL entries)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "Website", ROOT / "shared"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import config


class LiveScoreCompetitionKeyTests(unittest.TestCase):
    def test_wsl_aliases_collapse_to_womens_super_league(self):
        self.assertEqual(
            config.canonical_live_score_competition("England/WSL"),
            "England/Women's Super League",
        )
        self.assertEqual(
            config.canonical_live_score_competition("WSL"),
            "England/Women's Super League",
        )
        self.assertNotIn("England/WSL", config.LIVE_SCORE_COMPETITIONS)
        self.assertIn("England/Women's Super League", config.CORE_LIVE_POLL_COMPETITIONS)
        self.assertIn("Germany/Bundesliga 2", config.CORE_LIVE_POLL_COMPETITIONS)
        self.assertNotIn("Germany/Bundesliga 2", config.REDUCED_POLLING_COMPETITIONS)


if __name__ == "__main__":
    unittest.main()