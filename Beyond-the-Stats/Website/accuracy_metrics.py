"""Probabilistic accuracy of settled predictions (``GET /api/accuracy``).

The payload follows the iOS Prediction Accuracy contract (top-level totals,
one row per competition). Metrics, overall and per competition:

* ``hit_rate``   share of games where the most likely outcome happened
* ``correct`` / ``settled``  hits / graded games (``n`` = ``settled``)
* ``brier``      sum over H/D/A of (p - outcome)^2  (0 best, 2 worst; 0.667 = uniform)
* ``log_loss``   -ln p(actual)  (uniform guess = ln 3 = 1.0986)
* ``rps``        ranked probability score over H < D < A (0 best; standard in football)
* ``skill``      1 - log_loss / baseline log loss, where the baseline always
  predicts the competition's long-run H/D/A frequencies (> 0 = better than
  "always lean home"); ``skill_uniform`` = 1 - log_loss / ln 3
* ``draw_pred`` / ``draw_actual``  mean predicted draw probability vs real draw rate
* ``home/draw/away_accuracy_pct``  hit rate (0-100) when the model picked that
  outcome, with ``home/draw/away_picks`` counts (draw picks are rare)
* ``trend_delta_pct``  hit-rate change in percentage points vs the previous
  window of equal length (``season``: same span last season); null when the
  previous window has fewer than ``TREND_MIN_GAMES`` games
* ``recent_form``  last ``RECENT_FORM_LEN`` graded picks, oldest first
* ``pending``    predicted fixtures not yet settled that kick off in the next
  ``PENDING_DAYS`` days; ``total`` = ``settled`` + ``pending``
* ``calibration``  favourite probability buckets: predicted vs observed hit rate

Grading: the pre-match pick (``prematch_prediction`` snapshot when stored,
else the row's probabilities; ``prematch_locked`` counts the snapshot rows)
against the score in ``actual_home_goals`` / ``actual_away_goals``, so cup
ties settled on penalties grade as ``D``.

Source: ``past_games``, one record per fixture. Rows are merged when they
share an ESPN ``match_id``, a ``sync_key``, or date + competition + canonical
teams. Rows that share the date, competition and one canonical team are also
merged, since a club plays once a day (friendlies also need similar names).
Snapshots are stored daily in ``prediction_accuracy_history``.
"""
from __future__ import annotations

import difflib
import math
import re
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

LN3 = math.log(3.0)
EPS = 1e-4
WINDOWS = {"30d": 30, "90d": 90, "season": None}
CALIBRATION_BUCKETS = ((0.0, 0.40), (0.40, 0.50), (0.50, 0.60), (0.60, 0.70), (0.70, 0.80), (0.80, 1.01))
TREND_MIN_GAMES = 5
RECENT_FORM_LEN = 20
PENDING_DAYS = 7
BASE_RATE_PRIOR = 30.0  # pseudo-games pulling a competition's H/D/A rates toward the global rates
GLOBAL_BASE_RATES = (0.44, 0.26, 0.30)
_BASE_RATE_TTL = 6 * 3600
_CUP_WORDS = re.compile(
    r"\b(cup|copa|coupe|coppa|pokal|taça|taca|trophy|shield|supercup|super cup|supercopa|"
    r"champions league|europa league|conference league|libertadores|sudamericana|"
    r"nations league|world cup|euro|gold cup|asian cup|africa cup|playoffs?|knockout)\b",
    re.IGNORECASE,
)
SORT_KEYS = {"settled", "hit_rate", "skill", "competition"}

_base_rate_cache: dict = {"at": 0.0, "rates": None}


