"""Season calendar helpers for football-data.co.uk leagues and fixture search windows."""
from __future__ import annotations

import re
from datetime import date
from typing import Literal

import pandas as pd

FixtureWindowKind = Literal["european", "calendar_year", "cup"]
DEFAULT_CUP_LOOKAHEAD_DAYS = 180

# Current / upcoming season files may have only a few early results (or even a
# single row). Accept those so real tables and projections can start immediately.
CURRENT_SEASON_MIN_ROWS = 1

# European fall–spring seasons flip to the next start year on/after this date
# (e.g. Jul 15 2026 → 2026-27). Before then, keep targeting the prior season
# because schedules / squad lists are often not published yet. Jul–Aug often
# still has no next-season CSV (no games played) — projections use ESPN/roster.
EUROPEAN_SEASON_FLIP_MONTH = 7
EUROPEAN_SEASON_FLIP_DAY = 15

# Competitions that run Jan–Dec on a single calendar-year file (*statYYYY).
# Note: Liga MX is NOT here — it follows a Jul–May 26-27 style season
# (Apertura + Clausura) even though football-data files are named mexstatYYYY.
CALENDAR_YEAR_COMPETITION_PREFIXES = (
    "United States/",
    "Brazil/",
    "Japan/",
    "Argentina/",
)

CALENDAR_YEAR_STAT_PREFIXES = (
    "mlsstat",
    "brastat",
    "jpnstat",
    "argstat",
)
# Nordic / "new" format sources that are calendar-year leagues but historically
# written with YYYY-YY filenames. Treat them as calendar-year for "current".
CALENDAR_YEAR_ALIASED_STAT_PREFIXES = (
    "norstat",
    "swestat",
)

# Domestic competitions that use a single calendar year even when nested under
# Europe/ (or similar). Do not apply the Jul–May European flip to these.
CALENDAR_YEAR_COMPETITIONS = frozenset({
    "Norway/Eliteserien",
    "Sweden/Allsvenskan",
})
SEASON_FILE_PATTERN = re.compile(r"^(.+stat)(\d{4})(?:-(\d{2}))?\.csv$", re.IGNORECASE)


def competition_uses_calendar_year(competition_name: str) -> bool:
    """Return True for MLS, Brazil, J1, Argentina, and calendar-year EU leagues.

    Liga MX is Jul–May (Apertura/Clausura across a 26-27 style season) and uses
    ``european_season_start_year`` / European fixture bounds.
    """
    comp = str(competition_name or "").strip()
    if comp.startswith("Mexico/") or comp == "Mexico/Liga MX":
        return False
    if any(comp.startswith(prefix) for prefix in CALENDAR_YEAR_COMPETITION_PREFIXES):
        return True
    if comp in CALENDAR_YEAR_COMPETITIONS:
        return True
    return False


def uses_calendar_year_season(file_name: str) -> bool:
    """Return True for leagues whose season file year matches the calendar year.

    ``mexstatYYYY`` files use the European-style season *start* year (e.g.
    mexstat2026 for the 2026-27 Apertura/Clausura cycle), so they are not
    treated as calendar-year files here.
    """
    base = str(file_name or "").lower()
    if base.startswith("mexstat"):
        return False
    return any(
        base.startswith(prefix)
        for prefix in CALENDAR_YEAR_STAT_PREFIXES + CALENDAR_YEAR_ALIASED_STAT_PREFIXES
    )


def _as_timestamp(value) -> pd.Timestamp:
    if value is None:
        return pd.Timestamp(date.today())
    if isinstance(value, pd.Timestamp):
        return value.normalize()
    if hasattr(value, "year") and hasattr(value, "month") and hasattr(value, "day"):
        return pd.Timestamp(value).normalize()
    return pd.Timestamp(str(value)[:10]).normalize()


def _past_european_season_flip(ref: pd.Timestamp) -> bool:
    """True on/after EUROPEAN_SEASON_FLIP_MONTH/DAY in the reference year."""
    return (int(ref.month), int(ref.day)) >= (
        EUROPEAN_SEASON_FLIP_MONTH,
        EUROPEAN_SEASON_FLIP_DAY,
    )


