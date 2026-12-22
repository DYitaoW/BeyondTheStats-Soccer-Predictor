"""NFL testing routes: on-demand training, matchup odds, and season tables."""
from __future__ import annotations

import json

from .compat import Blueprint, jsonify, request
from .helpers import mutation_authorized

nfl_bp = Blueprint("nfl", __name__)
nfl_router = nfl_bp


def _nfl():
    from nfl import service

    return service


NFL_ENDPOINTS = (
    "GET /api/nfl",
    "GET /api/nfl/status",
    "GET /api/nfl/matchup?team_a=BUF&team_b=MIA",
    "GET /api/nfl/team?team=BUF",
    "GET /api/nfl/team/BUF",
    "GET /api/nfl/tables",
    "GET /api/nfl/standings",
    "GET /api/nfl/tables/real",
    "GET /api/nfl/tables/projected",
    "GET /api/nfl/playoffs",
    "GET /api/nfl/playoffs/bracket",
    "GET /api/nfl/games",
    "GET /api/nfl/games?week=16",
    "GET /api/nfl/games?date=2026-12-25",
    "GET /api/nfl/games/<game_id>",
    "GET /api/nfl/players",
    "GET /api/nfl/players/projections",
    "GET /api/nfl/pipeline",
    "POST /api/nfl/refresh",
    "POST /api/nfl/retrain",
    "POST /api/nfl/train",
)


@nfl_bp.get("/api/nfl")
@nfl_bp.get("/api/nfl/")
def api_nfl_index():
    """List NFL routes and include the current store status."""
    try:
        payload = dict(_nfl().nfl_status())
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc), "endpoints": list(NFL_ENDPOINTS)}), 500
    payload["endpoints"] = list(NFL_ENDPOINTS)
    return jsonify(payload)


@nfl_bp.get("/api/nfl/status")
def api_nfl_status():
    try:
        return jsonify(_nfl().nfl_status())
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@nfl_bp.get("/api/nfl/matchup")
def api_nfl_matchup():
    team_a = (request.args.get("team_a") or request.args.get("home") or "").strip()
    team_b = (request.args.get("team_b") or request.args.get("away") or "").strip()
    home = (request.args.get("home") or "").strip() or None
    if not team_a or not team_b:
        return jsonify({"ok": False, "error": "team_a and team_b are required"}), 400
    try:
        return jsonify(_nfl().matchup_odds(team_a, team_b, home=home))
    except FileNotFoundError:
        return jsonify({"ok": False, "error": "NFL model is not trained yet. POST /api/nfl/train first."}), 409
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@nfl_bp.get("/api/nfl/team")
@nfl_bp.get("/api/nfl/team/<team>")
def api_nfl_team(team: str = ""):
    team = (team or request.args.get("team") or "").strip()
    if not team:
        return jsonify({"ok": False, "error": "team is required"}), 400
    try:
        return jsonify(_nfl().team_page(team))
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@nfl_bp.get("/api/nfl/standings")
@nfl_bp.get("/api/nfl/tables/real")
def api_nfl_real_tables():
    """Live real standings with team profiles, quarterbacks, and player leaders."""
    try:
        payload = _nfl().real_standings()
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
    return _filtered_response(payload)


@nfl_bp.get("/api/nfl/tables/projected")
def api_nfl_projected_tables():
    """Simulated season tables and grouped odds."""
    runs, error = _runs_arg()
    if error:
        return error
    try:
        payload = _nfl().projected_tables(runs=runs)
    except FileNotFoundError:
        return jsonify({"ok": False, "error": "NFL model is not trained yet. POST /api/nfl/train first."}), 409
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
    return _filtered_response(payload)


@nfl_bp.get("/api/nfl/playoffs")
def api_nfl_playoffs():
    """Current and projected playoff picture, bracket, and stage odds."""
    runs, error = _runs_arg()
    if error:
        return error
    try:
        payload = _nfl().playoff_board(runs=runs)
    except FileNotFoundError:
        return jsonify({"ok": False, "error": "NFL model is not trained yet. POST /api/nfl/train first."}), 409
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
    return _filtered_response(payload)


def _runs_arg():
    runs_raw = (request.args.get("runs") or "").strip()
    if not runs_raw:
        return None, None
    try:
        return max(100, min(5000, int(runs_raw))), None
    except ValueError:
        return None, (jsonify({"ok": False, "error": "runs must be an integer"}), 400)