def _num(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def prediction_probs(row: dict) -> Optional[tuple[float, float, float]]:
    """Pre-match (H, D, A) decimals for a settled row, or None."""
    sources = []
    pre = row.get("prematch_prediction")
    if isinstance(pre, dict):
        sources.append(pre)
    sources.append(row)
    for src in sources:
        vals = [_num(src.get(k)) for k in ("prob_home", "prob_draw", "prob_away")]
        if any(v is None for v in vals):
            continue
        total = sum(vals)
        if total <= 0:
            continue
        return tuple(max(0.0, v) / total for v in vals)  # type: ignore[return-value]
    return None


def graded_result(row: dict) -> Optional[str]:
    """H/D/A from the stored score (penalty shoot-outs stay ``D``), else ``actual_result``."""
    h, a = _num(row.get("actual_home_goals")), _num(row.get("actual_away_goals"))
    if h is not None and a is not None:
        return "H" if h > a else ("A" if a > h else "D")
    result = str(row.get("actual_result") or "").strip().upper()
    return result if result in {"H", "D", "A"} else None


def is_cup_competition(competition: str) -> bool:
    try:
        import config

        if competition in getattr(config, "CUP_COMPETITIONS", set()):
            return True
    except Exception:
        pass
    name = str(competition or "").split("/", 1)[-1]
    return bool(_CUP_WORDS.search(name))


def _season_start(today) -> str:
    """Club-season start: 1 Jul (calendar-year leagues are covered by the window)."""
    year = today.year if today.month >= 7 else today.year - 1
    return f"{year}-07-01"


def _fold(text) -> str:
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", text)


def _canon_team(team, competition: str) -> str:
    text = str(team or "").strip()
    if not text:
        return ""
    try:
        import competition_rules

        text = competition_rules.canonical_team_name(text, competition) or text
    except Exception:
        pass
    return _fold(text)


def _similar(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.6


def _is_friendly(competition: str) -> bool:
    return "friend" in str(competition or "").lower()


def _clean_id(value) -> str:
    text = str(value or "").strip()
    return "" if text.lower() in {"", "none", "nan", "null"} else text


class _Union:
    def __init__(self, n: int):
        self.parent = list(range(n))

    def find(self, i: int) -> int:
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def join(self, i: int, j: int) -> None:
        ri, rj = self.find(i), self.find(j)
        if ri != rj:
            self.parent[max(ri, rj)] = min(ri, rj)


def settled_predictions(rows: Iterable[dict]) -> list[dict]:
    """One graded record per fixture.

    Record keys: competition, date, kickoff, home, away, probs, result,
    locked (pre-match snapshot used).
    """
    cands: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        result = graded_result(row)
        if result is None:
            continue
        if str(row.get("schedule_only") or "").strip().lower() in {"1", "true"}:
            continue
        if row.get("has_prediction") in (False, 0, "0", "false", "False"):
            continue
        probs = prediction_probs(row)
        if probs is None:
            continue
        comp = str(row.get("competition") or "").strip() or "Unknown"
        locked = isinstance(row.get("prematch_prediction"), dict)
        cands.append({
            "competition": comp,
            "date": str(row.get("match_date_iso") or row.get("match_date") or "")[:10],
            "kickoff": str(row.get("match_datetime_utc") or ""),
            "home": str(row.get("home_team") or "").strip(),
            "away": str(row.get("away_team") or "").strip(),
            "probs": probs,
            "result": result,
            "locked": locked,
            "_id": _clean_id(row.get("match_id")),
            "_sk": _clean_id(row.get("sync_key")).lower(),
            "_ch": _canon_team(row.get("home_team"), comp),
            "_ca": _canon_team(row.get("away_team"), comp),
        })

    uf = _Union(len(cands))
    seen: dict = {}

    def link(key, i):
        if key in seen:
            uf.join(seen[key], i)
        else:
            seen[key] = i

    by_day: dict = defaultdict(list)
    for i, c in enumerate(cands):
        if c["_id"]:
            link(("id", c["_id"]), i)
        if c["_sk"]:
            link(("sk", c["_sk"]), i)
        if c["date"] and c["_ch"] and c["_ca"]:
            link(("fx", c["date"], c["competition"], c["_ch"], c["_ca"]), i)
            by_day[(c["date"], c["competition"])].append(i)
    # Name variants ("Juarez" / "FC Juárez", "Aarhus" / "AGF"): same day,
    # competition and one canonical side means the same fixture.
    for (_day, comp), idx in by_day.items():
        for pos, i in enumerate(idx):
            for j in idx[pos + 1:]:
                a, b = cands[i], cands[j]
                if a["_ch"] == b["_ch"]:
                    other_ok = not _is_friendly(comp) or _similar(a["_ca"], b["_ca"])
                elif a["_ca"] == b["_ca"]:
                    other_ok = not _is_friendly(comp) or _similar(a["_ch"], b["_ch"])
                else:
                    continue
                if other_ok:
                    uf.join(i, j)

    groups: dict = defaultdict(list)
    for i in range(len(cands)):
        groups[uf.find(i)].append(cands[i])
    out = []
    for members in groups.values():
        # Prefer the stored pre-match snapshot, then an ESPN id, then a kickoff time.
        best = max(members, key=lambda c: (c["locked"], bool(c["_id"]), bool(c["kickoff"])))
        out.append({k: v for k, v in best.items() if not k.startswith("_")})
    out.sort(key=lambda r: (r["date"], r["kickoff"], r["competition"], r["home"]))
    return out


def base_rates(records: Iterable[dict]) -> dict:
    """Per-competition H/D/A frequencies, shrunk toward the global rates."""
    counts: dict = defaultdict(Counter)
    total: Counter = Counter()
    for r in records:
        counts[r["competition"]][r["result"]] += 1
        total[r["result"]] += 1
    n_all = sum(total.values())
    if n_all >= 50:
        glob = tuple((total[k] + 1.0) / (n_all + 3.0) for k in "HDA")
    else:
        glob = GLOBAL_BASE_RATES
    rates = {"__global__": glob}
    for comp, c in counts.items():
        n = sum(c.values())
        rates[comp] = tuple((c[k] + BASE_RATE_PRIOR * g) / (n + BASE_RATE_PRIOR) for k, g in zip("HDA", glob))
    return rates


def _store_base_rates() -> dict:
    """Long-run base rates from every settled fixture in the store (cached)."""
    now = time.time()
    if _base_rate_cache["rates"] is not None and now - _base_rate_cache["at"] < _BASE_RATE_TTL:
        return _base_rate_cache["rates"]
    try:
        rates = base_rates(load_records())
    except Exception:
        rates = {"__global__": GLOBAL_BASE_RATES}
    _base_rate_cache.update(at=now, rates=rates)
    return rates


def _round(v, nd=4):
    return None if v is None else round(v, nd)


def score(records: list[dict], rates: Optional[dict] = None) -> dict:
    """Aggregate metrics for a list of settled prediction records."""
    n = len(records)
    if not n:
        return {"n": 0, "settled": 0, "correct": 0}
    rates = rates or {}
    glob = rates.get("__global__", GLOBAL_BASE_RATES)
    hits = brier = ll = ll_base = rps = draw_pred = draw_act = 0.0
    picks: Counter = Counter()
    pick_hits: Counter = Counter()
    locked = 0
    for r in records:
        ph, pd_, pa = r["probs"]
        res = r["result"]
        oh, od, oa = (res == "H"), (res == "D"), (res == "A")
        pick = max((ph, "H"), (pd_, "D"), (pa, "A"))[1]
        hit = pick == res
        hits += hit
        picks[pick] += 1
        pick_hits[pick] += hit
        brier += (ph - oh) ** 2 + (pd_ - od) ** 2 + (pa - oa) ** 2
        p_actual = ph if oh else (pd_ if od else pa)
        ll += -math.log(max(EPS, p_actual))
        base = rates.get(r["competition"], glob)
        ll_base += -math.log(max(EPS, base["HDA".index(res)]))
        rps += ((ph - oh) ** 2 + (ph + pd_ - oh - od) ** 2) / 2.0
        draw_pred += pd_
        draw_act += od
        locked += bool(r.get("locked"))
    log_loss = ll / n
    baseline = ll_base / n
    out = {
        "n": n,
        "settled": n,
        "correct": int(hits),
        "hit_rate": round(hits / n, 4),
        "brier": round(brier / n, 4),
        "log_loss": round(log_loss, 4),
        "rps": round(rps / n, 4),
        "skill": round(1.0 - log_loss / baseline, 4) if baseline > 0 else None,
        "skill_uniform": round(1.0 - log_loss / LN3, 4),
        "baseline_log_loss": round(baseline, 4),
        "draw_pred": round(draw_pred / n, 4),
        "draw_actual": round(draw_act / n, 4),
        "prematch_locked": locked,
    }
    for key, label in (("H", "home"), ("D", "draw"), ("A", "away")):
        out[f"{label}_picks"] = picks[key]
        out[f"{label}_accuracy_pct"] = round(100.0 * pick_hits[key] / picks[key], 1) if picks[key] else 0.0
    return out


def recent_form(records: list[dict], limit: int = RECENT_FORM_LEN) -> list[bool]:
    """Hit/miss of the latest graded picks, oldest first."""
    ordered = sorted(records, key=lambda r: (r["date"], r["kickoff"]))[-limit:]
    return [max(zip(r["probs"], "HDA"))[1] == r["result"] for r in ordered]


def calibration(records: list[dict]) -> list[dict]:
    """Favourite-probability buckets: mean predicted vs observed hit rate."""
    buckets = []
    for lo, hi in CALIBRATION_BUCKETS:
        sel = []
        for r in records:
            fav = max(r["probs"])
            if lo <= fav < hi:
                outcome = "HDA"[list(r["probs"]).index(fav)]
                sel.append((fav, outcome == r["result"]))
        if not sel:
            continue
        buckets.append({
            "bucket": f"{int(lo * 100)}-{min(100, int(hi * 100))}%",
            "n": len(sel),
            "predicted": round(sum(p for p, _ in sel) / len(sel), 4),
            "observed": round(sum(1 for _, h in sel if h) / len(sel), 4),
        })
    return buckets


def _today():
    return datetime.now(ZoneInfo("America/New_York")).date()


def _window_bounds(window: str, today=None) -> tuple[str, str]:
    today = today or _today()
    days = WINDOWS.get(window, 30)
    start = _season_start(today) if days is None else (today - timedelta(days=days)).isoformat()
    return start, today.isoformat()


def _previous_bounds(window: str, today=None) -> tuple[str, str]:
    """The window just before ``window`` (``season``: same span one year earlier)."""
    today = today or _today()
    start, end = _window_bounds(window, today)
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    if WINDOWS.get(window, 30) is None:
        try:
            return s.replace(year=s.year - 1).isoformat(), e.replace(year=e.year - 1).isoformat()
        except ValueError:  # 29 Feb
            return (s - timedelta(days=365)).isoformat(), (e - timedelta(days=365)).isoformat()
    span = e - s
    prev_end = s - timedelta(days=1)
    return (prev_end - span).isoformat(), prev_end.isoformat()


def _excluded_competitions() -> set:
    try:
        import config

        return set(getattr(config, "LEAGUE_API_EXCLUDED_COMPETITIONS", set()))
    except Exception:
        return set()


def load_records(from_date: str = "", to_date: str = "", competition: str = "") -> list[dict]:
    from shared import sqlite_store

    rows = sqlite_store.load_past_games(competition_substr=competition or "", from_date=from_date, to_date=to_date)
    excluded = _excluded_competitions()
    return [r for r in settled_predictions(rows) if r["competition"] not in excluded]


def match_competition(query: str, names: Iterable[str]) -> set:
    """Competitions selected by ``query``: exact (case-insensitive), else the part
    after ``/`` (``Champions League`` -> ``Europe/Champions League``), else substring."""
    q = str(query or "").strip().lower()
    names = set(names)
    if not q:
        return names
    for test in (
        lambda c: c.lower() == q,
        lambda c: c.lower().split("/", 1)[-1] == q,
        lambda c: q in c.lower(),
    ):
        hit = {c for c in names if test(c)}
        if hit:
            return hit
    return set()


def pending_counts(today=None, days: int = PENDING_DAYS, settled: Iterable[dict] = ()) -> Counter:
    """Predicted, unsettled fixtures kicking off today .. today + ``days``, per competition."""
    from shared import sqlite_store

    today = today or _today()
    rows = sqlite_store.load_upcoming_games(from_date=today.isoformat(),
                                            to_date=(today + timedelta(days=days)).isoformat())
    done = {(r["date"], r["competition"], _canon_team(r["home"], r["competition"])) for r in settled}
    excluded = _excluded_competitions()
    out: Counter = Counter()
    seen = set()
    for row in rows:
        if row.get("has_prediction") is not True:
            continue
        if str(row.get("schedule_only") or "").strip().lower() in {"1", "true"}:
            continue
        if str(row.get("status") or "upcoming").strip().lower() not in {"", "upcoming", "scheduled", "pre"}:
            continue
        comp = str(row.get("competition") or "").strip()
        if not comp or comp in excluded:
            continue
        day = str(row.get("match_date_iso") or "")[:10]
        key = (day, comp, _canon_team(row.get("home_team"), comp))
        if key in done or key in seen:
            continue
        seen.add(key)
        out[comp] += 1
    return out


def _trend(current: dict, previous: list[dict], rates: dict) -> Optional[float]:
    if len(previous) < TREND_MIN_GAMES or not current.get("settled"):
        return None
    prev = score(previous, rates)
    return round(100.0 * (current["hit_rate"] - prev["hit_rate"]), 1)


def build_accuracy_payload(
    window: str = "30d",
    competition: str = "",
    min_games: int = 1,
    sort: str = "settled",
    locked_only: bool = False,
    today=None,
) -> dict:
    """``/api/accuracy`` body (iOS Prediction Accuracy contract)."""
    window = window if window in WINDOWS else "30d"
    sort = sort if sort in SORT_KEYS else "settled"
    today = today or _today()
    start, end = _window_bounds(window, today)
    prev_start, prev_end = _previous_bounds(window, today)
    loaded = load_records(min(start, prev_start), end)
    if locked_only:
        loaded = [r for r in loaded if r["locked"]]
    selected = match_competition(competition, {r["competition"] for r in loaded}) if competition else None
    if selected is not None:
        loaded = [r for r in loaded if r["competition"] in selected]
    records = [r for r in loaded if start <= r["date"] <= end]
    previous = [r for r in loaded if prev_start <= r["date"] <= prev_end]
    rates = _store_base_rates()

    try:
        pending = pending_counts(today, settled=records)
    except Exception:
        pending = Counter()
    if selected is not None:
        pending = Counter({c: v for c, v in pending.items() if c in selected})

    by_comp: dict = defaultdict(list)
    prev_by_comp: dict = defaultdict(list)
    for r in records:
        by_comp[r["competition"]].append(r)
    for r in previous:
        prev_by_comp[r["competition"]].append(r)

    comps = []
    for comp, recs in by_comp.items():
        if len(recs) < max(1, int(min_games)):
            continue
        s = score(recs, rates)
        comps.append({
            "competition": comp,
            "is_cup": is_cup_competition(comp),
            **s,
            "pending": int(pending.get(comp, 0)),
            "total": s["settled"] + int(pending.get(comp, 0)),
            "trend_delta_pct": _trend(s, prev_by_comp.get(comp, []), rates),
            "recent_form": recent_form(recs),
        })
    if sort == "hit_rate":
        comps.sort(key=lambda x: (-x["hit_rate"], -x["settled"], x["competition"]))
    elif sort == "skill":
        comps.sort(key=lambda x: (-(x["skill"] if x["skill"] is not None else -9), -x["settled"], x["competition"]))
    elif sort == "competition":
        comps.sort(key=lambda x: x["competition"])
    else:
        comps.sort(key=lambda x: (-x["settled"], x["competition"]))

    overall = score(records, rates)
    pending_total = int(sum(pending.values()))
    history = []
    try:
        from shared import sqlite_store

        history = sqlite_store.load_accuracy_history(competition or "ALL", window)
    except Exception:
        history = []
    return {
        "ok": True,
        "window": window,
        "from": start,
        "to": end,
        "competition": competition or None,
        **{k: v for k, v in overall.items()},
        "pending": pending_total,
        "total": overall["settled"] + pending_total,
        "trend_delta_pct": _trend(overall, previous, rates),
        "previous_window": {"from": prev_start, "to": prev_end},
        "locked_only": bool(locked_only),
        "sort": sort,
        "overall": overall,
        "competitions": comps,
        "calibration": calibration(records),
        "history": history,
        "metric_notes": {
            "hit_rate": "most likely outcome happened (0-1)",
            "brier": "0 best; 0.667 = uniform guess",
            "log_loss": "lower is better; 1.0986 = uniform guess",
            "rps": "ranked probability score, lower is better",
            "skill": "1 - log_loss / baseline_log_loss; baseline always predicts the competition's long-run "
                     "H/D/A rates; above 0 beats it",
            "skill_uniform": "1 - log_loss / ln 3; above 0 beats a 1/3 guess",
            "trend_delta_pct": "hit-rate change in percentage points vs previous_window; null below "
                               f"{TREND_MIN_GAMES} games",
            "pick_accuracy_pct": "hit rate (0-100) when the model picked that outcome; see *_picks for counts",
            "recent_form": f"last {RECENT_FORM_LEN} graded picks, oldest first",
            "pending": f"predicted fixtures not yet settled kicking off in the next {PENDING_DAYS} days",
            "grading": "pre-match pick vs final score; penalty shoot-outs count as draws; "
                       "prematch_locked = picks taken from the stored pre-kickoff snapshot",
        },
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def record_daily_snapshot(snapshot_date: Optional[str] = None) -> int:
    """Store today's metrics for every window (overall + per competition)."""
    from shared import sqlite_store

    today = _today()
    snapshot_date = snapshot_date or today.isoformat()
    rates = _store_base_rates()
    rows = []
    for window in WINDOWS:
        start, end = _window_bounds(window, today)
        records = load_records(start, end)
        if not records:
            continue
        rows.append({"competition": "ALL", "window": window, **score(records, rates)})
        by_comp: dict = defaultdict(list)
        for r in records:
            by_comp[r["competition"]].append(r)
        for comp, recs in by_comp.items():
            rows.append({"competition": comp, "window": window, **score(recs, rates)})
    return sqlite_store.save_accuracy_snapshot(snapshot_date, rows)