def is_european_club_offseason(reference_date=None) -> bool:
    """European club off-season: June 1 through the day before the Jul 15 flip.

    Calendar-year European leagues (Nordic etc.) are not covered by this helper;
    callers should exclude them via ``competition_uses_calendar_year``.
    """
    ref = _as_timestamp(reference_date)
    if int(ref.month) == 6:
        return True
    if int(ref.month) == EUROPEAN_SEASON_FLIP_MONTH and not _past_european_season_flip(ref):
        return True
    return False


def european_season_start_year(reference_date=None) -> int:
    """Start year of the active European season (flip date → May).

    On/after Jul 15 → current calendar year (e.g. Jul 15 2026 → 2026-27).
    Jan through Jul 14 → previous calendar year (e.g. Jul 10 2026 → 2025-26).
    """
    ref = _as_timestamp(reference_date)
    return int(ref.year) if _past_european_season_flip(ref) else int(ref.year) - 1


def expected_season_start_year(competition_or_file: str = "", reference_date=None) -> int:
    """Expected start year for the *current* season of a competition or file.

    Calendar-year leagues (MLS, Argentina, Brazil, Japan, Nordic aliases):
    the calendar year. European fall–spring leagues: ``european_season_start_year``.
    """
    ref = _as_timestamp(reference_date)
    name = str(competition_or_file or "")
    if uses_calendar_year_season(name) or competition_uses_calendar_year(name):
        return int(ref.year)
    return european_season_start_year(ref)


def is_in_progress_season(
    season_start_year: int,
    file_name: str = "",
    *,
    current_year: int | None = None,
    reference_date=None,
) -> bool:
    """Return True when a season file should use the relaxed in-progress row minimum.

    European: matches the active season start year after the Jul 15 flip
    (so on Jul 15 2026 the in-progress file is ``*stat2026-27``, not
    ``*stat2025-26``). Before the flip, ``*stat2025-26`` remains in progress.
    Calendar-year: matches the current calendar year.

    Note: early after the flip (Jul–most of Aug) the next-season CSV often does
    not exist yet — download/process simply won't have that file, and
    projections fall back to ESPN/roster (PATH B).
    """
    if reference_date is None:
        today = date.today()
        if current_year is not None and int(current_year) != today.year:
            # Historical call sites that only passed current_year — evaluate on
            # the European flip day of that year so "current" means post-flip.
            reference_date = date(
                int(current_year),
                EUROPEAN_SEASON_FLIP_MONTH,
                EUROPEAN_SEASON_FLIP_DAY,
            )
        else:
            reference_date = today
    expected = expected_season_start_year(file_name, reference_date=reference_date)
    return int(season_start_year) == int(expected)


def season_key_for_fixture_year(competition: str, competition_latest_key: str, fixture_year: int) -> str:
    """Bump a competition season key forward when fixtures belong to a newer calendar year."""
    if not competition_latest_key or fixture_year <= 0:
        return competition_latest_key
    base = str(competition_latest_key).replace("\\", "/").split("/")[-1]
    match = SEASON_FILE_PATTERN.match(base if base.endswith(".csv") else f"{base}.csv")
    if not match:
        return competition_latest_key
    latest_year = int(match.group(2))
    if fixture_year <= latest_year:
        return competition_latest_key
    prefix = match.group(1)
    if match.group(3):
        return f"{competition}/{prefix}{fixture_year}-{(fixture_year + 1) % 100:02d}"
    return f"{competition}/{prefix}{fixture_year}"


def _year_month_from_date(value) -> tuple[int, int] | None:
    if value is None:
        return None
    if hasattr(value, "year") and hasattr(value, "month"):
        return int(value.year), int(value.month)
    text = str(value).strip()[:10]
    if len(text) < 7:
        return None
    try:
        return int(text[:4]), int(text[5:7])
    except ValueError:
        return None


def liga_mx_tournament_label_for_date(match_date) -> str | None:
    """Return the Liga MX short-tournament label for a fixture date, e.g. ``Apertura 2026``."""
    parsed = _year_month_from_date(match_date)
    if not parsed:
        return None
    year, month = parsed
    if month >= 7:
        return f"Apertura {year}"
    return f"Clausura {year}"


def active_liga_mx_tournament_label(reference_date=None) -> str:
    """Return the active Liga MX short-tournament label for today (or a reference date)."""
    ref = reference_date or date.today()
    return liga_mx_tournament_label_for_date(ref) or ""


def fixture_window_kind(competition_name: str, *, is_cup: bool = False) -> FixtureWindowKind:
    if is_cup:
        return "cup"
    if competition_uses_calendar_year(competition_name):
        return "calendar_year"
    return "european"


