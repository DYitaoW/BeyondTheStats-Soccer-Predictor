"""NFL division and conference tiebreakers."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nfl.tiebreakers import StandingsBook, rank_division, seed_conference


def _game(home, away, home_score, away_score, game_id=None):
    return {
        "game_id": game_id or f"{away}_{home}_{home_score}_{away_score}",
        "home_team": home,
        "away_team": away,
        "home_score": home_score,
        "away_score": away_score,
    }


class NflTiebreakerTests(unittest.TestCase):
    def test_division_head_to_head_beats_point_differential(self):
        games = [
            _game("MIA", "BUF", 21, 20),
            _game("BUF", "NE", 45, 0),
            _game("MIA", "NYJ", 17, 16),
            _game("NYJ", "NE", 20, 17),
            _game("BUF", "NYJ", 24, 10),
            _game("NE", "MIA", 30, 13),
        ]
        book = StandingsBook(games)
        self.assertEqual(book.records["BUF"]["w"], book.records["MIA"]["w"])
        self.assertGreater(
            book.records["BUF"]["pf"] - book.records["BUF"]["pa"],
            book.records["MIA"]["pf"] - book.records["MIA"]["pa"],
        )
        self.assertEqual(rank_division(["BUF", "MIA", "NE", "NYJ"], book)[0], "MIA")

    def test_division_winner_seeds_ahead_of_better_wild_card_record(self):
        games = []
        # AFC East winner BUF finishes 1-0. AFC North runner-up CIN finishes 1-0 as well,
        # but the division winner takes the higher seed only after division order is set.
        games.append(_game("BUF", "MIA", 20, 10))
        games.append(_game("CIN", "CLE", 20, 10))
        games.append(_game("BAL", "PIT", 30, 7))
        games.append(_game("BAL", "CIN", 27, 24))
        games.append(_game("BAL", "CLE", 21, 14))
        book = StandingsBook(games)
        seeded = seed_conference(book, "AFC")
        self.assertEqual(seeded["divisions"]["East"][0], "BUF")
        self.assertIn(seeded["seeds"][0], seeded["divisions"]["East"][:1] + ["BAL"])
        self.assertLessEqual(seeded["seeds"].index("BUF"), 3)
        self.assertGreater(seeded["seeds"].index("CIN"), 3)

    def test_conference_seed_snapshot_is_stable(self):
        book = StandingsBook([_game("KC", "LV", 27, 20), _game("DEN", "LAC", 24, 17)])
        first = seed_conference(book, "AFC")
        second = seed_conference(book, "AFC")
        self.assertEqual(first["seeds"], second["seeds"])
        self.assertEqual(len(first["seeds"]), 7)
        self.assertEqual(len(set(first["seeds"])), 7)


if __name__ == "__main__":
    unittest.main()
