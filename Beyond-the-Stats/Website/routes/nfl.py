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
    "GET /api/nfl/tables",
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
def api_nfl_team():
    team = (request.args.get("team") or "").strip()
    if not team:
        return jsonify({"ok": False, "error": "team is required"}), 400
    try:
        return jsonify(_nfl().team_report(team))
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
    for key in ("conferences",):
        block = (payload.get(key) or {}).get(conference)
        if not block:
            return None
        filtered[key] = {conference: block}
    for section in ("real", "projected"):
        block = ((payload.get(section) or {}).get("conferences") or {}).get(conference)
        if not block:
            return None
        section_payload = dict(payload.get(section) or {})
        section_payload["conferences"] = {conference: block}
        section_payload["overall"] = [
            row for row in (payload.get(section) or {}).get("overall") or [] if row.get("conference") == conference
        ]
        filtered[section] = section_payload
    filtered["overall"] = [row for row in payload.get("overall") or [] if row.get("conference") == conference]
    filtered["playoff_odds"] = [row for row in payload.get("playoff_odds") or [] if row.get("conference") == conference]
    filtered["playoff_picture"] = [
        row for row in payload.get("playoff_picture") or [] if row.get("conference") == conference
    ]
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
    if division:
        divisions = ((filtered.get("conferences") or {}).get(conference) or {}).get("divisions") or {}
        if division not in divisions:
            return None
        for section in ("real", "projected"):
            section_payload = dict(filtered.get(section) or {})
            conf_block = dict((section_payload.get("conferences") or {}).get(conference) or {})
            div_rows = (conf_block.get("divisions") or {}).get(division) or []
            conf_block["divisions"] = {division: div_rows}
            conf_block["table"] = div_rows
            section_payload["conferences"] = {conference: conf_block}
            section_payload["overall"] = [row for row in section_payload.get("overall") or [] if row.get("division") == division]
            filtered[section] = section_payload
        filtered["conferences"] = {conference: {"divisions": {division: divisions[division]}, "table": divisions[division]}}
        filtered["overall"] = [row for row in filtered.get("overall") or [] if row.get("division") == division]
        filtered["playoff_odds"] = [row for row in filtered.get("playoff_odds") or [] if row.get("division") == division]
        filtered["odds"]["overall"] = [row for row in filtered["odds"].get("overall") or [] if row.get("division") == division]
        filtered["odds"]["divisions"] = {f"{conference} {division}": divisions[division]}
        filtered["playoffs"]["stage_odds"] = [
            row for row in filtered["playoffs"].get("stage_odds") or [] if row.get("division") == division
        ]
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