def european_season_bounds(reference_date=None) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Jul 1 of the active European season through May 31 of the end year.

    Fixture windows still use Jul 1 as the season calendar start; only the
    *which season is active* decision uses the Jul 15 flip.
    """
    start_year = european_season_start_year(reference_date)
    end_year = start_year + 1
    start = pd.Timestamp(year=start_year, month=7, day=1)
    end = pd.Timestamp(year=end_year, month=5, day=31)
    return start, end



def european_cup_table_season_bounds(reference_date=None) -> tuple[pd.Timestamp, pd.Timestamp]:
    """UEFA club cup league-phase window: Sept 1 → May 31 of the active season.

    Domestic leagues may start in August, but Champions/Europa/Conference
    league-phase matchdays begin in September — earlier dates are prior season
    or friendlies and must not seed cup tables.
    """
    start_year = european_season_start_year(reference_date)
    start = pd.Timestamp(year=start_year, month=9, day=1)
    end = pd.Timestamp(year=start_year + 1, month=5, day=31)
    return start, end


def leagues_cup_season_bounds(reference_date=None) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Leagues Cup (summer) window for the active calendar year: Jul 1 → Sep 30."""
    ref = _as_timestamp(reference_date)
    start = pd.Timestamp(year=ref.year, month=7, day=1)
    end = pd.Timestamp(year=ref.year, month=9, day=30)
    return start, end


def calendar_year_bounds(reference_date=None) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Jan 1 through Dec 31 of the reference calendar year."""
    ref = _as_timestamp(reference_date)
    start = pd.Timestamp(year=ref.year, month=1, day=1)
    end = pd.Timestamp(year=ref.year, month=12, day=31)
    return start, end


def cup_lookahead_bounds(
    reference_date=None,
    *,
    lookahead_days: int = DEFAULT_CUP_LOOKAHEAD_DAYS,
) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Rolling cup window from today through *lookahead_days* ahead."""
    ref = _as_timestamp(reference_date)
    days = max(1, int(lookahead_days))
    return ref, ref + pd.Timedelta(days=days)


