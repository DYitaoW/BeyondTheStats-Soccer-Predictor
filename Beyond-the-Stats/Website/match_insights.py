"""Upcoming-feed match insights (form, momentum, H2H, extended predictions).

The iOS app decodes these fields at the top level of ``/api/upcoming`` rows into
``MatchInsights`` (same keys as ``/api/match/<id>``). They are attached for
predicted club fixtures kicking off within the insights window (today through
seven days ahead, US Eastern calendar dates).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import config


def _row_date_iso(row: dict) -> str:
    raw = str(row.get("match_date_iso") or row.get("match_date") or "").strip()
    if len(raw) >= 10 and raw[4:5] == "-" and raw[7:8] == "-":
        return raw[:10]
    return ""

# Default window: today (ET) plus the next seven calendar days (8 days inclusive).
UPCOMING_INSIGHTS_WINDOW_DAYS = 7

# Keys preserved on slim list rows when present (see MatchInsights on iOS).
UPCOMING_INSIGHT_ROW_FIELDS = (
    "predicted_winner_label",
    "xpts_home",
    "xpts_away",
    "pred_home_goals_ht",
    "pred_away_goals_ht",
    "prob_home_ht",
    "prob_draw_ht",
    "prob_away_ht",
    "predicted_htft",
    "htft_prediction",
    "ht_correct_score_dist",
    "prob_highest_scoring_half",
    "pred_home_corners",
    "pred_away_corners",
    "pred_home_possession",
    "pred_away_possession",
    "pred_home_fouls",
    "pred_away_fouls",
    "pred_home_cards",
    "pred_away_cards",
    "home_attack_rating",
    "home_defence_rating",
    "away_attack_rating",
    "away_defence_rating",
    "clean_sheet",
    "last_5_home",
    "last_5_away",
    "last_5_home_at_home",
    "last_5_away_at_away",
    "home_momentum",
    "away_momentum",
    "head_to_head",
    "h2h_summary",
)


def _today_et() -> date:
    try:
        return datetime.now(ZoneInfo("America/New_York")).date()
    except Exception:
        return datetime.now().date()


def _parse_row_date(row: dict) -> date | None:
    raw = _row_date_iso(row)
    if not raw:
        return None
    try:
        return datetime.strptime(str(raw)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def match_date_in_insights_window(row: dict, *, window_days: int = UPCOMING_INSIGHTS_WINDOW_DAYS) -> bool:
    d = _parse_row_date(row)
    if not d:
        return False
    today = _today_et()
    end = today + timedelta(days=window_days)
    return today <= d <= end


def row_eligible_for_upcoming_insights(row: dict) -> bool:
    """True for predicted, non–schedule-only league fixtures inside the window."""
    if not isinstance(row, dict):
        return False
    if not match_date_in_insights_window(row):
        return False
    comp = str(row.get("competition", "") or "").strip()
    if not comp:
        return False
    if config.is_one_off_competition(comp):
        return False
    if comp in getattr(config, "UPCOMING_ONLY_COMPETITIONS", ()):
        return False
    if str(row.get("schedule_only", "")).strip().lower() in {"1", "true", "yes"}:
        return False
    quality = str(row.get("prediction_quality", "") or "").strip().lower()
    if quality in {"no_prediction", "schedule_only"}:
        return False
    has_pred = row.get("has_prediction")
    if has_pred is False:
        return False
    if has_pred is not True and quality not in {"prediction", "provisional", "fallback"}:
        return False
    return True


def _insights_core_present(row: dict) -> bool:
    return bool(row.get("home_momentum")) and row.get("head_to_head") is not None


def enrich_upcoming_row_insights(row: dict) -> dict:
    """Add match-detail analytics onto an upcoming row (in place)."""
    if not row_eligible_for_upcoming_insights(row):
        return row
    if _insights_core_present(row):
        wl = row.get("winner_label")
        if wl and not row.get("predicted_winner_label"):
            row["predicted_winner_label"] = wl
        return row
    try:
        from match_analytics import enrich_match_analytics

        enrich_match_analytics(row)
    except Exception:
        return row
    wl = row.get("winner_label")
    if wl and not row.get("predicted_winner_label"):
        row["predicted_winner_label"] = wl
    return row


def enrich_upcoming_insights_window(rows: list[dict]) -> None:
    """Enrich every eligible row in place (idempotent for already-rich rows)."""
    for row in rows:
        if isinstance(row, dict):
            enrich_upcoming_row_insights(row)


def copy_insight_fields_to_list_row(src: dict, dest: dict) -> None:
    """Merge insight keys from a full source row into a list/compact destination."""
    for key in UPCOMING_INSIGHT_ROW_FIELDS:
        if key not in src:
            continue
        val = src.get(key)
        # Keep empty lists/dicts: an empty head-to-head is a real result
        # (no prior meetings) and the iOS MatchInsights decoder expects the key.
        if val is None or val == "":
            continue
        dest[key] = val