def _filtered_response(payload: dict):
    conference = (request.args.get("conference") or "").strip().upper()
    division = (request.args.get("division") or "").strip().title()
    if not conference:
        return jsonify(payload)
    filtered = _filter_tables(payload, conference, division)
    if filtered is None:
        return jsonify({"ok": False, "error": "conference must be AFC or NFC and division East, North, South, or West"}), 400
    return jsonify(filtered)


@nfl_bp.get("/api/nfl/playoffs/bracket")
def api_nfl_playoff_bracket():
    """Most likely playoff bracket from the season simulations."""
    runs, error = _runs_arg()
    if error:
        return error
    try:
        from nfl.projections import playoff_bracket

        return jsonify(playoff_bracket(runs=runs))
    except FileNotFoundError:
        return jsonify({"ok": False, "error": "NFL model is not trained yet. POST /api/nfl/train first."}), 409
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@nfl_bp.get("/api/nfl/games")
def api_nfl_games():
    """Regular-season games for one week, one date, or one team."""
    try:
        from nfl.projections import list_games

        return jsonify(
            list_games(
                week=request.args.get("week"),
                date=request.args.get("date") or request.args.get("gameday"),
                team=request.args.get("team"),
            )
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@nfl_bp.get("/api/nfl/games/<game_id>")
def api_nfl_game(game_id: str):
    """One game with the projected winner and player stat projections."""
    try:
        from nfl.projections import game_detail

        return jsonify(game_detail(game_id))
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@nfl_bp.get("/api/nfl/players")
def api_nfl_players():
    """Current-season player totals."""
    try:
        from nfl.projections import player_stats

        limit = int(request.args.get("limit") or 50)
        return jsonify(
            player_stats(
                team=request.args.get("team"),
                position=request.args.get("position"),
                limit=limit,
            )
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@nfl_bp.get("/api/nfl/players/projections")
def api_nfl_player_projections():
    """Season player projections for passing, rushing, and receiving."""
    try:
        from nfl.projections import player_projections

        limit = int(request.args.get("limit") or 50)
        return jsonify(
            player_projections(
                team=request.args.get("team"),
                position=request.args.get("position"),
                limit=limit,
            )
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@nfl_bp.get("/api/nfl/tables")
def api_nfl_tables():
    runs_raw = (request.args.get("runs") or "").strip()
    runs = None
    if runs_raw:
        try:
            runs = max(100, min(5000, int(runs_raw)))
        except ValueError:
            return jsonify({"ok": False, "error": "runs must be an integer"}), 400
    try:
        payload = _nfl().season_tables(runs=runs)
    except FileNotFoundError:
        return jsonify({"ok": False, "error": "NFL model is not trained yet. POST /api/nfl/train first."}), 409
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500

    conference = (request.args.get("conference") or "").strip().upper()
    division = (request.args.get("division") or "").strip().title()
    if conference:
        payload = _filter_tables(payload, conference, division)
        if payload is None:
            return jsonify({"ok": False, "error": "conference must be AFC or NFC and division East, North, South, or West"}), 400
    return jsonify(payload)


def _filter_tables(payload: dict, conference: str, division: str):
    filtered = dict(payload)
    from nfl.teams import TEAMS

    if payload.get("teams"):
        filtered["teams"] = {
            team: summary
            for team, summary in payload["teams"].items()
            if TEAMS.get(team, ("", "", ""))[1] == conference
        }
    if "conferences" in payload:
        block = (payload.get("conferences") or {}).get(conference)
        if not block:
            return None
        filtered["conferences"] = {conference: block}
    elif "projected" not in payload and "playoffs" not in payload and "real" not in payload:
        return None
    for section in ("real", "projected"):
        if section not in payload:
            continue
        block = ((payload.get(section) or {}).get("conferences") or {}).get(conference)
        if not block:
            return None
        section_payload = dict(payload.get(section) or {})
        section_payload["conferences"] = {conference: block}
        section_payload["overall"] = [
            row for row in (payload.get(section) or {}).get("overall") or [] if row.get("conference") == conference
        ]
        section_payload["divisions"] = {
            name: rows
            for name, rows in ((payload.get(section) or {}).get("divisions") or {}).items()
            if name.startswith(conference + " ")
        }
        filtered[section] = section_payload
    filtered["overall"] = [row for row in payload.get("overall") or [] if row.get("conference") == conference]
    filtered["playoff_odds"] = [row for row in payload.get("playoff_odds") or [] if row.get("conference") == conference]
    filtered["playoff_picture"] = [
        row for row in payload.get("playoff_picture") or [] if row.get("conference") == conference
    ]
    if payload.get("playoffs"):
        playoffs = dict(payload.get("playoffs") or {})
        playoffs["real_seeds"] = [row for row in playoffs.get("real_seeds") or [] if row.get("conference") == conference]
        playoffs["projected_seeds"] = [
            row for row in playoffs.get("projected_seeds") or [] if row.get("conference") == conference
        ]
        playoffs["stage_odds"] = [row for row in playoffs.get("stage_odds") or [] if row.get("conference") == conference]
        filtered["playoffs"] = playoffs
    odds = dict(payload.get("odds") or {})
    odds["overall"] = [row for row in odds.get("overall") or [] if row.get("conference") == conference]
    odds["conferences"] = {conference: (odds.get("conferences") or {}).get(conference) or []}
    odds["divisions"] = {
        name: rows for name, rows in (odds.get("divisions") or {}).items() if name.startswith(conference + " ")
    }
    filtered["odds"] = odds
    if payload.get("divisions"):
        filtered["divisions"] = {
            name: rows
            for name, rows in (payload.get("divisions") or {}).items()
            if name.startswith(conference + " ")
        }
    if division:
        divisions = ((filtered.get("conferences") or {}).get(conference) or {}).get("divisions") or {}
        if not divisions:
            divisions = (((filtered.get("real") or filtered.get("projected") or {}).get("conferences") or {}).get(conference) or {}).get("divisions") or {}
        if division and division not in divisions and "playoffs" not in payload:
            return None
        if division and division not in divisions:
            divisions = {division: []}
        for section in ("real", "projected"):
            if section not in filtered:
                continue
            section_payload = dict(filtered.get(section) or {})
            conf_block = dict((section_payload.get("conferences") or {}).get(conference) or {})
            div_rows = (conf_block.get("divisions") or {}).get(division) or []
            conf_block["divisions"] = {division: div_rows}
            conf_block["table"] = div_rows
            section_payload["conferences"] = {conference: conf_block}
            section_payload["overall"] = [row for row in section_payload.get("overall") or [] if row.get("division") == division]
            section_payload["divisions"] = {f"{conference} {division}": div_rows}
            filtered[section] = section_payload
        filtered["conferences"] = {conference: {"divisions": {division: divisions[division]}, "table": divisions[division]}}
        if "divisions" in filtered:
            filtered["divisions"] = {f"{conference} {division}": divisions[division]}
        filtered["overall"] = [row for row in filtered.get("overall") or [] if row.get("division") == division]
        filtered["playoff_odds"] = [row for row in filtered.get("playoff_odds") or [] if row.get("division") == division]
        if filtered.get("odds"):
            filtered["odds"]["overall"] = [row for row in filtered["odds"].get("overall") or [] if row.get("division") == division]
            filtered["odds"]["divisions"] = {f"{conference} {division}": divisions[division]}
        if filtered.get("playoffs"):
            filtered["playoffs"]["stage_odds"] = [
                row for row in filtered["playoffs"].get("stage_odds") or [] if row.get("division") == division
            ]
        if filtered.get("teams"):
            filtered["teams"] = {
                team: summary
                for team, summary in filtered["teams"].items()
                if any(row.get("team") == team for row in divisions[division])
            }
    return filtered


def _queue_nfl(retrain: bool):
    if not mutation_authorized():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    hook = current_app_nfl_hook()
    if callable(hook):
        started = hook(trigger="api-retrain" if retrain else "api", retrain=retrain)
        if not started:
            return jsonify({"ok": False, "queued": False, "error": "NFL pipeline could not start."}), 409
        return jsonify({"ok": True, "queued": True, "mode": "backend", "retrain": retrain})
    from nfl.pipeline import run_pipeline

    result = run_pipeline(retrain=retrain, trigger="api")
    return jsonify(result), (200 if result.get("ok") else 500)


def current_app_nfl_hook():
    from .compat import current_app

    return current_app.config.get("_backend_nfl")


@nfl_bp.get("/api/nfl/pipeline")
def api_nfl_pipeline():
    from shared import paths

    path = paths.NFL_PIPELINE_STATUS_FILE
    if not path.is_file():
        return jsonify({"ok": True, "status": "idle"})
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
    payload["ok"] = bool(payload.get("ok"))
    return jsonify(payload)


@nfl_bp.post("/api/nfl/refresh")
def api_nfl_refresh():
    """Refresh changed NFL files and retrain only when the stored data changed."""
    return _queue_nfl(False)


@nfl_bp.post("/api/nfl/retrain")
def api_nfl_retrain():
    """Force an NFL retrain after refreshing changed files."""
    return _queue_nfl(True)


@nfl_bp.post("/api/nfl/train")
def api_nfl_train():
    """Refresh NFL history when needed and train the NFL model."""
    return _queue_nfl(True)
