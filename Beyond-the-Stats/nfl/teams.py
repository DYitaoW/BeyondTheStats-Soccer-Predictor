"""NFL team abbreviations, aliases, conferences, and divisions."""
from __future__ import annotations

TEAMS = {
    "BUF": ("Buffalo Bills", "AFC", "East"),
    "MIA": ("Miami Dolphins", "AFC", "East"),
    "NE": ("New England Patriots", "AFC", "East"),
    "NYJ": ("New York Jets", "AFC", "East"),
    "BAL": ("Baltimore Ravens", "AFC", "North"),
    "CIN": ("Cincinnati Bengals", "AFC", "North"),
    "CLE": ("Cleveland Browns", "AFC", "North"),
    "PIT": ("Pittsburgh Steelers", "AFC", "North"),
    "HOU": ("Houston Texans", "AFC", "South"),
    "IND": ("Indianapolis Colts", "AFC", "South"),
    "JAX": ("Jacksonville Jaguars", "AFC", "South"),
    "TEN": ("Tennessee Titans", "AFC", "South"),
    "DEN": ("Denver Broncos", "AFC", "West"),
    "KC": ("Kansas City Chiefs", "AFC", "West"),
    "LV": ("Las Vegas Raiders", "AFC", "West"),
    "LAC": ("Los Angeles Chargers", "AFC", "West"),
    "DAL": ("Dallas Cowboys", "NFC", "East"),
    "NYG": ("New York Giants", "NFC", "East"),
    "PHI": ("Philadelphia Eagles", "NFC", "East"),
    "WAS": ("Washington Commanders", "NFC", "East"),
    "CHI": ("Chicago Bears", "NFC", "North"),
    "DET": ("Detroit Lions", "NFC", "North"),
    "GB": ("Green Bay Packers", "NFC", "North"),
    "MIN": ("Minnesota Vikings", "NFC", "North"),
    "ATL": ("Atlanta Falcons", "NFC", "South"),
    "CAR": ("Carolina Panthers", "NFC", "South"),
    "NO": ("New Orleans Saints", "NFC", "South"),
    "TB": ("Tampa Bay Buccaneers", "NFC", "South"),
    "ARI": ("Arizona Cardinals", "NFC", "West"),
    "LA": ("Los Angeles Rams", "NFC", "West"),
    "SF": ("San Francisco 49ers", "NFC", "West"),
    "SEA": ("Seattle Seahawks", "NFC", "West"),
}

_ALIASES = {}
for _abbr, (_name, _conf, _div) in TEAMS.items():
    _ALIASES[_abbr.lower()] = _abbr
    _ALIASES[_name.lower()] = _abbr
    _ALIASES[_name.split()[-1].lower()] = _abbr
_ALIASES.update(
    {
        "bills": "BUF",
        "dolphins": "MIA",
        "patriots": "NE",
        "jets": "NYJ",
        "ravens": "BAL",
        "bengals": "CIN",
        "browns": "CLE",
        "steelers": "PIT",
        "texans": "HOU",
        "colts": "IND",
        "jaguars": "JAX",
        "jags": "JAX",
        "titans": "TEN",
        "broncos": "DEN",
        "chiefs": "KC",
        "raiders": "LV",
        "chargers": "LAC",
        "cowboys": "DAL",
        "giants": "NYG",
        "eagles": "PHI",
        "commanders": "WAS",
        "washington": "WAS",
        "bears": "CHI",
        "lions": "DET",
        "packers": "GB",
        "vikings": "MIN",
        "falcons": "ATL",
        "panthers": "CAR",
        "saints": "NO",
        "buccaneers": "TB",
        "bucs": "TB",
        "cardinals": "ARI",
        "rams": "LA",
        "lar": "LA",
        "49ers": "SF",
        "niners": "SF",
        "seahawks": "SEA",
    }
)


# nflverse schedules and injury reports keep the code a franchise used at the
# time; team and player stat files use today's code. Store everything under the
# current code so a franchise keeps one history across a move.
LEGACY_CODES = {"OAK": "LV", "SD": "LAC", "STL": "LA"}


def normalize_team(code) -> str:
    text = str(code or "").strip().upper()
    return LEGACY_CODES.get(text, text)


def resolve_team(value: str) -> str:
    text = " ".join(str(value or "").strip().lower().replace(".", "").split())
    if not text:
        raise ValueError("Team is required")
    if text in _ALIASES:
        return _ALIASES[text]
    raise ValueError(f"Unknown NFL team: {value}")


def team_info(abbr: str) -> dict:
    name, conference, division = TEAMS[abbr]
    return {
        "team": abbr,
        "name": name,
        "conference": conference,
        "division": division,
    }
