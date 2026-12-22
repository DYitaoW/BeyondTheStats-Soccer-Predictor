"""NFL testing routes: on-demand training, matchup odds, and season tables."""
from __future__ import annotations

from .compat import Blueprint, jsonify, request
from .helpers import mutation_authorized

nfl_bp = Blueprint("nfl", __name__)
nfl_router = nfl_bp


def _nfl():
    from nfl import service

    return service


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
    runs_raw = (request.args.get("runs") or "1500").strip()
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
        block = (payload.get("conferences") or {}).get(conference)
        if not block:
            return jsonify({"ok": False, "error": "conference must be AFC or NFC"}), 400
        payload = dict(payload)
        payload["conferences"] = {conference: block}
        payload["playoff_odds"] = [row for row in payload.get("playoff_odds") or [] if row.get("conference") == conference]
        payload["playoff_picture"] = [row for row in payload.get("playoff_picture") or [] if row.get("conference") == conference]
        if division:
            divisions = block.get("divisions") or {}
            if division not in divisions:
                return jsonify({"ok": False, "error": "division must be East, North, South, or West"}), 400
            payload["conferences"] = {conference: {"divisions": {division: divisions[division]}, "table": divisions[division]}}
    return jsonify(payload)


@nfl_bp.post("/api/nfl/train")
def api_nfl_train():
    """Refresh NFL history when needed and train the NFL model."""
    if not mutation_authorized():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    force = str(request.args.get("force") or "1").strip() not in {"0", "false", "no"}
    try:
        return jsonify(_nfl().train_on_demand(force=force, refresh=True))
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
