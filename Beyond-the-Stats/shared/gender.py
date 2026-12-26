"""Men's vs women's football: one definition for every pipeline and reader.

Men's and women's sides never play each other, so their data, name aliases,
form, head-to-head and models must never mix. Women's clubs often share the
bare club name with the men's team ("Arsenal", "Chelsea" in the WSL), so the
competition decides which side a row belongs to.
"""
from __future__ import annotations

import re

WOMENS_COMPETITION_RE = re.compile(
    r"women|\bwsl\b|nwsl|\bw\.\d|feminin|femenil|frauen|\bliga f\b|ladies|uwcl",
    re.IGNORECASE,
)
WOMENS_TEAM_NAME_RE = re.compile(
    r"\b(women|womens|women's|ladies|wfc|w\.f\.c\.?|femenil|feminino|feminine|f[eé]minines?|frauen|lionesses)\b",
    re.IGNORECASE,
)


def is_womens_competition(competition) -> bool:
    """True for women's competitions (WSL, NWSL, ESPN ``*.w.1`` slugs, ...)."""
    return bool(competition) and bool(WOMENS_COMPETITION_RE.search(str(competition)))


def has_womens_team_marker(name) -> bool:
    """True when a team name itself says it is a women's side ("Arsenal Women")."""
    return bool(name) and bool(WOMENS_TEAM_NAME_RE.search(str(name)))


def is_womens_query(team_name="", competition="") -> bool:
    """True when a team lookup is about a women's side (competition or name says so)."""
    return is_womens_competition(competition) or has_womens_team_marker(team_name)


def same_side(competition, womens: bool) -> bool:
    """True when ``competition`` belongs to the requested (men's / women's) side."""
    return is_womens_competition(competition) == bool(womens)