def fixture_search_bounds(
    competition_name: str,
    reference_date=None,
    *,
    is_cup: bool = False,
    cup_lookahead_days: int = DEFAULT_CUP_LOOKAHEAD_DAYS,
) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Return inclusive (start, end) fixture search bounds for a competition."""
    kind = fixture_window_kind(competition_name, is_cup=is_cup)
    if kind == "cup":
        return cup_lookahead_bounds(reference_date, lookahead_days=cup_lookahead_days)
    if kind == "calendar_year":
        return calendar_year_bounds(reference_date)
    return european_season_bounds(reference_date)


def espn_scan_day_count(
    competition_name: str,
    reference_date=None,
    *,
    is_cup: bool = False,
    cup_lookahead_days: int = DEFAULT_CUP_LOOKAHEAD_DAYS,
) -> int:
    """Number of ESPN scoreboard days to scan for one competition."""
    ref = _as_timestamp(reference_date)
    _, end = fixture_search_bounds(
        competition_name,
        reference_date=ref,
        is_cup=is_cup,
        cup_lookahead_days=cup_lookahead_days,
    )
    return max(1, int((end - ref).days) + 1)


# football-data.org documents date filters with a 10-day sample
# (dateFrom=2022-01-01, dateTo=2022-01-10) and rejects longer ranges
# with HTTP 400. ``dateTo`` is also exclusive.
FOOTBALL_DATA_MAX_DATE_RANGE_DAYS = 10
UPCOMING_FOOTBALL_DATA_STATUSES = frozenset({"SCHEDULED", "TIMED"})


def football_data_api_date_params(
    competition_name: str,
    reference_date=None,
    *,
    is_cup: bool = False,
    cup_lookahead_days: int = DEFAULT_CUP_LOOKAHEAD_DAYS,
) -> dict[str, str]:
    """Build football-data.org ``dateFrom`` / ``dateTo`` query params."""
    start, end = fixture_search_bounds(
        competition_name,
        reference_date=reference_date,
        is_cup=is_cup,
        cup_lookahead_days=cup_lookahead_days,
    )
    return {
        "dateFrom": start.strftime("%Y-%m-%d"),
        "dateTo": end.strftime("%Y-%m-%d"),
    }


def football_data_upcoming_query_params(
    competition_name: str,
    reference_date=None,
    *,
    is_cup: bool = False,
    cup_lookahead_days: int = DEFAULT_CUP_LOOKAHEAD_DAYS,
) -> dict[str, str]:
    """Query params for an upcoming-match list.

    Season-long windows omit ``dateFrom`` / ``dateTo`` so the API returns the
    current season. Callers still drop past matches and apply
    :func:`filter_fixtures_to_bounds`. Short windows keep an exclusive
    ``dateTo``.
    """
    start, end = fixture_search_bounds(
        competition_name,
        reference_date=reference_date,
        is_cup=is_cup,
        cup_lookahead_days=cup_lookahead_days,
    )
    span_days = int((end.normalize() - start.normalize()).days)
    if span_days > FOOTBALL_DATA_MAX_DATE_RANGE_DAYS:
        return {}
    exclusive_end = end.normalize() + pd.Timedelta(days=1)
    return {
        "dateFrom": start.strftime("%Y-%m-%d"),
        "dateTo": exclusive_end.strftime("%Y-%m-%d"),
    }


def is_upcoming_football_data_match(match) -> bool:
    """Keep scheduled and timed fixtures; drop finished or in-play rows."""
    status = str((match or {}).get("status") or "").strip().upper()
    return not status or status in UPCOMING_FOOTBALL_DATA_STATUSES


def filter_fixtures_to_bounds(
    fixtures,
    competition_name: str,
    reference_date=None,
    *,
    is_cup: bool = False,
    cup_lookahead_days: int = DEFAULT_CUP_LOOKAHEAD_DAYS,
    date_column: str = "match_date",
):
    """Filter a fixture frame to the competition's season search window."""
    if fixtures is None:
        return fixtures
    try:
        if getattr(fixtures, "empty", True):
            return fixtures
    except Exception:
        return fixtures

    ref = _as_timestamp(reference_date)
    start, end = fixture_search_bounds(
        competition_name,
        reference_date=ref,
        is_cup=is_cup,
        cup_lookahead_days=cup_lookahead_days,
    )
    frame = fixtures.copy()
    frame[date_column] = pd.to_datetime(frame[date_column], errors="coerce").dt.normalize()
    lower = max(ref, start)
    return frame[
        frame[date_column].notna()
        & (frame[date_column] >= lower)
        & (frame[date_column] <= end)
    ].reset_index(drop=True)


FIFA_INTERNATIONAL_WINDOWS = (
    # (start_month, start_day, end_month, end_day)
    (3, 15, 3, 31),    # March spring break
    (5, 25, 7, 15),    # Late May - mid July summer break / tourneys
    (9, 1, 9, 16),     # Early September autumn break
    (10, 3, 10, 18),   # October autumn break
    (11, 8, 11, 23),   # November autumn break
)


def get_international_windows_for_year(year: int) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """Return inclusive Timestamp intervals for international windows in the given year."""
    intervals = []
    for sm, sd, em, ed in FIFA_INTERNATIONAL_WINDOWS:
        try:
            start = pd.Timestamp(year=year, month=sm, day=sd)
            end = pd.Timestamp(year=year, month=em, day=ed)
            intervals.append((start, end))
        except Exception:
            pass
    return intervals


def is_near_international_window(reference_date=None, lookahead_days: int = 14) -> bool:
    """Return True if reference_date is currently inside or within lookahead_days of a FIFA international break.

    Used to avoid wasteful ESPN querying for international friendlies during off-periods
    (e.g., mid-winter or mid-league months with no scheduled international fixtures).
    """
    ref = _as_timestamp(reference_date)
    window_end = ref + pd.Timedelta(days=max(0, int(lookahead_days)))

    for y in (ref.year - 1, ref.year, ref.year + 1):
        for w_start, w_end in get_international_windows_for_year(y):
            # Check overlap between [ref, window_end] and [w_start, w_end]
            if max(ref, w_start) <= min(window_end, w_end):
                return True
    return False


def next_international_window(reference_date=None) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    """Return the next upcoming (or current) international window (start, end) after reference_date."""
    ref = _as_timestamp(reference_date)
    candidates = []
    for y in (ref.year, ref.year + 1):
        for w_start, w_end in get_international_windows_for_year(y):
            if w_end >= ref:
                candidates.append((w_start, w_end))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[0]

